import secrets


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
        if must_change and request.path not in self.allowed_paths and not request.path.startswith("/api/v1/"):
            from django.shortcuts import redirect

            return redirect("first_password_change")
        return self.get_response(request)
