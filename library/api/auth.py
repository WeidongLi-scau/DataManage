from functools import wraps
import ipaddress
import logging
import time

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from ..models import PAT_VALID_SCOPES, PersonalAccessToken, UserAccountState, parse_pat_prefix
from ..views import auth as auth_views
from ..views._helpers import _compat

logger = logging.getLogger(__name__)

ERROR_STATUS_MAP = {
    "AUTH_INVALID": 401,
    "SCOPE_INSUFFICIENT": 403,
    "NOT_FOUND": 404,
    "VALIDATION_ERROR": 400,
    "CONFLICT_OPTIMISTIC_LOCK": 409,
    "HASH_DUPLICATE": 409,
    "PAYLOAD_TOO_LARGE": 413,
    "RATE_LIMITED": 429,
}

_FORBIDDEN_QUERY_TOKEN_KEYS = frozenset({"token", "access_token", "api_key"})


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
            logger.warning("Invalid AGENT_API_ALLOWED_CIDRS entry: %s", raw_cidr)
    if not networks:
        return False
    return any(parsed_ip in net for net in networks)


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


def _extract_bearer_token(request) -> tuple[str | None, str | None]:
    auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
    if not auth_header:
        return None, "missing_bearer_token"
    parts = auth_header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        return None, "invalid_auth_header"
    return parts[1], None


def agent_api_endpoint(view_func=None, *, scope: str = "read"):
    if scope not in PAT_VALID_SCOPES:
        raise ValueError(f"Unsupported Agent API scope: {scope!r}")

    def decorator(func):
        @csrf_exempt
        @wraps(func)
        def wrapped(request, *args, **kwargs):
            if any(key.casefold() in _FORBIDDEN_QUERY_TOKEN_KEYS for key in request.GET):
                return api_error(
                    "AUTH_INVALID",
                    "Tokens in URL query parameters are forbidden; use Authorization: Bearer.",
                    details={"reason": "query_token_forbidden"},
                )

            client_ip = _resolve_client_ip(request)
            if not _is_ip_allowed(client_ip):
                return api_error(
                    "AUTH_INVALID",
                    "Client IP address is not in AGENT_API_ALLOWED_CIDRS.",
                    details={"reason": "cidr_not_allowed"},
                )

            raw_token, header_reason = _extract_bearer_token(request)
            if header_reason is not None or raw_token is None:
                return api_error(
                    "AUTH_INVALID",
                    "Missing or invalid Bearer token.",
                    details={"reason": header_reason or "invalid_auth_header"},
                )

            prefix = parse_pat_prefix(raw_token)
            if prefix is None:
                return api_error(
                    "AUTH_INVALID",
                    "Invalid personal access token.",
                    details={"reason": "invalid_token"},
                )

            token = PersonalAccessToken.objects.select_related("user").filter(prefix=prefix).first()
            if token is None or not token.verify_token(raw_token):
                return api_error(
                    "AUTH_INVALID",
                    "Invalid personal access token.",
                    details={"reason": "invalid_token"},
                )

            if token.is_revoked:
                return api_error(
                    "AUTH_INVALID",
                    "Personal access token has been revoked.",
                    details={"reason": "token_revoked"},
                )

            now = timezone.now()
            if token.is_expired(now=now):
                return api_error(
                    "AUTH_INVALID",
                    "Personal access token has expired.",
                    details={"reason": "token_expired"},
                )

            if not token.user.is_active:
                return api_error(
                    "AUTH_INVALID",
                    "Token owner account is inactive.",
                    details={"reason": "user_inactive"},
                )

            if UserAccountState.objects.filter(user_id=token.user_id, must_change_password=True).exists():
                return api_error(
                    "AUTH_INVALID",
                    "Account must change initial password before using Agent API.",
                    details={"reason": "password_change_required"},
                )

            if not token.has_scope(scope):
                return api_error(
                    "SCOPE_INSUFFICIENT",
                    f"Token lacks required scope: {scope}.",
                    details={"required_scope": scope},
                )

            retry_after = _check_agent_rate_limit(token.pk)
            if retry_after is not None:
                return api_error(
                    "RATE_LIMITED",
                    "Agent API rate limit exceeded.",
                    details={"retry_after": retry_after},
                    headers={"Retry-After": str(retry_after)},
                )

            parsed_ip = auth_views._parse_ip(client_ip)
            last_used_ip = str(parsed_ip) if parsed_ip is not None else None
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

            response = func(request, *args, **kwargs)
            return _apply_api_security_headers(response)

        return wrapped

    if view_func is not None:
        return decorator(view_func)
    return decorator
