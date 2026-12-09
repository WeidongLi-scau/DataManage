from django.core.cache import cache
from django.utils.functional import SimpleLazyObject

from .models import UserAccountState
from .permissions import can_access_recycle_bin as _can_access_recycle_bin
from .permissions import manageable_groups as _manageable_groups
from .services.notifications import unread_notification_count as _unread_notification_count

NOTIFICATION_UNREAD_CACHE_KEY_PREFIX = "notif_unread:v1:"
NOTIFICATION_UNREAD_CACHE_TTL = 300


def unread_notification_cache_key(user_id: int) -> str:
    return f"{NOTIFICATION_UNREAD_CACHE_KEY_PREFIX}{int(user_id)}"


def invalidate_unread_notification_cache(user_id: int | None) -> None:
    if user_id:
        cache.delete(unread_notification_cache_key(user_id))


def _resolve_can_access_recycle_bin(request, user) -> bool:
    cached = getattr(request, "_cached_can_access_recycle_bin", None)
    if cached is None:
        cached = _can_access_recycle_bin(user)
        request._cached_can_access_recycle_bin = cached
    return bool(cached)


def _resolve_can_manage_any_group(request, user) -> bool:
    cached = getattr(request, "_cached_can_manage_any_group", None)
    if cached is None:
        cached = _manageable_groups(user).exists()
        request._cached_can_manage_any_group = cached
    return bool(cached)


def _resolve_show_onboarding_card(request, user) -> bool:
    cached = getattr(request, "_cached_show_onboarding_card", None)
    if cached is None:
        flags = getattr(request, "_account_state_flags", None)
        if isinstance(flags, dict) and "onboarding_dismissed" in flags:
            cached = not bool(flags["onboarding_dismissed"])
        else:
            account_state = getattr(request, "_account_state", None)
            if account_state is not None:
                cached = not bool(getattr(account_state, "onboarding_dismissed", False))
            else:
                dismissed = (
                    UserAccountState.objects.filter(user=user).values_list("onboarding_dismissed", flat=True).first()
                )
                cached = not bool(dismissed)
        request._cached_show_onboarding_card = cached
    return bool(cached)


def _resolve_unread_notification_count(request, user) -> int:
    cached = getattr(request, "_cached_unread_notification_count", None)
    if cached is not None:
        return int(cached)
    cache_key = unread_notification_cache_key(user.pk)
    count = cache.get(cache_key)
    if count is None:
        count = int(_unread_notification_count(user) or 0)
        cache.set(cache_key, count, timeout=NOTIFICATION_UNREAD_CACHE_TTL)
    else:
        count = int(count)
    request._cached_unread_notification_count = count
    return count


def _resolve_security_role(request, user) -> str:
    cached = getattr(request, "_cached_security_role", None)
    if cached is not None:
        return str(cached)
    flags = getattr(request, "_account_state_flags", None)
    if isinstance(flags, dict) and flags.get("security_role"):
        role = str(flags["security_role"])
    elif getattr(user, "_cached_security_role", None):
        role = str(user._cached_security_role)
    else:
        role = (
            UserAccountState.objects.filter(user=user).values_list("security_role", flat=True).first()
            or UserAccountState.SecurityRole.STANDARD
        )
    request._cached_security_role = role
    return role


def _resolve_can_manage_system_ops(request, user) -> bool:
    role = _resolve_security_role(request, user)
    return role == UserAccountState.SecurityRole.OPS_ADMIN


def _resolve_can_view_audit_logs(request, user) -> bool:
    role = _resolve_security_role(request, user)
    return role == UserAccountState.SecurityRole.AUDITOR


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
        can_manage_any_group = False
        can_manage_system_ops = False
        can_view_audit_logs = False
        show_onboarding_card = False
        unread_notif_count = 0
    elif getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        can_recycle = True
        can_manage_any_group = True
        can_manage_system_ops = True
        can_view_audit_logs = True
        show_onboarding_card = SimpleLazyObject(lambda req=request, u=user: _resolve_show_onboarding_card(req, u))
        unread_notif_count = SimpleLazyObject(lambda req=request, u=user: _resolve_unread_notification_count(req, u))
    else:
        can_recycle = SimpleLazyObject(lambda req=request, u=user: _resolve_can_access_recycle_bin(req, u))
        can_manage_any_group = SimpleLazyObject(lambda req=request, u=user: _resolve_can_manage_any_group(req, u))
        can_manage_system_ops = SimpleLazyObject(lambda req=request, u=user: _resolve_can_manage_system_ops(req, u))
        can_view_audit_logs = SimpleLazyObject(lambda req=request, u=user: _resolve_can_view_audit_logs(req, u))
        show_onboarding_card = SimpleLazyObject(lambda req=request, u=user: _resolve_show_onboarding_card(req, u))
        unread_notif_count = SimpleLazyObject(lambda req=request, u=user: _resolve_unread_notification_count(req, u))
    return {
        "must_change_password": must_change,
        "undo_deleted_material": undo_deleted,
        "can_access_recycle_bin": can_recycle,
        "can_manage_any_group": can_manage_any_group,
        "can_manage_system_ops": can_manage_system_ops,
        "can_view_audit_logs": can_view_audit_logs,
        "show_onboarding_card": show_onboarding_card,
        "unread_notification_count": unread_notif_count,
    }
