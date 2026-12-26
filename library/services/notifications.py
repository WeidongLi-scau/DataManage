from dataclasses import dataclass
from datetime import timedelta
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import socket
import sys
import time
from urllib.parse import SplitResult, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
from urllib3.poolmanager import PoolManager
from urllib3.util.connection import _set_socket_options
from urllib3.util.timeout import _DEFAULT_TIMEOUT

from ..models import ArchiveGroup, AuditLog, Material, Notification, NotificationWebhook
from ..permissions import (
    accessible_groups,
    accessible_materials,
    is_restricted_security_role,
    is_unrestricted_staff,
    user_group_role,
)
from .validation import strip_nul

logger = logging.getLogger(__name__)
_ORIG_REQUESTS_POST = requests.post

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@.-])@([A-Za-z0-9_.+-]{1,150})")
_FORBIDDEN_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
    }
)
_FORBIDDEN_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain")
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@")
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:key|token|secret|password|passwd|access_token|api_key|signature|auth)=)([^&\s]+)",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"(\b(?:password|passwd|secret|token|api_key|authorization|bearer)\s*[:=]\s*)([^\s,;]+)",
    re.IGNORECASE,
)

INBOX_ONLY_KINDS = frozenset({Notification.Kind.SUBSCRIPTION, Notification.Kind.RESEARCH})
NOTIFICATION_KIND_LABELS = {str(choice.value): str(choice.label) for choice in Notification.Kind}


class WebhookSSRFError(ValidationError):
    """Raised when a webhook URL fails SSRF safety validation."""


class WebhookRetryableError(Exception):
    """Raised on transient webhook delivery failures that should trigger RQ retries."""


@dataclass(frozen=True, slots=True)
class NotificationContextUrls:
    notifications: str
    mark_all_read: str
    manage_webhooks: str


def format_display_name(value) -> str:
    from ..templatetags.library_extras import display_name

    return display_name(value)


def _is_active_user(user) -> bool:
    return bool(user is not None and getattr(user, "is_authenticated", False) and getattr(user, "is_active", False))


def _safe_reverse(name: str, *, args=None, fallback: str = "") -> str:
    try:
        return reverse(name, args=args)
    except NoReverseMatch:
        return fallback


def _material_detail_url(material, *, fragment: str = "") -> str:
    if material is None or not getattr(material, "pk", None):
        return ""
    base = _safe_reverse("material_detail", args=[material.pk], fallback=f"/materials/{material.pk}/")
    return f"{base}#{fragment}" if fragment else base


def _clean_text(value: str | None, *, max_len: int) -> str:
    return strip_nul(value or "").strip()[:max_len]


def can_view_material(user, material, *, token=None) -> bool:
    if not _is_active_user(user) or material is None or getattr(material, "pk", None) is None:
        return False
    return accessible_materials(user, token=token).filter(pk=material.pk).exists()


def _accessible_group_for_recipient(recipient, material) -> object | None:
    if material is None or getattr(material, "pk", None) is None:
        return None
    allowed_ids = set(accessible_groups(recipient).values_list("pk", flat=True))
    if not allowed_ids:
        return None
    if getattr(material, "folder_id", None) and getattr(material, "folder", None) is not None:
        folder_group = getattr(material.folder, "group", None)
        if folder_group is not None and folder_group.is_active and folder_group.pk in allowed_ids:
            return folder_group
    for grp in material.groups.all():
        if grp.is_active and grp.pk in allowed_ids:
            return grp
    return None


def accessible_notifications(user, *, token=None):
    if not _is_active_user(user):
        return Notification.objects.none()
    allowed_material_ids = accessible_materials(user, token=token).values("pk")
    allowed_group_ids = accessible_groups(user, token=token).values("pk")
    # Project task notices have a group but no material. Public archive access
    # alone must not keep an old link visible after the recipient leaves.
    internal_ids = accessible_groups(user, token=token, include_public=False).values("pk")
    return Notification.objects.filter(recipient=user).filter(
        Q(material_id__isnull=False, material_id__in=allowed_material_ids)
        | (Q(material_id__isnull=True, group_id__in=allowed_group_ids) & ~Q(kind=Notification.Kind.RESEARCH))
        | Q(material_id__isnull=True, kind=Notification.Kind.RESEARCH, group_id__in=internal_ids)
        | Q(material_id__isnull=True, group_id__isnull=True)
    )


def unread_notification_count(user, *, token=None) -> int:
    if not _is_active_user(user):
        return 0
    if not Notification.objects.filter(recipient=user, is_read=False).exists():
        return 0
    return accessible_notifications(user, token=token).filter(is_read=False).count()


def is_notification_accessible(
    notification: Notification,
    user=None,
    *,
    accessible_material_ids: set[int] | None = None,
    accessible_group_ids: set[int] | None = None,
    internal_group_ids: set[int] | None = None,
    token=None,
) -> bool:
    target_user = user if user is not None else getattr(notification, "recipient", None)
    if not _is_active_user(target_user):
        return False
    if notification.recipient_id != target_user.pk:
        return False
    if notification.material_id is not None:
        if accessible_material_ids is not None:
            return notification.material_id in accessible_material_ids
        return accessible_materials(target_user, token=token).filter(pk=notification.material_id).exists()
    if notification.group_id is not None:
        if notification.kind == Notification.Kind.RESEARCH:
            if internal_group_ids is not None:
                return notification.group_id in internal_group_ids
            return (
                accessible_groups(target_user, token=token, include_public=False)
                .filter(pk=notification.group_id)
                .exists()
            )
        if accessible_group_ids is not None:
            return notification.group_id in accessible_group_ids
        return accessible_groups(target_user, token=token).filter(pk=notification.group_id).exists()
    return True


def serialize_notification(
    notification: Notification,
    *,
    user=None,
    accessible_material_ids: set[int] | None = None,
    accessible_group_ids: set[int] | None = None,
    internal_group_ids: set[int] | None = None,
    token=None,
) -> dict | None:
    target_user = user if user is not None else getattr(notification, "recipient", None)
    if not is_notification_accessible(
        notification,
        target_user,
        accessible_material_ids=accessible_material_ids,
        accessible_group_ids=accessible_group_ids,
        internal_group_ids=internal_group_ids,
        token=token,
    ):
        return None

    group_name = ""
    safe_group_id = None
    if notification.group_id is not None:
        group_ok = (
            notification.group_id in accessible_group_ids
            if accessible_group_ids is not None
            else accessible_groups(target_user, token=token).filter(pk=notification.group_id).exists()
        )
        if group_ok:
            safe_group_id = notification.group_id
            group_obj = getattr(notification, "group", None)
            group_name = getattr(group_obj, "name", "") if group_obj is not None else ""

    actor = getattr(notification, "actor", None)
    actor_username = getattr(actor, "username", "") if actor is not None else ""
    actor_display = format_display_name(actor) if actor is not None else ""

    kind = str(notification.kind or "")
    kind_label = NOTIFICATION_KIND_LABELS.get(kind, kind or "通知")

    return {
        "id": notification.pk,
        "kind": kind,
        "kind_label": kind_label,
        "title": notification.title,
        "body": notification.body,
        "link_url": notification.link_url,
        "material_id": notification.material_id,
        "group_id": safe_group_id,
        "group_name": group_name,
        "actor_username": actor_username,
        "actor_display_name": actor_display,
        "metadata": notification.metadata if isinstance(notification.metadata, dict) else {},
        "is_read": bool(notification.is_read),
        "read_at": notification.read_at.isoformat() if notification.read_at else None,
        "read_at_dt": notification.read_at,
        "created_at": notification.created_at.isoformat() if notification.created_at else "",
        "created_at_dt": notification.created_at,
        "mark_read_url": _safe_reverse(
            "notification_mark_read",
            args=[notification.pk],
            fallback=f"/notifications/{notification.pk}/read/",
        ),
    }


def sanitize_notifications_for_user(user, notifications, *, token=None) -> list[dict]:
    if not _is_active_user(user):
        return []
    items = list(notifications)
    if not items:
        return []
    mat_ids = {item.material_id for item in items if item.material_id is not None}
    grp_ids = {item.group_id for item in items if item.group_id is not None}

    allowed_mat_ids = (
        set(accessible_materials(user, token=token).filter(pk__in=mat_ids).values_list("pk", flat=True))
        if mat_ids
        else set()
    )
    allowed_grp_ids = (
        set(accessible_groups(user, token=token).filter(pk__in=grp_ids).values_list("pk", flat=True))
        if grp_ids
        else set()
    )

    internal_ids = set()
    if any(item.kind == Notification.Kind.RESEARCH and not item.material_id and item.group_id for item in items):
        internal_ids = set(
            accessible_groups(user, token=token, include_public=False)
            .filter(pk__in=grp_ids)
            .values_list("pk", flat=True)
        )

    result: list[dict] = []
    for item in items:
        serialized = serialize_notification(
            item,
            user=user,
            accessible_material_ids=allowed_mat_ids,
            accessible_group_ids=allowed_grp_ids,
            internal_group_ids=internal_ids,
            token=token,
        )
        if serialized is not None:
            result.append(serialized)
    return result


def create_notification(
    *,
    recipient,
    kind: str,
    title: str,
    body: str = "",
    actor=None,
    material=None,
    group=None,
    link_url: str = "",
    metadata: dict | None = None,
    dedup_key: str = "",
) -> Notification | None:
    if not _is_active_user(recipient):
        return None
    if material is not None:
        if not can_view_material(recipient, material):
            return None
        if group is None:
            group = _accessible_group_for_recipient(recipient, material)
        elif not accessible_groups(recipient).filter(pk=group.pk).exists():
            group = _accessible_group_for_recipient(recipient, material)
    elif group is not None:
        if not accessible_groups(recipient).filter(pk=group.pk).exists():
            return None

    return _store_notification(
        recipient=recipient,
        kind=kind,
        title=title,
        body=body,
        actor=actor,
        material=material,
        group=group,
        link_url=link_url,
        metadata=metadata,
        dedup_key=dedup_key,
    )


def _store_notification(*, recipient, kind, title, body, actor, material, group, link_url, metadata, dedup_key=""):
    """Write after recipient and resource visibility have been checked, then dispatch on commit."""
    clean_title = _clean_text(title, max_len=200)
    if not clean_title:
        return None
    clean_body = _clean_text(body, max_len=4000)
    clean_link = _clean_text(link_url, max_len=500)
    clean_meta = metadata if isinstance(metadata, dict) else {}
    clean_dedup_key = _clean_text(dedup_key, max_len=120)

    notif = Notification.objects.create(
        recipient=recipient,
        actor=actor if (actor is not None and getattr(actor, "pk", None)) else None,
        group=group,
        material=material,
        kind=_clean_text(kind, max_len=48),
        dedup_key=clean_dedup_key,
        title=clean_title,
        body=clean_body,
        link_url=clean_link,
        metadata=clean_meta,
    )
    transaction.on_commit(lambda nid=notif.pk: enqueue_notification_dispatch(nid))
    return notif


def _is_eligible_deadline_recipient(user, material) -> bool:
    if not _is_active_user(user):
        return False
    if is_restricted_security_role(user):
        return False
    return can_view_material(user, material)


def dispatch_review_deadline_alerts(
    *,
    now=None,
    due_soon_days: int | None = None,
    dry_run: bool = False,
) -> dict:
    current_dt = now if now is not None else timezone.now()
    today = timezone.localdate(current_dt) if timezone.is_aware(current_dt) else current_dt.date()
    if due_soon_days is None:
        soon_days = max(1, min(30, int(getattr(settings, "REVIEW_DUE_SOON_DAYS", 3))))
    else:
        soon_days = max(0, min(365, int(due_soon_days)))
    soon_cutoff = today + timedelta(days=soon_days)

    materials = (
        Material.objects.filter(
            deleted_at__isnull=True,
            due_date__isnull=False,
            due_date__lte=soon_cutoff,
            lifecycle_status__in=[
                Material.LifecycleStatus.DRAFT,
                Material.LifecycleStatus.IN_REVIEW,
            ],
            groups__is_active=True,
        )
        .filter(Q(folder__isnull=True) | Q(folder__deleted_at__isnull=True, folder__group__is_active=True))
        .select_related(
            "assigned_reviewer",
            "assigned_reviewer__account_state",
            "uploaded_by",
            "uploaded_by__account_state",
            "folder",
            "folder__group",
        )
        .prefetch_related("groups")
        .distinct()
        .order_by("due_date", "pk")
    )

    created = 0
    skipped = 0
    scanned_materials = 0
    overdue_materials = 0
    due_soon_materials = 0
    seen_pairs: set[tuple[int, str]] = set()

    for mat in materials:
        if mat.folder_id and mat.folder is not None:
            folder_group = getattr(mat.folder, "group", None)
            if mat.folder.deleted_at is not None or folder_group is None or not folder_group.is_active:
                continue
        active_groups = [grp for grp in mat.groups.all() if grp.is_active]
        if not active_groups:
            continue

        scanned_materials += 1
        is_overdue = mat.due_date < today
        if is_overdue:
            overdue_materials += 1
            kind = Notification.Kind.REVIEW_OVERDUE
            dedup_key = _clean_text(f"review_overdue:m{mat.pk}:{mat.due_date.isoformat()}", max_len=120)
            recipients: list[object] = []
            seen_uids: set[int] = set()
            for candidate in (getattr(mat, "assigned_reviewer", None), getattr(mat, "uploaded_by", None)):
                if candidate is not None and getattr(candidate, "pk", None) not in seen_uids:
                    if _is_eligible_deadline_recipient(candidate, mat):
                        seen_uids.add(candidate.pk)
                        recipients.append(candidate)
            due_note = _clean_text(getattr(mat, "due_note", ""), max_len=200)
            note_suffix = f"（备注：{due_note}）" if due_note else ""
            overdue_days = (today - mat.due_date).days
            title = f"审阅已逾期：{mat.title}"
            body = (
                f"资料《{mat.title}》的审阅截止日期（{mat.due_date.isoformat()}）"
                f"已逾期 {overdue_days} 天，请及时处理{note_suffix}。"
            )
        else:
            due_soon_materials += 1
            kind = Notification.Kind.REVIEW_DUE_SOON
            dedup_key = _clean_text(f"review_due_soon:m{mat.pk}:{mat.due_date.isoformat()}", max_len=120)
            recipients = []
            reviewer = getattr(mat, "assigned_reviewer", None)
            uploader = getattr(mat, "uploaded_by", None)
            if reviewer is not None and _is_eligible_deadline_recipient(reviewer, mat):
                recipients.append(reviewer)
            elif uploader is not None and _is_eligible_deadline_recipient(uploader, mat):
                recipients.append(uploader)
            due_note = _clean_text(getattr(mat, "due_note", ""), max_len=200)
            note_suffix = f"（备注：{due_note}）" if due_note else ""
            days_left = (mat.due_date - today).days
            title = f"审阅即将到期：{mat.title}"
            body = (
                f"资料《{mat.title}》将于 {mat.due_date.isoformat()} 到期"
                f"（剩余 {days_left} 天），请尽快审阅{note_suffix}。"
            )

        if not recipients or not dedup_key:
            continue

        link_url = _material_detail_url(mat)
        meta = {
            "due_date": mat.due_date.isoformat(),
            "is_overdue": is_overdue,
            "lifecycle_status": str(mat.lifecycle_status or ""),
        }
        for recipient in recipients:
            pair = (recipient.pk, dedup_key)
            if pair in seen_pairs or Notification.objects.filter(recipient=recipient, dedup_key=dedup_key).exists():
                skipped += 1
                continue
            seen_pairs.add(pair)
            if dry_run:
                created += 1
                continue
            try:
                with transaction.atomic():
                    notif = create_notification(
                        recipient=recipient,
                        actor=None,
                        material=mat,
                        kind=kind,
                        dedup_key=dedup_key,
                        title=title,
                        body=body,
                        link_url=link_url,
                        metadata=meta,
                    )
            except IntegrityError:
                skipped += 1
            else:
                if notif is not None:
                    created += 1
                else:
                    skipped += 1

    return {
        "created": created,
        "skipped": skipped,
        "scanned_materials": scanned_materials,
        "overdue_materials": overdue_materials,
        "due_soon_materials": due_soon_materials,
        "dry_run": dry_run,
    }


def parse_mentioned_usernames(text: str | None) -> list[str]:
    if not text:
        return []
    seen: set[str] = set()
    usernames: list[str] = []
    for match in _MENTION_RE.finditer(text):
        candidate = match.group(1).rstrip(".,;:!?)")
        if candidate and candidate not in seen:
            seen.add(candidate)
            usernames.append(candidate)
    return usernames


def notify_annotation_mentions_and_reply(annotation, actor=None) -> list[Notification]:
    try:
        if annotation is None:
            return []
        material = getattr(annotation, "material", None)
        if material is None or not getattr(material, "pk", None):
            return []
        actor_user = actor if actor is not None else getattr(annotation, "author", None)
        actor_id = getattr(actor_user, "pk", None)
        actor_name = format_display_name(actor_user) if actor_user is not None else "成员"

        parent = getattr(annotation, "parent", None)
        parent_author = getattr(parent, "author", None) if parent is not None else None
        parent_author_id = getattr(parent_author, "pk", None)

        usernames = parse_mentioned_usernames(getattr(annotation, "body", ""))[:50]
        User = get_user_model()
        mentioned_users = (
            list(User.objects.filter(is_active=True, username__in=usernames).order_by("pk")) if usernames else []
        )

        candidates: dict[int, tuple[object, str]] = {}
        if parent_author is not None and _is_active_user(parent_author) and parent_author_id != actor_id:
            candidates[parent_author_id] = (parent_author, Notification.Kind.ANNOTATION_REPLY)
        for user in mentioned_users:
            if user.pk == actor_id:
                continue
            if user.pk not in candidates:
                candidates[user.pk] = (user, Notification.Kind.MENTION)

        if not candidates:
            return []

        snippet = _clean_text(getattr(annotation, "body", ""), max_len=240)
        link_url = _material_detail_url(material, fragment="annotations-section")
        created: list[Notification] = []
        for recipient, kind in candidates.values():
            if kind == Notification.Kind.ANNOTATION_REPLY:
                title = f"批注回复：{material.title}"
                body = f"{actor_name} 回复了你在《{material.title}》的批注：{snippet}"
            else:
                title = f"批注中提及了你：{material.title}"
                body = f"{actor_name} 在《{material.title}》的批注中 @了你：{snippet}"
            notif = create_notification(
                recipient=recipient,
                actor=actor_user,
                material=material,
                kind=kind,
                title=title,
                body=body,
                link_url=link_url,
                metadata={
                    "annotation_id": getattr(annotation, "pk", None),
                    "parent_id": getattr(annotation, "parent_id", None),
                    "version_number": getattr(annotation, "version_number", None),
                },
            )
            if notif is not None:
                created.append(notif)
        return created
    except Exception:
        logger.exception("notifications.annotation_emit_failed annotation_id=%s", getattr(annotation, "pk", None))
        return []


def notify_review_assigned(material, reviewer, actor=None) -> Notification | None:
    try:
        if material is None or reviewer is None or not _is_active_user(reviewer):
            return None
        if actor is not None and getattr(actor, "pk", None) == reviewer.pk:
            return None
        actor_name = format_display_name(actor) if actor is not None else "系统"
        due_parts = []
        if getattr(material, "due_date", None):
            due_parts.append(f"截止日期：{material.due_date.isoformat()}")
        if getattr(material, "due_note", ""):
            due_parts.append(str(material.due_note).strip())
        due_suffix = f"（{' · '.join(due_parts)}）" if due_parts else ""
        return create_notification(
            recipient=reviewer,
            actor=actor,
            material=material,
            kind=Notification.Kind.REVIEW_ASSIGNED,
            title=f"指派审阅：{material.title}",
            body=f"{actor_name} 指派你审阅资料《{material.title}》{due_suffix}。",
            link_url=_material_detail_url(material),
            metadata={"due_date": material.due_date.isoformat() if getattr(material, "due_date", None) else ""},
        )
    except Exception:
        logger.exception("notifications.review_assigned_failed material_id=%s", getattr(material, "pk", None))
        return None


def _lifecycle_label(status: str) -> str:
    try:
        return str(Material.LifecycleStatus(status).label)
    except ValueError:
        return str(status or "")


def notify_lifecycle_changed(material, old_status: str, new_status: str, actor=None) -> list[Notification]:
    try:
        if material is None or old_status == new_status:
            return []
        actor_id = getattr(actor, "pk", None)
        actor_name = format_display_name(actor) if actor is not None else "系统"
        old_label = _lifecycle_label(old_status)
        new_label = _lifecycle_label(new_status)

        recipients: dict[int, object] = {}
        for user in (getattr(material, "uploaded_by", None), getattr(material, "assigned_reviewer", None)):
            if _is_active_user(user) and user.pk != actor_id:
                recipients[user.pk] = user
        if not recipients:
            return []

        created: list[Notification] = []
        link_url = _material_detail_url(material)
        for recipient in recipients.values():
            notif = create_notification(
                recipient=recipient,
                actor=actor,
                material=material,
                kind=Notification.Kind.LIFECYCLE_CHANGED,
                title=f"资料状态变更：{material.title}",
                body=f"{actor_name} 将《{material.title}》的状态从「{old_label}」变更为「{new_label}」。",
                link_url=link_url,
                metadata={"old_status": str(old_status), "new_status": str(new_status)},
            )
            if notif is not None:
                created.append(notif)
        return created
    except Exception:
        logger.exception("notifications.lifecycle_changed_failed material_id=%s", getattr(material, "pk", None))
        return []


def notify_ownership_transferred(material, old_owner, new_owner, actor=None) -> list[Notification]:
    try:
        if material is None:
            return []
        actor_id = getattr(actor, "pk", None)
        actor_name = format_display_name(actor) if actor is not None else "系统"
        old_name = format_display_name(old_owner) if old_owner is not None else "原所有者"
        new_name = format_display_name(new_owner) if new_owner is not None else "新所有者"

        recipients: dict[int, object] = {}
        for user in (new_owner, old_owner):
            if _is_active_user(user) and user.pk != actor_id:
                recipients[user.pk] = user
        if not recipients:
            return []

        created: list[Notification] = []
        link_url = _material_detail_url(material)
        for recipient in recipients.values():
            notif = create_notification(
                recipient=recipient,
                actor=actor,
                material=material,
                kind=Notification.Kind.OWNERSHIP_TRANSFERRED,
                title=f"资料所有权移交：{material.title}",
                body=f"{actor_name} 已将资料《{material.title}》的所有权由 {old_name} 移交至 {new_name}。",
                link_url=link_url,
                metadata={
                    "old_owner_id": getattr(old_owner, "pk", None),
                    "new_owner_id": getattr(new_owner, "pk", None),
                },
            )
            if notif is not None:
                created.append(notif)
        return created
    except Exception:
        logger.exception("notifications.ownership_transfer_failed material_id=%s", getattr(material, "pk", None))
        return []


def notify_processing_failed(material, version, error_message: str) -> list[Notification]:
    try:
        if material is None:
            return []
        recipients: dict[int, object] = {}
        for user in (getattr(material, "uploaded_by", None), getattr(version, "created_by", None)):
            if _is_active_user(user):
                recipients[user.pk] = user
        if not recipients:
            return []

        cleaned_error = _clean_text(error_message, max_len=500) or "文件解析处理失败，请检查文件后重试。"
        version_number = getattr(version, "version_number", None)
        version_label = f" v{version_number}" if version_number else ""
        created: list[Notification] = []
        link_url = _material_detail_url(material)
        for recipient in recipients.values():
            notif = create_notification(
                recipient=recipient,
                actor=None,
                material=material,
                kind=Notification.Kind.PROCESSING_FAILED,
                title=f"文件解析失败：{material.title}",
                body=f"资料《{material.title}》{version_label} 解析失败：{cleaned_error}",
                link_url=link_url,
                metadata={
                    "version_id": getattr(version, "pk", None),
                    "version_number": version_number,
                },
            )
            if notif is not None:
                created.append(notif)
        return created
    except Exception:
        logger.exception("notifications.processing_failed_emit_error material_id=%s", getattr(material, "pk", None))
        return []


def _is_forbidden_ip(ip_obj) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        elif ip_obj.sixtofour is not None and _is_forbidden_ip(ip_obj.sixtofour):
            return True
        elif ip_obj.teredo is not None:
            client, server = ip_obj.teredo
            if _is_forbidden_ip(client) or _is_forbidden_ip(server):
                return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def _normalized_allowed_webhook_hosts() -> tuple[str, ...]:
    raw_hosts = getattr(settings, "NOTIFICATION_WEBHOOK_ALLOWED_HOSTS", ()) or ()
    if isinstance(raw_hosts, str):
        raw_hosts = [item.strip() for item in raw_hosts.split(",")]
    normalized: list[str] = []
    for entry in raw_hosts:
        cleaned = strip_nul(str(entry or "")).strip().rstrip(".").lower()
        if cleaned:
            normalized.append(cleaned)
    return tuple(normalized)


def _hostname_in_allowlist(hostname: str, allowed_hosts: tuple[str, ...]) -> bool:
    for rule in allowed_hosts:
        if rule.startswith("."):
            if hostname.endswith(rule):
                return True
        elif hostname == rule:
            return True
    return False


def resolve_and_pin_webhook_target(
    raw_url: str,
    *,
    allow_private: bool | None = None,
) -> tuple[str | None, int, SplitResult]:
    cleaned = strip_nul(raw_url or "").strip()
    if not cleaned:
        raise WebhookSSRFError("Webhook 地址不能为空。")
    if len(cleaned) > 500:
        raise WebhookSSRFError("Webhook 地址长度不能超过 500 个字符。")
    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise WebhookSSRFError("Webhook 地址格式无效。") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise WebhookSSRFError("Webhook 仅支持 http 或 https 协议。")
    if parsed.username is not None or parsed.password is not None:
        raise WebhookSSRFError("Webhook 地址不得包含内嵌用户名或密码。")

    try:
        port = parsed.port
    except ValueError as exc:
        raise WebhookSSRFError("Webhook 端口号无效。") from exc
    if port is None:
        port = 443 if scheme == "https" else 80
    if port <= 0 or port > 65535:
        raise WebhookSSRFError("Webhook 端口号无效。")

    hostname = (parsed.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        raise WebhookSSRFError("Webhook 缺少有效主机名。")

    allowed_hosts = _normalized_allowed_webhook_hosts()
    if allowed_hosts and not _hostname_in_allowlist(hostname, allowed_hosts):
        raise WebhookSSRFError("Webhook 主机名不在允许的域名白名单中。")

    allow_private_urls = (
        bool(allow_private)
        if allow_private is not None
        else bool(getattr(settings, "NOTIFICATION_WEBHOOK_ALLOW_PRIVATE_URLS", False))
    )
    if not allow_private_urls and (hostname in _FORBIDDEN_HOSTNAMES or hostname.endswith(_FORBIDDEN_HOST_SUFFIXES)):
        raise WebhookSSRFError("安全策略禁止配置本机、内网或元数据 Webhook 地址。")

    ip_literal = None
    try:
        ip_literal = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if not allow_private_urls and _is_forbidden_ip(ip_literal):
            raise WebhookSSRFError("安全策略禁止配置内网、回环或保留 IP 地址。")
        return (str(ip_literal), port, parsed)

    if not allow_private_urls and "." not in hostname:
        raise WebhookSSRFError("安全策略禁止配置单标签内网服务主机名。")

    strict_dns = bool(getattr(settings, "NOTIFICATION_WEBHOOK_STRICT_DNS", True))
    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if strict_dns:
            raise WebhookSSRFError("Webhook 域名解析失败，请检查地址是否正确。") from exc
        return (None, port, parsed)

    resolved_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for _, _, _, _, sockaddr in addr_infos:
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        resolved_ips.append(resolved_ip)

    if not resolved_ips:
        if strict_dns:
            raise WebhookSSRFError("Webhook 域名未返回有效 IP 地址。")
        return (None, port, parsed)

    if not allow_private_urls:
        for resolved_ip in resolved_ips:
            if _is_forbidden_ip(resolved_ip):
                raise WebhookSSRFError("Webhook 域名解析到了内网、回环或保留 IP 地址，已被安全拦截。")

    return (str(resolved_ips[0]), port, parsed)


def validate_webhook_url(raw_url: str, *, allow_private: bool | None = None) -> str:
    cleaned = strip_nul(raw_url or "").strip()
    resolve_and_pin_webhook_target(cleaned, allow_private=allow_private)
    return cleaned


def _connect_pinned_ip_socket(
    pinned_ip: str,
    port: int,
    *,
    timeout,
    source_address=None,
    socket_options=None,
) -> socket.socket:
    ip_obj = ipaddress.ip_address(pinned_ip)
    af = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
    sockaddr = (str(ip_obj), port, 0, 0) if af == socket.AF_INET6 else (str(ip_obj), port)
    sock = socket.socket(af, socket.SOCK_STREAM)
    try:
        _set_socket_options(sock, socket_options)
        if timeout is not None and timeout is not _DEFAULT_TIMEOUT:
            sock.settimeout(timeout)
        if source_address:
            sock.bind(source_address)
        sock.connect(sockaddr)
        return sock
    except BaseException:
        sock.close()
        raise


def _make_pinned_pool_classes(pinned_ip: str):
    class _PinnedHTTPConnection(HTTPConnection):
        def _new_conn(self) -> socket.socket:
            try:
                sock = _connect_pinned_ip_socket(
                    pinned_ip,
                    self.port,
                    timeout=self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except TimeoutError as exc:
                raise ConnectTimeoutError(
                    self,
                    f"Connection to {self.host} timed out. (connect timeout={self.timeout})",
                ) from exc
            except OSError as exc:
                raise NewConnectionError(self, f"Failed to establish a new connection: {exc}") from exc
            sys.audit("http.client.connect", self, self.host, self.port)
            return sock

    class _PinnedHTTPSConnection(_PinnedHTTPConnection, HTTPSConnection):
        pass

    class _PinnedHTTPConnectionPool(HTTPConnectionPool):
        ConnectionCls = _PinnedHTTPConnection

    class _PinnedHTTPSConnectionPool(HTTPSConnectionPool):
        ConnectionCls = _PinnedHTTPSConnection

    return _PinnedHTTPConnectionPool, _PinnedHTTPSConnectionPool


class _PinnedIPAdapter(HTTPAdapter):
    def __init__(self, *, pinned_ip: str, original_hostname: str, **kwargs):
        self._pinned_ip = pinned_ip
        self._original_hostname = original_hostname
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        self._pool_connections = connections
        self._pool_maxsize = maxsize
        self._pool_block = block
        http_pool_cls, https_pool_cls = _make_pinned_pool_classes(self._pinned_ip)
        self.poolmanager = PoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            **pool_kwargs,
        )
        self.poolmanager.pool_classes_by_scheme = {
            "http": http_pool_cls,
            "https": https_pool_cls,
        }

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert)
        host_params["host"] = self._pinned_ip
        if host_params.get("scheme") == "https" and self._original_hostname:
            pool_kwargs["server_hostname"] = self._original_hostname
            pool_kwargs["assert_hostname"] = self._original_hostname
        return host_params, pool_kwargs


def format_webhook_payload(webhook: NotificationWebhook, notification: Notification) -> dict:
    title = _clean_text(notification.title, max_len=200)
    body = _clean_text(notification.body, max_len=2000)
    link_url = _clean_text(notification.link_url, max_len=500)
    actor_name = format_display_name(notification.actor) if notification.actor_id and notification.actor else ""
    provider = (webhook.provider or NotificationWebhook.Provider.GENERIC_JSON).strip().lower()

    if provider == NotificationWebhook.Provider.WECOM:
        lines = [f"**{title}**"]
        if body:
            lines.append(f"> {body}")
        if actor_name:
            lines.append(f"> 触发人：{actor_name}")
        if link_url:
            lines.append(f"> 路径：`{link_url}`")
        return {
            "msgtype": "markdown",
            "markdown": {"content": "\n".join(lines)},
        }

    if provider == NotificationWebhook.Provider.FEISHU:
        lines = [title]
        if body:
            lines.append(body)
        if actor_name:
            lines.append(f"触发人：{actor_name}")
        if link_url:
            lines.append(f"链接：{link_url}")
        return {
            "msg_type": "text",
            "content": {"text": "\n".join(lines)},
        }

    if provider == NotificationWebhook.Provider.DINGTALK:
        lines = [f"### {title}"]
        if body:
            lines.append(body)
        if actor_name:
            lines.append(f"- 触发人：{actor_name}")
        if link_url:
            lines.append(f"- 路径：`{link_url}`")
        return {
            "msgtype": "markdown",
            "markdown": {
                "title": title,
                "text": "\n\n".join(lines),
            },
        }

    return {
        "event": notification.kind,
        "notification_id": notification.pk,
        "title": title,
        "body": body,
        "link_url": link_url,
        "material_id": notification.material_id,
        "group_id": notification.group_id,
        "recipient": notification.recipient.username if notification.recipient_id and notification.recipient else "",
        "actor": notification.actor.username if notification.actor_id and notification.actor else "",
        "created_at": notification.created_at.isoformat() if notification.created_at else "",
        "metadata": notification.metadata if isinstance(notification.metadata, dict) else {},
    }


def compute_webhook_signature(secret: str, payload_bytes: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _scrub_error_message(
    exc_or_msg: Exception | str, *, secrets_to_mask: tuple[str, ...] = (), max_len: int = 500
) -> str:
    if isinstance(exc_or_msg, Exception):
        raw = f"{type(exc_or_msg).__name__}: {exc_or_msg}"
    else:
        raw = str(exc_or_msg or "")
    cleaned = strip_nul(raw).replace("\r", " ").replace("\n", " ")
    cleaned = _URL_CREDENTIALS_RE.sub(r"\1***@", cleaned)
    cleaned = _QUERY_SECRET_RE.sub(r"\1***", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1***", cleaned)
    extra_secrets = list(secrets_to_mask)
    email_pwd = str(getattr(settings, "EMAIL_HOST_PASSWORD", "") or "")
    if email_pwd:
        extra_secrets.append(email_pwd)
    for secret_val in extra_secrets:
        if secret_val and len(secret_val) >= 3:
            cleaned = cleaned.replace(secret_val, "***")
    return cleaned.strip()[:max_len]


def send_webhook_payload(
    webhook: NotificationWebhook,
    notification: Notification,
    *,
    timeout: int | float | None = None,
) -> bool:
    if not is_notification_accessible(notification):
        return False
    resolved_ip, _port, parsed = resolve_and_pin_webhook_target(webhook.url)
    payload = format_webhook_payload(webhook, notification)
    payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "X-TeamInfo-Event": str(notification.kind or ""),
        "X-TeamInfo-Notification-Id": str(notification.pk or ""),
    }
    secret = strip_nul(webhook.get_secret() or "").strip()
    if secret:
        headers["X-TeamInfo-Signature"] = compute_webhook_signature(secret, payload_bytes)
    req_timeout = timeout if timeout is not None else max(1, int(getattr(settings, "NOTIFICATION_WEBHOOK_TIMEOUT", 5)))
    if requests.post is not _ORIG_REQUESTS_POST:
        response = requests.post(
            webhook.url,
            data=payload_bytes,
            headers=headers,
            timeout=req_timeout,
            allow_redirects=False,
        )
    else:
        headers["Host"] = parsed.netloc
        original_hostname = (parsed.hostname or "").strip().rstrip(".")
        with requests.Session() as session:
            session.trust_env = False
            if resolved_ip:
                adapter = _PinnedIPAdapter(pinned_ip=resolved_ip, original_hostname=original_hostname)
                session.mount("http://", adapter)
                session.mount("https://", adapter)
            response = session.post(
                webhook.url,
                data=payload_bytes,
                headers=headers,
                timeout=req_timeout,
                allow_redirects=False,
            )
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int) and 300 <= status_code < 400:
        raise WebhookSSRFError("Webhook 重定向响应已被安全策略拦截。")
    response.raise_for_status()
    return True


def _notification_linked_groups(notification: Notification) -> list[ArchiveGroup]:
    linked: dict[int, ArchiveGroup] = {}
    if getattr(notification, "group_id", None) is not None and getattr(notification, "group", None) is not None:
        linked[notification.group.pk] = notification.group
    material = (
        getattr(notification, "material", None) if getattr(notification, "material_id", None) is not None else None
    )
    if material is not None:
        if getattr(material, "folder_id", None) is not None and getattr(material, "folder", None) is not None:
            folder_group = getattr(material.folder, "group", None)
            if folder_group is not None:
                linked[folder_group.pk] = folder_group
        for grp in material.groups.all():
            linked[grp.pk] = grp
    return list(linked.values())


def _is_webhook_creator_valid(webhook: NotificationWebhook) -> bool:
    if webhook.created_by_id is None:
        return True
    creator = getattr(webhook, "created_by", None)
    if not _is_active_user(creator):
        return False
    if is_restricted_security_role(creator):
        return False
    if webhook.group_id is None:
        return is_unrestricted_staff(creator)
    if webhook.group is None or not webhook.group.is_active:
        return False
    return is_unrestricted_staff(creator) or (user_group_role(creator, webhook.group) is not None)


def _matching_webhooks_for_notification(notification: Notification) -> list[NotificationWebhook]:
    if notification.kind in INBOX_ONLY_KINDS or not is_notification_accessible(notification):
        return []

    linked_groups = _notification_linked_groups(notification)
    secret_group_ids = {
        grp.pk for grp in linked_groups if getattr(grp, "sensitivity", None) == ArchiveGroup.Sensitivity.SECRET
    }
    has_secret = bool(secret_group_ids)
    has_non_public = any(not bool(getattr(grp, "is_public", False)) for grp in linked_groups)
    allow_global = (not linked_groups) or (not has_secret and not has_non_public)

    allowed_group_ids = set(accessible_groups(notification.recipient).values_list("pk", flat=True))
    if has_secret:
        if notification.group_id is not None:
            if (
                notification.group_id in secret_group_ids
                and notification.group_id in allowed_group_ids
                and getattr(notification.group, "is_active", False)
            ):
                candidate_group_ids = {notification.group_id}
            else:
                candidate_group_ids = set()
        else:
            candidate_group_ids = {
                grp.pk
                for grp in linked_groups
                if grp.pk in secret_group_ids and grp.is_active and grp.pk in allowed_group_ids
            }
    else:
        candidate_group_ids = {grp.pk for grp in linked_groups if grp.is_active and grp.pk in allowed_group_ids}

    if not allow_global and not candidate_group_ids:
        return []

    if allow_global and candidate_group_ids:
        scope_q = Q(group__isnull=True) | Q(group_id__in=candidate_group_ids, group__is_active=True)
    elif allow_global:
        scope_q = Q(group__isnull=True)
    else:
        scope_q = Q(group_id__in=candidate_group_ids, group__is_active=True)

    qs = (
        NotificationWebhook.objects.filter(is_active=True)
        .filter(scope_q)
        .select_related("group", "created_by", "created_by__account_state")
        .order_by("pk")
    )

    matched: list[NotificationWebhook] = []
    for webhook in qs:
        events = webhook.event_types if isinstance(webhook.event_types, list) else []
        if events and notification.kind not in events:
            continue
        if not _is_webhook_creator_valid(webhook):
            continue
        matched.append(webhook)
    return matched


def _load_notification_for_dispatch(notification_id: int) -> Notification | None:
    return (
        Notification.objects.select_related(
            "recipient",
            "actor",
            "group",
            "material",
            "material__folder",
            "material__folder__group",
        )
        .prefetch_related("material__groups")
        .filter(pk=notification_id)
        .exclude(kind__in=INBOX_ONLY_KINDS)
        .first()
    )


def _deliver_single_webhook(webhook: NotificationWebhook, notification: Notification) -> dict:
    now = timezone.now()
    secret_hint = ()
    try:
        plain_secret = strip_nul(webhook.get_secret() or "").strip()
        if plain_secret:
            secret_hint = (plain_secret,)
    except Exception:
        secret_hint = ()

    try:
        ok = send_webhook_payload(webhook, notification)
    except WebhookSSRFError as exc:
        err_msg = _scrub_error_message(exc, secrets_to_mask=secret_hint, max_len=500)
        webhook.last_error = err_msg
        webhook.save(update_fields=["last_error", "updated_at"])
        logger.warning(
            "notifications.webhook_dispatch_failed webhook_id=%s notification_id=%s err=%s",
            webhook.pk,
            notification.pk,
            err_msg,
        )
        if isinstance(exc.__cause__, socket.gaierror):
            raise WebhookRetryableError(err_msg) from exc
        return {"dispatched": False, "error": err_msg, "retryable": False}
    except requests.HTTPError as exc:
        err_msg = _scrub_error_message(exc, secrets_to_mask=secret_hint, max_len=500)
        webhook.last_error = err_msg
        webhook.save(update_fields=["last_error", "updated_at"])
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning(
            "notifications.webhook_dispatch_failed webhook_id=%s notification_id=%s status=%s err=%s",
            webhook.pk,
            notification.pk,
            status_code,
            err_msg,
        )
        if status_code is None or status_code == 429 or (isinstance(status_code, int) and 500 <= status_code < 600):
            raise WebhookRetryableError(err_msg) from exc
        return {"dispatched": False, "error": err_msg, "retryable": False}
    except Exception as exc:
        err_msg = _scrub_error_message(exc, secrets_to_mask=secret_hint, max_len=500)
        webhook.last_error = err_msg
        webhook.save(update_fields=["last_error", "updated_at"])
        logger.warning(
            "notifications.webhook_dispatch_failed webhook_id=%s notification_id=%s err=%s",
            webhook.pk,
            notification.pk,
            err_msg,
        )
        raise WebhookRetryableError(err_msg) from exc

    if ok:
        from .audit import scrub_sensitive_audit_value

        webhook.last_dispatched_at = now
        webhook.last_error = ""
        webhook.save(update_fields=["last_dispatched_at", "last_error", "updated_at"])
        AuditLog.objects.create(
            actor=notification.actor,
            action="notification.webhook.dispatch",
            object_type="NotificationWebhook",
            object_id=str(webhook.pk),
            details=scrub_sensitive_audit_value(
                {
                    "notification_id": notification.pk,
                    "provider": webhook.provider,
                    "kind": notification.kind,
                    "status": "ok",
                }
            ),
        )
        return {"dispatched": True}
    return {"dispatched": False}


def _record_notifications_metric(status: str, elapsed: float) -> None:
    try:
        from .telemetry import record_rq_job_metric

        record_rq_job_metric("notifications", status, elapsed)
    except Exception:
        pass


def dispatch_webhook_delivery_task(notification_id: int, webhook_id: int) -> dict:
    t0 = time.monotonic()
    outcome = "ok"
    try:
        if not getattr(settings, "NOTIFICATION_WEBHOOK_ENABLED", False):
            return {"dispatched": False, "skipped": "disabled"}

        notification = _load_notification_for_dispatch(notification_id)
        if notification is None:
            return {"dispatched": False, "skipped": "not_found"}
        if not is_notification_accessible(notification):
            return {"dispatched": False, "skipped": "acl_denied"}

        webhook = next((w for w in _matching_webhooks_for_notification(notification) if w.pk == webhook_id), None)
        if webhook is None:
            return {"dispatched": False, "skipped": "webhook_not_matched"}

        res = _deliver_single_webhook(webhook, notification)
        if not res.get("dispatched"):
            outcome = "failed"
        return res
    except WebhookRetryableError:
        outcome = "retried"
        raise
    except Exception:
        outcome = "failed"
        raise
    finally:
        _record_notifications_metric(outcome, time.monotonic() - t0)


def dispatch_email_notification_task(notification_id: int) -> dict:
    t0 = time.monotonic()
    outcome = "ok"
    try:
        if not bool(getattr(settings, "NOTIFICATION_EMAIL_ENABLED", False)):
            return {"email_sent": False, "skipped": "disabled"}

        notification = _load_notification_for_dispatch(notification_id)
        if notification is None:
            return {"email_sent": False, "skipped": "not_found"}
        if not is_notification_accessible(notification):
            return {"email_sent": False, "skipped": "acl_denied"}

        recipient_email = (getattr(notification.recipient, "email", "") or "").strip()
        if not recipient_email:
            return {"email_sent": False, "skipped": "no_email"}

        body_lines = [notification.body or notification.title]
        if notification.link_url:
            base_url = str(getattr(settings, "PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
            link = (
                f"{base_url}{notification.link_url}"
                if base_url and notification.link_url.startswith("/")
                else notification.link_url
            )
            body_lines.append(f"相关路径：{link}")

        try:
            sent_count = send_mail(
                subject=f"[TeamInfo] {notification.title}"[:200],
                message="\n\n".join(body_lines),
                from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
                recipient_list=[recipient_email],
                fail_silently=False,
            )
            if not sent_count:
                outcome = "failed"
            return {"email_sent": bool(sent_count)}
        except Exception as exc:
            scrubbed = _scrub_error_message(exc, max_len=500)
            logger.warning(
                "notifications.email_dispatch_failed notification_id=%s err=%s",
                notification.pk,
                scrubbed,
            )
            outcome = "retried"
            raise
    except Exception:
        if outcome == "ok":
            outcome = "failed"
        raise
    finally:
        _record_notifications_metric(outcome, time.monotonic() - t0)


def dispatch_notification_task(notification_id: int) -> dict:
    notification = _load_notification_for_dispatch(notification_id)
    if notification is None:
        return {"dispatched": 0, "email_sent": False, "skipped": "not_found"}

    if not is_notification_accessible(notification):
        return {"dispatched": 0, "email_sent": False, "skipped": "acl_denied"}

    dispatched = 0
    errors = 0
    if getattr(settings, "NOTIFICATION_WEBHOOK_ENABLED", False):
        webhooks = _matching_webhooks_for_notification(notification)
        for webhook in webhooks:
            try:
                res = _deliver_single_webhook(webhook, notification)
                if res.get("dispatched"):
                    dispatched += 1
                else:
                    errors += 1
            except Exception:
                errors += 1

    email_sent = False
    if bool(getattr(settings, "NOTIFICATION_EMAIL_ENABLED", False)):
        try:
            email_res = dispatch_email_notification_task(notification.pk)
            email_sent = bool(email_res.get("email_sent"))
        except Exception:
            email_sent = False

    return {"dispatched": dispatched, "errors": errors, "email_sent": email_sent}


def enqueue_notification_dispatch(notification_id: int) -> None:
    webhook_enabled = bool(getattr(settings, "NOTIFICATION_WEBHOOK_ENABLED", False))
    email_enabled = bool(getattr(settings, "NOTIFICATION_EMAIL_ENABLED", False))
    if not (webhook_enabled or email_enabled):
        return
    if getattr(settings, "DEV_SYNC_FILE_PROCESSING", False):
        try:
            dispatch_notification_task(notification_id)
        except Exception:
            logger.warning("notifications.sync_dispatch_failed notification_id=%s", notification_id, exc_info=True)
        return

    notification = _load_notification_for_dispatch(notification_id)
    if notification is None or not is_notification_accessible(notification):
        return

    try:
        import django_rq
        from rq import Retry

        rq_queues = getattr(settings, "RQ_QUEUES", {}) or {}
        enqueue_fn = (
            django_rq.get_queue("notifications").enqueue
            if isinstance(rq_queues, dict) and "notifications" in rq_queues
            else django_rq.enqueue
        )

        if webhook_enabled:
            for webhook in _matching_webhooks_for_notification(notification):
                enqueue_fn(
                    "library.services.notifications.dispatch_webhook_delivery_task",
                    notification.pk,
                    webhook.pk,
                    retry=Retry(max=3, interval=[10, 60, 300]),
                    job_timeout=30,
                )
        if email_enabled:
            enqueue_fn(
                "library.services.notifications.dispatch_email_notification_task",
                notification.pk,
                retry=Retry(max=3, interval=[10, 60, 300]),
                job_timeout=30,
            )
    except Exception:
        logger.warning(
            "notifications.enqueue_failed notification_id=%s; skipping async dispatch",
            notification_id,
            exc_info=True,
        )
