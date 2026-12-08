from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from ..forms import MaterialMetadataForm, VersionNotesForm
from ..models import (
    ArchiveGroup,
    Folder,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialCollection,
    MaterialRelation,
    MaterialVersion,
    RecentMaterialAccess,
    StarredMaterial,
    UploadBatchItem,
)
from ..permissions import (
    accessible_collections,
    accessible_materials,
    accessible_recycle_bin_folders,
    accessible_recycle_bin_materials,
    can_access_recycle_bin,
    can_annotate_material,
    can_edit_material,
    can_lock_object,
    can_manage_collection,
    can_manage_material,
    can_publish_to_group,
    can_purge_recycle_bin,
    can_restore_deleted_material,
    can_write_folder,
    managed_group_id_set,
    requires_public_exposure_confirmation,
)
from ..services.audit import build_audit_diff, get_material_audit_history
from ..services.diff import diff_material_versions
from ..services.folders import build_folder_path_map, visible_folders
from ..services.material_ops import (
    BulkOrganizeConflictError,
    BulkOrganizeError,
    BulkOrganizeNotFoundError,
    can_retry_material_version,
    replace_material_version,
    restore_single_material,
    set_object_lock,
    transition_material_lifecycle,
    upsert_collection_item,
)
from ..services.metadata_schemas import (
    build_extra_metadata_display,
    build_extra_metadata_form_groups,
    extract_extra_metadata_from_post,
)
from ..services.preview import (
    ARCHIVE_PREVIEW_EXTENSIONS,
    TEXT_PREVIEW_EXTENSIONS,
    PreviewRateLimitError,
    _extract_version_text,
    build_detail_preview_context,
    check_preview_rate_limit,
    extract_zip_to_folder,
    get_extracted_text_summary,
)
from ..services.uploads import rollback_blob_cleanup
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..services.validation import strip_nul
from ..templatetags.library_extras import can_preview_version
from ._helpers import (
    _audit,
    _call_audit,
    _call_delete_index_materials,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _call_group_queryset,
    _compat,
    _group_queryset,
    _version_token,
)
from .uploads import _ORIG_SAVE_PUBLICATION, _save_publication


class _ConcurrencyConflict(Exception):
    def __init__(self, latest):
        super().__init__("concurrency_conflict")
        self.latest = latest


def _material_audit_snapshot(mat) -> dict:
    groups = list(mat.groups.order_by("pk").values_list("pk", "name"))
    cols = list(mat.collections.order_by("pk").values_list("pk", "name"))
    pub = getattr(mat, "publication", None)
    snapshot = {
        "title": mat.title,
        "description": mat.description,
        "category_id": mat.category_id,
        "tags": mat.tags,
        "record_type": mat.record_type,
        "document_date": mat.document_date.isoformat() if mat.document_date else None,
        "extra_metadata": dict(mat.extra_metadata or {}),
        "group_ids": [pk for pk, _ in groups],
        "group_names": [name for _, name in groups],
        "collection_ids": [pk for pk, _ in cols],
        "collection_names": [name for _, name in cols],
    }
    if mat.record_type == Material.RecordType.PUBLICATION and pub is not None:
        snapshot["publication"] = {
            "authors": pub.authors,
            "author_role": pub.author_role,
            "corresponding_authors": pub.corresponding_authors,
            "publication_date": pub.publication_date.isoformat() if pub.publication_date else None,
            "publication_year": pub.publication_year,
            "publication_month": pub.publication_month,
            "journal_id": pub.journal_id,
            "journal_name": pub.journal_name,
            "volume": pub.volume,
            "issue": pub.issue,
            "pages": pub.pages,
            "doi": pub.doi,
            "url": pub.url,
        }
    else:
        snapshot["publication"] = None
    return snapshot


def _can_retry_version(user, material, version, *, now=None):
    return can_retry_material_version(user, material, version, now=now)


_ORIG_CAN_RETRY_VERSION = _can_retry_version


def _safe_retry_redirect(request, material_id: int):
    next_url = strip_nul(request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("material_detail", material_id=material_id)


@login_required
@require_POST
def retry_processing(request, material_id, version_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        raise Http404
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            not locked
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(request.user).filter(pk=locked.pk).exists()
            or not can_manage_material(request.user, locked)
        ):
            raise Http404
        version = get_object_or_404(
            MaterialVersion.objects.select_for_update().defer("extracted_text"), pk=version_id, material=locked
        )
        if not _compat("_can_retry_version", _can_retry_version, _ORIG_CAN_RETRY_VERSION, "library.views")(
            request.user, locked, version
        ):
            messages.info(request, "该版本不需要重新处理。")
        else:
            version.status = MaterialVersion.Status.PENDING
            version.error_message = ""
            version.save(update_fields=["status", "error_message", "updated_at"])
            if locked.current_version_id == version.pk:
                UploadBatchItem.objects.filter(material=locked).update(
                    status=MaterialVersion.Status.PENDING,
                    error_message="",
                )
            _call_audit(_audit, request, "material.processing.retry", locked, version=version.version_number)
            transaction.on_commit(lambda vid=version.pk: _call_enqueue_processing(vid))
            messages.success(request, "已重新提交文件处理任务。")
    return _safe_retry_redirect(request, material.pk)


@login_required
def material_processing_status(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user).select_related("current_version"),
        pk=material_id,
    )
    ver = material.current_version
    can_retry = bool(
        ver is not None
        and _compat("_can_retry_version", _can_retry_version, _ORIG_CAN_RETRY_VERSION, "library.views")(
            request.user, material, ver
        )
    )
    can_preview = bool(ver is not None and ver.status != MaterialVersion.Status.FAILED and can_preview_version(ver))
    status_val = material.processing_status
    status_label = ver.get_status_display() if ver is not None else "待处理"
    response = JsonResponse(
        {
            "ok": True,
            "material_id": material.pk,
            "processing_status": status_val,
            "status": status_val,
            "status_label": status_label,
            "version_id": ver.pk if ver is not None else None,
            "version_number": ver.version_number if ver is not None else None,
            "error_message": ver.error_message if ver is not None else "",
            "can_preview": can_preview,
            "can_retry": can_retry,
            "is_terminal": bool(
                ver is not None and ver.status in {MaterialVersion.Status.READY, MaterialVersion.Status.FAILED}
            ),
            "detail_url": reverse("material_detail", args=[material.pk]),
            "preview_url": reverse("preview_material", args=[material.pk]) if can_preview else "",
            "retry_url": reverse("retry_processing", args=[material.pk, ver.pk])
            if can_retry and ver is not None
            else "",
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response


def _build_material_detail_context(
    request,
    material,
    *,
    replace_conflict: bool = False,
    lifecycle_conflict: bool = False,
    expected_updated_at: str | None = None,
) -> dict:
    is_admin = bool(request.user.is_staff or request.user.is_superuser)
    managed_ids = None if is_admin else (managed_group_id_set(request.user) or set())
    active_gids = {g.pk for g in material.groups.all() if g.is_active}
    can_manage = can_manage_material(request.user, material, managed_group_ids=managed_ids)
    can_edit = True if is_admin else can_edit_material(request.user, material, managed_group_ids=managed_ids)
    can_lock_material = True if is_admin else bool(active_gids and active_gids.issubset(managed_ids))
    can_annotate = True if is_admin else can_annotate_material(request.user, material)
    can_archive = bool(is_admin or (active_gids and active_gids.issubset(managed_ids)))
    now = timezone.now()
    versions = list(material.versions.select_related("created_by").defer("extracted_text").all())
    versions_by_pk = {v.pk: v for v in versions}
    for version in versions:
        version.can_preview = can_preview_version(version)
        version.can_retry = _compat("_can_retry_version", _can_retry_version, _ORIG_CAN_RETRY_VERSION, "library.views")(
            request.user, material, version, now=now
        )

    star_agg = StarredMaterial.objects.filter(material=material).aggregate(
        total=Count("pk"),
        mine=Count("pk", filter=Q(user=request.user)),
    )
    star_count = int(star_agg["total"] or 0)
    is_starred = bool(star_agg["mine"])

    ann_version_raw = strip_nul(request.GET.get("ann_version") or "").strip()
    ann_version_filter = _parse_ascii_int(ann_version_raw, min_value=1, max_value=10000) if ann_version_raw else None
    annotations_qs = (
        material.annotations.select_related("author", "edited_by", "resolved_by", "version", "parent")
        .defer("version__extracted_text")
        .order_by("created_at", "pk")
    )
    if ann_version_filter is not None:
        annotations_qs = annotations_qs.filter(version_number=ann_version_filter)
    annotations = list(annotations_qs)
    root_annotations = []
    root_ids = set()
    replies_by_parent: dict[int, list] = {}
    for ann in annotations:
        ann.can_modify = bool(can_annotate and (is_admin or ann.author_id == request.user.id))
        ann.can_resolve = bool(can_annotate and (is_admin or ann.author_id == request.user.id or can_edit))
        ann.reply_list = []
        if ann.parent_id is None:
            root_annotations.append(ann)
            root_ids.add(ann.pk)
        else:
            replies_by_parent.setdefault(ann.parent_id, []).append(ann)
    for root in root_annotations:
        root.reply_list = replies_by_parent.get(root.pk, [])
    for parent_id, reply_items in replies_by_parent.items():
        if parent_id not in root_ids:
            root_annotations.extend(reply_items)

    v1_id = _parse_ascii_int(request.GET.get("v1"), min_value=1) if request.GET.get("v1") else None
    v2_id = _parse_ascii_int(request.GET.get("v2"), min_value=1) if request.GET.get("v2") else None
    version_diff = None
    diff_v1_id = v1_id
    diff_v2_id = v2_id
    if v1_id is not None and v2_id is not None and v1_id in versions_by_pk and v2_id in versions_by_pk:
        version_diff = diff_material_versions(material, versions_by_pk[v1_id], versions_by_pk[v2_id])
    elif len(versions) >= 2:
        diff_v1_id = diff_v1_id or versions[1].pk
        diff_v2_id = diff_v2_id or versions[0].pk

    accessible_qs = accessible_materials(request.user)
    raw_relation_pairs = MaterialRelation.relation_pairs_for(material, accessible_qs)
    relation_pairs = []
    related_ids = set()
    for rel, target in raw_relation_pairs:
        related_ids.add(target.pk)
        can_delete_rel = (
            request.user.is_staff or request.user.is_superuser or rel.created_by_id == request.user.id or can_manage
        )
        relation_pairs.append({"relation": rel, "target": target, "can_delete": can_delete_rel})

    rel_q = strip_nul(request.GET.get("rel_q") or "").strip()[:120]
    is_js_client = request.COOKIES.get("teaminfo_has_js") == "1"
    if is_js_client and not rel_q:
        relation_candidates = []
    else:
        candidates_qs = accessible_qs.exclude(pk=material.pk)
        if related_ids:
            candidates_qs = candidates_qs.exclude(pk__in=related_ids)
        if rel_q:
            candidates_qs = candidates_qs.filter(
                Q(title__icontains=rel_q)
                | Q(current_version__original_name__icontains=rel_q)
                | Q(tags__icontains=rel_q)
            )
        relation_candidates = list(
            candidates_qs.select_related(None)
            .select_related("current_version")
            .prefetch_related(None)
            .only("id", "title", "current_version__extension")
            .order_by("-updated_at", "-pk")[:30]
        )

    view_mode = "text" if strip_nul(request.GET.get("view", "")).strip().lower() == "text" else "original"
    current_version = material.current_version
    can_preview = can_preview_version(current_version)
    if current_version is not None:
        versions_by_pk = {v.pk: v for v in versions}
        matched_version = versions_by_pk.get(current_version.pk)
        current_version.can_preview = can_preview
        if matched_version is not None:
            current_version.can_retry = matched_version.can_retry
        else:
            current_version.can_retry = _compat(
                "_can_retry_version", _can_retry_version, _ORIG_CAN_RETRY_VERSION, "library.views"
            )(request.user, material, current_version, now=now)
    preview_ctx = {
        "active_preview_mode": view_mode,
        "preview_kind": "unavailable",
        "preview_payload": {},
        "preview_content_url": reverse("preview_content", args=[material.pk]) if current_version else "",
        "extracted_text": "",
        "extracted_text_length": 0,
        "extracted_truncated": False,
        "has_extracted_text": False,
    }
    if current_version and current_version.original_file:
        ext = (current_version.extension or "").lower()
        rate_limited = False
        if (
            can_preview
            and material.processing_status != "failed"
            and ext in (TEXT_PREVIEW_EXTENSIONS | ARCHIVE_PREVIEW_EXTENSIONS)
        ):
            try:
                check_preview_rate_limit(request.user.pk)
            except PreviewRateLimitError:
                rate_limited = True
        if rate_limited:
            if view_mode == "text":
                stored_text, truncated = _extract_version_text(current_version, ext)
                preview_ctx.update(
                    {
                        "preview_kind": "rate_limited",
                        "preview_payload": {"error": "预览请求过于频繁，请稍后再试。"},
                        "extracted_text": stored_text,
                        "extracted_text_length": len(stored_text),
                        "extracted_truncated": truncated,
                        "has_extracted_text": bool(stored_text.strip()),
                    }
                )
            else:
                text_len, has_text = get_extracted_text_summary(current_version)
                preview_ctx.update(
                    {
                        "preview_kind": "rate_limited",
                        "preview_payload": {"error": "预览请求过于频繁，请稍后再试。"},
                        "extracted_text": "",
                        "extracted_text_length": text_len,
                        "extracted_truncated": text_len >= 1_000_000,
                        "has_extracted_text": has_text,
                    }
                )
        elif can_preview and material.processing_status != "failed":
            preview_ctx = build_detail_preview_context(
                current_version,
                view_mode=view_mode,
                preview_url=reverse("preview_content", args=[material.pk]),
            )
        elif material.processing_status == "failed":
            text_len, has_text = get_extracted_text_summary(current_version)
            preview_ctx.update(
                {
                    "extracted_text": "",
                    "extracted_text_length": text_len,
                    "extracted_truncated": text_len >= 1_000_000,
                    "has_extracted_text": has_text,
                }
            )
        else:
            stored_text = strip_nul(current_version.extracted_text or "")
            preview_ctx.update(
                {
                    "extracted_text": stored_text,
                    "extracted_text_length": len(stored_text),
                    "extracted_truncated": len(stored_text) >= 1_000_000,
                    "has_extracted_text": bool(stored_text.strip()),
                }
            )

    folder_ids_for_paths = [
        fid for fid in [material.folder_id, *(item["target"].folder_id for item in relation_pairs)] if fid is not None
    ]
    folder_path_map = build_folder_path_map(folder_ids_for_paths) if folder_ids_for_paths else {}

    has_any_group_subq = MaterialCollection.groups.through.objects.filter(materialcollection_id=OuterRef("pk"))
    if is_admin:
        group_col_q = (
            Exists(has_any_group_subq.filter(archivegroup_id__in=active_gids)) if active_gids else Q(pk__in=[])
        )
    else:
        group_col_q = (
            Exists(has_any_group_subq.filter(archivegroup_id__in=active_gids))
            & Exists(has_any_group_subq.filter(archivegroup_id__in=managed_ids))
            if (active_gids and managed_ids)
            else Q(pk__in=[])
        )
    personal_col_q = ~Exists(has_any_group_subq) & Q(created_by=request.user)
    manageable_reading_lists = list(
        MaterialCollection.objects.filter(is_active=True)
        .filter(personal_col_q | group_col_q)
        .annotate(_has_groups=Exists(has_any_group_subq))
        .order_by("name", "pk")
    )
    for col in manageable_reading_lists:
        col.is_personal = not col._has_groups
    current_collection_ids = {c.pk for c in material.collections.all()}

    zip_extract_groups = []
    zip_extract_folders = []
    if preview_ctx.get("preview_kind") == "zip":
        zip_extract_groups = [g for g in material.groups.all() if g.is_active and can_publish_to_group(request.user, g)]
        if zip_extract_groups:
            zip_extract_folders = [
                f
                for f in visible_folders(request.user).filter(group__in=zip_extract_groups)
                if can_write_folder(request.user, f)
            ]

    return {
        "material": material,
        "versions": versions,
        "preview_version": current_version,
        "can_manage": can_manage,
        "can_edit": can_edit,
        "can_lock_material": can_lock_material,
        "can_annotate": can_annotate,
        "can_archive": can_archive,
        "lifecycle_choices": Material.LifecycleStatus.choices,
        "can_preview": can_preview,
        "is_starred": is_starred,
        "star_count": star_count,
        "annotations": annotations,
        "root_annotations": root_annotations,
        "ann_version_filter": ann_version_filter,
        "version_diff": version_diff,
        "diff_v1_id": diff_v1_id,
        "diff_v2_id": diff_v2_id,
        "manageable_reading_lists": manageable_reading_lists,
        "current_collection_ids": current_collection_ids,
        "zip_extract_groups": zip_extract_groups,
        "zip_extract_folders": zip_extract_folders,
        "relation_pairs": relation_pairs,
        "relation_candidates": relation_candidates,
        "rel_q": rel_q,
        "relation_types": MaterialRelation.RelationType.choices,
        "extra_metadata_rows": build_extra_metadata_display(material),
        "folder_path_map": folder_path_map,
        "audit_history": get_material_audit_history(material) if (can_manage or can_edit) else [],
        "version_notes_form": VersionNotesForm(),
        "download_url": reverse("download_material", args=[material.pk]) if current_version else "",
        "expected_updated_at": (
            expected_updated_at if expected_updated_at is not None else _version_token(material.updated_at)
        ),
        "replace_conflict": replace_conflict,
        "lifecycle_conflict": lifecycle_conflict,
        **preview_ctx,
    }


@login_required
@never_cache
def material_detail(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related("folder", "folder__group", "folder__parent", "category", "publication", "publication__journal")
        .prefetch_related("collections"),
        pk=material_id,
    )
    RecentMaterialAccess.record(request.user, material)
    return render(request, "library/detail.html", _build_material_detail_context(request, material))


@login_required
def edit_material(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user).select_related("folder", "publication", "publication__journal"),
        pk=material_id,
    )
    if not can_edit_material(request.user, material):
        if material.is_locked or (material.folder_id and material.folder and material.folder.is_locked):
            messages.error(request, "该资料或所在目录已锁定，仅项目负责人或管理员可编辑。")
        else:
            messages.error(request, "只有上传者、分组编辑者或管理员可以编辑该资料。")
        return redirect("material_detail", material_id=material.pk)
    include_groups = True
    allowed_groups = (
        ArchiveGroup.objects.filter(is_active=True)
        if request.user.is_staff or request.user.is_superuser
        else _call_group_queryset(_group_queryset, request.user)
    )
    allowed_collections = accessible_collections(request.user).filter(groups__in=allowed_groups).distinct()
    current_journal_id = getattr(getattr(material, "publication", None), "journal_id", None)
    form = MaterialMetadataForm(
        request.POST or None,
        group_queryset=allowed_groups,
        collection_queryset=allowed_collections,
        include_groups=include_groups,
        category_id=material.category_id,
        journal_id=current_journal_id,
        initial={
            "title": material.title,
            "description": material.description,
            "category": material.category_id,
            "tags": material.tags,
            "groups": material.groups.filter(pk__in=allowed_groups),
            "collections": material.collections.filter(pk__in=allowed_collections),
            "record_type": material.record_type,
            "document_date": material.document_date,
            "bibtex_raw": getattr(getattr(material, "publication", None), "bibtex_raw", ""),
            "authors": getattr(getattr(material, "publication", None), "authors", ""),
            "author_role": getattr(getattr(material, "publication", None), "author_role", ""),
            "corresponding_authors": getattr(getattr(material, "publication", None), "corresponding_authors", ""),
            "publication_date": getattr(getattr(material, "publication", None), "publication_date", None),
            "publication_year": getattr(getattr(material, "publication", None), "publication_year", None),
            "publication_month": getattr(getattr(material, "publication", None), "publication_month", None),
            "journal": current_journal_id,
            "journal_name": getattr(getattr(material, "publication", None), "displayed_journal", ""),
            "volume": getattr(getattr(material, "publication", None), "volume", ""),
            "issue": getattr(getattr(material, "publication", None), "issue", ""),
            "pages": getattr(getattr(material, "publication", None), "pages", ""),
            "doi": getattr(getattr(material, "publication", None), "doi", ""),
            "url": getattr(getattr(material, "publication", None), "url", ""),
        },
    )
    expected_updated_at = (
        request.POST.get("expected_updated_at", "").strip() if request.method == "POST" else ""
    ) or _version_token(material.updated_at)
    concurrency_conflict = False
    latest_material = None
    public_confirm_required = False
    public_group_names = []
    extra_metadata_values = dict(material.extra_metadata or {})
    extra_metadata_errors = {}
    if request.method == "POST":
        form.is_valid()
        submitted_rt = (request.POST.get("record_type") or material.record_type).strip()
        extra_metadata_values, extra_metadata_errors = extract_extra_metadata_from_post(
            request.POST, record_type=submitted_rt, existing=material.extra_metadata
        )
        for err_msg in extra_metadata_errors.values():
            form.add_error(None, err_msg)
    if request.method == "POST" and form.is_valid() and not extra_metadata_errors:
        try:
            with transaction.atomic():
                post_group_ids = {group.pk for group in form.cleaned_data["groups"]}
                group_ids_to_lock = sorted(
                    post_group_ids
                    | ({material.folder.group_id} if material.folder_id else set())
                    | set(material.groups.values_list("pk", flat=True))
                )
                if group_ids_to_lock:
                    list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))
                if material.folder_id:
                    Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
                locked = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder", "publication")
                    .prefetch_related("groups", "collections")
                    .filter(pk=material.pk, deleted_at__isnull=True)
                    .first()
                )
                if (
                    not locked
                    or (locked.folder_id and locked.folder.deleted_at is not None)
                    or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                    or not can_edit_material(request.user, locked)
                ):
                    raise Http404
                submitted_token = request.POST.get("expected_updated_at", "").strip()
                if (
                    submitted_token
                    and request.POST.get("force_overwrite") != "1"
                    and submitted_token != _version_token(locked.updated_at)
                ):
                    raise _ConcurrencyConflict(locked)
                existing_groups = list(locked.groups.all())
                allowed_group_id_set = {g.pk for g in allowed_groups}
                preserved_groups = [g for g in existing_groups if g.pk not in allowed_group_id_set]
                preserved_collections = list(locked.collections.exclude(pk__in=allowed_collections))
                selected_groups = list(form.cleaned_data["groups"]) + preserved_groups
                selected_collections = list(form.cleaned_data["collections"]) + preserved_collections
                selected_group_ids = {group.pk for group in selected_groups}
                existing_group_ids = {g.pk for g in existing_groups}
                if not (request.user.is_staff or request.user.is_superuser):
                    if any(
                        g.pk not in existing_group_ids and not can_publish_to_group(request.user, g)
                        for g in selected_groups
                    ):
                        form.add_error("groups", "包含无权限添加的项目分组。")
                        raise ValidationError("groups")
                selected_collection_ids = [collection.pk for collection in selected_collections]
                if selected_collection_ids:
                    group_linked_collection_ids = set(
                        MaterialCollection.groups.through.objects.filter(
                            materialcollection_id__in=selected_collection_ids,
                        ).values_list("materialcollection_id", flat=True)
                    )
                    valid_group_collection_ids = (
                        set(
                            MaterialCollection.groups.through.objects.filter(
                                materialcollection_id__in=group_linked_collection_ids,
                                archivegroup_id__in=selected_group_ids,
                            ).values_list("materialcollection_id", flat=True)
                        )
                        if group_linked_collection_ids
                        else set()
                    )
                    invalid_collection = any(
                        cid in group_linked_collection_ids and cid not in valid_group_collection_ids
                        for cid in selected_collection_ids
                    )
                else:
                    invalid_collection = False
                if not selected_groups:
                    form.add_error("groups", "资料至少需要归属一个分组。")
                    raise ValidationError("groups")
                if locked.folder_id and locked.folder.group_id not in selected_group_ids:
                    form.add_error("groups", "所属目录的项目授权不可在此移除；请使用跨项目移动调整归档与授权。")
                    raise ValidationError("groups")
                if invalid_collection:
                    form.add_error("collections", "所选专题合集不属于资料的任一授权分组。")
                    raise ValidationError("collections")
                if (
                    requires_public_exposure_confirmation(existing_groups, selected_groups)
                    and request.POST.get("confirm_public") != "yes"
                ):
                    public_confirm_required = True
                    public_group_names = [group.name for group in selected_groups if group.is_public]
                    form.add_error(
                        None,
                        "该资料将从私有状态加入公共资料组并向全站成员公开，请勾选下方确认框后再保存。",
                    )
                    raise ValidationError("confirm_public")

                before_material_map = _material_audit_snapshot(locked)
                locked.title = form.cleaned_data["title"]
                locked.description = form.cleaned_data["description"]
                locked.category = form.cleaned_data["category"]
                locked.tags = form.cleaned_data["tags"]
                locked.record_type = form.cleaned_data["record_type"]
                locked.document_date = (
                    form.cleaned_data["document_date"]
                    if locked.record_type != Material.RecordType.PUBLICATION
                    else None
                )
                locked.extra_metadata = extra_metadata_values
                locked.save(
                    update_fields=[
                        "title",
                        "description",
                        "category",
                        "tags",
                        "record_type",
                        "document_date",
                        "extra_metadata",
                        "updated_at",
                    ]
                )
                locked.groups.set(selected_groups)
                locked.collections.set(selected_collections)
                if locked.record_type == Material.RecordType.PUBLICATION:
                    _compat(
                        "_save_publication",
                        _save_publication,
                        _ORIG_SAVE_PUBLICATION,
                        "library.views",
                        "library.views.uploads",
                    )(locked, form.cleaned_data)
                locked_for_audit = (
                    Material.objects.select_related("publication")
                    .prefetch_related("groups", "collections")
                    .get(pk=locked.pk)
                )
                after_material_map = _material_audit_snapshot(locked_for_audit)
                _call_audit(
                    _audit,
                    request,
                    "material.update",
                    locked,
                    title=locked.title[:120],
                    **build_audit_diff(before_material_map, after_material_map),
                )
                vids = [locked.current_version_id] if locked.current_version_id else []
                transaction.on_commit(
                    lambda mid=locked.pk, version_ids=vids: _call_enqueue_index_materials(
                        [mid], version_ids=version_ids
                    )
                )
            messages.success(request, "资料信息已更新。")
            return redirect("material_detail", material_id=material.pk)
        except _ConcurrencyConflict as exc:
            concurrency_conflict = True
            latest_material = exc.latest
            expected_updated_at = _version_token(exc.latest.updated_at)
        except ValidationError:
            pass
    journals_qs = (
        Journal.objects.filter(Q(is_active=True) | Q(pk=current_journal_id))
        if current_journal_id
        else Journal.objects.filter(is_active=True)
    )
    active_record_type = (
        request.POST.get("record_type", material.record_type) if request.method == "POST" else material.record_type
    )
    return render(
        request,
        "library/edit.html",
        {
            "form": form,
            "material": material,
            "include_groups": include_groups,
            "journals": journals_qs,
            "expected_updated_at": expected_updated_at,
            "concurrency_conflict": concurrency_conflict,
            "latest_material": latest_material,
            "public_confirm_required": public_confirm_required,
            "public_group_names": public_group_names,
            "extra_metadata_form": build_extra_metadata_form_groups(
                active_record_type, extra_metadata_values, extra_metadata_errors
            ),
        },
        status=409 if concurrency_conflict else 200,
    )


@login_required
@require_POST
def replace_material(request, material_id):
    material = get_object_or_404(accessible_materials(request.user).select_related("folder"), pk=material_id)
    if not can_edit_material(request.user, material):
        if material.is_locked or (material.folder_id and material.folder and material.folder.is_locked):
            messages.error(request, "该资料或所在目录已锁定，仅项目负责人或管理员可替换文件。")
        else:
            messages.error(request, "只有上传者、分组编辑者或管理员可以替换文件。")
        return redirect("material_detail", material_id=material.pk)
    uploaded = request.FILES.get("file")
    notes_form = VersionNotesForm(request.POST)
    if not uploaded:
        messages.error(request, "请选择要替换的新文件。")
    elif uploaded.size > settings.MAX_UPLOAD_SIZE:
        messages.error(request, "单个文件不能超过 100 MB。")
    elif not notes_form.is_valid():
        first_err = next((errs[0] for errs in notes_form.errors.values() if errs), "版本标签或说明无效。")
        messages.error(request, first_err)
    else:
        try:
            with rollback_blob_cleanup(), transaction.atomic():
                if material.folder_id:
                    Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
                locked = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder")
                    .filter(pk=material.pk, deleted_at__isnull=True)
                    .first()
                )
                if (
                    not locked
                    or (locked.folder_id and locked.folder.deleted_at is not None)
                    or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                    or not can_edit_material(request.user, locked)
                ):
                    raise Http404
                submitted_token = request.POST.get("expected_updated_at", "").strip()
                if (
                    submitted_token
                    and request.POST.get("force_overwrite") != "1"
                    and submitted_token != _version_token(locked.updated_at)
                ):
                    raise _ConcurrencyConflict(locked)
                version = replace_material_version(
                    locked,
                    uploaded_file=uploaded,
                    user=request.user,
                    change_note=notes_form.cleaned_data.get("change_note", ""),
                    version_label=notes_form.cleaned_data.get("version_label", ""),
                )
                audit_extra = {"version": version.version_number}
                if version.version_label:
                    audit_extra["version_label"] = version.version_label
                if version.change_note:
                    audit_extra["change_note"] = version.change_note
                _call_audit(_audit, request, "material.replace", locked, **audit_extra)
                transaction.on_commit(lambda version_id=version.pk: _call_enqueue_processing(version_id))
            messages.success(request, "已接收新版本，旧版本仍保留。")
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
        except _ConcurrencyConflict as exc:
            latest_material = get_object_or_404(
                accessible_materials(request.user)
                .select_related(
                    "folder", "folder__group", "folder__parent", "category", "publication", "publication__journal"
                )
                .prefetch_related("collections"),
                pk=exc.latest.pk,
            )
            return render(
                request,
                "library/detail.html",
                _build_material_detail_context(
                    request,
                    latest_material,
                    replace_conflict=True,
                    expected_updated_at=_version_token(latest_material.updated_at),
                ),
                status=409,
            )
    return redirect("material_detail", material_id=material.pk)


@login_required
@require_POST
def delete_material(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    if not can_manage_material(request.user, material):
        messages.error(request, "只有上传者或管理员可以移入回收站。")
        return redirect("home")
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .prefetch_related("groups")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            not locked
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(request.user).filter(pk=locked.pk).exists()
        ):
            raise Http404
        if not can_manage_material(request.user, locked):
            messages.error(request, "只有上传者或管理员可以移入回收站。")
            return redirect("home")
        group_ids = sorted(g.pk for g in locked.groups.all())
        locked.deleted_at = timezone.now()
        locked.deleted_by = request.user
        locked.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
        _call_audit(
            _audit,
            request,
            "material.delete",
            locked,
            title=locked.title[:120],
            folder_id=locked.folder_id,
            group_ids=group_ids,
            before={"deleted_at": None},
            after={"deleted_at": locked.deleted_at.isoformat()},
        )
        vids = [locked.current_version_id] if locked.current_version_id else []
        transaction.on_commit(
            lambda mid=locked.pk, version_ids=vids: _call_enqueue_index_materials([mid], version_ids=version_ids)
        )
    request.session["undo_deleted_material"] = {"id": locked.pk, "title": locked.title[:120]}
    messages.success(request, "资料已移入回收站，管理员可随时恢复。")
    return redirect("home")


def _cleanup_previews(preview_names):
    """Reclaim UUID-scoped preview PDFs that are no longer referenced by any version.

    Content-addressed StoredFile blobs (`objects/<sha[:2]>/<sha>`) are intentionally retained
    across online purges to eliminate concurrent upload-vs-purge TOCTOU data loss and ProtectedError
    races; unreferenced blobs can be reclaimed safely via an offline maintenance pass.
    """
    for preview_name in dict.fromkeys(name for name in preview_names if name):
        try:
            from django.core.files.storage import default_storage

            if not MaterialVersion.objects.filter(preview_file=preview_name).exists():
                default_storage.delete(preview_name)
        except Exception:
            pass


@login_required
@never_cache
def recycle_bin(request):
    if not can_access_recycle_bin(request.user):
        raise Http404
    is_admin = request.user.is_staff or request.user.is_superuser
    managed_ids = set() if is_admin else managed_group_id_set(request.user)
    can_purge = can_purge_recycle_bin(request.user)
    has_manageable_folders = is_admin or bool(managed_ids)
    active_type = strip_nul(request.GET.get("type", "all")).strip().lower()
    if active_type not in {"all", "materials", "folders"}:
        active_type = "all"
    if not has_manageable_folders and active_type == "folders":
        active_type = "materials"
    query = strip_nul(request.GET.get("q", "")).strip()[:120]

    materials_qs = (
        accessible_recycle_bin_materials(request.user, managed_group_ids=managed_ids)
        .select_related("deleted_by", "folder", "folder__group")
        .order_by("-deleted_at", "-pk")
    )
    all_folders = (
        list(
            accessible_recycle_bin_folders(request.user, managed_group_ids=managed_ids)
            .select_related("group", "parent")
            .order_by("-deleted_at", "-pk")
        )
        if has_manageable_folders
        else []
    )
    root_folders = [
        folder
        for folder in all_folders
        if not folder.parent or folder.deletion_batch is None or folder.parent.deletion_batch != folder.deletion_batch
    ]

    all_material_count = materials_qs.count()
    all_folder_count = len(root_folders)

    if query:
        materials_qs = materials_qs.filter(
            Q(title__icontains=query)
            | Q(current_version__original_name__icontains=query)
            | Q(folder__group__name__icontains=query)
        )
        query_cf = query.casefold()
        root_folders = [
            folder
            for folder in root_folders
            if query_cf in folder.name.casefold() or query_cf in folder.group.name.casefold()
        ]

    filtered_material_count = materials_qs.count()
    filtered_folder_count = len(root_folders)
    extra_folders_count = 0
    show_folders_section = False

    if active_type == "folders":
        page_obj = Paginator(root_folders, 50).get_page(request.GET.get("page"))
        folders = list(page_obj.object_list)
        materials = []
        show_folders_section = True
    elif active_type == "materials":
        page_obj = Paginator(materials_qs, 50).get_page(request.GET.get("page"))
        materials = list(page_obj.object_list)
        folders = []
    else:
        mat_paginator = Paginator(materials_qs, 50)
        if mat_paginator.count == 0 and root_folders:
            page_obj = Paginator(root_folders, 50).get_page(request.GET.get("page"))
            folders = list(page_obj.object_list)
            materials = []
            show_folders_section = True
        else:
            page_obj = mat_paginator.get_page(request.GET.get("page"))
            materials = list(page_obj.object_list)
            show_folders_section = page_obj.number == 1
            folders = root_folders[:50] if show_folders_section else []
            extra_folders_count = max(0, len(root_folders) - 50) if show_folders_section else 0

    filter_pairs = []
    if active_type != "all":
        filter_pairs.append(("type", active_type))
    if query:
        filter_pairs.append(("q", query))
    filter_query = urlencode(filter_pairs)

    return render(
        request,
        "library/recycle_bin.html",
        {
            "materials": materials,
            "folders": folders,
            "active_type": active_type,
            "query": query,
            "all_material_count": all_material_count,
            "all_folder_count": all_folder_count,
            "filtered_material_count": filtered_material_count,
            "filtered_folder_count": filtered_folder_count,
            "page_obj": page_obj,
            "filter_query": filter_query,
            "extra_folders_count": extra_folders_count,
            "show_folders_section": show_folders_section and has_manageable_folders,
            "has_manageable_folders": has_manageable_folders,
            "can_purge": can_purge,
        },
    )


@login_required
@require_POST
def recycle_bin_batch(request):
    if not can_access_recycle_bin(request.user):
        raise Http404
    is_admin = request.user.is_staff or request.user.is_superuser
    managed_ids = set() if is_admin else managed_group_id_set(request.user)
    operation = strip_nul(request.POST.get("operation", "")).strip()
    if operation == "restore_materials":
        raw_ids = request.POST.getlist("materials")
        parsed_ids = [_parse_ascii_int(value) for value in raw_ids]
        if not raw_ids or len(raw_ids) > 200 or any(value is None for value in parsed_ids):
            messages.error(request, "请选择 1–200 份待恢复资料。")
            return redirect("recycle_bin")
        restored = 0
        skipped_folder = 0
        material_ids = []
        version_ids = []
        unique_ids = sorted(set(parsed_ids))
        candidate_meta = list(
            Material.objects.filter(pk__in=unique_ids, deleted_at__isnull=False).values_list(
                "folder_id", "folder__group_id"
            )
        )
        folder_ids_to_lock = sorted({fid for fid, _ in candidate_meta if fid is not None})
        group_ids_to_lock = sorted(
            {gid for _, gid in candidate_meta if gid is not None}
            | set(ArchiveGroup.objects.filter(materials__in=unique_ids).values_list("pk", flat=True))
        )
        with transaction.atomic():
            if group_ids_to_lock:
                list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))
            locked_folders = (
                {f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk")}
                if folder_ids_to_lock
                else {}
            )
            locked_items = list(
                Material.objects.select_for_update(of=("self",))
                .select_related("folder")
                .prefetch_related("groups")
                .filter(pk__in=unique_ids, deleted_at__isnull=False)
                .order_by("pk")
            )
            if not is_admin:
                visible_ids = set(
                    accessible_recycle_bin_materials(request.user, managed_group_ids=managed_ids)
                    .filter(pk__in=unique_ids)
                    .values_list("pk", flat=True)
                )
                if len(locked_items) != len(unique_ids) or len(visible_ids) != len(unique_ids):
                    raise Http404
                for item in locked_items:
                    if not can_restore_deleted_material(request.user, item, managed_group_ids=managed_ids):
                        raise Http404
            for item in locked_items:
                locked_folder = locked_folders.get(item.folder_id) if item.folder_id else None
                if locked_folder is None and item.folder_id:
                    locked_folder = item.folder
                if locked_folder and locked_folder.deleted_at is not None:
                    skipped_folder += 1
                    continue
                before_deleted_at = item.deleted_at.isoformat() if item.deleted_at else None
                group_ids = sorted(g.pk for g in item.groups.all())
                item.deleted_at = None
                item.deleted_by = None
                item.folder_deletion_batch = None
                item.save(update_fields=["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"])
                _call_audit(
                    _audit,
                    request,
                    "material.restore",
                    item,
                    batch=True,
                    title=item.title[:120],
                    folder_id=item.folder_id,
                    group_ids=group_ids,
                    before={"deleted_at": before_deleted_at},
                    after={"deleted_at": None},
                )
                material_ids.append(item.pk)
                if item.current_version_id:
                    version_ids.append(item.current_version_id)
                restored += 1
            if material_ids:
                transaction.on_commit(
                    lambda mids=material_ids, vids=version_ids: _call_enqueue_index_materials(mids, version_ids=vids)
                )
        if restored and skipped_folder:
            messages.warning(request, f"已恢复 {restored} 份资料；另有 {skipped_folder} 份因所属目录仍在回收站未恢复。")
        elif restored:
            messages.success(request, f"已批量恢复 {restored} 份资料。")
        else:
            messages.error(request, "所选资料所属文件夹仍在回收站，请先恢复对应文件夹。")
        return redirect("recycle_bin")

    if operation == "purge_materials":
        if not can_purge_recycle_bin(request.user):
            raise Http404
        if request.POST.get("confirmed") != "yes":
            messages.error(request, "请先二次确认彻底清理操作。")
            return redirect("recycle_bin")
        raw_ids = request.POST.getlist("materials")
        parsed_ids = [_parse_ascii_int(value) for value in raw_ids]
        if not raw_ids or len(raw_ids) > 200 or any(value is None for value in parsed_ids):
            messages.error(request, "请选择 1–200 份待清理资料。")
            return redirect("recycle_bin")
        preview_names = []
        purged_material_ids = []
        purged = 0
        with transaction.atomic():
            locked_items = list(
                Material.objects.select_for_update()
                .filter(pk__in=sorted(set(parsed_ids)), deleted_at__isnull=False)
                .order_by("pk")
            )
            for item in locked_items:
                versions = list(item.versions.only("id", "preview_file"))
                preview_names.extend(v.preview_file.name for v in versions if v.preview_file)
                item_pk, item_title = item.pk, item.title
                purged_material_ids.append(item_pk)
                item.current_version = None
                item.save(update_fields=["current_version"])
                item.delete()
                _call_audit(_audit, request, "material.purge", None, material_id=item_pk, title=item_title[:120])
                purged += 1
            if preview_names:
                transaction.on_commit(lambda previews=list(preview_names): _cleanup_previews(previews))
            if purged_material_ids:
                transaction.on_commit(lambda ids=list(purged_material_ids): _call_delete_index_materials(ids))
        messages.success(request, f"已彻底清理 {purged} 份回收站资料。")
        return redirect("recycle_bin")

    if operation == "purge_folder":
        if not can_purge_recycle_bin(request.user):
            raise Http404
        if request.POST.get("confirmed") != "yes":
            messages.error(request, "请先二次确认彻底清理文件夹操作。")
            return redirect("recycle_bin")
        folder_pk = _parse_ascii_int(request.POST.get("folder_id", ""))
        if folder_pk is None:
            raise Http404
        root_preview = get_object_or_404(Folder, pk=folder_pk, deleted_at__isnull=False)
        preview_names = []
        with transaction.atomic():
            ArchiveGroup.objects.select_for_update().filter(pk=root_preview.group_id).first()
            candidate_folder_ids = (
                list(
                    Folder.objects.filter(
                        deletion_batch=root_preview.deletion_batch,
                        deleted_at__isnull=False,
                    ).values_list("pk", flat=True)
                )
                if root_preview.deletion_batch
                else [folder_pk]
            )
            if folder_pk not in candidate_folder_ids:
                candidate_folder_ids.append(folder_pk)
            locked_folders = list(
                Folder.objects.select_for_update()
                .filter(pk__in=sorted(set(candidate_folder_ids)), deleted_at__isnull=False)
                .order_by("pk")
            )
            locked_map = {f.pk: f for f in locked_folders}
            root = locked_map.get(folder_pk)
            if root is None:
                raise Http404
            if (
                root.parent_id
                and root.parent
                and root.deletion_batch is not None
                and root.parent.deletion_batch == root.deletion_batch
            ):
                messages.error(request, "请从该批次最上层文件夹执行清理。")
                return redirect("recycle_bin")
            folder_ids = [f.pk for f in locked_folders]
            if Folder.objects.filter(parent_id__in=folder_ids).exclude(pk__in=folder_ids).exists():
                messages.error(request, "该目录下仍存在独立删除或未清理的子目录，请先清理或恢复子目录后再执行此操作。")
                return redirect("recycle_bin")
            if Material.objects.filter(folder_id__in=folder_ids, deleted_at__isnull=True).exists():
                messages.error(request, "该目录下仍有未删除资料，无法彻底清理。")
                return redirect("recycle_bin")
            deleted_mats = list(
                Material.objects.select_for_update()
                .filter(folder_id__in=folder_ids, deleted_at__isnull=False)
                .order_by("pk")
            )
            purged_material_ids = [mat.pk for mat in deleted_mats]
            for mat in deleted_mats:
                versions = list(mat.versions.only("id", "preview_file"))
                preview_names.extend(v.preview_file.name for v in versions if v.preview_file)
                mat.current_version = None
                mat.save(update_fields=["current_version"])
                mat.delete()
            # Delete folders bottom-up by breaking parent links first (PROTECT safe)
            Folder.objects.filter(pk__in=folder_ids).update(parent=None)
            Folder.objects.filter(pk__in=folder_ids).delete()
            _call_audit(
                _audit,
                request,
                "folder.purge",
                None,
                folder_id=folder_pk,
                folder_count=len(folder_ids),
                material_count=len(deleted_mats),
            )
            if preview_names:
                transaction.on_commit(lambda previews=list(preview_names): _cleanup_previews(previews))
            if purged_material_ids:
                transaction.on_commit(lambda ids=list(purged_material_ids): _call_delete_index_materials(ids))
        messages.success(request, f"已彻底清理目录及关联资料（{len(folder_ids)} 个目录，{len(deleted_mats)} 份资料）。")
        return redirect("recycle_bin")

    messages.error(request, "无效的回收站批量操作。")
    return redirect("recycle_bin")


@login_required
@require_POST
def restore_material(request, material_id):
    managed_ids = managed_group_id_set(request.user)
    material = get_object_or_404(
        accessible_recycle_bin_materials(request.user, managed_group_ids=managed_ids), pk=material_id
    )
    if not can_restore_deleted_material(request.user, material, managed_group_ids=managed_ids):
        raise Http404
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .prefetch_related("groups")
            .filter(pk=material.pk, deleted_at__isnull=False)
            .first()
        )
        if not locked or not accessible_materials(request.user, include_deleted=True).filter(pk=locked.pk).exists():
            raise Http404
        if not can_restore_deleted_material(request.user, locked, managed_group_ids=managed_ids):
            raise Http404
        if locked.folder and locked.folder.deleted_at:
            messages.error(request, "请先从回收站恢复所属文件夹。")
            return redirect("recycle_bin" if can_access_recycle_bin(request.user) else "home")
        group_ids = sorted(g.pk for g in locked.groups.all())
        before_deleted_at, _, _ = restore_single_material(locked, clear_folder_batch=False)
        _call_audit(
            _audit,
            request,
            "material.restore",
            locked,
            title=locked.title[:120],
            folder_id=locked.folder_id,
            group_ids=group_ids,
            before={"deleted_at": before_deleted_at},
            after={"deleted_at": None},
        )
        vids = [locked.current_version_id] if locked.current_version_id else []
        transaction.on_commit(
            lambda mid=locked.pk, version_ids=vids: _call_enqueue_index_materials([mid], version_ids=version_ids)
        )
    messages.success(request, "资料已恢复。")
    return redirect("recycle_bin" if can_access_recycle_bin(request.user) else "home")


def _is_json_request(request):
    return request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in (
        request.headers.get("Accept", "")
    )


@login_required
@require_POST
def material_annotation_create(request, material_id):
    material = get_object_or_404(accessible_materials(request.user), pk=material_id)
    is_json = _is_json_request(request)
    if not can_annotate_material(request.user, material):
        if is_json:
            return JsonResponse({"ok": False, "error": "当前账户无权对该资料添加批注。"}, status=403)
        raise PermissionDenied("当前账户无权对该资料添加批注。")

    body = strip_nul(request.POST.get("body") or "").strip()[:5000]
    if not body:
        if is_json:
            return JsonResponse({"ok": False, "error": "批注内容不能为空。"}, status=400)
        messages.error(request, "批注内容不能为空。")
        return redirect(f"{reverse('material_detail', args=[material.pk])}#annotations-section")

    parent = None
    raw_parent_id = (request.POST.get("parent_id") or "").strip()
    if raw_parent_id:
        parent_pk = _parse_ascii_int(raw_parent_id, min_value=1)
        if parent_pk is None:
            raise Http404
        parent = get_object_or_404(MaterialAnnotation.objects.filter(material=material), pk=parent_pk)
        if parent.parent_id is not None:
            if is_json:
                return JsonResponse({"ok": False, "error": "仅支持一级回复，无法嵌套回复。"}, status=400)
            messages.error(request, "仅支持一级回复，无法对已有回复再次嵌套回复。")
            return redirect(f"{reverse('material_detail', args=[material.pk])}#annotations-section")

    location_hint = strip_nul(request.POST.get("location_hint") or "").strip()[:120]

    raw_version_id = (request.POST.get("version_id") or "").strip()
    if raw_version_id:
        version_id = _parse_ascii_int(raw_version_id)
        if version_id is None:
            raise Http404
        version = get_object_or_404(material.versions.defer("extracted_text"), pk=version_id)
    elif parent is not None and parent.version_id:
        version = parent.version
    else:
        version = material.current_version
    version_number = version.version_number if version else (parent.version_number if parent is not None else 1)

    annotation = MaterialAnnotation(
        material=material,
        version=version,
        version_number=version_number,
        author=request.user,
        parent=parent,
        location_hint=location_hint,
        body=body,
    )
    annotation.full_clean()
    annotation.save()
    _call_audit(
        _audit,
        request,
        "material.annotation.create",
        material,
        annotation_id=annotation.pk,
        version_number=annotation.version_number,
        parent_id=annotation.parent_id,
        location_hint=annotation.location_hint,
    )
    if is_json:
        return JsonResponse(
            {
                "ok": True,
                "annotation": {
                    "id": annotation.pk,
                    "version_id": annotation.version_id,
                    "version_number": annotation.version_number,
                    "parent_id": annotation.parent_id,
                    "location_hint": annotation.location_hint,
                    "is_resolved": annotation.is_resolved,
                    "body": annotation.body,
                },
            },
            status=201,
        )
    messages.success(request, "已添加回复。" if parent else "已添加版本批注。")
    return redirect(f"{reverse('material_detail', args=[material.pk])}#annotations-section")


@login_required
@require_POST
def material_annotation_edit(request, annotation_id):
    annotation = get_object_or_404(
        MaterialAnnotation.objects.select_related("material", "version").defer("version__extracted_text"),
        pk=annotation_id,
    )
    if not accessible_materials(request.user).filter(pk=annotation.material_id).exists():
        raise Http404
    is_json = _is_json_request(request)
    if not can_annotate_material(request.user, annotation.material) or not (
        request.user.is_staff or request.user.is_superuser or annotation.author_id == request.user.id
    ):
        if is_json:
            return JsonResponse({"ok": False, "error": "只有批注作者或管理员可以编辑该批注。"}, status=403)
        raise PermissionDenied("只有批注作者或管理员可以编辑该批注。")

    body = strip_nul(request.POST.get("body") or "").strip()[:5000]
    if not body:
        if is_json:
            return JsonResponse({"ok": False, "error": "批注内容不能为空。"}, status=400)
        messages.error(request, "批注内容不能为空。")
        return redirect(f"{reverse('material_detail', args=[annotation.material_id])}#annotations-section")

    raw_version_id = (request.POST.get("version_id") or "").strip()
    if raw_version_id:
        version_id = _parse_ascii_int(raw_version_id)
        if version_id is None:
            raise Http404
        version = get_object_or_404(annotation.material.versions.defer("extracted_text"), pk=version_id)
        annotation.version = version
        annotation.version_number = version.version_number

    if "location_hint" in request.POST:
        annotation.location_hint = strip_nul(request.POST.get("location_hint") or "").strip()[:120]

    annotation.body = body
    annotation.edited_by = request.user
    annotation.full_clean()
    annotation.save()
    _call_audit(
        _audit,
        request,
        "material.annotation.edit",
        annotation.material,
        annotation_id=annotation.pk,
        version_number=annotation.version_number,
        location_hint=annotation.location_hint,
    )
    if is_json:
        return JsonResponse(
            {
                "ok": True,
                "annotation": {
                    "id": annotation.pk,
                    "version_id": annotation.version_id,
                    "version_number": annotation.version_number,
                    "parent_id": annotation.parent_id,
                    "location_hint": annotation.location_hint,
                    "is_resolved": annotation.is_resolved,
                    "body": annotation.body,
                },
            }
        )
    messages.success(request, "批注已更新。")
    return redirect(f"{reverse('material_detail', args=[annotation.material_id])}#annotations-section")


@login_required
@require_POST
def material_annotation_resolve(request, annotation_id):
    annotation = get_object_or_404(
        MaterialAnnotation.objects.select_related("material", "material__folder"),
        pk=annotation_id,
    )
    if not accessible_materials(request.user).filter(pk=annotation.material_id).exists():
        raise Http404
    is_json = _is_json_request(request)
    is_admin = bool(request.user.is_staff or request.user.is_superuser)
    can_resolve = can_annotate_material(request.user, annotation.material) and (
        is_admin or annotation.author_id == request.user.id or can_edit_material(request.user, annotation.material)
    )
    if not can_resolve:
        if is_json:
            return JsonResponse({"ok": False, "error": "无权切换该批注的解决状态。"}, status=403)
        raise PermissionDenied("无权切换该批注的解决状态。")

    if "is_resolved" in request.POST:
        target_resolved = request.POST.get("is_resolved") in {"1", "true", "on", "yes"}
    else:
        target_resolved = not annotation.is_resolved

    annotation.is_resolved = target_resolved
    if target_resolved:
        annotation.resolved_by = request.user
        annotation.resolved_at = timezone.now()
    else:
        annotation.resolved_by = None
        annotation.resolved_at = None
    annotation.save(update_fields=["is_resolved", "resolved_by", "resolved_at", "updated_at"])
    _call_audit(
        _audit,
        request,
        "material.annotation.resolve",
        annotation.material,
        annotation_id=annotation.pk,
        is_resolved=annotation.is_resolved,
    )
    if is_json:
        return JsonResponse(
            {
                "ok": True,
                "annotation_id": annotation.pk,
                "is_resolved": annotation.is_resolved,
                "resolved_at": annotation.resolved_at.isoformat() if annotation.resolved_at else None,
            }
        )
    messages.success(request, "批注已标记为已解决。" if annotation.is_resolved else "批注已重新打开。")
    return redirect(f"{reverse('material_detail', args=[annotation.material_id])}#annotations-section")


@login_required
@require_POST
def material_annotation_delete(request, annotation_id):
    annotation = get_object_or_404(
        MaterialAnnotation.objects.select_related("material", "version").defer("version__extracted_text"),
        pk=annotation_id,
    )
    if not accessible_materials(request.user).filter(pk=annotation.material_id).exists():
        raise Http404
    is_json = _is_json_request(request)
    if not can_annotate_material(request.user, annotation.material) or not (
        request.user.is_staff or request.user.is_superuser or annotation.author_id == request.user.id
    ):
        if is_json:
            return JsonResponse({"ok": False, "error": "只有批注作者或管理员可以删除该批注。"}, status=403)
        raise PermissionDenied("只有批注作者或管理员可以删除该批注。")

    ann_pk = annotation.pk
    ver_num = annotation.version_number
    material = annotation.material
    annotation.delete()
    _call_audit(
        _audit,
        request,
        "material.annotation.delete",
        material,
        annotation_id=ann_pk,
        version_number=ver_num,
    )
    if is_json:
        return JsonResponse({"ok": True, "deleted_id": ann_pk})
    messages.success(request, "批注已删除。")
    return redirect(f"{reverse('material_detail', args=[material.pk])}#annotations-section")


@login_required
@never_cache
def material_relation_search(request, material_id):
    accessible_qs = accessible_materials(request.user)
    material = get_object_or_404(accessible_qs.prefetch_related(None), pk=material_id)
    q = strip_nul(request.GET.get("q") or "").strip()[:120]
    if not (_is_json_request(request) or request.GET.get("format") == "json"):
        base_url = reverse("material_detail", args=[material.pk])
        return redirect(
            f"{base_url}?{urlencode({'rel_q': q})}#relations-section" if q else f"{base_url}#relations-section"
        )

    existing_ids = MaterialRelation.related_materials_for(material, accessible_qs).values("pk")
    candidates = (
        accessible_qs.exclude(pk=material.pk)
        .exclude(pk__in=existing_ids)
        .select_related(None)
        .select_related("current_version")
        .prefetch_related(None)
        .only("id", "title", "record_type", "current_version__extension", "current_version__original_name")
    )
    if q:
        candidates = candidates.filter(
            Q(title__icontains=q) | Q(current_version__original_name__icontains=q) | Q(tags__icontains=q)
        )
    results = [
        {
            "id": item.pk,
            "title": item.title,
            "record_type": item.get_record_type_display(),
            "extension": item.extension,
            "original_name": item.original_name,
        }
        for item in candidates.order_by("-updated_at", "-pk")[:20]
    ]
    return JsonResponse({"ok": True, "results": results})


@login_required
@require_POST
def material_relation_add(request, material_id):
    accessible_qs = accessible_materials(request.user)
    material = get_object_or_404(accessible_qs.prefetch_related(None), pk=material_id)
    is_json = _is_json_request(request)
    target_id = _parse_ascii_int(request.POST.get("target_material_id", ""))
    if target_id is None:
        if is_json:
            return JsonResponse({"ok": False, "error": "请选择有效的关联资料。"}, status=400)
        messages.error(request, "请选择有效的关联资料。")
        return redirect(f"{reverse('material_detail', args=[material.pk])}#relations-section")

    target = get_object_or_404(accessible_qs, pk=target_id)
    relation_type = strip_nul(request.POST.get("relation_type") or MaterialRelation.RelationType.RELATED).strip()
    if relation_type not in MaterialRelation.RelationType.values:
        relation_type = MaterialRelation.RelationType.RELATED

    try:
        relation, created = MaterialRelation.link(
            material,
            target,
            relation_type=relation_type,
            created_by=request.user,
        )
    except ValidationError as exc:
        err = "；".join(exc.messages)
        if is_json:
            return JsonResponse({"ok": False, "error": err}, status=400)
        messages.error(request, err)
        return redirect(f"{reverse('material_detail', args=[material.pk])}#relations-section")

    if created:
        _call_audit(
            _audit,
            request,
            "material.relation.create",
            material,
            relation_id=relation.pk,
            target_id=target.pk,
            relation_type=relation.relation_type,
        )
    if is_json:
        return JsonResponse(
            {
                "ok": True,
                "created": created,
                "relation": {
                    "id": relation.pk,
                    "relation_type": relation.relation_type,
                    "relation_label": relation.get_relation_type_display(),
                    "target_id": target.pk,
                    "target_title": target.title,
                    "target_url": reverse("material_detail", args=[target.pk]),
                    "target_extension": target.extension,
                },
            },
            status=201 if created else 200,
        )
    if created:
        messages.success(request, f"已建立与“{target.title}”的关联。")
    else:
        messages.info(request, f"与“{target.title}”的关联已存在。")
    return redirect(f"{reverse('material_detail', args=[material.pk])}#relations-section")


@login_required
@require_POST
def material_relation_delete(request, material_id, relation_id):
    accessible_qs = accessible_materials(request.user)
    material = get_object_or_404(accessible_qs.prefetch_related(None), pk=material_id)
    relation = get_object_or_404(MaterialRelation.objects.for_material(material), pk=relation_id)
    other_id = relation.to_material_id if relation.from_material_id == material.pk else relation.from_material_id
    if not accessible_qs.filter(pk=other_id).exists():
        raise Http404

    is_json = _is_json_request(request)
    if not (
        request.user.is_staff
        or request.user.is_superuser
        or relation.created_by_id == request.user.id
        or can_manage_material(request.user, material)
    ):
        if is_json:
            return JsonResponse({"ok": False, "error": "无权移除此资料关联。"}, status=403)
        raise PermissionDenied("无权移除此资料关联。")

    rel_pk = relation.pk
    relation.delete()
    _call_audit(
        _audit,
        request,
        "material.relation.delete",
        material,
        relation_id=rel_pk,
        target_id=other_id,
    )
    if is_json:
        return JsonResponse({"ok": True, "deleted_id": rel_pk})
    messages.success(request, "已移除资料关联。")
    return redirect(f"{reverse('material_detail', args=[material.pk])}#relations-section")


@login_required
@require_POST
def material_lock_toggle(request, material_id):
    material = get_object_or_404(accessible_materials(request.user).select_related("folder"), pk=material_id)
    if not can_lock_object(request.user, material):
        raise Http404
    target_locked = request.POST.get("is_locked") in {"1", "true", "on", "yes"}
    try:
        updated = set_object_lock(request.user, material, is_locked=target_locked)
        messages.success(request, "资料已锁定（仅管理员/负责人可修改）。" if updated.is_locked else "资料已解锁。")
    except BulkOrganizeError as exc:
        messages.error(request, str(exc))
    return redirect("material_detail", material_id=material.pk)


@login_required
@require_POST
def material_lifecycle_transition(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related("folder", "folder__group", "folder__parent", "category", "publication", "publication__journal")
        .prefetch_related("collections", "groups"),
        pk=material_id,
    )
    new_status = (request.POST.get("lifecycle_status") or "").strip()
    force_overwrite = request.POST.get("force_overwrite") == "1"
    expected_token = None if force_overwrite else ((request.POST.get("expected_updated_at") or "").strip() or None)
    try:
        updated = transition_material_lifecycle(
            request.user,
            material,
            new_status,
            expected_updated_at=expected_token,
            enqueue_index_fn=_call_enqueue_index_materials,
        )
        from . import search as search_views

        search_views.bump_facet_catalog_version()
        messages.success(request, f"资料生命周期状态已更新为「{updated.get_lifecycle_status_display()}」。")
        return redirect("material_detail", material_id=material.pk)
    except BulkOrganizeConflictError:
        latest_material = get_object_or_404(
            accessible_materials(request.user)
            .select_related(
                "folder", "folder__group", "folder__parent", "category", "publication", "publication__journal"
            )
            .prefetch_related("collections", "groups"),
            pk=material.pk,
        )
        return render(
            request,
            "library/detail.html",
            _build_material_detail_context(
                request,
                latest_material,
                lifecycle_conflict=True,
                expected_updated_at=_version_token(latest_material.updated_at),
            ),
            status=409,
        )
    except BulkOrganizeNotFoundError as exc:
        raise Http404 from exc
    except BulkOrganizeError as exc:
        messages.error(request, str(exc))
        return redirect("material_detail", material_id=material.pk)


@login_required
@require_POST
def extract_material_zip(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related("folder", "folder__group", "current_version", "category")
        .prefetch_related("groups"),
        pk=material_id,
    )
    version = material.current_version
    if not version or not version.original_file or (version.extension or "").lower() != ".zip":
        raise Http404

    folder_raw = (request.POST.get("target_folder_id") or "").strip()
    target_folder = None
    target_group = None
    if folder_raw:
        folder_pk = _parse_ascii_int(folder_raw, min_value=1)
        if folder_pk is None:
            raise Http404
        target_folder = get_object_or_404(visible_folders(request.user), pk=folder_pk)
        target_group = target_folder.group
    else:
        group_raw = (request.POST.get("target_group_id") or "").strip()
        if group_raw:
            group_pk = _parse_ascii_int(group_raw, min_value=1)
            if group_pk is None:
                raise Http404
            target_group = get_object_or_404(_group_queryset(request.user), pk=group_pk)
        elif material.folder_id and material.folder:
            target_folder = material.folder
            target_group = material.folder.group
        else:
            target_group = next((g for g in material.groups.all() if g.is_active), None)

    if target_group is None:
        messages.error(request, "请选择可写入的目标项目/课题组。")
        return redirect("material_detail", material_id=material.pk)

    try:
        result = extract_zip_to_folder(
            request.user,
            version.original_file,
            group=target_group,
            target_folder=target_folder,
            tags=material.tags,
            category=material.category,
            record_type=material.record_type,
            enqueue_index_fn=_call_enqueue_index_materials,
        )
        for vid in result["version_ids"]:
            _call_enqueue_processing(vid)
        from . import search as search_views

        search_views.bump_facet_catalog_version()
        messages.success(
            request,
            f"已解压归档文件并导入 {result['file_count']} 份资料（新建 {len(result['created_folders'])} 个目录）。",
        )
        if target_folder:
            return redirect("folder_browse", group_id=target_group.pk, folder_id=target_folder.pk)
        if result["created_folders"]:
            return redirect("folder_browse", group_id=target_group.pk, folder_id=result["created_folders"][0].pk)
        return redirect("group_browse", group_id=target_group.pk)
    except (ValidationError, PermissionDenied, ValueError, OSError) as exc:
        err_msg = "；".join(exc.messages) if isinstance(exc, ValidationError) else (str(exc) or "ZIP 压缩包解压失败。")
        messages.error(request, err_msg)
        return redirect("material_detail", material_id=material.pk)


@login_required
@require_POST
def material_add_to_collection(request, material_id):
    material = get_object_or_404(
        accessible_materials(request.user).prefetch_related("groups"),
        pk=material_id,
    )
    collection_id = _parse_ascii_int(request.POST.get("collection_id"), min_value=1)
    if collection_id is None:
        messages.error(request, "请选择有效的专题合集或阅读清单。")
        return redirect("material_detail", material_id=material.pk)

    collection = get_object_or_404(
        accessible_collections(request.user).prefetch_related("groups"),
        pk=collection_id,
    )
    if not can_manage_collection(request.user, collection):
        raise Http404

    col_gids = {g.pk for g in collection.groups.all()}
    mat_gids = {g.pk for g in material.groups.all()}
    if col_gids and not (col_gids & mat_gids):
        messages.error(request, "该资料不属于此专题合集关联的项目组，无法加入。")
        return redirect("material_detail", material_id=material.pk)

    raw_pos = (request.POST.get("position") or "").strip()
    pos = None
    if raw_pos:
        pos = _parse_ascii_int(raw_pos, min_value=0)
        if pos is None:
            messages.error(request, "排序序号须为非负整数。")
            return redirect("material_detail", material_id=material.pk)
    note = strip_nul(request.POST.get("curator_note") or "").strip()[:1000]
    try:
        with transaction.atomic():
            item = upsert_collection_item(
                collection,
                material,
                added_by=request.user,
                position=pos,
                curator_note=note if note or "curator_note" in request.POST else None,
            )
            _call_audit(
                _audit,
                request,
                "collection.item.upsert",
                collection,
                collection_name=collection.name,
                material_id=material.pk,
                position=item.position,
            )
        messages.success(request, f"已将资料加入「{collection.name}」。")
    except BulkOrganizeError as exc:
        messages.error(request, str(exc))
    return redirect("material_detail", material_id=material.pk)
