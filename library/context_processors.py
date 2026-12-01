from django.utils.functional import SimpleLazyObject

from .permissions import can_access_recycle_bin as _can_access_recycle_bin


def _resolve_can_access_recycle_bin(request, user) -> bool:
    cached = getattr(request, "_cached_can_access_recycle_bin", None)
    if cached is None:
        cached = _can_access_recycle_bin(user)
        request._cached_can_access_recycle_bin = cached
    return bool(cached)


def account_flags(request):
    undo_deleted = None
    if request.method == "GET" and hasattr(request, "session") and "undo_deleted_material" in request.session:
        undo_deleted = request.session.pop("undo_deleted_material", None)
    user = getattr(request, "user", None)
    must_change = getattr(request, "must_change_password", False)
    if (
        must_change
        or user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        can_recycle = False
    elif getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        can_recycle = True
    else:
        can_recycle = SimpleLazyObject(lambda req=request, u=user: _resolve_can_access_recycle_bin(req, u))
    return {
        "must_change_password": must_change,
        "undo_deleted_material": undo_deleted,
        "can_access_recycle_bin": can_recycle,
    }
