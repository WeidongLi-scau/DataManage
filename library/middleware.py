import logging
import secrets

from django.core.exceptions import PermissionDenied
from django.http import Http404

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
    allowed_paths = {"/password/change/", "/logout/", "/health/"}

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from .models import UserAccountState

        must_change = bool(
            request.user.is_authenticated
            and (
                request.session.get("must_change_password")
                or UserAccountState.objects.filter(user=request.user, must_change_password=True).exists()
            )
        )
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
            return api_error("SCOPE_INSUFFICIENT", "Permission denied.", status=403)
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
        if response.status_code == 404 and content_type != "application/json":
            response = api_error("NOT_FOUND", "API endpoint or resource not found.", status=404)
        elif response.status_code == 405 and content_type != "application/json":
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
        elif response.status_code >= 500 and content_type != "application/json":
            response = api_error("INTERNAL_ERROR", "Internal server error.", status=500)

        return _apply_api_security_headers(response)
