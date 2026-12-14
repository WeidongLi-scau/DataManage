from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from ..context_processors import invalidate_unread_notification_cache
from ..models import ArchiveGroup, AuditLog, Notification, NotificationWebhook
from ..permissions import is_restricted_security_role, is_unrestricted_staff, manageable_groups
from ..services.audit import scrub_sensitive_audit_value
from ..services.notifications import (
    NOTIFICATION_KIND_LABELS,
    WebhookSSRFError,
    accessible_notifications,
    sanitize_notifications_for_user,
    unread_notification_count,
    validate_webhook_url,
)
from ..services.validation import parse_ascii_int, strip_nul


def _safe_reverse(name: str, *, args=None, fallback: str = "") -> str:
    try:
        return reverse(name, args=args)
    except NoReverseMatch:
        return fallback


def _is_json_request(request) -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in (
        request.headers.get("Accept", "")
    )


def _safe_redirect_url(request, raw_url: str | None, fallback_url: str) -> str:
    candidate = (raw_url or "").strip()
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return fallback_url


def _notification_urls() -> dict[str, str]:
    return {
        "notifications_url": _safe_reverse("notifications", fallback="/notifications/"),
        "mark_all_read_url": _safe_reverse("notification_mark_all_read", fallback="/notifications/read-all/"),
        "manage_webhooks_url": _safe_reverse("manage_webhooks", fallback="/manage/webhooks/"),
        "management_home_url": _safe_reverse("management_home", fallback="/manage/"),
    }


@login_required
@never_cache
def notification_list(request):
    raw_filter = strip_nul(request.GET.get("filter") or request.GET.get("status") or "all").strip().lower()
    active_filter = "unread" if raw_filter == "unread" else "all"

    base_qs = (
        accessible_notifications(request.user)
        .select_related("actor", "group", "material")
        .defer("material__current_version__extracted_text")
    )
    counts = base_qs.aggregate(
        total=Count("pk"),
        unread=Count("pk", filter=Q(is_read=False)),
    )
    total_count = int(counts.get("total") or 0)
    unread_count = int(counts.get("unread") or 0)

    list_qs = base_qs.filter(is_read=False) if active_filter == "unread" else base_qs
    page_obj = Paginator(list_qs, 20).get_page(request.GET.get("page"))
    notifications = sanitize_notifications_for_user(request.user, page_obj.object_list)

    is_admin = is_unrestricted_staff(request.user)
    can_manage_webhooks = (not is_restricted_security_role(request.user)) and (
        is_admin or manageable_groups(request.user).exists()
    )
    filter_query = urlencode({"filter": "unread"}) if active_filter == "unread" else ""

    return render(
        request,
        "library/notifications.html",
        {
            "active_filter": active_filter,
            "notifications": notifications,
            "page_obj": page_obj,
            "total_count": total_count,
            "unread_count": unread_count,
            "filter_query": filter_query,
            "can_manage_webhooks": can_manage_webhooks,
            **_notification_urls(),
        },
    )


@login_required
@require_POST
def notification_mark_read(request, pk):
    notification = get_object_or_404(accessible_notifications(request.user), pk=pk)
    if not notification.is_read:
        notification.is_read = True
        notification.read_at = timezone.now()
        notification.save(update_fields=["is_read", "read_at"])

    if _is_json_request(request):
        return JsonResponse(
            {
                "ok": True,
                "id": notification.pk,
                "is_read": True,
                "unread_count": unread_notification_count(request.user),
            }
        )

    messages.success(request, "已标记为已读。")
    fallback = _safe_reverse("notifications", fallback="/notifications/")
    raw_next = request.POST.get("next") or request.GET.get("next")
    return redirect(_safe_redirect_url(request, raw_next, fallback))


@login_required
@require_POST
def notification_mark_all_read(request):
    now = timezone.now()
    updated_count = Notification.objects.filter(recipient=request.user, is_read=False).update(
        is_read=True,
        read_at=now,
    )
    invalidate_unread_notification_cache(request.user.pk)

    if _is_json_request(request):
        return JsonResponse(
            {
                "ok": True,
                "updated": int(updated_count),
                "unread_count": 0,
            }
        )

    if updated_count:
        messages.success(request, f"已将 {updated_count} 条未读通知标记为已读。")
    else:
        messages.info(request, "当前没有未读通知。")
    fallback = _safe_reverse("notifications", fallback="/notifications/")
    raw_next = request.POST.get("next") or request.GET.get("next")
    return redirect(_safe_redirect_url(request, raw_next, fallback))


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def manage_webhooks(request):
    if is_restricted_security_role(request.user):
        raise Http404
    is_admin = is_unrestricted_staff(request.user)
    managed_qs = (
        ArchiveGroup.objects.filter(is_active=True).order_by("name", "pk")
        if is_admin
        else manageable_groups(request.user).order_by("name", "pk")
    )
    if not is_admin and not managed_qs.exists():
        raise Http404

    scoped_webhooks = (
        NotificationWebhook.objects.select_related("group", "created_by").order_by("name", "pk")
        if is_admin
        else NotificationWebhook.objects.filter(group__in=managed_qs)
        .select_related("group", "created_by")
        .order_by("name", "pk")
    )

    urls = _notification_urls()
    form_errors: dict[str, str] = {}
    form_values = {
        "name": "",
        "provider": NotificationWebhook.Provider.GENERIC_JSON,
        "url": "",
        "secret": "",
        "group_id": "",
        "event_types": [],
        "is_active": True,
    }

    if request.method == "POST":
        action = strip_nul(request.POST.get("action") or "create").strip().lower()
        if action in {"toggle", "delete"}:
            webhook_id = parse_ascii_int(request.POST.get("webhook_id"), min_value=1)
            if webhook_id is None:
                raise Http404
            hook = get_object_or_404(scoped_webhooks, pk=webhook_id)
            if action == "toggle":
                with transaction.atomic():
                    hook.is_active = not hook.is_active
                    hook.save(update_fields=["is_active", "updated_at"])
                    AuditLog.objects.create(
                        actor=request.user,
                        action="notification.webhook.update",
                        object_type="NotificationWebhook",
                        object_id=str(hook.pk),
                        details=scrub_sensitive_audit_value(
                            {
                                "name": hook.name,
                                "group_id": hook.group_id,
                                "is_active": hook.is_active,
                            }
                        ),
                    )
                messages.success(request, f"Webhook「{hook.name}」已{'启用' if hook.is_active else '停用'}。")
                return redirect(urls["manage_webhooks_url"])

            with transaction.atomic():
                hook_id = hook.pk
                hook_name = hook.name
                hook_group_id = hook.group_id
                hook.delete()
                AuditLog.objects.create(
                    actor=request.user,
                    action="notification.webhook.delete",
                    object_type="NotificationWebhook",
                    object_id=str(hook_id),
                    details=scrub_sensitive_audit_value(
                        {
                            "name": hook_name,
                            "group_id": hook_group_id,
                        }
                    ),
                )
            messages.success(request, f"已删除 Webhook「{hook_name}」。")
            return redirect(urls["manage_webhooks_url"])

        edit_hook = None
        if action in {"edit", "update"}:
            webhook_id = parse_ascii_int(request.POST.get("webhook_id"), min_value=1)
            if webhook_id is None:
                raise Http404
            edit_hook = get_object_or_404(scoped_webhooks, pk=webhook_id)

        name = strip_nul(request.POST.get("name") or "").strip()[:120]
        provider = strip_nul(request.POST.get("provider") or NotificationWebhook.Provider.GENERIC_JSON).strip()
        raw_url = strip_nul(request.POST.get("url") or "").strip()
        secret = strip_nul(request.POST.get("secret") or "").strip()[:255]
        raw_group_id = strip_nul(request.POST.get("group_id") or "").strip()
        raw_events = [strip_nul(v).strip() for v in request.POST.getlist("event_types") if strip_nul(v).strip()]
        is_active = request.POST.get("is_active") in {"on", "true", "1", "yes"}

        valid_kinds = set(Notification.Kind.values)
        selected_events = [ev for ev in dict.fromkeys(raw_events) if ev in valid_kinds]

        form_values = {
            "name": name,
            "provider": provider,
            "url": raw_url,
            "secret": "",
            "group_id": raw_group_id,
            "event_types": selected_events,
            "is_active": is_active,
        }

        target_group = None
        if raw_group_id:
            gid = parse_ascii_int(raw_group_id, min_value=1)
            if gid is None:
                raise Http404
            target_group = managed_qs.filter(pk=gid).first()
            if target_group is None:
                raise Http404
        elif not is_admin:
            form_errors["group_id"] = "项目组负责人必须选择所负责的项目组。"

        if not name:
            form_errors["name"] = "Webhook 名称不能为空。"
        if provider not in set(NotificationWebhook.Provider.values):
            form_errors["provider"] = "不支持的 Webhook 通道类型。"

        validated_url = ""
        try:
            validated_url = validate_webhook_url(raw_url)
        except WebhookSSRFError as exc:
            form_errors["url"] = exc.messages[0] if getattr(exc, "messages", None) else str(exc)

        if not form_errors:
            if edit_hook is not None:
                with transaction.atomic():
                    edit_hook.name = name
                    edit_hook.provider = provider
                    edit_hook.url = validated_url
                    edit_hook.group = target_group
                    edit_hook.event_types = selected_events
                    edit_hook.is_active = is_active
                    update_fields = ["name", "provider", "url", "group", "event_types", "is_active", "updated_at"]
                    if secret:
                        edit_hook.secret = secret
                        update_fields.append("secret")
                    edit_hook.save(update_fields=update_fields)
                    AuditLog.objects.create(
                        actor=request.user,
                        action="notification.webhook.update",
                        object_type="NotificationWebhook",
                        object_id=str(edit_hook.pk),
                        details=scrub_sensitive_audit_value(
                            {
                                "name": edit_hook.name,
                                "provider": edit_hook.provider,
                                "group_id": edit_hook.group_id,
                                "event_types": edit_hook.event_types,
                                "is_active": edit_hook.is_active,
                                "has_secret": bool(edit_hook.secret),
                            }
                        ),
                    )
                messages.success(request, f"Webhook「{edit_hook.name}」已更新。")
                return redirect(urls["manage_webhooks_url"])

            with transaction.atomic():
                hook = NotificationWebhook.objects.create(
                    name=name,
                    provider=provider,
                    url=validated_url,
                    secret=secret,
                    group=target_group,
                    event_types=selected_events,
                    is_active=is_active,
                    created_by=request.user,
                )
                AuditLog.objects.create(
                    actor=request.user,
                    action="notification.webhook.create",
                    object_type="NotificationWebhook",
                    object_id=str(hook.pk),
                    details=scrub_sensitive_audit_value(
                        {
                            "name": hook.name,
                            "provider": hook.provider,
                            "group_id": hook.group_id,
                            "event_types": hook.event_types,
                            "is_active": hook.is_active,
                            "has_secret": bool(hook.secret),
                        }
                    ),
                )
            messages.success(request, f"Webhook「{hook.name}」已创建。")
            return redirect(urls["manage_webhooks_url"])

    query = strip_nul(request.GET.get("q") or "").strip()[:120]
    webhooks_qs = scoped_webhooks
    if query:
        webhooks_qs = webhooks_qs.filter(
            Q(name__icontains=query) | Q(provider__icontains=query) | Q(group__name__icontains=query)
        )
    page_obj = Paginator(webhooks_qs, 30).get_page(request.GET.get("page"))

    event_choices = [(str(k.value), str(k.label)) for k in Notification.Kind]
    webhook_rows = []
    for hook in page_obj.object_list:
        ev_list = hook.event_types if isinstance(hook.event_types, list) else []
        webhook_rows.append(
            {
                "obj": hook,
                "event_labels": [NOTIFICATION_KIND_LABELS.get(ev, ev) for ev in ev_list],
            }
        )

    return render(
        request,
        "library/manage_webhooks.html",
        {
            "is_admin": is_admin,
            "managed_groups": list(managed_qs),
            "webhooks": webhook_rows,
            "page_obj": page_obj,
            "query": query,
            "filter_query": urlencode({"q": query}) if query else "",
            "provider_choices": NotificationWebhook.Provider.choices,
            "event_choices": event_choices,
            "form_values": form_values,
            "form_errors": form_errors,
            "webhook_feature_enabled": bool(getattr(settings, "NOTIFICATION_WEBHOOK_ENABLED", False)),
            **urls,
        },
    )
