from datetime import timedelta
import json
import re
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q
from django.http import HttpResponse, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from ..models import (
    ArchiveGroup,
    Material,
    MaterialAnnotation,
    MaterialVersion,
    Notification,
    PersonalAccessToken,
    RecentMaterialAccess,
    SavedFilter,
    StarredMaterial,
    UploadBatch,
)
from ..permissions import (
    _UNSET,
    accessible_materials,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
    visible_group_id_set,
)
from ..services.bibliography import (
    AUTHOR_ROLE_FILTER_LABELS,
    build_author_filter_q,
    build_journal_filter_q,
    match_author_roles_from_query,
)
from ..services.folders import build_folder_path_map, folder_path
from ..services.preview import can_preview_version
from ..services.search import search_materials_page
from ..services.validation import strip_nul
from ..templatetags.library_extras import ext_badge_key, ext_badge_label, parse_location_hint
from ._helpers import _audit, _call_audit


def _is_version_previewable(version) -> bool:
    return bool(
        version is not None and version.status != MaterialVersion.Status.FAILED and can_preview_version(version)
    )


SAVED_FILTER_KEYS = (
    "q",
    "type",
    "group",
    "folder",
    "recursive",
    "category",
    "collection",
    "uploader",
    "tag",
    "tags",
    "record_type",
    "year",
    "year_from",
    "year_to",
    "after",
    "before",
    "document_after",
    "document_before",
    "ext",
    "status",
    "has_file",
    "starred",
    "author",
    "author_role",
    "journal",
    "volume",
    "issue",
    "doi",
    "lifecycle_status",
    "legal_status",
    "project_stage",
    "degree_level",
    "semester",
    "cas_partition",
    "ccf_rank",
    "view",
    "sort",
)


def _is_json_request(request):
    return request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in (
        request.headers.get("Accept", "")
    )


def _safe_redirect_url(request, raw_url, fallback_url):
    candidate = (raw_url or "").strip()
    if candidate and url_has_allowed_host_and_scheme(
        candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return candidate
    return fallback_url


def _request_payload(request):
    if (request.content_type or "").split(";")[0].strip().lower() == "application/json":
        try:
            data = json.loads(request.body.decode("utf-8") or "{}")
            return data if isinstance(data, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
    return request.POST


def sanitize_filter_query(raw_query):
    if not isinstance(raw_query, str):
        return "", {}
    cleaned_raw = strip_nul(raw_query).strip().lstrip("?")
    if not cleaned_raw:
        return "", {}
    parsed = QueryDict(cleaned_raw, mutable=False)
    output = QueryDict(mutable=True)
    params = {}
    for key in SAVED_FILTER_KEYS:
        val = strip_nul(parsed.get(key) or "").strip()
        if not val:
            continue
        output[key] = val[:255]
        params[key] = val[:255]
    return output.urlencode(), params


def _default_filter_name(clean_params):
    parts = []
    if clean_params.get("q"):
        parts.append(clean_params["q"])
    record_type_label = dict(Material.RecordType.choices).get(clean_params.get("record_type"))
    if record_type_label:
        parts.append(record_type_label)
    role_label = AUTHOR_ROLE_FILTER_LABELS.get(clean_params.get("author_role", ""))
    if role_label:
        parts.append(role_label)
    if clean_params.get("cas_partition"):
        parts.append(clean_params["cas_partition"])
    if clean_params.get("ccf_rank"):
        parts.append(f"CCF {clean_params['ccf_rank']}")
    if clean_params.get("type"):
        parts.append(clean_params["type"].upper())
    if clean_params.get("year"):
        parts.append(clean_params["year"])
    elif clean_params.get("year_from") or clean_params.get("year_to"):
        parts.append(f"{clean_params.get('year_from', '')}–{clean_params.get('year_to', '')}".strip("–"))
    label = " · ".join(parts).strip()
    return (label or "常用筛选")[:80]


VALID_SAVED_FILTER_SCOPES = frozenset(SavedFilter.Scope.values)


def parse_saved_filter_scope(raw_scope, *, default: str | None = SavedFilter.Scope.HOME) -> str | None:
    if raw_scope is None:
        return default
    if not isinstance(raw_scope, str):
        return None
    cleaned = strip_nul(raw_scope).strip().lower()
    if not cleaned:
        return default
    if cleaned in VALID_SAVED_FILTER_SCOPES:
        return cleaned
    return None


def _serialize_saved_filter(sf):
    return {
        "id": sf.pk,
        "name": sf.name,
        "scope": sf.scope,
        "query_string": sf.query_string,
        "query_params": sf.query_params,
        "updated_at": sf.updated_at.isoformat() if sf.updated_at else "",
    }


@login_required
@require_POST
def material_star_toggle(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    with transaction.atomic():
        deleted, _ = StarredMaterial.objects.filter(user=request.user, material=material).delete()
        if deleted:
            starred = False
        else:
            StarredMaterial.objects.get_or_create(user=request.user, material=material)
            starred = True
        count = StarredMaterial.objects.filter(material=material).count()
    _call_audit(_audit, request, "material.star" if starred else "material.unstar", material)
    if _is_json_request(request):
        return JsonResponse({"ok": True, "starred": starred, "count": count})
    messages.success(request, "已加入我的星标。" if starred else "已取消星标。")
    fallback = reverse("material_detail", args=[material.pk])
    raw_next = request.POST.get("next") or request.GET.get("next")
    return redirect(_safe_redirect_url(request, raw_next, fallback))


@login_required
@never_cache
def workspace_starred(request):
    query = strip_nul(request.GET.get("q", "")).strip()[:120]
    allowed_group_ids = visible_group_id_set(request.user)
    qs = (
        accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
        .filter(starred_by__user=request.user)
        .select_related(
            "current_version",
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "publication",
            "publication__journal",
        )
        .annotate(starred_at=F("starred_by__created_at"))
        .order_by("-starred_at", "-pk")
    )
    if query:
        matched_roles = match_author_roles_from_query(query)
        qs = qs.filter(
            Q(title__icontains=query)
            | Q(current_version__original_name__icontains=query)
            | Q(tags__icontains=query)
            | build_author_filter_q(query)
            | build_journal_filter_q(query)
            | (Q(publication__author_role__in=matched_roles) if matched_roles else Q(pk__in=[]))
        )
    page_obj = Paginator(qs, 20).get_page(request.GET.get("page"))
    page_items = list(page_obj.object_list)
    page_obj.object_list = page_items
    folder_ids = [item.folder_id for item in page_items if item.folder_id]
    folder_path_map = build_folder_path_map(folder_ids) if folder_ids else {}
    for item in page_items:
        item.is_previewable = _is_version_previewable(item.current_version)
    filter_query = urlencode({"q": query}) if query else ""
    return render(
        request,
        "library/workspace_starred.html",
        {
            "page_obj": page_obj,
            "query": query,
            "filter_query": filter_query,
            "allowed_group_ids": allowed_group_ids,
            "folder_path_map": folder_path_map,
        },
    )


@login_required
@never_cache
def workspace_recent(request):
    active_tab = strip_nul(request.GET.get("tab", "all")).strip().lower()
    if active_tab not in {"all", "personal", "team"}:
        active_tab = "all"

    allowed_group_ids = visible_group_id_set(request.user)
    if allowed_group_ids is not None and not allowed_group_ids:
        personal_qs = RecentMaterialAccess.objects.none()
        team_accesses_qs = RecentMaterialAccess.objects.none()
        team_updates_qs = Material.objects.none()
    else:
        recent_base = RecentMaterialAccess.objects.filter(
            material__deleted_at__isnull=True,
        ).filter(Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True))
        if allowed_group_ids is not None:
            recent_base = recent_base.filter(
                Exists(
                    Material.groups.through.objects.filter(
                        material_id=OuterRef("material_id"),
                        archivegroup_id__in=allowed_group_ids,
                    )
                )
            )
        personal_qs = (
            recent_base.filter(user=request.user)
            .select_related(
                "material",
                "material__current_version",
                "material__uploaded_by",
                "material__category",
                "material__folder",
                "material__folder__group",
            )
            .defer("material__current_version__extracted_text")
            .order_by("-accessed_at", "-pk")
        )
        team_accesses_qs = (
            recent_base.select_related(
                "user",
                "material",
                "material__current_version",
                "material__uploaded_by",
                "material__category",
                "material__folder",
                "material__folder__group",
            )
            .defer("material__current_version__extracted_text")
            .prefetch_related(
                Prefetch("material__groups", queryset=ArchiveGroup.objects.filter(is_active=True)),
            )
            .order_by("-accessed_at", "-pk")
        )
        team_updates_qs = (
            accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
            .select_related("current_version", "uploaded_by", "category", "folder", "folder__group")
            .order_by("-updated_at", "-pk")
        )

    page_obj = None
    if active_tab == "personal":
        page_obj = Paginator(personal_qs, 20).get_page(request.GET.get("page"))
        personal_items = list(page_obj.object_list)
        team_accesses = []
        team_updates = []
    elif active_tab == "team":
        page_obj = Paginator(team_accesses_qs, 20).get_page(request.GET.get("page"))
        personal_items = []
        team_accesses = list(page_obj.object_list)
        team_updates = list(team_updates_qs[:15])
    else:
        personal_items = list(personal_qs[:20])
        team_accesses = list(team_accesses_qs[:20])
        team_updates = list(team_updates_qs[:15])

    displayed_material_ids = {
        *(entry.material_id for entry in personal_items),
        *(entry.material_id for entry in team_accesses),
        *(mat.pk for mat in team_updates),
    }
    starred_ids = (
        set(
            StarredMaterial.objects.filter(
                user=request.user,
                material_id__in=displayed_material_ids,
            ).values_list("material_id", flat=True)
        )
        if displayed_material_ids
        else set()
    )
    for entry in personal_items:
        mat = entry.material
        ver = mat.current_version if mat.current_version_id else None
        mat.is_starred = entry.material_id in starred_ids
        mat.is_previewable = _is_version_previewable(ver)
        entry.is_pdf = bool(ver is not None and (ver.extension or "").lower() == ".pdf")
        entry.resume_page = (
            entry.last_page
            if (entry.last_page and entry.last_version_id and entry.last_version_id == mat.current_version_id)
            else None
        )
    for entry in team_accesses:
        entry.material.is_starred = entry.material_id in starred_ids
        entry.material.is_previewable = _is_version_previewable(entry.material.current_version)
    for mat in team_updates:
        mat.is_starred = mat.pk in starred_ids
        mat.is_previewable = _is_version_previewable(mat.current_version)

    folder_ids = [
        fid
        for fid in (
            *(entry.material.folder_id for entry in personal_items),
            *(entry.material.folder_id for entry in team_accesses),
            *(mat.folder_id for mat in team_updates),
        )
        if fid
    ]
    folder_path_map = build_folder_path_map(folder_ids) if folder_ids else {}

    return render(
        request,
        "library/workspace_recent.html",
        {
            "active_tab": active_tab,
            "personal_items": personal_items,
            "team_accesses": team_accesses,
            "team_updates": team_updates,
            "page_obj": page_obj,
            "allowed_group_ids": allowed_group_ids,
            "folder_path_map": folder_path_map,
            "filter_query": urlencode({"tab": active_tab}) if active_tab != "all" else "",
        },
    )


def _quick_search_item(material, allowed_group_ids, *, folder_path_map=None):
    version = material.current_version
    if version is not None:
        ext = (version.extension or "").lstrip(".").strip().lower() or "file"
    elif material.record_type == Material.RecordType.PUBLICATION:
        ext = "bib"
    else:
        ext = "file"
    path_str = ""
    folder = material.folder
    if folder is not None and folder.deleted_at is None and folder.group.is_active:
        if allowed_group_ids is None or folder.group_id in allowed_group_ids:
            path_str = (folder_path_map.get(folder.pk) if folder_path_map is not None else None) or folder_path(folder)
    can_prev = _is_version_previewable(version)
    return {
        "id": material.pk,
        "title": material.title,
        "url": reverse("material_detail", args=[material.pk]),
        "preview_url": reverse("preview_material", args=[material.pk]) if can_prev else "",
        "can_preview": can_prev,
        "ext": ext,
        "ext_label": ext.upper(),
        "record_type": material.record_type,
        "record_type_label": material.get_record_type_display(),
        "path": path_str,
        "updated_at": material.updated_at.strftime("%Y-%m-%d") if material.updated_at else "",
    }


@login_required
@never_cache
def workspace_quick_search(request):
    query = strip_nul(request.GET.get("q", "")).strip()[:120]
    allowed_group_ids = visible_group_id_set(request.user)

    if allowed_group_ids is not None and not allowed_group_ids:
        return JsonResponse({"ok": True, "mode": "search" if query else "recent", "query": query, "items": []})

    if not query:
        recent_qs = RecentMaterialAccess.objects.filter(
            user=request.user,
            material__deleted_at__isnull=True,
        ).filter(Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True))
        if allowed_group_ids is not None:
            recent_qs = recent_qs.filter(
                Exists(
                    Material.groups.through.objects.filter(
                        material_id=OuterRef("material_id"),
                        archivegroup_id__in=allowed_group_ids,
                    )
                )
            )
        recent_rows = list(
            recent_qs.select_related(
                "material",
                "material__current_version",
                "material__folder",
                "material__folder__group",
            )
            .defer("material__current_version__extracted_text")
            .order_by("-accessed_at", "-pk")[:6]
        )
        folder_path_map = build_folder_path_map(
            [row.material.folder_id for row in recent_rows if row.material.folder_id]
        )
        items = [
            _quick_search_item(row.material, allowed_group_ids, folder_path_map=folder_path_map) for row in recent_rows
        ]
        return JsonResponse({"ok": True, "mode": "recent", "query": "", "items": items})

    mats = None
    if settings.MEILI_ENABLED:
        paged_res = search_materials_page(
            request.user,
            query,
            page=1,
            page_size=8,
            allowed_group_ids=(list(allowed_group_ids) if allowed_group_ids is not None else _UNSET),
            include_snippets=False,
        )
        if paged_res is not None:
            mats = list(paged_res["items"][:8])

    if mats is None:
        matched_roles = match_author_roles_from_query(query)
        mats = list(
            accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
            .select_related("current_version", "folder", "folder__group", "publication", "publication__journal")
            .defer("current_version__extracted_text")
            .prefetch_related(None)
            .filter(
                Q(title__icontains=query)
                | Q(current_version__original_name__icontains=query)
                | Q(tags__icontains=query)
                | Q(description__icontains=query)
                | build_author_filter_q(query)
                | build_journal_filter_q(query)
                | Q(publication__doi__icontains=query)
                | (Q(publication__author_role__in=matched_roles) if matched_roles else Q(pk__in=[]))
            )
            .order_by("-updated_at", "-pk")[:8]
        )
    folder_path_map = build_folder_path_map([mat.folder_id for mat in mats if mat.folder_id])
    items = [_quick_search_item(mat, allowed_group_ids, folder_path_map=folder_path_map) for mat in mats]
    return JsonResponse({"ok": True, "mode": "search", "query": query, "items": items})


def _safe_reverse(viewname: str, *args) -> str:
    try:
        return reverse(viewname, args=args)
    except NoReverseMatch:
        return ""


@login_required
@never_cache
def workbench(request):
    today = timezone.localdate()
    now = timezone.now()
    deadline_cutoff = today + timedelta(days=14)
    pat_cutoff = now + timedelta(days=14)

    allowed_group_ids = visible_group_id_set(request.user)
    base_materials = (
        accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
        .select_related("folder", "folder__group", "current_version", "uploaded_by", "assigned_reviewer", "category")
        .prefetch_related(None)
        .defer("current_version__extracted_text")
    )

    assigned_reviews = list(
        base_materials.filter(
            assigned_reviewer=request.user,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
        ).order_by("due_date", "-updated_at", "-pk")[:12]
    )
    for item in assigned_reviews:
        item.is_overdue = bool(item.due_date and item.due_date < today)

    unassigned_in_review = []
    can_manage_any_group = False
    managed_ids_for_queue = None
    if not is_restricted_security_role(request.user):
        if is_unrestricted_staff(request.user):
            can_manage_any_group = True
            unassigned_in_review = list(
                base_materials.filter(
                    lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
                    assigned_reviewer__isnull=True,
                ).order_by("due_date", "-updated_at", "-pk")[:12]
            )
        else:
            managed_ids = managed_group_id_set(request.user)
            if managed_ids:
                can_manage_any_group = True
                managed_ids_for_queue = managed_ids
                unassigned_in_review = list(
                    base_materials.filter(
                        lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
                        assigned_reviewer__isnull=True,
                    )
                    .filter(
                        Exists(
                            Material.groups.through.objects.filter(
                                material_id=OuterRef("pk"),
                                archivegroup_id__in=managed_ids,
                            )
                        )
                    )
                    .order_by("due_date", "-updated_at", "-pk")[:12]
                )
    for item in unassigned_in_review:
        item.is_overdue = bool(item.due_date and item.due_date < today)
    unassigned_queue_params = {"lifecycle_status": Material.LifecycleStatus.IN_REVIEW, "view": "table"}
    if managed_ids_for_queue and len(managed_ids_for_queue) == 1:
        unassigned_queue_params["group"] = str(next(iter(managed_ids_for_queue)))
    home_base_url = _safe_reverse("home") or "/"
    unassigned_review_queue_url = f"{home_base_url}?{urlencode(unassigned_queue_params)}"

    my_drafts = list(
        base_materials.filter(
            uploaded_by=request.user,
            lifecycle_status=Material.LifecycleStatus.DRAFT,
        ).order_by("-updated_at", "-pk")[:12]
    )

    upcoming_deadlines = list(
        base_materials.filter(
            due_date__isnull=False,
            due_date__lte=deadline_cutoff,
        ).order_by("due_date", "-updated_at", "-pk")[:15]
    )
    for item in upcoming_deadlines:
        item.is_overdue = item.due_date < today
        item.days_remaining = (item.due_date - today).days

    accessible_mat_pks = (
        accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
        .select_related(None)
        .prefetch_related(None)
        .defer(None)
        .values("pk")
    )
    mention_token = f"@{request.user.username}"
    mention_re = re.compile(
        rf"(?<![A-Za-z0-9_@.-])@{re.escape(request.user.username)}(?![A-Za-z0-9_.-])",
        re.IGNORECASE,
    )
    raw_annotations = list(
        MaterialAnnotation.objects.filter(
            is_resolved=False,
            parent__isnull=True,
            material_id__in=accessible_mat_pks,
        )
        .filter(
            Q(material__uploaded_by=request.user)
            | Q(material__assigned_reviewer=request.user)
            | Q(author=request.user)
            | Q(replies__author=request.user)
            | Q(body__icontains=mention_token)
            | Q(replies__body__icontains=mention_token)
        )
        .distinct()
        .select_related("material", "material__folder", "material__folder__group", "author")
        .prefetch_related(
            Prefetch(
                "replies",
                queryset=MaterialAnnotation.objects.select_related("author").order_by("created_at", "pk"),
            )
        )
        .order_by("-updated_at", "-pk")[:24]
    )
    unresolved_annotations = []
    for ann in raw_annotations:
        is_direct = (
            ann.author_id == request.user.pk
            or ann.material.uploaded_by_id == request.user.pk
            or ann.material.assigned_reviewer_id == request.user.pk
            or any(rep.author_id == request.user.pk for rep in ann.replies.all())
        )
        if not is_direct:
            is_mentioned = bool(
                mention_re.search(ann.body or "") or any(mention_re.search(rep.body or "") for rep in ann.replies.all())
            )
            if not is_mentioned:
                continue
        ann.reply_count = len(ann.replies.all())
        hint_target = parse_location_hint(ann.location_hint)
        ann.target_page = hint_target["num"] if (hint_target and hint_target["kind"] == "page") else None
        detail_url = _safe_reverse("material_detail", ann.material_id)
        if ann.target_page and detail_url:
            ann.jump_url = f"{detail_url}?page={ann.target_page}#annotation-{ann.pk}"
        elif detail_url:
            ann.jump_url = f"{detail_url}?ann_filter=unresolved#annotation-{ann.pk}"
        else:
            ann.jump_url = ""
        unresolved_annotations.append(ann)
        if len(unresolved_annotations) >= 12:
            break

    notif_qs = Notification.objects.filter(recipient=request.user, is_read=False).filter(
        Q(material__isnull=True) | Q(material_id__in=accessible_mat_pks)
    )
    if allowed_group_ids is not None:
        if allowed_group_ids:
            notif_qs = notif_qs.filter(Q(group__isnull=True) | Q(group_id__in=allowed_group_ids))
        else:
            notif_qs = notif_qs.filter(group__isnull=True)
    unread_notifications = list(
        notif_qs.select_related("actor", "material", "group").order_by("-created_at", "-pk")[:10]
    )

    expiring_pats = list(
        PersonalAccessToken.objects.filter(
            user=request.user,
            revoked_at__isnull=True,
            expires_at__isnull=False,
            expires_at__gt=now,
            expires_at__lte=pat_cutoff,
        ).order_by("expires_at", "-pk")[:10]
    )
    for tok in expiring_pats:
        tok.days_remaining = max(0, (tok.expires_at - now).days)

    pending_batches = list(
        UploadBatch.objects.filter(created_by=request.user)
        .annotate(
            total_count=Count("items"),
            failed_count=Count(
                "items",
                filter=Q(items__material__current_version__status=MaterialVersion.Status.FAILED)
                | (Q(items__material__isnull=True) & Q(items__status=MaterialVersion.Status.FAILED)),
            ),
            pending_count=Count(
                "items",
                filter=Q(
                    items__material__current_version__status__in=[
                        MaterialVersion.Status.PENDING,
                        MaterialVersion.Status.PROCESSING,
                    ]
                )
                | (
                    Q(items__material__isnull=True)
                    & Q(items__status__in=[MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING])
                ),
            ),
        )
        .filter(Q(failed_count__gt=0) | Q(pending_count__gt=0))
        .order_by("-created_at", "-pk")[:10]
    )

    if allowed_group_ids is not None and not allowed_group_ids:
        recent_access_rows = []
    else:
        recent_access_rows = list(
            RecentMaterialAccess.objects.filter(
                user=request.user,
                material_id__in=accessible_mat_pks,
            )
            .select_related("material", "material__current_version", "material__category")
            .defer("material__current_version__extracted_text")
            .order_by("-accessed_at", "-pk")[:6]
        )
    recent_visits = []
    for entry in recent_access_rows:
        mat = entry.material
        ver = mat.current_version if mat.current_version_id else None
        ext_key = ext_badge_key(mat)
        ext_label = ext_badge_label(mat)
        is_pdf = bool(ver is not None and (ver.extension or "").lower() == ".pdf")
        can_prev = _is_version_previewable(ver)
        resume_page = (
            entry.last_page
            if (entry.last_page and entry.last_version_id and entry.last_version_id == mat.current_version_id)
            else None
        )
        recent_visits.append(
            {
                "material_id": mat.pk,
                "version_id": mat.current_version_id,
                "extension": ext_key,
                "ext_label": ext_label,
                "is_pdf": is_pdf,
                "title": mat.title,
                "visited_at": entry.accessed_at,
                "accessed_at": entry.accessed_at,
                "last_page": entry.last_page,
                "last_scale": entry.last_scale,
                "last_version_id": entry.last_version_id,
                "progress_updated_at": entry.progress_updated_at,
                "resume_page": resume_page,
                "can_preview": can_prev,
                "detail_url": _safe_reverse("material_detail", mat.pk),
                "preview_url": _safe_reverse("preview_material", mat.pk) if can_prev else "",
                "category_name": mat.category.name if mat.category_id else "",
            }
        )

    wb_card_counts = {
        "reviews": len(assigned_reviews),
        "unassigned_reviews": len(unassigned_in_review),
        "drafts": len(my_drafts),
        "deadlines": len(upcoming_deadlines),
        "annotations": len(unresolved_annotations),
        "notifications": len(unread_notifications),
        "tokens": len(expiring_pats),
    }
    wb_empty_cards = []
    if not assigned_reviews:
        wb_empty_cards.append({"key": "reviews", "anchor_id": "wb-reviews", "label": "待审任务", "count": 0})
    if not my_drafts:
        wb_empty_cards.append({"key": "drafts", "anchor_id": "wb-drafts", "label": "个人草稿", "count": 0})
    if not upcoming_deadlines:
        wb_empty_cards.append({"key": "deadlines", "anchor_id": "wb-deadlines", "label": "即将到期", "count": 0})
    if not expiring_pats:
        wb_empty_cards.append({"key": "tokens", "anchor_id": "wb-tokens", "label": "即将过期令牌", "count": 0})

    workbench_is_all_empty = not any(
        (
            assigned_reviews,
            unassigned_in_review,
            my_drafts,
            upcoming_deadlines,
            unresolved_annotations,
            unread_notifications,
            expiring_pats,
            pending_batches,
            recent_visits,
        )
    )

    notifications_url = _safe_reverse("notifications")
    return render(
        request,
        "library/workbench.html",
        {
            "today": today,
            "now": now,
            "workbench_is_all_empty": workbench_is_all_empty,
            "assigned_reviews": assigned_reviews,
            "unassigned_in_review": unassigned_in_review,
            "unassigned_review_queue_url": unassigned_review_queue_url,
            "can_manage_any_group": can_manage_any_group,
            "my_drafts": my_drafts,
            "upcoming_deadlines": upcoming_deadlines,
            "unresolved_annotations": unresolved_annotations,
            "unread_notifications": unread_notifications,
            "expiring_pats": expiring_pats,
            "pending_batches": pending_batches,
            "recent_visits": recent_visits,
            "recent_accesses": recent_visits,
            "recent_materials": recent_visits,
            "continue_reading_items": recent_visits,
            "wb_empty_cards": wb_empty_cards,
            "wb_card_counts": wb_card_counts,
            "notifications_url": notifications_url,
            "workbench_url": _safe_reverse("workbench"),
        },
    )


@login_required
@never_cache
def saved_filters(request):
    is_json = _is_json_request(request)
    if request.method == "POST":
        payload = _request_payload(request)
        if "scope" in payload:
            raw_scope = payload.get("scope")
            if raw_scope == "":
                scope = SavedFilter.Scope.HOME
            else:
                scope = parse_saved_filter_scope(raw_scope, default=None)
        else:
            scope = SavedFilter.Scope.HOME
        if scope is None:
            if is_json:
                return JsonResponse(
                    {"ok": False, "error": "无效的筛选作用域（仅支持 home 或 publications）。"},
                    status=400,
                )
            return HttpResponse(
                "无效的筛选作用域（仅支持 home 或 publications）。",
                status=400,
                content_type="text/plain; charset=utf-8",
            )

        raw_query = payload.get("query_string", "")
        clean_qs, clean_params = sanitize_filter_query(raw_query)
        fallback = reverse("publications") if scope == SavedFilter.Scope.PUBLICATIONS else reverse("home")
        next_url = _safe_redirect_url(request, payload.get("next"), f"{fallback}?{clean_qs}" if clean_qs else fallback)

        if not clean_qs:
            if is_json:
                return JsonResponse({"ok": False, "error": "筛选条件不能为空。"}, status=400)
            messages.error(request, "筛选条件不能为空，请先设置条件后再保存。")
            return redirect(next_url)

        mode = strip_nul(str(payload.get("mode") or "")).strip().lower()
        name = " ".join(strip_nul(str(payload.get("name") or "")).split())[:80]

        if mode == "quick":
            existing_same = (
                SavedFilter.objects.filter(user=request.user, scope=scope, query_string=clean_qs)
                .order_by("-updated_at", "-pk")
                .first()
            )
            if existing_same is not None:
                existing_same.save(update_fields=["updated_at"])
                if is_json:
                    return JsonResponse({"ok": True, "filter": _serialize_saved_filter(existing_same)}, status=200)
                messages.success(request, f"已保存筛选组合“{existing_same.name}”。")
                return redirect(next_url)

            base_name = name or _default_filter_name(clean_params)
            candidate = base_name
            suffix = 2
            while SavedFilter.objects.filter(user=request.user, scope=scope, name=candidate).exists():
                tag = f" ({suffix})"
                candidate = f"{base_name[: 80 - len(tag)]}{tag}"
                suffix += 1
            name = candidate
        else:
            if not name:
                if is_json:
                    return JsonResponse({"ok": False, "error": "请输入筛选组合名称。"}, status=400)
                messages.error(request, "请输入筛选组合名称。")
                return redirect(next_url)
            if SavedFilter.objects.filter(user=request.user, scope=scope, name=name).exists():
                if is_json:
                    return JsonResponse({"ok": False, "error": "已存在同名筛选组合，请使用其他名称。"}, status=400)
                messages.error(request, "已存在同名筛选组合，请使用其他名称。")
                return redirect(next_url)

        try:
            with transaction.atomic():
                sf = SavedFilter.objects.create(
                    user=request.user,
                    scope=scope,
                    name=name,
                    query_string=clean_qs,
                    query_params=clean_params,
                )
        except IntegrityError:
            if is_json:
                return JsonResponse({"ok": False, "error": "已存在同名筛选组合，请使用其他名称。"}, status=400)
            messages.error(request, "已存在同名筛选组合，请使用其他名称。")
            return redirect(next_url)

        if is_json:
            return JsonResponse({"ok": True, "filter": _serialize_saved_filter(sf)}, status=201)
        messages.success(request, f"已保存筛选组合“{sf.name}”。")
        return redirect(next_url)

    qs = SavedFilter.objects.filter(user=request.user)
    raw_scope_filter = request.GET.get("scope")
    if raw_scope_filter is not None and strip_nul(raw_scope_filter).strip():
        scope_filter = parse_saved_filter_scope(raw_scope_filter, default=None)
        if scope_filter is None:
            if is_json:
                return JsonResponse(
                    {"ok": False, "error": "无效的筛选作用域（仅支持 home 或 publications）。"},
                    status=400,
                )
            return HttpResponse(
                "无效的筛选作用域（仅支持 home 或 publications）。",
                status=400,
                content_type="text/plain; charset=utf-8",
            )
        qs = qs.filter(scope=scope_filter)
    filters = list(qs.order_by("-updated_at", "-pk"))
    if is_json:
        return JsonResponse({"ok": True, "filters": [_serialize_saved_filter(sf) for sf in filters]})
    home_url = reverse("home")
    pub_url = reverse("publications")
    for sf in filters:
        sf.target_base_url = pub_url if sf.scope == SavedFilter.Scope.PUBLICATIONS else home_url
        sf.scope_label = sf.get_scope_display()
    return render(request, "library/saved_filters.html", {"saved_filters": filters})


@login_required
@require_POST
def saved_filter_edit(request, filter_id):
    is_json = _is_json_request(request)
    sf = get_object_or_404(SavedFilter, pk=filter_id, user=request.user)
    payload = _request_payload(request)
    next_url = _safe_redirect_url(request, payload.get("next"), reverse("saved_filters"))

    name = " ".join(strip_nul(str(payload.get("name") or "")).split())[:80]
    if not name:
        if is_json:
            return JsonResponse({"ok": False, "error": "筛选组合名称不能为空。"}, status=400)
        messages.error(request, "筛选组合名称不能为空。")
        return redirect(next_url)

    target_scope = sf.scope
    update_fields = ["name", "updated_at"]
    if "scope" in payload and payload.get("scope") not in (None, ""):
        parsed_scope = parse_saved_filter_scope(payload.get("scope"), default=None)
        if parsed_scope is None:
            if is_json:
                return JsonResponse(
                    {"ok": False, "error": "无效的筛选作用域（仅支持 home 或 publications）。"},
                    status=400,
                )
            return HttpResponse(
                "无效的筛选作用域（仅支持 home 或 publications）。",
                status=400,
                content_type="text/plain; charset=utf-8",
            )
        if parsed_scope != sf.scope:
            target_scope = parsed_scope
            sf.scope = parsed_scope
            update_fields.append("scope")

    if "query_string" in payload:
        clean_qs, clean_params = sanitize_filter_query(str(payload.get("query_string") or ""))
        if not clean_qs:
            if is_json:
                return JsonResponse({"ok": False, "error": "筛选条件不能为空。"}, status=400)
            messages.error(request, "筛选条件不能为空。")
            return redirect(next_url)
        sf.query_string = clean_qs
        sf.query_params = clean_params
        update_fields.extend(["query_string", "query_params"])

    try:
        with transaction.atomic():
            if SavedFilter.objects.filter(user=request.user, scope=target_scope, name=name).exclude(pk=sf.pk).exists():
                if is_json:
                    return JsonResponse({"ok": False, "error": "已存在同名筛选组合，请使用其他名称。"}, status=400)
                messages.error(request, "已存在同名筛选组合，请使用其他名称。")
                return redirect(next_url)
            sf.name = name
            sf.save(update_fields=update_fields)
    except IntegrityError:
        if is_json:
            return JsonResponse({"ok": False, "error": "已存在同名筛选组合，请使用其他名称。"}, status=400)
        messages.error(request, "已存在同名筛选组合，请使用其他名称。")
        return redirect(next_url)
    if is_json:
        return JsonResponse({"ok": True, "filter": _serialize_saved_filter(sf)})
    messages.success(request, f"已更新筛选组合“{sf.name}”。")
    return redirect(next_url)


@login_required
@require_POST
def saved_filter_delete(request, filter_id):
    is_json = _is_json_request(request)
    sf = get_object_or_404(SavedFilter, pk=filter_id, user=request.user)
    payload = _request_payload(request)
    next_url = _safe_redirect_url(request, payload.get("next"), reverse("saved_filters"))
    deleted_name = sf.name
    sf.delete()
    if is_json:
        return JsonResponse({"ok": True, "deleted_id": filter_id})
    messages.success(request, f"已删除筛选组合“{deleted_name}”。")
    return redirect(next_url)
