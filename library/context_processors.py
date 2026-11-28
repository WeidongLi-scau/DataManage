def account_flags(request):
    undo_deleted = None
    if request.method == "GET" and hasattr(request, "session") and "undo_deleted_material" in request.session:
        undo_deleted = request.session.pop("undo_deleted_material", None)
    return {
        "must_change_password": getattr(request, "must_change_password", False),
        "undo_deleted_material": undo_deleted,
    }
