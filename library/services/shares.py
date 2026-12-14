from datetime import timedelta
import hashlib
import secrets

from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from ..models import ArchiveGroup, AuditLog, ExternalShareLink
from ..permissions import can_manage_material
from .validation import strip_nul

SHARE_TOKEN_PREFIX = "ti_shr_"
DEFAULT_SHARE_TTL_HOURS = 24 * 7
MAX_SHARE_TTL_DAYS = 365
PASSCODE_FAIL_LIMIT = 5
PASSCODE_FAIL_WINDOW_SECONDS = 300


class ShareLinkError(Exception):
    pass


class ShareLinkPermissionError(ShareLinkError):
    pass


class ShareLinkBlockedError(ShareLinkError):
    pass


class ShareLinkValidationError(ShareLinkError):
    pass


def hash_share_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").strip().encode("utf-8")).hexdigest()


def generate_share_token() -> tuple[str, str, str]:
    raw_token = f"{SHARE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    prefix = raw_token[:16]
    return raw_token, prefix, hash_share_token(raw_token)


def is_material_share_blocked(material) -> tuple[bool, str]:
    if material is None or material.deleted_at is not None:
        return True, "资料不存在或已移入回收站。"
    if material.folder_id and getattr(material, "folder", None) is not None:
        if material.folder.deleted_at is not None:
            return True, "资料所在目录已删除。"
        f_group = getattr(material.folder, "group", None)
        if f_group is not None and f_group.is_active:
            if f_group.sensitivity == ArchiveGroup.Sensitivity.SECRET:
                return True, "绝密分组禁止创建或访问外部分享链接。"
            if not f_group.allow_external_share:
                return True, f"分组「{f_group.name}」已禁用外部分享。"

    if "groups" in getattr(material, "_prefetched_objects_cache", {}):
        active_groups = [g for g in material.groups.all() if g.is_active]
    else:
        active_groups = list(material.groups.filter(is_active=True))
    if not active_groups:
        return True, "资料未关联任何启用项目组，无法外部分享。"
    for grp in active_groups:
        if grp.sensitivity == ArchiveGroup.Sensitivity.SECRET:
            return True, "绝密分组禁止创建或访问外部分享链接。"
        if not grp.allow_external_share:
            return True, f"分组「{grp.name}」已禁用外部分享。"
    return False, ""


def create_external_share_link(
    *,
    material,
    created_by,
    expires_at=None,
    ttl_hours: int | None = None,
    max_views: int | None = None,
    passcode: str = "",
    allow_download: bool = True,
    label: str = "",
    emit_audit: bool = True,
    token=None,
) -> tuple[ExternalShareLink, str]:
    if not can_manage_material(created_by, material, token=token):
        raise ShareLinkPermissionError("当前账户无权为该资料创建外部分享链接。")

    blocked, reason = is_material_share_blocked(material)
    if blocked:
        raise ShareLinkBlockedError(reason)

    now = timezone.now()
    if expires_at is None:
        hours = DEFAULT_SHARE_TTL_HOURS if ttl_hours is None else int(ttl_hours)
        if hours < 1 or hours > MAX_SHARE_TTL_DAYS * 24:
            raise ShareLinkValidationError(f"分享有效期需在 1 小时至 {MAX_SHARE_TTL_DAYS} 天之间。")
        expires_at = now + timedelta(hours=hours)
    else:
        if timezone.is_naive(expires_at):
            expires_at = timezone.make_aware(expires_at, timezone.get_current_timezone())
        if expires_at <= now:
            raise ShareLinkValidationError("过期时间必须晚于当前时间。")
        if expires_at > now + timedelta(days=MAX_SHARE_TTL_DAYS):
            raise ShareLinkValidationError(f"分享有效期不能超过 {MAX_SHARE_TTL_DAYS} 天。")

    if max_views is not None:
        try:
            max_views = int(max_views)
        except (TypeError, ValueError) as exc:
            raise ShareLinkValidationError("最大访问次数必须是正整数。") from exc
        if max_views < 1 or max_views > 1_000_000:
            raise ShareLinkValidationError("最大访问次数需在 1 至 1,000,000 之间。")

    cleaned_passcode = strip_nul(passcode or "").strip()
    if len(cleaned_passcode) > 64:
        raise ShareLinkValidationError("提取码长度不能超过 64 个字符。")
    passcode_hash = make_password(cleaned_passcode) if cleaned_passcode else ""

    cleaned_label = strip_nul(label or "").strip()[:120]
    raw_token, prefix, token_hash = generate_share_token()

    with transaction.atomic():
        link = ExternalShareLink.objects.create(
            token_hash=token_hash,
            token_prefix=prefix,
            material=material,
            created_by=created_by,
            label=cleaned_label,
            passcode_hash=passcode_hash,
            expires_at=expires_at,
            max_views=max_views,
            allow_download=bool(allow_download),
        )
        if emit_audit:
            AuditLog.objects.create(
                actor=created_by,
                action="share_link.create",
                object_type="ExternalShareLink",
                object_id=str(link.pk),
                details={
                    "material_id": material.pk,
                    "token_prefix": prefix,
                    "expires_at": expires_at.isoformat(),
                    "max_views": max_views,
                    "has_passcode": bool(passcode_hash),
                    "allow_download": bool(allow_download),
                },
            )
    return link, raw_token


def revoke_external_share_link(
    link: ExternalShareLink,
    *,
    revoked_by,
    emit_audit: bool = True,
    token=None,
) -> ExternalShareLink:
    if link is None or not getattr(link, "pk", None):
        raise ShareLinkValidationError("外部分享链接不存在。")
    if not can_manage_material(revoked_by, link.material, token=token):
        raise ShareLinkPermissionError("当前账户无权吊销该外部分享链接。")
    now = timezone.now()
    with transaction.atomic():
        locked = ExternalShareLink.objects.select_for_update().get(pk=link.pk)
        if not locked.is_revoked:
            locked.is_revoked = True
            locked.revoked_at = now
            locked.revoked_by = revoked_by
            locked.save(update_fields=["is_revoked", "revoked_at", "revoked_by"])
            if emit_audit:
                AuditLog.objects.create(
                    actor=revoked_by,
                    action="share_link.revoke",
                    object_type="ExternalShareLink",
                    object_id=str(locked.pk),
                    details={
                        "material_id": locked.material_id,
                        "token_prefix": locked.token_prefix,
                    },
                )
    return locked


def resolve_valid_share_link(
    raw_token: str,
    *,
    now=None,
    allow_max_views_exhausted: bool = False,
) -> tuple[ExternalShareLink | None, str]:
    cleaned = strip_nul(raw_token or "").strip()
    if not cleaned or len(cleaned) < 16 or len(cleaned) > 200:
        return None, "invalid_token"
    token_hash = hash_share_token(cleaned)
    link = (
        ExternalShareLink.objects.select_related(
            "material",
            "material__current_version",
            "material__folder",
            "material__folder__group",
            "material__category",
        )
        .prefetch_related("material__groups")
        .filter(token_hash=token_hash)
        .first()
    )
    if link is None:
        return None, "not_found"
    current = now or timezone.now()
    if link.is_revoked:
        return link, "revoked"
    if link.expires_at <= current:
        return link, "expired"
    if not allow_max_views_exhausted and link.max_views is not None and link.view_count >= link.max_views:
        return link, "max_views_exceeded"
    blocked, _ = is_material_share_blocked(link.material)
    if blocked:
        return link, "blocked"
    return link, ""


def _passcode_fail_cache_key(link_id: int, client_ip: str) -> str:
    safe_ip = (client_ip or "unknown").replace(":", "_")[:64]
    return f"teaminfo:share_pass_fail:{link_id}:{safe_ip}"


def is_share_passcode_rate_limited(link: ExternalShareLink, *, client_ip: str = "") -> bool:
    key = _passcode_fail_cache_key(link.pk, client_ip)
    try:
        count = int(cache.get(key) or 0)
    except Exception:
        count = 0
    return count >= PASSCODE_FAIL_LIMIT


def verify_share_passcode(link: ExternalShareLink, raw_passcode: str, *, client_ip: str = "") -> tuple[bool, str]:
    if not link.passcode_hash:
        return True, ""
    if is_share_passcode_rate_limited(link, client_ip=client_ip):
        return False, "rate_limited"
    candidate = strip_nul(raw_passcode or "").strip()
    if candidate and check_password(candidate, link.passcode_hash):
        key = _passcode_fail_cache_key(link.pk, client_ip)
        try:
            cache.delete(key)
        except Exception:
            pass
        return True, ""
    key = _passcode_fail_cache_key(link.pk, client_ip)
    try:
        if not cache.add(key, 1, timeout=PASSCODE_FAIL_WINDOW_SECONDS):
            cache.incr(key)
    except Exception:
        pass
    return False, "invalid_passcode"


def consume_share_view(link: ExternalShareLink, *, now=None) -> bool:
    current = now or timezone.now()
    updated = (
        ExternalShareLink.objects.filter(
            pk=link.pk,
            is_revoked=False,
            expires_at__gt=current,
        )
        .filter(Q(max_views__isnull=True) | Q(view_count__lt=F("max_views")))
        .update(view_count=F("view_count") + 1, last_accessed_at=current)
    )
    if updated:
        link.refresh_from_db(fields=["view_count", "last_accessed_at"])
        return True
    return False
