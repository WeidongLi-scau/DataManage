import logging
import secrets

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

logger = logging.getLogger(__name__)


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


class PasswordChangeRequiredMiddleware:
    allowed_paths = {"/password/change/", "/logout/", "/health/", "/favicon.ico"}

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path in {"/health/", "/favicon.ico"} or _is_agent_api_path(request.path):
            request.must_change_password = False
            return self.get_response(request)

        from .models import UserAccountState

        must_change = False
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            session = getattr(request, "session", None)
            if session and session.get("must_change_password"):
                must_change = True
            else:
                use_cache = not getattr(settings, "TESTING", False)
                cache_key = f"must_change_pw:v1:{user.pk}"
                cached = None
                if use_cache:
                    try:
                        cached = cache.get(cache_key)
                    except Exception:
                        cached = None
                if cached is not None:
                    must_change = bool(cached)
                else:
                    must_change = UserAccountState.objects.filter(user=user, must_change_password=True).exists()
                    if use_cache:
                        try:
                            cache.set(cache_key, must_change, timeout=60)
                        except Exception:
                            pass
        request.must_change_password = must_change
        if must_change and request.path not in self.allowed_paths and not _is_agent_api_path(request.path):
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
