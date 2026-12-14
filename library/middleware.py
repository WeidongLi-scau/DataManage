from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
import json
import logging
import re
import secrets
import time
import uuid

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import (
    BadRequest,
    PermissionDenied,
    RequestDataTooBig,
    SuspiciousOperation,
    TooManyFieldsSent,
    TooManyFilesSent,
)
from django.http import Http404, RawPostDataException, UnreadablePostError
from django.http.multipartparser import MultiPartParserError
from django.utils import timezone

from .services.telemetry import record_http_metric

logger = logging.getLogger(__name__)

_REQUEST_ID_CTX: ContextVar[str] = ContextVar("teaminfo_request_id", default="")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,128}$")


def get_current_request_id() -> str:
    return _REQUEST_ID_CTX.get() or ""


def _sanitize_request_id(raw_value: str | None) -> str:
    candidate = (raw_value or "").strip()
    if candidate and _REQUEST_ID_RE.fullmatch(candidate):
        return candidate
    return uuid.uuid4().hex


class RequestIDLogFilter(logging.Filter):
    """Attach the active request_id from contextvar to every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "request_id", None):
            record.request_id = get_current_request_id() or "-"
        return True


class JsonLogFormatter(logging.Formatter):
    """Structured single-line JSON log formatter for LOG_FORMAT=json deployments."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", None) or get_current_request_id() or "-",
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class RequestIDMiddleware:
    """Propagate validated X-Request-ID from Nginx or mint a UUID4 hex, binding logging context."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        req_id = _sanitize_request_id(request.META.get("HTTP_X_REQUEST_ID"))
        request.request_id = req_id
        token = _REQUEST_ID_CTX.set(req_id)
        started = time.monotonic()
        response = None
        try:
            response = self.get_response(request)
        finally:
            _REQUEST_ID_CTX.reset(token)
            elapsed = max(0.0, time.monotonic() - started)
            status_code = getattr(response, "status_code", 500) if response is not None else 500
            try:
                record_http_metric(getattr(request, "method", "OTHER"), status_code, elapsed)
            except Exception:
                pass
        response["X-Request-ID"] = req_id
        return response


class StrictCSPMiddleware:
    _PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=()"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        nonce = secrets.token_urlsafe(16)
        request.csp_nonce = nonce
        response = self.get_response(request)
        style_src = f"style-src 'self' 'nonce-{nonce}'" if response.status_code == 500 else "style-src 'self'"
        csp = (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            f"{style_src}; "
            "img-src 'self' data: blob:; "
            "font-src 'self'; "
            "frame-src 'self'; "
            "object-src 'none'; "
            "base-uri 'none'; "
            "form-action 'self'; "
            "frame-ancestors 'self'"
        )
        response.setdefault("Content-Security-Policy", csp)
        response.setdefault("Referrer-Policy", "same-origin")
        response.setdefault("Permissions-Policy", self._PERMISSIONS_POLICY)
        response.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.setdefault("X-Content-Type-Options", "nosniff")
        response.setdefault("X-Frame-Options", "SAMEORIGIN")
        return response


def _is_agent_api_path(path: str) -> bool:
    return path == "/api/v1" or path.startswith("/api/v1/")


def _matches_exempt_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        bare = prefix.rstrip("/")
        if path == bare or path.startswith(f"{bare}/"):
            return True
    return False


class PasswordChangeRequiredMiddleware:
    _no_account_query_paths = frozenset(
        {
            "/health/",
            "/health/live",
            "/health/live/",
            "/health/ready",
            "/health/ready/",
            "/metrics",
            "/metrics/",
            "/favicon.ico",
        }
    )
    _exempt_prefixes = ("/login/2fa/", "/login/oidc/", "/s/")
    allowed_paths = {
        "/password/change/",
        "/logout/",
        "/health/",
        "/health/live",
        "/health/live/",
        "/health/ready",
        "/health/ready/",
        "/metrics",
        "/metrics/",
        "/favicon.ico",
    }

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _touch_active_user_session(session_key: str) -> None:
        throttle_seconds = max(0, int(getattr(settings, "USER_SESSION_LAST_SEEN_THROTTLE_SECONDS", 300)))
        seen_cache_key = f"usess_seen:v1:{session_key}"
        if throttle_seconds > 0:
            try:
                if cache.get(seen_cache_key):
                    return
            except Exception:
                pass

        from .models import UserSession

        now = timezone.now()
        qs = UserSession.objects.filter(session_key=session_key, revoked_at__isnull=True)
        if throttle_seconds > 0:
            qs = qs.filter(last_seen_at__lte=now - timedelta(seconds=throttle_seconds))
        qs.update(last_seen_at=now)
        if throttle_seconds > 0:
            try:
                cache.set(seen_cache_key, 1, timeout=throttle_seconds)
            except Exception:
                pass

    def __call__(self, request):
        path = request.path
        if (
            path in self._no_account_query_paths
            or _is_agent_api_path(path)
            or _matches_exempt_prefix(path, self._exempt_prefixes)
        ):
            request.must_change_password = False
            return self.get_response(request)

        from .models import UserAccountState

        must_change = False
        onboarding_dismissed = False
        security_role = "standard"
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            session = getattr(request, "session", None)
            use_cache = not getattr(settings, "TESTING", False)
            session_key = str(getattr(session, "session_key", "") or "")[:64] if session is not None else ""
            if use_cache and session_key:
                self._touch_active_user_session(session_key)
            cache_key = f"must_change_pw:v1:{user.pk}"
            cached = None
            if use_cache:
                try:
                    cached = cache.get(cache_key)
                except Exception:
                    cached = None
            if (
                isinstance(cached, dict)
                and "must_change_password" in cached
                and "onboarding_dismissed" in cached
                and "security_role" in cached
            ):
                must_change = bool(cached["must_change_password"])
                onboarding_dismissed = bool(cached["onboarding_dismissed"])
                security_role = cached["security_role"] or "standard"
            else:
                row = (
                    UserAccountState.objects.filter(user=user)
                    .values_list("must_change_password", "onboarding_dismissed", "security_role")
                    .first()
                )
                if row is not None:
                    must_change = bool(row[0])
                    onboarding_dismissed = bool(row[1])
                    security_role = row[2] or "standard"
                if use_cache:
                    try:
                        cache.set(
                            cache_key,
                            {
                                "must_change_password": must_change,
                                "onboarding_dismissed": onboarding_dismissed,
                                "security_role": security_role,
                            },
                            timeout=60,
                        )
                    except Exception:
                        pass
            if session and session.get("must_change_password"):
                must_change = True
            user._cached_security_role = security_role
        request.must_change_password = must_change
        request._account_state_flags = {
            "must_change_password": must_change,
            "onboarding_dismissed": onboarding_dismissed,
            "security_role": security_role,
        }
        if (
            must_change
            and path not in self.allowed_paths
            and not _is_agent_api_path(path)
            and not _matches_exempt_prefix(path, self._exempt_prefixes)
        ):
            from django.shortcuts import redirect

            return redirect("first_password_change")
        return self.get_response(request)


class AgentAPIMiddleware:
    """Enforce JSON error envelopes and security headers for /api/v1/ requests."""

    def __init__(self, get_response):
        self.get_response = get_response

    def process_exception(self, request, exception):
        if not _is_agent_api_path(request.path):
            return None
        from .api.auth import api_error

        if isinstance(exception, Http404):
            return api_error("NOT_FOUND", "Resource not found.", status=404)
        if isinstance(exception, PermissionDenied):
            return api_error("PERMISSION_DENIED", "Permission denied.", status=403)
        if isinstance(exception, RequestDataTooBig):
            request._mark_post_parse_error()
            return api_error(
                "PAYLOAD_TOO_LARGE",
                "Request payload exceeds server limit.",
                status=413,
                details={"reason": "request_data_too_big"},
            )
        if isinstance(exception, TooManyFilesSent):
            request._mark_post_parse_error()
            return api_error(
                "PAYLOAD_TOO_LARGE",
                "Too many files in multipart request.",
                status=413,
                details={"reason": "too_many_files"},
            )
        if isinstance(exception, TooManyFieldsSent):
            request._mark_post_parse_error()
            return api_error(
                "PAYLOAD_TOO_LARGE",
                "Too many fields in multipart request.",
                status=413,
                details={"reason": "too_many_fields"},
            )
        if isinstance(exception, MultiPartParserError):
            request._mark_post_parse_error()
            return api_error(
                "VALIDATION_ERROR",
                "Malformed multipart/form-data request.",
                status=400,
                details={"reason": "invalid_multipart"},
            )
        if isinstance(exception, RawPostDataException):
            return api_error(
                "VALIDATION_ERROR",
                "Request body could not be read.",
                status=400,
                details={"reason": "invalid_body"},
            )
        if isinstance(exception, (BadRequest, UnreadablePostError, SuspiciousOperation)):
            return api_error(
                "VALIDATION_ERROR",
                "Malformed request body.",
                status=400,
                details={"reason": "bad_request"},
            )
        logger.exception("Unhandled exception in Agent API: %s %s", request.method, request.path)
        return api_error("INTERNAL_ERROR", "Internal server error.", status=500)

    def __call__(self, request):
        if not _is_agent_api_path(request.path):
            return self.get_response(request)

        from .api.auth import _apply_api_security_headers, api_error, api_not_found

        try:
            if request.path == "/api/v1":
                response = api_not_found(request)
            else:
                response = self.get_response(request)
        except Exception as exc:
            response = self.process_exception(request, exc)
            if response is None:
                raise

        content_type = (response.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            if response.status_code == 400:
                response = api_error(
                    "VALIDATION_ERROR",
                    "Bad request.",
                    status=400,
                    details={"reason": "bad_request"},
                )
            elif response.status_code == 401:
                response = api_error(
                    "AUTH_INVALID",
                    "Authentication required.",
                    status=401,
                    details={"reason": "unauthorized"},
                )
            elif response.status_code == 403:
                response = api_error(
                    "PERMISSION_DENIED",
                    "Permission denied.",
                    status=403,
                    details={"reason": "forbidden"},
                )
            elif response.status_code == 404:
                response = api_error("NOT_FOUND", "API endpoint or resource not found.", status=404)
            elif response.status_code == 405:
                allow_header = response.get("Allow", "")
                allowed = [m.strip() for m in allow_header.split(",") if m.strip()]
                headers = {"Allow": allow_header} if allow_header else None
                response = api_error(
                    "METHOD_NOT_ALLOWED",
                    f"Method {request.method} not allowed.",
                    status=405,
                    details={"method": request.method, "allowed_methods": allowed},
                    headers=headers,
                )
            elif response.status_code == 413:
                response = api_error(
                    "PAYLOAD_TOO_LARGE",
                    "Request payload exceeds server limit.",
                    status=413,
                    details={"reason": "payload_too_large"},
                )
            elif response.status_code == 429:
                response = api_error(
                    "RATE_LIMITED",
                    "Rate limit exceeded.",
                    status=429,
                    details={"reason": "rate_limited"},
                    headers={"Retry-After": response.get("Retry-After") or "60"},
                )
            elif response.status_code >= 500:
                response = api_error("INTERNAL_ERROR", "Internal server error.", status=500)

        return _apply_api_security_headers(response)
