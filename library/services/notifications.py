from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import socket
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
import requests

from ..models import AuditLog, Material, Notification, NotificationWebhook
from ..permissions import accessible_groups, accessible_materials
from ..templatetags.library_extras import display_name as format_display_name
from .audit import scrub_sensitive_audit_value
from .validation import strip_nul

logger = logging.getLogger(__name__)

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.+-])@([A-Za-z0-9_.+-]{1,150})")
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

NOTIFICATION_KIND_LABELS = {str(choice.value): str(choice.label) for choice in Notification.Kind}


class WebhookSSRFError(ValidationError):
    """Raised when a webhook URL fails SSRF safety validation."""


@dataclass(frozen=True, slots=True)
class NotificationContextUrls:
    notifications: str
    mark_all_read: str
    manage_webhooks: str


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
    return Notification.objects.filter(recipient=user).filter(
        Q(material_id__isnull=False, material_id__in=allowed_material_ids)
        | Q(material_id__isnull=True, group_id__isnull=False, group_id__in=allowed_group_ids)
        | Q(material_id__isnull=True, group_id__isnull=True)
    )


def unread_notification_count(user, *, token=None) -> int:
    if not _is_active_user(user):
        return 0
    rows = list(Notification.objects.filter(recipient=user, is_read=False).values_list("pk", "group_id", "material_id"))
    if not rows:
        return 0

    mat_ids = {mat_id for _, _, mat_id in rows if mat_id is not None}
    grp_ids = {grp_id for _, grp_id, mat_id in rows if mat_id is None and grp_id is not None}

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

    count = 0
    for _, grp_id, mat_id in rows:
        if mat_id is not None:
            if mat_id in allowed_mat_ids:
                count += 1
        elif grp_id is not None:
            if grp_id in allowed_grp_ids:
                count += 1
        else:
            count += 1
    return count


def is_notification_accessible(
    notification: Notification,
    user=None,
    *,
    accessible_material_ids: set[int] | None = None,
    accessible_group_ids: set[int] | None = None,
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
    token=None,
) -> dict | None:
    target_user = user if user is not None else getattr(notification, "recipient", None)
    if not is_notification_accessible(
        notification,
        target_user,
        accessible_material_ids=accessible_material_ids,
        accessible_group_ids=accessible_group_ids,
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

    result: list[dict] = []
    for item in items:
        serialized = serialize_notification(
            item,
            user=user,
            accessible_material_ids=allowed_mat_ids,
            accessible_group_ids=allowed_grp_ids,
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

    clean_title = _clean_text(title, max_len=200)
    if not clean_title:
        return None
    clean_body = _clean_text(body, max_len=4000)
    clean_link = _clean_text(link_url, max_len=500)
    clean_meta = metadata if isinstance(metadata, dict) else {}

    notif = Notification.objects.create(
        recipient=recipient,
        actor=actor if (actor is not None and getattr(actor, "pk", None)) else None,
        group=group,
        material=material,
        kind=_clean_text(kind, max_len=48),
        title=clean_title,
        body=clean_body,
        link_url=clean_link,
        metadata=clean_meta,
    )
    transaction.on_commit(lambda nid=notif.pk: enqueue_notification_dispatch(nid))
    return notif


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
        material = getattr(annotation, "material", None)
        if material is None or not getattr(material, "pk", None):
            return []
        actor_user = actor if actor is not None else getattr(annotation, "author", None)
        actor_id = getattr(actor_user, "pk", None)
        actor_name = format_display_name(actor_user) if actor_user is not None else "成员"

        parent = getattr(annotation, "parent", None)
        parent_author = getattr(parent, "author", None) if parent is not None else None
        parent_author_id = getattr(parent_author, "pk", None)

        usernames = parse_mentioned_usernames(getattr(annotation, "body", ""))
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
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        ip_obj = ip_obj.ipv4_mapped
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_webhook_url(raw_url: str, *, allow_private: bool | None = None) -> str:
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
    if parsed.username or parsed.password:
        raise WebhookSSRFError("Webhook 地址不得包含内嵌用户名或密码。")

    try:
        port = parsed.port
    except ValueError as exc:
        raise WebhookSSRFError("Webhook 端口号无效。") from exc
    if port is None:
        port = 443 if scheme == "https" else 80

    hostname = (parsed.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        raise WebhookSSRFError("Webhook 缺少有效主机名。")

    allow_private_urls = (
        bool(allow_private)
        if allow_private is not None
        else bool(getattr(settings, "NOTIFICATION_WEBHOOK_ALLOW_PRIVATE_URLS", False))
    )
    if allow_private_urls:
        return cleaned

    if hostname in _FORBIDDEN_HOSTNAMES or hostname.endswith(_FORBIDDEN_HOST_SUFFIXES):
        raise WebhookSSRFError("安全策略禁止配置本机、内网或元数据 Webhook 地址。")

    ip_literal = None
    try:
        ip_literal = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if _is_forbidden_ip(ip_literal):
            raise WebhookSSRFError("安全策略禁止配置内网、回环或保留 IP 地址。")
        return cleaned

    if "." not in hostname:
        raise WebhookSSRFError("安全策略禁止配置单标签内网服务主机名。")

    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if getattr(settings, "NOTIFICATION_WEBHOOK_STRICT_DNS", False):
            raise WebhookSSRFError("Webhook 域名解析失败，请检查地址是否正确。") from exc
        return cleaned

    for _, _, _, _, sockaddr in addr_infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if _is_forbidden_ip(resolved_ip):
            raise WebhookSSRFError("Webhook 域名解析到了内网、回环或保留 IP 地址，已被安全拦截。")

    return cleaned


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


def send_webhook_payload(
    webhook: NotificationWebhook,
    notification: Notification,
    *,
    timeout: int | float | None = None,
) -> bool:
    if not is_notification_accessible(notification):
        return False
    validate_webhook_url(webhook.url)
    payload = format_webhook_payload(webhook, notification)
    payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "X-TeamInfo-Event": str(notification.kind or ""),
        "X-TeamInfo-Notification-Id": str(notification.pk or ""),
    }
    secret = strip_nul(getattr(webhook, "secret", "") or "").strip()
    if secret:
        headers["X-TeamInfo-Signature"] = compute_webhook_signature(secret, payload_bytes)
    req_timeout = timeout if timeout is not None else max(1, int(getattr(settings, "NOTIFICATION_WEBHOOK_TIMEOUT", 5)))
    response = requests.post(
        webhook.url,
        data=payload_bytes,
        headers=headers,
        timeout=req_timeout,
        allow_redirects=False,
    )
    response.raise_for_status()
    return True


def _matching_webhooks_for_notification(notification: Notification) -> list[NotificationWebhook]:
    qs = NotificationWebhook.objects.filter(is_active=True)
    allowed_group_ids = set(accessible_groups(notification.recipient).values_list("pk", flat=True))
    candidate_group_ids: set[int] = set()
    if notification.group_id is not None and notification.group_id in allowed_group_ids:
        candidate_group_ids.add(notification.group_id)
    if notification.material_id is not None and notification.material is not None:
        for grp in notification.material.groups.all():
            if grp.is_active and grp.pk in allowed_group_ids:
                candidate_group_ids.add(grp.pk)
    if candidate_group_ids:
        qs = qs.filter(Q(group__isnull=True) | Q(group_id__in=candidate_group_ids))
    else:
        qs = qs.filter(group__isnull=True)

    matched: list[NotificationWebhook] = []
    for webhook in qs.order_by("pk"):
        events = webhook.event_types if isinstance(webhook.event_types, list) else []
        if events and notification.kind not in events:
            continue
        matched.append(webhook)
    return matched


def dispatch_notification_task(notification_id: int) -> dict:
    notification = (
        Notification.objects.select_related("recipient", "actor", "group", "material")
        .prefetch_related("material__groups")
        .filter(pk=notification_id)
        .first()
    )
    if notification is None:
        return {"dispatched": 0, "email_sent": False, "skipped": "not_found"}

    if not is_notification_accessible(notification):
        return {"dispatched": 0, "email_sent": False, "skipped": "acl_denied"}

    dispatched = 0
    errors = 0
    if getattr(settings, "NOTIFICATION_WEBHOOK_ENABLED", False):
        webhooks = _matching_webhooks_for_notification(notification)
        for webhook in webhooks:
            now = timezone.now()
            try:
                ok = send_webhook_payload(webhook, notification)
                if ok:
                    dispatched += 1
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
            except Exception as exc:
                errors += 1
                err_msg = _clean_text(f"{type(exc).__name__}: {exc}", max_len=500)
                webhook.last_error = err_msg
                webhook.save(update_fields=["last_error", "updated_at"])
                logger.warning(
                    "notifications.webhook_dispatch_failed webhook_id=%s notification_id=%s err=%s",
                    webhook.pk,
                    notification.pk,
                    type(exc).__name__,
                )

    email_sent = False
    if getattr(settings, "NOTIFICATION_EMAIL_ENABLED", False):
        recipient_email = (getattr(notification.recipient, "email", "") or "").strip()
        if recipient_email:
            try:
                body_lines = [notification.body or notification.title]
                if notification.link_url:
                    body_lines.append(f"相关路径：{notification.link_url}")
                sent_count = send_mail(
                    subject=f"[TeamInfo] {notification.title}"[:200],
                    message="\n\n".join(body_lines),
                    from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
                    recipient_list=[recipient_email],
                    fail_silently=True,
                )
                email_sent = bool(sent_count)
            except Exception:
                logger.warning(
                    "notifications.email_dispatch_failed notification_id=%s",
                    notification.pk,
                    exc_info=True,
                )

    return {"dispatched": dispatched, "errors": errors, "email_sent": email_sent}


def enqueue_notification_dispatch(notification_id: int) -> None:
    if not (
        getattr(settings, "NOTIFICATION_WEBHOOK_ENABLED", False)
        or getattr(settings, "NOTIFICATION_EMAIL_ENABLED", False)
    ):
        return
    if getattr(settings, "DEV_SYNC_FILE_PROCESSING", False):
        try:
            dispatch_notification_task(notification_id)
        except Exception:
            logger.warning("notifications.sync_dispatch_failed notification_id=%s", notification_id, exc_info=True)
        return

    try:
        import django_rq
        from rq import Retry

        django_rq.enqueue(
            "library.services.notifications.dispatch_notification_task",
            notification_id,
            retry=Retry(max=3, interval=[10, 60, 300]),
            job_timeout=30,
        )
    except Exception:
        logger.warning(
            "notifications.enqueue_failed notification_id=%s; skipping async dispatch",
            notification_id,
            exc_info=True,
        )
