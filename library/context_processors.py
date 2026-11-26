def account_flags(request):
    return {"must_change_password": getattr(request, "must_change_password", False)}
