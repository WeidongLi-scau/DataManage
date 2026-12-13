import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..models import AuditLog, ExternalShareLink
from ..permissions import accessible_materials, can_manage_material
from ..services.preview import TEXT_PREVIEW_MIME_TYPES, can_preview_version, read_bounded_text
from ..services.shares import (
    DEFAULT_SHARE_TTL_HOURS,
    ShareLinkError,
    consume_share_view,
    create_external_share_link,
    is_material_share_blocked,
    resolve_valid_share_link,
    revoke_external_share_link,
    verify_share_passcode,
)
from ..services.validation import MAX_DB_INT32, parse_ascii_int, strip_nul
from ..services.watermark import apply_pdf_watermark, is_watermark_required_for_material
from .auth import _get_client_ip
from .files import _PREVIEW_SANDBOX_CSP, _preview_asset

logger = logging.getLogger(__name__)

_SHARE_DENY_AUDIT_LIMIT = 20
_SHARE_DENY_AUDIT_WINDOW = 60


def _safe_share_public_url(token: str) -> str:
    try:
        return reverse("share_public", args=[token])
    except NoReverseMatch:
        return f"/s/{token}/"


def _safe_material_detail_url(material_id: int) -> str:
    try:
        return reverse("material_detail", args=[material_id])
    except NoReverseMatch:
        return f"/materials/{material_id}/"


def _should_audit_unknown_share_denial(client_ip: str) -> bool:
    key = f"teaminfo:share_deny_rl:{(client_ip or 'unknown').replace(':', '_')[:64]}"
    try:
        if cache.add(key, 1, timeout=_SHARE_DENY_AUDIT_WINDOW):
            return True
        count = cache.incr(key)
        return count <= _SHARE_DENY_AUDIT_LIMIT
    except Exception:
        return True


def _serve_share_file(request, link: ExternalShareLink, *, as_attachment: bool) -> HttpResponse:
    material = link.material
    version = material.current_version
    if not version or not version.original_file:
        raise Http404

    if as_attachment:
        file_field = version.original_file
        filename = version.original_name
        content_type = "application/octet-stream"
        is_pdf = (version.extension or "").lower() == ".pdf"
        csp = None
    else:
        try:
            file_field, filename, content_type = _preview_asset(version)
        except (Http404, OSError, ValueError) as exc:
            raise Http404 from exc
        csp = _PREVIEW_SANDBOX_CSP
        is_pdf = content_type == "application/pdf"
        if content_type in TEXT_PREVIEW_MIME_TYPES.values() or content_type == "application/x-ipynb+json":
            try:
                text, _, _ = read_bounded_text(file_field)
            except OSError as exc:
                raise Http404 from exc
            resp = HttpResponse(text, content_type="text/plain; charset=utf-8")
            resp["Content-Disposition"] = content_disposition_header(False, filename)
            resp["X-Content-Type-Options"] = "nosniff"
            resp["Cache-Control"] = "private, no-store"
            resp["Content-Security-Policy"] = csp
            return resp

    if is_pdf and is_watermark_required_for_material(material):
        try:
            with file_field.open("rb") as fh:
                raw_bytes = fh.read()
            request_id = getattr(request, "request_id", "") or request.META.get("HTTP_X_REQUEST_ID", "")
            wm_bytes = apply_pdf_watermark(
                raw_bytes,
                username=f"share:{link.token_prefix}",
                request_id=request_id,
            )
        except Exception as exc:
            logger.warning("Failed to watermark shared PDF link=%s material=%s", link.pk, material.pk, exc_info=True)
            raise Http404 from exc
        resp = HttpResponse(wm_bytes, content_type="application/pdf")
        resp["Content-Disposition"] = content_disposition_header(as_attachment, filename)
        resp["Content-Length"] = str(len(wm_bytes))
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Cache-Control"] = "private, no-store"
        resp["X-Watermark-Applied"] = "1"
        if csp:
            resp["Content-Security-Policy"] = csp
        return resp

    try:
        fh = file_field.open("rb")
    except OSError as exc:
        raise Http404 from exc
    resp = FileResponse(
        fh,
        as_attachment=as_attachment,
        filename=filename,
        content_type=content_type,
    )
    if not as_attachment:
        resp["Content-Disposition"] = content_disposition_header(False, filename)
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "private, no-store"
    if csp:
        resp["Content-Security-Policy"] = csp
    return resp


@never_cache
@require_http_methods(["GET", "POST"])
def public_share_view(request, token):
    client_ip = _get_client_ip(request)
    link, err_reason = resolve_valid_share_link(token, allow_max_views_exhausted=True)
    if err_reason:
        if link is not None or _should_audit_unknown_share_denial(client_ip):
            AuditLog.objects.create(
                actor=None,
                action="share_link.access_denied",
                object_type="ExternalShareLink",
                object_id=str(link.pk) if link is not None else "",
                details={
                    "reason": err_reason,
                    "token_prefix": link.token_prefix if link is not None else strip_nul(token or "")[:16],
                    "remote_ip": client_ip,
                },
            )
        raise Http404

    wants_download = request.GET.get("download") in {"1", "true", "yes"}
    wants_preview = request.GET.get("preview") in {"1", "true", "yes"}
    is_subresource = bool(wants_download or wants_preview)
    grant_key = f"_share_view_granted_{link.pk}"
    has_session_grant = bool(request.session.get(grant_key))

    if link.max_views is not None and link.view_count >= link.max_views and not (is_subresource and has_session_grant):
        AuditLog.objects.create(
            actor=None,
            action="share_link.access_denied",
            object_type="ExternalShareLink",
            object_id=str(link.pk),
            details={
                "reason": "max_views_exceeded",
                "token_prefix": link.token_prefix,
                "remote_ip": client_ip,
            },
        )
        raise Http404

    share_url = _safe_share_public_url(token)

    if link.passcode_hash:
        verified_map = request.session.get("verified_share_links") or {}
        if not isinstance(verified_map, dict):
            verified_map = {}
        is_unlocked = verified_map.get(str(link.pk)) == link.passcode_hash[:16]

        if request.method == "POST":
            submitted = request.POST.get("passcode", "")
            ok, fail_reason = verify_share_passcode(link, submitted, client_ip=client_ip)
            if ok:
                new_map = dict(verified_map)
                new_map[str(link.pk)] = link.passcode_hash[:16]
                request.session["verified_share_links"] = new_map
                return redirect(share_url)
            AuditLog.objects.create(
                actor=None,
                action="share_link.access_denied",
                object_type="ExternalShareLink",
                object_id=str(link.pk),
                details={
                    "reason": fail_reason,
                    "token_prefix": link.token_prefix,
                    "remote_ip": client_ip,
                },
            )
            status_code = 429 if fail_reason == "rate_limited" else 403
            err_msg = (
                "提取码尝试次数过多，请稍后再试。" if fail_reason == "rate_limited" else "提取码不正确，请核对后重试。"
            )
            return render(
                request,
                "library/share_public.html",
                {
                    "needs_passcode": True,
                    "passcode_error": err_msg,
                    "rate_limited": fail_reason == "rate_limited",
                    "share_label": link.label,
                    "share_url": share_url,
                    "expires_at": link.expires_at,
                },
                status=status_code,
            )

        if not is_unlocked:
            return render(
                request,
                "library/share_public.html",
                {
                    "needs_passcode": True,
                    "passcode_error": "",
                    "rate_limited": False,
                    "share_label": link.label,
                    "share_url": share_url,
                    "expires_at": link.expires_at,
                },
            )
    elif request.method == "POST":
        return redirect(share_url)

    if wants_download and not link.allow_download:
        AuditLog.objects.create(
            actor=None,
            action="share_link.access_denied",
            object_type="ExternalShareLink",
            object_id=str(link.pk),
            details={
                "reason": "download_disabled",
                "token_prefix": link.token_prefix,
                "remote_ip": client_ip,
            },
        )
        raise Http404

    if not (is_subresource and has_session_grant):
        if not consume_share_view(link):
            AuditLog.objects.create(
                actor=None,
                action="share_link.access_denied",
                object_type="ExternalShareLink",
                object_id=str(link.pk),
                details={
                    "reason": "max_views_or_expired",
                    "token_prefix": link.token_prefix,
                    "remote_ip": client_ip,
                },
            )
            raise Http404
        request.session[grant_key] = True

    mode = "download" if wants_download else ("preview" if wants_preview else "page")
    AuditLog.objects.create(
        actor=None,
        action="share_link.access",
        object_type="ExternalShareLink",
        object_id=str(link.pk),
        details={
            "material_id": link.material_id,
            "token_prefix": link.token_prefix,
            "mode": mode,
            "view_count": link.view_count,
            "remote_ip": client_ip,
        },
    )

    if wants_download:
        return _serve_share_file(request, link, as_attachment=True)
    if wants_preview:
        return _serve_share_file(request, link, as_attachment=False)

    material = link.material
    version = material.current_version
    remaining_views = max(0, link.max_views - link.view_count) if link.max_views is not None else None
    return render(
        request,
        "library/share_public.html",
        {
            "needs_passcode": False,
            "link": link,
            "material": material,
            "version": version,
            "allow_download": link.allow_download,
            "can_preview": bool(version and can_preview_version(version)),
            "watermark_applied": bool(
                version and (version.extension or "").lower() == ".pdf" and is_watermark_required_for_material(material)
            ),
            "remaining_views": remaining_views,
            "share_url": share_url,
            "expires_at": link.expires_at,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def material_shares_view(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user).select_related("folder", "folder__group").prefetch_related("groups"),
        pk=material_id,
    )
    if not can_manage_material(request.user, material):
        raise Http404

    wants_json = (
        "application/json" in (request.headers.get("Accept") or "")
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )
    detail_url = _safe_material_detail_url(material.pk)
    shares_redirect_url = f"{detail_url}?shares_open=1#shares-heading"

    if request.method == "POST":
        action = (request.POST.get("action") or "create").strip().lower()
        if action == "revoke":
            link_id = parse_ascii_int(request.POST.get("link_id"), min_value=1, max_value=MAX_DB_INT32)
            link = get_object_or_404(ExternalShareLink, pk=link_id, material=material)
            try:
                revoke_external_share_link(link, revoked_by=request.user)
            except ShareLinkError as exc:
                if wants_json:
                    return JsonResponse({"ok": False, "error": str(exc)}, status=400)
                messages.error(request, str(exc))
                return redirect(shares_redirect_url)
            if wants_json:
                return JsonResponse({"ok": True, "revoked_id": link.pk})
            messages.success(request, f"已吊销外部分享链接（{link.token_prefix}）。")
            return redirect(shares_redirect_url)

        ttl_hours = parse_ascii_int(request.POST.get("ttl_hours"), min_value=1, max_value=365 * 24)
        if ttl_hours is None:
            ttl_days = parse_ascii_int(request.POST.get("ttl_days"), min_value=1, max_value=365)
            ttl_hours = ttl_days * 24 if ttl_days is not None else DEFAULT_SHARE_TTL_HOURS

        expires_at = None
        raw_expires_at = strip_nul(request.POST.get("expires_at") or "").strip()
        if raw_expires_at:
            parsed_dt = parse_datetime(raw_expires_at)
            if parsed_dt is None:
                err_msg = "过期时间格式无效。"
                if wants_json:
                    return JsonResponse({"ok": False, "error": err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect(shares_redirect_url)
            if timezone.is_naive(parsed_dt):
                parsed_dt = timezone.make_aware(parsed_dt, timezone.get_current_timezone())
            expires_at = parsed_dt

        raw_max_views = strip_nul(request.POST.get("max_views") or "").strip()
        max_views = None
        if raw_max_views:
            max_views = parse_ascii_int(raw_max_views, min_value=1, max_value=1_000_000)
            if max_views is None:
                err_msg = "最大访问次数必须是 1 到 1,000,000 之间的正整数。"
                if wants_json:
                    return JsonResponse({"ok": False, "error": err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect(shares_redirect_url)

        passcode = strip_nul(request.POST.get("passcode") or "").strip()
        allow_download_raw = (request.POST.get("allow_download") or "").strip().lower()
        allow_download = allow_download_raw not in {"0", "false", "no", "off"}
        if "allow_download_present" in request.POST and "allow_download" not in request.POST:
            allow_download = False
        label = strip_nul(request.POST.get("label") or "").strip()[:120]

        try:
            link, raw_token = create_external_share_link(
                material=material,
                created_by=request.user,
                expires_at=expires_at,
                ttl_hours=ttl_hours,
                max_views=max_views,
                passcode=passcode,
                allow_download=allow_download,
                label=label,
            )
        except ShareLinkError as exc:
            if wants_json:
                return JsonResponse({"ok": False, "error": str(exc)}, status=400)
            messages.error(request, str(exc))
            return redirect(shares_redirect_url)

        share_path = _safe_share_public_url(raw_token)
        share_url = request.build_absolute_uri(share_path)
        if wants_json:
            return JsonResponse(
                {
                    "ok": True,
                    "id": link.pk,
                    "token_prefix": link.token_prefix,
                    "share_path": share_path,
                    "share_url": share_url,
                    "expires_at": link.expires_at.isoformat(),
                    "max_views": link.max_views,
                    "allow_download": link.allow_download,
                    "has_passcode": bool(link.passcode_hash),
                },
                status=201,
            )
        messages.success(request, f"已生成外部分享链接：{share_url}")
        return redirect(shares_redirect_url)

    blocked, blocked_reason = is_material_share_blocked(material)
    links = [
        {
            "id": item.pk,
            "token_prefix": item.token_prefix,
            "label": item.label,
            "has_passcode": bool(item.passcode_hash),
            "expires_at": item.expires_at.isoformat(),
            "max_views": item.max_views,
            "view_count": item.view_count,
            "allow_download": item.allow_download,
            "is_revoked": item.is_revoked,
            "created_at": item.created_at.isoformat(),
        }
        for item in material.external_share_links.order_by("-created_at", "-pk")[:50]
    ]
    if wants_json:
        return JsonResponse(
            {
                "ok": True,
                "material_id": material.pk,
                "blocked": blocked,
                "blocked_reason": blocked_reason,
                "links": links,
            }
        )
    return redirect(detail_url)
