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
        if must_change and request.path not in self.allowed_paths:
            from django.shortcuts import redirect

            return redirect("first_password_change")
        return self.get_response(request)

