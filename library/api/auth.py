from functools import wraps
import ipaddress
import json
import logging
import time

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import (
    BadRequest,
    RequestDataTooBig,
    SuspiciousOperation,
    TooManyFieldsSent,
    TooManyFilesSent,
)
from django.db.models import prefetch_related_objects
from django.http import JsonResponse, RawPostDataException, UnreadablePostError
from django.http.multipartparser import MultiPartParserError
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt

from ..models import PAT_VALID_SCOPES, AuditLog, PersonalAccessToken, UserAccountState, parse_pat_prefix
from ..services.audit import scrub_sensitive_audit_value
from ..services.validation import strip_nul
from ..views import auth as auth_views
from ..views._helpers import _compat, _version_token

logger = logging.getLogger(__name__)

ERROR_STATUS_MAP = {
    "AUTH_INVALID": 401,
    "SCOPE_INSUFFICIENT": 403,
    "PERMISSION_DENIED": 403,
    "NOT_FOUND": 404,
    "VALIDATION_ERROR": 400,
    "CONFLICT_OPTIMISTIC_LOCK": 409,
    "HASH_DUPLICATE": 409,
    "PAYLOAD_TOO_LARGE": 413,
    "RATE_LIMITED": 429,
}

_FORBIDDEN_QUERY_TOKEN_KEYS = frozenset({"token", "access_token", "api_key"})
_HTTP_METHOD_ORDER = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
_VALID_HTTP_METHODS = frozenset(_HTTP_METHOD_ORDER)


def _apply_api_security_headers(response):
    response.setdefault("Cache-Control", "private, no-store")
    response.setdefault("X-Content-Type-Options", "nosniff")
    return response


def api_json_response(data, *, status=200, headers=None) -> JsonResponse:
    response = JsonResponse(data, status=status)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    if headers:
        for key, value in headers.items():
            response[key] = value
    return response


def api_error(code: str, message: str, *, status=None, details=None, headers=None) -> JsonResponse:
    resolved_status = status if status is not None else ERROR_STATUS_MAP.get(code, 400)
    payload = {
        "error": {
            "code": code,
            "message": message,
            "details": details if details is not None else {},
        }
    }
    return api_json_response(payload, status=resolved_status, headers=headers)


def _resolve_client_ip(request) -> str:
    ip_fn = _compat(
        "_get_client_ip",
        auth_views._get_client_ip,
        auth_views._ORIG_GET_CLIENT_IP,
        "library.views",
    )
    return (ip_fn(request) or "").strip()


def _is_ip_allowed(client_ip: str) -> bool:
    allowed_cidrs = getattr(settings, "AGENT_API_ALLOWED_CIDRS", [])
    if not allowed_cidrs:
        return True
    parsed_ip = auth_views._parse_ip(client_ip)
    if parsed_ip is None:
        return False
    networks = []
    for raw_cidr in allowed_cidrs:
        try:
            networks.append(ipaddress.ip_network(raw_cidr, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid AGENT_API_ALLOWED_CIDRS entry: %s", raw_cidr)
    if not networks:
        return False
    return any(parsed_ip in net for net in networks)


def _is_token_ip_allowed(token: PersonalAccessToken, client_ip: str) -> bool:
    token_cidrs = getattr(token, "allowed_cidrs", None) or []
    if not token_cidrs:
        return True
    parsed_ip = auth_views._parse_ip(client_ip)
    if parsed_ip is None:
        return False
    networks = []
    for raw_cidr in token_cidrs:
        try:
            networks.append(ipaddress.ip_network(raw_cidr, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid token allowed_cidrs entry for token_id=%s: %s", token.pk, raw_cidr)
    if not networks:
        return False
    return any(parsed_ip in net for net in networks)


def _ip_fail_rate_limit_context(client_ip: str) -> tuple[int, int, str, int] | None:
    if not client_ip:
        return None
    limit = max(1, int(getattr(settings, "AGENT_API_IP_FAIL_LIMIT", 30)))
    window = max(1, int(getattr(settings, "AGENT_API_IP_FAIL_WINDOW_SECONDS", 60)))
    now_ts = int(time.time())
    bucket = now_ts // window
    retry_after = max(1, window - (now_ts % window))
    key = f"agent_api_ip_fail_rl:{client_ip}:{bucket}"
    return limit, window, key, retry_after


def _check_agent_ip_fail_rate_limit(client_ip: str) -> int | None:
    ctx = _ip_fail_rate_limit_context(client_ip)
    if ctx is None:
        return None
    limit, _, key, retry_after = ctx
    try:
        count = cache.get(key)
        if count is not None and int(count) >= limit:
            return retry_after
    except Exception:
        logger.warning("Agent API IP fail rate-limit cache error for ip=%s", client_ip, exc_info=True)
    return None


def _record_agent_ip_fail(client_ip: str) -> None:
    ctx = _ip_fail_rate_limit_context(client_ip)
    if ctx is None:
        return
    _, window, key, _ = ctx
    try:
        if cache.add(key, 1, timeout=window):
            return
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, timeout=window)
    except Exception:
        logger.warning("Agent API IP fail counter cache error for ip=%s", client_ip, exc_info=True)


def _check_agent_rate_limit(token_id: int) -> int | None:
    limit = int(getattr(settings, "AGENT_API_RATE_LIMIT", 120))
    window = max(1, int(getattr(settings, "AGENT_API_RATE_WINDOW_SECONDS", 60)))
    if limit <= 0:
        return None
    now_ts = int(time.time())
    bucket = now_ts // window
    key = f"agent_api_rl:{token_id}:{bucket}"
    retry_after = max(1, window - (now_ts % window))
    try:
        added = cache.add(key, 1, timeout=window)
        if added:
            return None
        try:
            count = cache.incr(key)
        except ValueError:
            cache.add(key, 1, timeout=window)
            return None
        if count > limit:
            return retry_after
    except Exception:
        logger.warning("Agent API rate-limit cache error for token_id=%s", token_id, exc_info=True)
    return None


def _consume_api_audit_rate_limit(client_ip: str, reason: str) -> bool:
    window = max(1, int(getattr(settings, "API_AUTH_AUDIT_WINDOW_SECONDS", 60)))
    burst = max(1, int(getattr(settings, "API_AUTH_AUDIT_BURST", 10)))
    key = f"api_audit_rl:{client_ip or 'unknown'}:{reason}"
    try:
        if cache.add(key, 1, timeout=window):
            return True
        try:
            count = cache.incr(key)
        except ValueError:
            cache.set(key, 1, timeout=window)
            return True
        return int(count) <= burst
    except Exception:
        logger.warning("Agent API audit rate-limit cache error for ip=%s reason=%s", client_ip, reason, exc_info=True)
        return False


def _audit_api_denied(
    request,
    *,
    action: str,
    reason: str,
    client_ip: str = "",
    actor=None,
    token=None,
    token_prefix: str = "",
    extra_details: dict | None = None,
) -> None:
    if not _consume_api_audit_rate_limit(client_ip, reason):
        return
    resolved_prefix = ""
    if token is not None:
        resolved_prefix = strip_nul(getattr(token, "prefix", "") or "")
    elif token_prefix:
        resolved_prefix = strip_nul(token_prefix)
    request_id = strip_nul(
        getattr(request, "request_id", "") or request.META.get("HTTP_X_REQUEST_ID", "") or ""
    ).strip()[:64]
    path = strip_nul(getattr(request, "path", "") or "")[:120]
    method = strip_nul((getattr(request, "method", "") or "").upper())[:16]
    details: dict = {
        "source": "agent_api",
        "reason": strip_nul(reason),
        "method": method,
        "path": path,
    }
    if client_ip:
        details["remote_ip"] = strip_nul(client_ip)
    if resolved_prefix:
        details["token_prefix"] = resolved_prefix
    if request_id:
        details["request_id"] = request_id
    if isinstance(extra_details, dict):
        for k, v in extra_details.items():
            details[k] = v
    cleaned_details = scrub_sensitive_audit_value(details)
    try:
        AuditLog.objects.create(
            actor=actor,
            action=action,
            object_type="PersonalAccessToken" if token is not None else "",
            object_id=str(token.pk) if token is not None and getattr(token, "pk", None) is not None else "",
            details=cleaned_details,
        )
    except Exception:
        logger.warning(
            "Failed to record Agent API denial AuditLog for action=%s reason=%s", action, reason, exc_info=True
        )


def _extract_bearer_token(request) -> tuple[str | None, str | None]:
    auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
    if not auth_header:
        return None, "missing_bearer_token"
    parts = auth_header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        return None, "invalid_auth_header"
    return parts[1], None


def _authenticate_agent_request(request):
    client_ip = _resolve_client_ip(request)
    if any(key.casefold() in _FORBIDDEN_QUERY_TOKEN_KEYS for key in request.GET):
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason="query_token_forbidden",
            client_ip=client_ip,
            actor=None,
        )
        return (
            None,
            client_ip,
            None,
            api_error(
                "AUTH_INVALID",
                "Tokens in URL query parameters are forbidden; use Authorization: Bearer.",
                details={"reason": "query_token_forbidden"},
            ),
        )

    if not _is_ip_allowed(client_ip):
        raw_hdr_token, _ = _extract_bearer_token(request)
        parsed_prefix = parse_pat_prefix(raw_hdr_token) if raw_hdr_token else None
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason="cidr_not_allowed",
            client_ip=client_ip,
            actor=None,
            token_prefix=parsed_prefix or "",
        )
        return (
            None,
            client_ip,
            None,
            api_error(
                "AUTH_INVALID",
                "Client IP address is not in AGENT_API_ALLOWED_CIDRS.",
                details={"reason": "cidr_not_allowed"},
            ),
        )

    ip_retry_after = _check_agent_ip_fail_rate_limit(client_ip)
    if ip_retry_after is not None:
        return (
            None,
            client_ip,
            None,
            api_error(
                "RATE_LIMITED",
                "Too many failed authentication attempts; retry later.",
                status=429,
                details={"retry_after": ip_retry_after, "reason": "ip_rate_limited"},
                headers={"Retry-After": str(ip_retry_after)},
            ),
        )

    raw_token, header_reason = _extract_bearer_token(request)
    if header_reason is not None or raw_token is None:
        _record_agent_ip_fail(client_ip)
        resolved_reason = header_reason or "invalid_auth_header"
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason=resolved_reason,
            client_ip=client_ip,
            actor=None,
        )
        return (
            None,
            client_ip,
            None,
            api_error(
                "AUTH_INVALID",
                "Missing or invalid Bearer token.",
                details={"reason": resolved_reason},
            ),
        )

    prefix = parse_pat_prefix(raw_token)
    if prefix is None:
        _record_agent_ip_fail(client_ip)
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason="invalid_token",
            client_ip=client_ip,
            actor=None,
        )
        return (
            None,
            client_ip,
            None,
            api_error(
                "AUTH_INVALID",
                "Invalid personal access token.",
                details={"reason": "invalid_token"},
            ),
        )

    token = PersonalAccessToken.objects.select_related("user", "user__account_state").filter(prefix=prefix).first()
    if token is None or not token.verify_token(raw_token):
        _record_agent_ip_fail(client_ip)
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason="invalid_token",
            client_ip=client_ip,
            actor=None,
            token_prefix=prefix,
        )
        return (
            None,
            client_ip,
            None,
            api_error(
                "AUTH_INVALID",
                "Invalid personal access token.",
                details={"reason": "invalid_token"},
            ),
        )

    if token.is_revoked:
        _record_agent_ip_fail(client_ip)
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason="token_revoked",
            client_ip=client_ip,
            actor=token.user,
            token=token,
        )
        return (
            None,
            client_ip,
            None,
            api_error(
                "AUTH_INVALID",
                "Personal access token has been revoked.",
                details={"reason": "token_revoked"},
            ),
        )

    now = timezone.now()
    if token.is_expired(now=now):
        _record_agent_ip_fail(client_ip)
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason="token_expired",
            client_ip=client_ip,
            actor=token.user,
            token=token,
        )
        return (
            None,
            client_ip,
            now,
            api_error(
                "AUTH_INVALID",
                "Personal access token has expired.",
                details={"reason": "token_expired"},
            ),
        )

    if not token.user.is_active:
        _record_agent_ip_fail(client_ip)
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason="user_inactive",
            client_ip=client_ip,
            actor=token.user,
            token=token,
        )
        return (
            None,
            client_ip,
            now,
            api_error(
                "AUTH_INVALID",
                "Token owner account is inactive.",
                details={"reason": "user_inactive"},
            ),
        )

    try:
        acct_state = token.user.account_state
    except UserAccountState.DoesNotExist:
        acct_state = None
    if acct_state is not None and acct_state.must_change_password:
        _record_agent_ip_fail(client_ip)
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason="password_change_required",
            client_ip=client_ip,
            actor=token.user,
            token=token,
        )
        return (
            None,
            client_ip,
            now,
            api_error(
                "AUTH_INVALID",
                "Account must change initial password before using Agent API.",
                details={"reason": "password_change_required"},
            ),
        )

    if not _is_token_ip_allowed(token, client_ip):
        _record_agent_ip_fail(client_ip)
        _audit_api_denied(
            request,
            action="api.auth.denied",
            reason="token_cidr_not_allowed",
            client_ip=client_ip,
            actor=token.user,
            token=token,
        )
        return (
            None,
            client_ip,
            now,
            api_error(
                "AUTH_INVALID",
                "Client IP address is not in token allowed_cidrs.",
                details={"reason": "token_cidr_not_allowed"},
            ),
        )

    prefetch_related_objects([token], "allowed_groups")
    return token, client_ip, now, None


def _enforce_scope_and_rate_limit(request, token, client_ip: str, now, scope: str | None):
    retry_after = _check_agent_rate_limit(token.pk)
    if retry_after is not None:
        return api_error(
            "RATE_LIMITED",
            "Agent API rate limit exceeded.",
            details={"retry_after": retry_after},
            headers={"Retry-After": str(retry_after)},
        )

    if scope is not None and not token.has_scope(scope):
        _audit_api_denied(
            request,
            action="api.scope.denied",
            reason="scope_insufficient",
            client_ip=client_ip,
            actor=token.user,
            token=token,
            extra_details={"required_scope": scope},
        )
        return api_error(
            "SCOPE_INSUFFICIENT",
            f"Token lacks required scope: {scope}.",
            details={"required_scope": scope},
        )

    parsed_ip = auth_views._parse_ip(client_ip)
    last_used_ip = str(parsed_ip) if parsed_ip is not None else None
    if (
        token.last_used_at is None
        or (now - token.last_used_at).total_seconds() >= 60
        or token.last_used_ip != last_used_ip
    ):
        PersonalAccessToken.objects.filter(pk=token.pk).update(
            last_used_at=now,
            last_used_ip=last_used_ip,
        )
        token.last_used_at = now
        token.last_used_ip = last_used_ip

    request.agent_token = token
    request.agent_user = token.user
    request.agent_client_ip = client_ip
    request.user = token.user
    return None


def agent_api_endpoint(view_func=None, *, scope: str = "read"):
    if scope not in PAT_VALID_SCOPES:
        raise ValueError(f"Unsupported Agent API scope: {scope!r}")

    def decorator(func):
        @csrf_exempt
        @wraps(func)
        def wrapped(request, *args, **kwargs):
            token, client_ip, now, auth_err = _authenticate_agent_request(request)
            if auth_err is not None:
                return auth_err

            scope_err = _enforce_scope_and_rate_limit(request, token, client_ip, now, scope)
            if scope_err is not None:
                return scope_err

            response = func(request, *args, **kwargs)
            return _apply_api_security_headers(response)

        return wrapped

    if view_func is not None:
        return decorator(view_func)
    return decorator


def agent_method_dispatch(handlers: dict, *, allow_head: bool = True):
    if not handlers:
        raise ValueError("handlers must be a non-empty mapping of HTTP method -> (scope, view_func)")

    normalized_handlers = {}
    for method, spec in handlers.items():
        if not isinstance(method, str) or method.upper() not in _VALID_HTTP_METHODS:
            raise ValueError(f"Unsupported HTTP method: {method!r}")
        if not isinstance(spec, tuple) or len(spec) != 2:
            raise ValueError(f"Handler spec for {method!r} must be (scope, callable)")
        scope, handler = spec
        if scope not in PAT_VALID_SCOPES:
            raise ValueError(f"Unsupported Agent API scope: {scope!r}")
        if not callable(handler):
            raise ValueError(f"Handler for {method!r} must be callable")
        normalized_handlers[method.upper()] = (scope, handler)

    allowed_set = set(normalized_handlers)
    if allow_head and "GET" in normalized_handlers:
        allowed_set.add("HEAD")
    allowed_methods = [m for m in _HTTP_METHOD_ORDER if m in allowed_set]
    allow_header = ", ".join(allowed_methods)

    @csrf_exempt
    def wrapped(request, *args, **kwargs):
        token, client_ip, now, auth_err = _authenticate_agent_request(request)
        if auth_err is not None:
            return auth_err

        method = (request.method or "").upper()
        lookup_method = "GET" if (method == "HEAD" and allow_head and "HEAD" not in normalized_handlers) else method
        target = normalized_handlers.get(lookup_method)
        if target is None:
            retry_after = _check_agent_rate_limit(token.pk)
            if retry_after is not None:
                return api_error(
                    "RATE_LIMITED",
                    "Agent API rate limit exceeded.",
                    details={"retry_after": retry_after},
                    headers={"Retry-After": str(retry_after)},
                )
            return api_error(
                "METHOD_NOT_ALLOWED",
                f"Method {method or 'UNKNOWN'} not allowed.",
                status=405,
                details={"method": method, "allowed_methods": allowed_methods},
                headers={"Allow": allow_header},
            )

        required_scope, handler = target
        scope_err = _enforce_scope_and_rate_limit(request, token, client_ip, now, required_scope)
        if scope_err is not None:
            return scope_err

        response = handler(request, *args, **kwargs)
        return _apply_api_security_headers(response)

    wrapped._agent_methods = {m: s for m, (s, _) in normalized_handlers.items()}
    return wrapped


@csrf_exempt
def api_not_found(request, *args, **kwargs):
    token, client_ip, now, auth_err = _authenticate_agent_request(request)
    if auth_err is not None:
        return auth_err

    rate_err = _enforce_scope_and_rate_limit(request, token, client_ip, now, scope=None)
    if rate_err is not None:
        return rate_err

    return api_error("NOT_FOUND", "API endpoint not found.", status=404)


def _contains_null_byte(value) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, list):
        return any(_contains_null_byte(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_null_byte(k) or _contains_null_byte(v) for k, v in value.items())
    return False


def parse_multipart_request(request, *, check_null_bytes: bool = True):
    try:
        files_data = request.FILES
        post_data = request.POST
    except RequestDataTooBig:
        request._mark_post_parse_error()
        return (
            None,
            None,
            api_error(
                "PAYLOAD_TOO_LARGE",
                "Request payload exceeds server limit.",
                status=413,
                details={"reason": "request_data_too_big"},
            ),
        )
    except TooManyFilesSent:
        request._mark_post_parse_error()
        return (
            None,
            None,
            api_error(
                "PAYLOAD_TOO_LARGE",
                "Too many files in multipart request.",
                status=413,
                details={"reason": "too_many_files"},
            ),
        )
    except TooManyFieldsSent:
        request._mark_post_parse_error()
        return (
            None,
            None,
            api_error(
                "PAYLOAD_TOO_LARGE",
                "Too many fields in multipart request.",
                status=413,
                details={"reason": "too_many_fields"},
            ),
        )
    except MultiPartParserError:
        request._mark_post_parse_error()
        return (
            None,
            None,
            api_error(
                "VALIDATION_ERROR",
                "Malformed multipart/form-data request.",
                status=400,
                details={"reason": "invalid_multipart"},
            ),
        )
    except (BadRequest, UnreadablePostError, SuspiciousOperation):
        return (
            None,
            None,
            api_error(
                "VALIDATION_ERROR",
                "Malformed request body.",
                status=400,
                details={"reason": "bad_request"},
            ),
        )

    if check_null_bytes:
        for key, values in post_data.lists():
            if "\x00" in key:
                return (
                    None,
                    None,
                    api_error(
                        "VALIDATION_ERROR",
                        "Request field name must not contain null bytes.",
                        details={"field": key.replace("\x00", ""), "reason": "null_byte"},
                    ),
                )
            for val in values:
                if "\x00" in val:
                    return (
                        None,
                        None,
                        api_error(
                            "VALIDATION_ERROR",
                            f"Field '{key}' must not contain null bytes.",
                            details={"field": key, "reason": "null_byte"},
                        ),
                    )
        for field_key, file_list in files_data.lists():
            for uploaded in file_list:
                if "\x00" in (getattr(uploaded, "name", "") or ""):
                    return (
                        None,
                        None,
                        api_error(
                            "VALIDATION_ERROR",
                            f"Filename for '{field_key}' must not contain null bytes.",
                            details={"field": field_key, "reason": "null_byte"},
                        ),
                    )
    return post_data, files_data, None


def parse_json_body(request, *, required: bool = True, max_bytes: int = 2 * 1024 * 1024):
    content_type = (request.content_type or "").split(";")[0].strip().lower()
    raw_len = request.META.get("CONTENT_LENGTH")
    if raw_len:
        try:
            if int(raw_len) > max_bytes:
                return None, api_error(
                    "PAYLOAD_TOO_LARGE",
                    f"Request body exceeds {max_bytes} bytes.",
                    status=413,
                    details={"max_bytes": max_bytes},
                )
        except ValueError:
            pass
    if content_type == "multipart/form-data":
        if required:
            return None, api_error(
                "VALIDATION_ERROR",
                "Multipart form data is not supported on JSON endpoints.",
                details={"reason": "invalid_content_type"},
            )
        if (request.method or "").upper() == "POST":
            post_data, files_data, mp_err = parse_multipart_request(request, check_null_bytes=False)
            if mp_err is not None:
                return None, mp_err
            if not post_data and not files_data:
                return {}, None
            return None, api_error(
                "VALIDATION_ERROR",
                "JSON request body is required when payload is provided.",
                details={"reason": "invalid_content_type"},
            )
    try:
        raw_body = request.body
    except RequestDataTooBig:
        return None, api_error(
            "PAYLOAD_TOO_LARGE",
            f"Request body exceeds {max_bytes} bytes.",
            status=413,
            details={"max_bytes": max_bytes},
        )
    except RawPostDataException:
        return None, api_error(
            "VALIDATION_ERROR",
            "Request body could not be read.",
            details={"reason": "invalid_body"},
        )
    except (BadRequest, UnreadablePostError, SuspiciousOperation):
        return None, api_error(
            "VALIDATION_ERROR",
            "Malformed request body.",
            details={"reason": "bad_request"},
        )
    if len(raw_body) > max_bytes:
        return None, api_error(
            "PAYLOAD_TOO_LARGE",
            f"Request body exceeds {max_bytes} bytes.",
            status=413,
            details={"max_bytes": max_bytes},
        )
    if not raw_body or not raw_body.strip():
        if required:
            return None, api_error(
                "VALIDATION_ERROR",
                "JSON request body is required.",
                details={"reason": "empty_body"},
            )
        return {}, None
    if content_type == "multipart/form-data":
        return None, api_error(
            "VALIDATION_ERROR",
            "JSON request body is required when payload is provided.",
            details={"reason": "invalid_content_type"},
        )
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return None, api_error(
            "VALIDATION_ERROR",
            "Request body must be valid UTF-8 JSON.",
            details={"reason": "invalid_utf8"},
        )
    if "\x00" in text:
        return None, api_error(
            "VALIDATION_ERROR",
            "Request body must not contain null bytes.",
            details={"reason": "null_byte"},
        )
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None, api_error(
            "VALIDATION_ERROR",
            "Invalid JSON request body.",
            details={"reason": "invalid_json"},
        )
    if not isinstance(data, dict):
        return None, api_error(
            "VALIDATION_ERROR",
            "JSON request body must be an object.",
            details={"reason": "json_not_object"},
        )
    if _contains_null_byte(data):
        return None, api_error(
            "VALIDATION_ERROR",
            "Request body must not contain null bytes.",
            details={"reason": "null_byte"},
        )
    return data, None


def parse_bool_value(raw_val, *, field_name: str, default=None):
    if raw_val is None:
        return default, None
    if isinstance(raw_val, bool):
        return raw_val, None
    if isinstance(raw_val, str):
        lowered = raw_val.strip().lower()
        if not lowered:
            return default, None
        if lowered in {"1", "true", "yes", "on"}:
            return True, None
        if lowered in {"0", "false", "no", "off"}:
            return False, None
    return None, api_error(
        "VALIDATION_ERROR",
        f"Invalid boolean value for {field_name}.",
        details={"field": field_name},
    )


def matches_expected_updated_at(raw_expected, current_dt) -> tuple[bool, str | None]:
    if raw_expected is None:
        return False, "missing_expected_updated_at"
    if not isinstance(raw_expected, str):
        return False, "invalid_expected_updated_at"
    token = raw_expected.strip()
    if not token:
        return False, "missing_expected_updated_at"
    if current_dt is None:
        return False, "stale_expected_updated_at"
    if token == _version_token(current_dt):
        return True, None
    parsed = parse_datetime(token)
    if parsed is not None and timezone.is_aware(parsed):
        if parsed == current_dt or _version_token(parsed) == _version_token(current_dt):
            return True, None
    return False, "stale_expected_updated_at"


def optimistic_lock_error(
    raw_expected,
    current_dt,
    *,
    latest_snapshot: dict,
    reason: str | None = None,
    extra_details: dict | None = None,
):
    resolved_reason = reason or (
        "missing_expected_updated_at"
        if not (isinstance(raw_expected, str) and raw_expected.strip())
        else "stale_expected_updated_at"
    )
    details = {
        "reason": resolved_reason,
        "expected_updated_at": raw_expected if raw_expected not in (None, "") else None,
        "current_updated_at": current_dt.isoformat() if current_dt else None,
        "current_version_token": _version_token(current_dt),
        "latest": latest_snapshot,
    }
    if extra_details:
        details.update(extra_details)
    return api_error(
        "CONFLICT_OPTIMISTIC_LOCK",
        "Missing or stale expected_updated_at; refresh latest state and retry.",
        status=409,
        details=details,
    )
