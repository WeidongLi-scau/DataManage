from datetime import UTC

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import connection, transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.http import Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache

from library.services.agenda_navigation import agenda_origin
from library.services.dashboard_navigation import dashboard_back
from library.services.project_files import files_back
from library.services.result_navigation import clean_filters, result_back
from library.services.review_queue import advance, navigation, review_detail

from ...forms import VersionNotesForm
from ...models import (
    Folder,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialRelation,
    MaterialTextChunk,
    MaterialVersion,
    RecentMaterialAccess,
    StarredMaterial,
)
from ...permissions import (
    RESTRICTED_SECURITY_ROLES,
    _material_is_locked,
    accessible_materials,
    can_annotate_material,
    can_manage_material,
    can_modify_material_content,
    can_publish_to_group,
    is_restricted_security_role,
    is_unrestricted_staff,
    locked_folder_tree_id_set,
    managed_group_id_set,
)
from ...services.archives import CONVERTIBLE_TO_ZIP_FORMATS, detect_archive_format, is_supported_archive
from ...services.audit import get_material_audit_history
from ...services.bibliography import extract_publication_arxiv_id, find_citation_candidates
from ...services.diff import diff_material_versions
from ...services.folders import build_folder_path_map, folder_choices, visible_folders
from ...services.graph import build_material_relation_graph
from ...services.material_ops import is_reextractable_version
from ...services.metadata_extract import (
    enrich_material_from_external,
    enrich_metadata_from_external,
    merge_suggested_metadata,
    normalize_arxiv_id,
    normalize_doi_value,
)
from ...services.metadata_schemas import build_extra_metadata_display
from ...services.preview import (
    ARCHIVE_PREVIEW_EXTENSIONS,
    TEXT_PREVIEW_EXTENSIONS,
    PreviewRateLimitError,
    _extract_version_text,
    build_detail_preview_context,
    check_preview_rate_limit,
    extract_version_mermaid_blocks,
    get_extracted_text_summary,
)
from ...services.search import find_similar_materials
from ...services.search.passages import get_version_matched_pages
from ...services.shares import is_material_share_blocked
from ...services.uploads import format_size_limit
from ...services.validation import parse_ascii_int as _parse_ascii_int
from ...services.validation import strip_nul
from ...templatetags.library_extras import can_preview_version
from .._helpers import _audit, _call_audit, _call_enqueue_index_materials, _version_token
from ..reading_progress import get_reading_progress_preview_attrs
from ._helpers import (
    _ORIG_BUILD_GRAPH,
    _ORIG_FIND_SIMILAR,
    _ORIG_RECENT_RECORD,
    _UNSET,
    _build_1hop_relation_graph_from_pairs,
    _build_security_warning,
    _build_suggested_metadata_card,
    _call_can_retry_version,
    _fast_detail_similar_materials,
    _is_json_request,
    _pkg_attr,
    _safe_reverse,
)


def _build_material_detail_context(
    request,
    material,
    *,
    replace_conflict: bool = False,
    lifecycle_conflict: bool = False,
    quick_edit_conflict: bool = False,
    quick_edit_error: str = "",
    review_conflict: bool = False,
    review_error: str = "",
    adopt_metadata_conflict: bool = False,
    adopt_duplicate_matches: list[dict] | None = None,
    convert_zip_conflict: bool = False,
    expected_updated_at: str | None = None,
    recent_entry=_UNSET,
) -> dict:
    is_admin = is_unrestricted_staff(request.user)
    is_restricted = is_restricted_security_role(request.user)
    managed_ids = None if is_admin else (managed_group_id_set(request.user) or set())
    active_gids = {g.pk for g in material.groups.all() if g.is_active}
    can_manage = can_manage_material(request.user, material, managed_group_ids=managed_ids)
    can_edit = True if is_admin else can_modify_material_content(request.user, material, managed_group_ids=managed_ids)
    can_lock_material = (
        True if is_admin else (not is_restricted and bool(active_gids and active_gids.issubset(managed_ids)))
    )
    can_annotate = True if is_admin else can_annotate_material(request.user, material)
    can_archive = bool(is_admin or (not is_restricted and active_gids and active_gids.issubset(managed_ids)))
    now = timezone.now()
    call_can_retry_fn = _pkg_attr("_call_can_retry_version", _call_can_retry_version)
    versions = list(
        material.versions.select_related("created_by")
        .defer("extracted_text")
        .annotate(
            has_page_chunks=Exists(
                MaterialTextChunk.objects.filter(version_id=OuterRef("pk"), page_number__isnull=False)
            )
        )
        .all()
    )
    versions_by_pk = {v.pk: v for v in versions}
    for version in versions:
        version.can_preview = can_preview_version(version)
        version.can_retry = call_can_retry_fn(request.user, material, version, now=now)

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

    unresolved_annotation_count = sum(1 for item in root_annotations if not item.is_resolved)
    ann_filter = "unresolved" if strip_nul(request.GET.get("ann_filter") or "").strip().lower() == "unresolved" else ""
    if ann_filter == "unresolved":
        root_annotations = [item for item in root_annotations if not item.is_resolved]

    v1_id = _parse_ascii_int(request.GET.get("v1"), min_value=1) if request.GET.get("v1") else None
    v2_id = _parse_ascii_int(request.GET.get("v2"), min_value=1) if request.GET.get("v2") else None
    version_diff = None
    diff_v1_id = v1_id
    diff_v2_id = v2_id
    diff_fn = _pkg_attr("diff_material_versions", diff_material_versions)
    if v1_id is not None and v2_id is not None and v1_id in versions_by_pk and v2_id in versions_by_pk:
        version_diff = diff_fn(material, versions_by_pk[v1_id], versions_by_pk[v2_id])
    elif len(versions) >= 2:
        diff_v1_id = diff_v1_id or versions[1].pk
        diff_v2_id = diff_v2_id or versions[0].pk

    accessible_qs = accessible_materials(request.user)
    raw_relation_pairs = MaterialRelation.relation_pairs_for(material, accessible_qs)
    relation_pairs = []
    related_ids = set()
    for rel, target in raw_relation_pairs:
        related_ids.add(target.pk)
        can_delete_rel = is_admin or (not is_restricted and (rel.created_by_id == request.user.id or can_manage))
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
            current_version.can_retry = call_can_retry_fn(request.user, material, current_version, now=now)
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
    sheet_index = _parse_ascii_int(request.GET.get("sheet"), min_value=0, max_value=100) or 0
    table_page = _parse_ascii_int(request.GET.get("tpage"), min_value=1, max_value=1000) or 1
    tiff_page = _parse_ascii_int(request.GET.get("tiff_page"), min_value=1, max_value=1000) or 1
    diagram_frame_url = _safe_reverse(
        "material_preview_diagram_frame",
        material.pk,
        fallback=f"/materials/{material.pk}/preview/diagram-frame/",
    )
    check_rate_fn = _pkg_attr("check_preview_rate_limit", check_preview_rate_limit)
    build_preview_fn = _pkg_attr("build_detail_preview_context", build_detail_preview_context)
    if current_version and current_version.original_file:
        ext = (current_version.extension or "").lower()
        rate_limited = False
        if (
            can_preview
            and material.processing_status != "failed"
            and (ext in (TEXT_PREVIEW_EXTENSIONS | ARCHIVE_PREVIEW_EXTENSIONS) or is_supported_archive(current_version))
        ):
            try:
                check_rate_fn(request.user.pk)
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
            preview_ctx = build_preview_fn(
                current_version,
                view_mode=view_mode,
                preview_url=reverse("preview_content", args=[material.pk]),
                sheet_index=sheet_index,
                table_page=table_page,
                tiff_page=tiff_page,
                diagram_frame_url=diagram_frame_url,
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

    detail_query = strip_nul(request.GET.get("q") or "").strip()[:200]
    initial_pdf_page = _parse_ascii_int(request.GET.get("page"), min_value=1, max_value=10000)
    pdf_page_matches = []
    if (
        detail_query
        and current_version is not None
        and preview_ctx.get("preview_kind") == "pdf"
        and material.processing_status != "failed"
    ):
        get_matches_fn = _pkg_attr("get_version_matched_pages", get_version_matched_pages)
        pdf_page_matches = get_matches_fn(current_version.pk, detail_query)

    folder_path_map = {}
    quick_edit_categories = (
        list(MaterialCategory.objects.filter(is_active=True).order_by("name", "pk")) if can_edit else []
    )
    if can_manage:
        if material.folder_id and material.folder and material.folder.group_id in active_gids and not relation_pairs:
            group_folders = folder_choices(request.user, material.folder.group, group_verified=True)
            folder_path_map = {f.pk: f"{material.folder.group.name} / {f.display_path}" for f in group_folders}
            tree_locked_ids = locked_folder_tree_id_set(group_folders)
            move_folder_targets = [
                f
                for f in group_folders
                if f.pk != material.folder_id
                and (is_admin or (managed_ids is not None and f.group_id in managed_ids) or f.pk not in tree_locked_ids)
            ]
        elif is_admin:
            all_active_folders = list(Folder.objects.filter(deleted_at__isnull=True).select_related("group"))
            by_id_all = {f.pk: f for f in all_active_folders}
            for f in all_active_folders:
                names, seen, cur = [], set(), f
                while cur and cur.pk not in seen:
                    seen.add(cur.pk)
                    names.append(cur.name)
                    cur = by_id_all.get(cur.parent_id)
                f.display_path = " / ".join(reversed(names))
                folder_path_map[f.pk] = f"{f.group.name} / {f.display_path}"
            all_target_folders = sorted(all_active_folders, key=lambda f: (f.group_id, f.display_path.casefold()))
            move_folder_targets = [f for f in all_target_folders if f.pk != material.folder_id]
        else:
            all_target_folders = folder_choices(request.user)
            folder_path_map = {f.pk: f"{f.group.name} / {f.display_path}" for f in all_target_folders}
            tree_locked_ids = locked_folder_tree_id_set(all_target_folders)
            move_folder_targets = [
                f
                for f in all_target_folders
                if f.pk != material.folder_id
                and ((managed_ids is not None and f.group_id in managed_ids) or f.pk not in tree_locked_ids)
            ]
    else:
        move_folder_targets = []

    find_similar_fn = _pkg_attr("find_similar_materials", find_similar_materials)
    orig_find_similar = _pkg_attr("_ORIG_FIND_SIMILAR", _ORIG_FIND_SIMILAR)
    if find_similar_fn is orig_find_similar:
        similar_materials = _fast_detail_similar_materials(material, accessible_qs, limit=5)
    else:
        similar_materials = find_similar_fn(material, request.user, limit=5)

    for sm in similar_materials:
        sm_folder = sm.folder if sm.folder_id else None
        if sm_folder is not None and sm_folder.pk not in folder_path_map and sm_folder.parent_id is None:
            folder_path_map[sm_folder.pk] = f"{sm_folder.group.name} / {sm_folder.name}"

    missing_folder_ids = [
        fid
        for fid in [
            material.folder_id,
            *(item["target"].folder_id for item in relation_pairs),
            *(sm.folder_id for sm in similar_materials),
        ]
        if fid is not None and fid not in folder_path_map
    ]
    if missing_folder_ids:
        folder_path_map.update(build_folder_path_map(missing_folder_ids))

    graph_hops_raw = _parse_ascii_int(request.GET.get("graph_hops"), min_value=1, max_value=2)
    graph_hops = 2 if (graph_hops_raw is not None and graph_hops_raw >= 2) else 1
    build_graph_fn = _pkg_attr("build_material_relation_graph", build_material_relation_graph)
    orig_build_graph = _pkg_attr("_ORIG_BUILD_GRAPH", _ORIG_BUILD_GRAPH)
    if graph_hops == 1 and build_graph_fn is orig_build_graph:
        build_1hop_fn = _pkg_attr("_build_1hop_relation_graph_from_pairs", _build_1hop_relation_graph_from_pairs)
        if build_1hop_fn is not _build_1hop_relation_graph_from_pairs:
            relation_graph = build_1hop_fn(material, raw_relation_pairs)
        else:
            relation_graph = build_graph_fn(material, request.user, hops=1, preloaded_pairs=raw_relation_pairs)
    else:
        relation_graph = build_graph_fn(material, request.user, hops=graph_hops)

    active_group_objs = [g for g in material.groups.all() if g.is_active]
    if can_edit and active_gids:
        user_model = get_user_model()
        if any(g.is_public for g in active_group_objs) and len(active_group_objs) == 1:
            reviewable_users = list(
                user_model.objects.filter(is_active=True)
                .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
                .only("id", "username", "first_name", "last_name")
                .order_by("username", "pk")[:200]
            )
        else:
            reviewable_users = list(
                user_model.objects.filter(is_active=True)
                .filter(
                    Q(is_staff=True)
                    | Q(is_superuser=True)
                    | Q(archive_groups__in=active_gids)
                    | Q(managed_archive_groups__in=active_gids)
                    | Q(group_memberships__group_id__in=active_gids)
                )
                .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
                .distinct()
                .only("id", "username", "first_name", "last_name")
                .order_by("username", "pk")[:200]
            )
    else:
        reviewable_users = []

    is_review_overdue = bool(
        material.due_date
        and material.lifecycle_status
        not in (
            Material.LifecycleStatus.APPROVED,
            Material.LifecycleStatus.FINAL,
            Material.LifecycleStatus.ARCHIVED,
        )
        and material.due_date < timezone.localdate()
    )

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
    if preview_ctx.get("preview_kind") == "zip" and preview_ctx.get("preview_payload", {}).get("can_extract", True):
        zip_extract_groups = [g for g in material.groups.all() if g.is_active and can_publish_to_group(request.user, g)]
        if zip_extract_groups:
            candidate_folders = list(visible_folders(request.user).filter(group__in=zip_extract_groups))
            zip_locked_ids = locked_folder_tree_id_set(candidate_folders)
            zip_extract_folders = [
                f
                for f in candidate_folders
                if is_admin or (managed_ids is not None and f.group_id in managed_ids) or f.pk not in zip_locked_ids
            ]

    archive_fmt = (
        detect_archive_format(current_version.original_name or "", current_version.extension or "")
        if (current_version and current_version.original_file)
        else None
    )
    can_convert_archive_to_zip = bool(
        can_edit and current_version and current_version.original_file and archive_fmt in CONVERTIBLE_TO_ZIP_FORMATS
    )
    suggested_metadata_card = _build_suggested_metadata_card(material, current_version) if can_edit else None
    adopt_metadata_url = _safe_reverse(
        "material_adopt_metadata",
        material.pk,
        fallback=f"/materials/{material.pk}/adopt-metadata/",
    )
    convert_to_zip_url = _safe_reverse(
        "material_convert_to_zip",
        material.pk,
        fallback=f"/materials/{material.pk}/convert-to-zip/",
    )
    share_blocked, share_blocked_reason = _pkg_attr("is_material_share_blocked", is_material_share_blocked)(material)
    active_share_links = (
        list(material.external_share_links.filter(is_revoked=False).order_by("-created_at", "-pk")[:20])
        if (can_manage and not share_blocked)
        else []
    )
    share_active_count = sum(
        1
        for link in active_share_links
        if (link.expires_at is None or link.expires_at > now)
        and (link.max_views is None or link.view_count < link.max_views)
    )
    share_auto_open = request.GET.get("shares_open") == "1"
    material_shares_url = _safe_reverse(
        "material_shares",
        material.pk,
        fallback=f"/materials/{material.pk}/shares/",
    )
    max_upload_size_bytes = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    max_chunked_file_size = max(1, int(getattr(settings, "MAX_CHUNKED_FILE_SIZE", 2 * 1024 * 1024 * 1024)))
    pub_obj = getattr(material, "publication", None)
    sugg_raw = getattr(current_version, "suggested_metadata", None) if current_version else None
    enrich_doi = normalize_doi_value(
        (pub_obj.doi if pub_obj else "") or (sugg_raw.get("doi", "") if isinstance(sugg_raw, dict) else "")
    )
    enrich_arxiv = extract_publication_arxiv_id(
        url=pub_obj.url if pub_obj else "",
        doi=pub_obj.doi if pub_obj else "",
        bibtex_raw=pub_obj.bibtex_raw if pub_obj else "",
        extra_metadata=material.extra_metadata,
        suggested_metadata=sugg_raw,
    )
    external_enricher_enabled = bool(getattr(settings, "ENABLE_EXTERNAL_METADATA_ENRICHER", False))
    can_enrich_metadata = bool(
        external_enricher_enabled and can_edit and not is_restricted and (enrich_doi or enrich_arxiv)
    )
    has_ref_ids = bool(
        current_version
        and isinstance(getattr(current_version, "extraction_meta", None), dict)
        and current_version.extraction_meta.get("reference_identifiers")
    )
    find_cit_fn = _pkg_attr("find_citation_candidates", find_citation_candidates)
    citation_candidates = (
        find_cit_fn(material, request.user, limit=10)
        if (current_version is not None and (material.record_type == Material.RecordType.PUBLICATION or has_ref_ids))
        else []
    )
    rp_kwargs: dict = {}
    if recent_entry is not _UNSET:
        rp_kwargs["recent_entry"] = recent_entry
    if ann_version_filter is None or (
        current_version is not None and ann_version_filter == current_version.version_number
    ):
        rp_kwargs["preloaded_annotations"] = annotations
    rp_fn = _pkg_attr("get_reading_progress_preview_attrs", get_reading_progress_preview_attrs)
    reading_progress_attrs = rp_fn(
        request.user,
        material,
        current_version,
        **rp_kwargs,
    )

    extraction_meta = (
        dict(current_version.extraction_meta)
        if current_version is not None and isinstance(getattr(current_version, "extraction_meta", None), dict)
        else {}
    )
    current_ext = (current_version.extension or "").lower() if current_version is not None else ""
    is_pdf_version = current_ext == ".pdf"
    matched_current_ver = versions_by_pk.get(current_version.pk) if current_version is not None else None
    has_page_chunks = (
        bool(getattr(matched_current_ver, "has_page_chunks", False))
        if (is_pdf_version and matched_current_ver is not None)
        else (
            MaterialTextChunk.objects.filter(version=current_version, page_number__isnull=False).exists()
            if is_pdf_version
            else False
        )
    )
    has_extracted_text_val = bool(preview_ctx.get("has_extracted_text"))
    extracted_len_val = int(preview_ctx.get("extracted_text_length") or 0)
    page_count_meta = extraction_meta.get("page_count")
    page_count_val = (
        int(page_count_meta)
        if isinstance(page_count_meta, int) and not isinstance(page_count_meta, bool) and page_count_meta >= 0
        else None
    )
    ocr_applied = bool(extraction_meta.get("ocr_applied"))
    ocr_status = str(extraction_meta.get("ocr_status") or "")
    ocr_backend = str(extraction_meta.get("ocr_backend") or "")
    ocr_attempted_pages = int(extraction_meta.get("ocr_attempted_pages") or 0)
    ocr_succeeded_pages = int(extraction_meta.get("ocr_succeeded_pages") or 0)
    ocr_failed_page_count = int(extraction_meta.get("ocr_failed_page_count") or 0)
    ocr_failed_pages = list(extraction_meta.get("ocr_failed_pages") or [])
    avg_chars_raw = extraction_meta.get("avg_chars_per_page")
    if isinstance(avg_chars_raw, (int, float)) and not isinstance(avg_chars_raw, bool):
        avg_chars_per_page = float(avg_chars_raw)
    elif page_count_val and page_count_val > 0:
        avg_chars_per_page = round(extracted_len_val / page_count_val, 2)
    else:
        avg_chars_per_page = None

    if not has_extracted_text_val:
        source_label = "未提取"
    elif ocr_applied:
        if (
            is_pdf_version
            and page_count_val
            and page_count_val > 0
            and 0 < ocr_succeeded_pages < page_count_val
            and not extraction_meta.get("force_ocr")
        ):
            source_label = "原生文本 + OCR 补充"
        else:
            source_label = "OCR 识别"
    else:
        source_label = "原生文本"

    min_chars_threshold = int(getattr(settings, "OCR_MIN_CHARS_PER_PAGE", 40) or 40)
    low_text_density = bool(
        is_pdf_version
        and (
            not has_extracted_text_val or (avg_chars_per_page is not None and avg_chars_per_page < min_chars_threshold)
        )
    )
    needs_reextract = bool(
        is_pdf_version
        and current_version is not None
        and (current_version.status == MaterialVersion.Status.FAILED or low_text_density or not has_page_chunks)
    )
    can_reextract = bool(can_edit and not is_restricted and is_reextractable_version(current_version))
    reextract_url = _safe_reverse(
        "reextract_material",
        material.pk,
        fallback=f"/materials/{material.pk}/reextract/",
    )
    extraction_summary = (
        {
            "source_label": source_label,
            "is_pdf": is_pdf_version,
            "page_count": page_count_val,
            "avg_chars_per_page": avg_chars_per_page,
            "ocr_applied": ocr_applied,
            "ocr_backend": ocr_backend,
            "ocr_status": ocr_status,
            "ocr_attempted_pages": ocr_attempted_pages,
            "ocr_succeeded_pages": ocr_succeeded_pages,
            "ocr_failed_page_count": ocr_failed_page_count,
            "ocr_failed_pages": ocr_failed_pages,
            "has_page_chunks": has_page_chunks,
            "has_extracted_text": has_extracted_text_val,
            "extracted_text_length": extracted_len_val,
            "low_text_density": low_text_density,
            "needs_reextract": needs_reextract,
            "can_reextract": can_reextract,
        }
        if current_version is not None
        else None
    )

    origin = agenda_origin(request, "review", material.pk)
    review_nav = navigation(request, material, origin=origin)
    agenda_back = None
    if origin:
        agenda_back = review_nav["back"] if review_nav else origin.resolve_back(request.user)
    # The entry point only determines navigation. An assigned reviewer may
    # decide an unlocked submission without acquiring any editing controls.
    assigned = (
        material.assigned_reviewer_id == request.user.pk
        and material.lifecycle_status == Material.LifecycleStatus.IN_REVIEW
    )
    reviewer_only = assigned and not can_edit and not is_restricted and not _material_is_locked(material)
    review_hint = ""
    if review_nav:
        if review_nav["next"]:
            review_hint = "保存成功后继续审阅下一项。"
        elif review_nav.get("agenda"):
            review_hint = "保存成功后返回我的日程。"
        else:
            review_hint = "保存成功后返回队列。"
    return {
        "material": material,
        "versions": versions,
        "preview_version": current_version,
        "can_manage": can_manage,
        "can_edit": can_edit,
        "reviewer_only": reviewer_only,
        "can_submit_review": reviewer_only or (assigned and can_edit),
        "review_hint": review_hint,
        "can_lock_material": can_lock_material,
        "can_annotate": can_annotate,
        "can_add_relation": not is_restricted,
        "can_archive": can_archive,
        "is_admin_viewer": is_admin,
        "allowed_group_ids": (
            active_gids
            | (
                {material.folder.group_id}
                if (material.folder_id and material.folder and material.folder.group.is_active)
                else set()
            )
        )
        if is_admin
        else None,
        "active_material_groups": [g for g in material.groups.all() if g.is_active],
        "active_material_collections": [c for c in material.collections.all() if c.is_active],
        "lifecycle_choices": Material.LifecycleStatus.choices,
        "can_preview": can_preview,
        "is_starred": is_starred,
        "star_count": star_count,
        "annotations": annotations,
        "root_annotations": root_annotations,
        "unresolved_annotation_count": unresolved_annotation_count,
        "ann_filter": ann_filter,
        "ann_version_filter": ann_version_filter,
        "quick_edit_categories": quick_edit_categories,
        "move_folder_targets": move_folder_targets,
        "quick_edit_conflict": quick_edit_conflict,
        "quick_edit_error": quick_edit_error,
        "adopt_metadata_conflict": adopt_metadata_conflict,
        "adopt_duplicate_matches": adopt_duplicate_matches or [],
        "convert_zip_conflict": convert_zip_conflict,
        "suggested_metadata_card": suggested_metadata_card,
        "adopt_metadata_url": adopt_metadata_url,
        "external_enricher_enabled": external_enricher_enabled,
        "can_enrich_metadata": can_enrich_metadata,
        "enrich_doi": enrich_doi,
        "enrich_arxiv": enrich_arxiv,
        "citation_candidates": citation_candidates,
        "convert_to_zip_url": convert_to_zip_url,
        "diagram_frame_url": diagram_frame_url,
        "can_convert_archive_to_zip": can_convert_archive_to_zip,
        "security_warning": _build_security_warning(current_version),
        "share_blocked": share_blocked,
        "share_blocked_reason": share_blocked_reason,
        "active_share_links": active_share_links,
        "share_active_count": share_active_count,
        "share_auto_open": share_auto_open,
        "material_shares_url": material_shares_url,
        "max_upload_size_label": format_size_limit(max_upload_size_bytes),
        "max_chunked_size_label": format_size_limit(max_chunked_file_size),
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
        "relation_graph": relation_graph,
        "similar_materials": similar_materials,
        "reviewable_users": reviewable_users,
        "review_conflict": review_conflict,
        "review_error": review_error,
        "agenda_back": agenda_back,
        "agenda_params": origin.params() if origin else "",
        "review_nav": review_nav,
        "dashboard_back": dashboard_back(request, material_id=material.pk),
        "files_back": files_back(request, material.pk),
        "result_back": result_back(request, material),
        "is_review_overdue": is_review_overdue,
        "extra_metadata_rows": build_extra_metadata_display(material),
        "folder_path_map": folder_path_map,
        "audit_history": _pkg_attr("get_material_audit_history", get_material_audit_history)(material)
        if (can_manage or can_edit)
        else [],
        "version_notes_form": VersionNotesForm(),
        "download_url": reverse("download_material", args=[material.pk]) if current_version else "",
        "expected_updated_at": (
            expected_updated_at if expected_updated_at is not None else _version_token(material.updated_at)
        ),
        "replace_conflict": replace_conflict,
        "lifecycle_conflict": lifecycle_conflict,
        "detail_query": detail_query,
        "initial_pdf_page": initial_pdf_page,
        "preview_navigation": clean_filters(
            request.GET,
            ("origin", "layout", "results", "hit", "files", "dashboard", "agenda", "focus", "queue", "project", "due"),
        ),
        "pdf_page_matches": pdf_page_matches,
        "has_page_chunks": has_page_chunks,
        "extraction_summary": extraction_summary,
        "can_reextract": can_reextract,
        "reextract_url": reextract_url,
        **reading_progress_attrs,
        **preview_ctx,
    }


@login_required
@never_cache
def material_detail(request, material_id):
    from ...services.audit import build_audit_diff
    from ...services.material_ops import (
        BulkOrganizeConflictError,
        BulkOrganizeNotFoundError,
        BulkOrganizePermissionError,
        BulkOrganizeValidationError,
        matches_version_token,
        update_material_review_metadata,
    )
    from ...templatetags.library_extras import split_tags
    from ._helpers import _ConcurrencyConflict, _material_audit_snapshot

    material = get_object_or_404(
        accessible_materials(request.user)
        .select_related(
            "folder",
            "folder__group",
            "folder__parent",
            "category",
            "uploaded_by",
            "assigned_reviewer",
            "current_version",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("collections", "groups"),
        pk=material_id,
    )
    if request.method == "POST" and request.POST.get("action") == "enrich_metadata":
        is_json = _is_json_request(request)
        if not bool(getattr(settings, "ENABLE_EXTERNAL_METADATA_ENRICHER", False)):
            msg = "外部 DOI/arXiv 元数据补全功能默认关闭，当前环境未启用。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403)
            messages.error(request, msg)
            return render(
                request,
                "library/detail.html",
                _build_material_detail_context(request, material),
                status=403,
            )
        if not can_modify_material_content(request.user, material):
            msg = "当前账户无权对该资料执行元数据补全。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403)
            messages.error(request, msg)
            return render(
                request,
                "library/detail.html",
                _build_material_detail_context(request, material),
                status=403,
            )
        pub_obj = getattr(material, "publication", None)
        cur_ver = material.current_version
        sugg_raw = getattr(cur_ver, "suggested_metadata", None) if cur_ver else None
        req_doi = normalize_doi_value(
            strip_nul(request.POST.get("doi") or "").strip()
            or (pub_obj.doi if pub_obj else "")
            or (sugg_raw.get("doi", "") if isinstance(sugg_raw, dict) else "")
        )
        req_arxiv = normalize_arxiv_id(
            strip_nul(request.POST.get("arxiv_id") or "").strip()
        ) or extract_publication_arxiv_id(
            url=pub_obj.url if pub_obj else "",
            doi=pub_obj.doi if pub_obj else "",
            bibtex_raw=pub_obj.bibtex_raw if pub_obj else "",
            extra_metadata=material.extra_metadata,
            suggested_metadata=sugg_raw,
        )
        if not req_doi and not req_arxiv:
            msg = "未检测到有效的 DOI 或 arXiv ID，无法执行外部补全。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=400)
            messages.info(request, msg)
            return redirect("material_detail", material_id=material.pk)

        enrich_fn = _pkg_attr("enrich_metadata_from_external", enrich_metadata_from_external)
        enriched = enrich_fn(doi=req_doi, arxiv_id=req_arxiv)
        if not enriched:
            msg = "未能从外部来源获取到新的书目元数据（或请求受策略拦截/超时）。"
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=200)
            messages.info(request, msg)
            return redirect("material_detail", material_id=material.pk)

        call_audit_fn = _pkg_attr("_call_audit", _call_audit)
        audit_fn = _pkg_attr("_audit", _audit)
        enrich_mat_fn = _pkg_attr("enrich_material_from_external", enrich_material_from_external)
        enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
        submitted_token = (request.POST.get("expected_updated_at") or "").strip()
        force_overwrite = request.POST.get("force_overwrite") == "1"
        try:
            with transaction.atomic():
                if material.folder_id:
                    Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
                locked = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related(
                        "folder",
                        "folder__group",
                        "folder__parent",
                        "publication",
                        "publication__journal",
                        "current_version",
                    )
                    .defer("current_version__extracted_text")
                    .prefetch_related("groups")
                    .filter(pk=material.pk, deleted_at__isnull=True)
                    .first()
                )
                if (
                    locked is None
                    or (locked.folder_id and locked.folder.deleted_at is not None)
                    or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                    or not can_modify_material_content(request.user, locked)
                ):
                    raise Http404
                if (
                    submitted_token
                    and not force_overwrite
                    and not matches_version_token(submitted_token, locked.updated_at)[0]
                ):
                    raise _ConcurrencyConflict(locked)
                if locked.current_version_id and locked.current_version is not None:
                    ver_locked = locked.current_version
                    ver_locked.suggested_metadata = merge_suggested_metadata(ver_locked.suggested_metadata, enriched)
                    ver_locked.save(update_fields=["suggested_metadata", "updated_at"])
                writeback_res = enrich_mat_fn(
                    locked,
                    actor=request.user,
                    enriched=enriched,
                    record_audit=False,
                )
                call_audit_fn(
                    audit_fn,
                    request,
                    "material.metadata.enrich",
                    locked,
                    source=enriched.get("source", ""),
                    doi=req_doi,
                    arxiv_id=req_arxiv,
                    updated_fields=writeback_res.get("updated_fields", []),
                    journal_linked=writeback_res.get("journal_linked", False),
                )
                if writeback_res.get("updated_fields"):
                    vids = [locked.current_version_id] if locked.current_version_id else []
                    transaction.on_commit(
                        lambda mid=locked.pk, version_ids=vids, fn=enqueue_idx_fn: fn([mid], version_ids=version_ids)
                    )
        except _ConcurrencyConflict as exc:
            latest = exc.latest
            latest_token = _version_token(latest.updated_at)
            msg = "该资料在你补全元数据期间已被他人更新，请刷新后再试。"
            if is_json:
                return JsonResponse(
                    {
                        "ok": False,
                        "conflict": True,
                        "error": msg,
                        "expected_updated_at": latest_token,
                    },
                    status=409,
                )
            messages.warning(request, msg)
            return render(
                request,
                "library/detail.html",
                _build_material_detail_context(request, latest),
                status=409,
            )
        if is_json:
            return JsonResponse(
                {
                    "ok": True,
                    "enriched": enriched,
                    "updated_fields": writeback_res.get("updated_fields", []),
                    "journal_linked": writeback_res.get("journal_linked", False),
                }
            )
        messages.success(request, "已从外部来源补全并同步空白书目字段；可在右侧“建议元数据”核对其余字段。")
        return redirect("material_detail", material_id=material.pk)

    if request.method == "POST" and request.POST.get("action") == "quick_edit":
        from django.utils.dateparse import parse_date

        is_json = _is_json_request(request)
        if not can_modify_material_content(request.user, material):
            if material.lifecycle_status == Material.LifecycleStatus.ARCHIVED:
                msg = "资料已归档锁定，仅项目负责人或无限制管理员可编辑。"
                if is_json:
                    return JsonResponse({"ok": False, "error": msg}, status=403)
                return HttpResponseForbidden(msg)
            msg = (
                "该资料或所在目录已锁定，仅项目负责人或管理员可编辑。"
                if _material_is_locked(material)
                else "只有上传者、分组编辑者或管理员可以编辑该资料。"
            )
            if is_json:
                return JsonResponse({"ok": False, "error": msg}, status=403)
            messages.error(request, msg)
            return redirect("material_detail", material_id=material.pk)

        title_val = strip_nul(request.POST.get("title") or "").strip()
        tags_val = strip_nul(request.POST.get("tags") or "").strip()[:500]
        category_raw = (request.POST.get("category") or "").strip()
        doc_date_raw = strip_nul(request.POST.get("document_date") or "").strip()
        submitted_token = (request.POST.get("expected_updated_at") or "").strip()
        force_overwrite = request.POST.get("force_overwrite") == "1"

        field_errors = {}
        if not title_val:
            field_errors["title"] = "标题不能为空。"
        elif len(title_val) > 255:
            field_errors["title"] = "标题长度不能超过 255 个字符。"

        selected_category = None
        if category_raw:
            cat_pk = _parse_ascii_int(category_raw)
            if cat_pk is None:
                field_errors["category"] = "所选分类无效。"
            else:
                selected_category = MaterialCategory.objects.filter(pk=cat_pk, is_active=True).first()
                if selected_category is None:
                    field_errors["category"] = "所选分类不存在或已停用。"

        parsed_doc_date = None
        if material.record_type != Material.RecordType.PUBLICATION and doc_date_raw:
            parsed_doc_date = parse_date(doc_date_raw)
            if parsed_doc_date is None:
                field_errors["document_date"] = "日期格式无效，请使用 YYYY-MM-DD。"

        if field_errors:
            err_msg = "；".join(field_errors.values())
            if is_json:
                return JsonResponse({"ok": False, "error": err_msg, "field_errors": field_errors}, status=400)
            return render(
                request,
                "library/detail.html",
                _build_material_detail_context(request, material, quick_edit_error=err_msg),
                status=400,
            )

        call_audit_fn = _pkg_attr("_call_audit", _call_audit)
        audit_fn = _pkg_attr("_audit", _audit)
        enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
        try:
            with transaction.atomic():
                locked = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder", "category", "publication")
                    .prefetch_related("groups", "collections")
                    .filter(pk=material.pk, deleted_at__isnull=True)
                    .first()
                )
                if (
                    not locked
                    or (locked.folder_id and locked.folder.deleted_at is not None)
                    or not accessible_materials(request.user).filter(pk=locked.pk).exists()
                ):
                    raise Http404
                if not can_modify_material_content(request.user, locked):
                    if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED:
                        msg = "资料已归档锁定，仅项目负责人或无限制管理员可编辑。"
                        if is_json:
                            return JsonResponse({"ok": False, "error": msg}, status=403)
                        return HttpResponseForbidden(msg)
                    raise Http404
                if (
                    submitted_token
                    and not force_overwrite
                    and not matches_version_token(submitted_token, locked.updated_at)[0]
                ):
                    raise _ConcurrencyConflict(locked)

                before_map = _material_audit_snapshot(locked)
                locked.title = title_val
                locked.tags = tags_val
                locked.category = selected_category
                locked.document_date = (
                    parsed_doc_date if locked.record_type != Material.RecordType.PUBLICATION else None
                )
                locked.save(update_fields=["title", "tags", "category", "document_date", "updated_at"])
                after_map = _material_audit_snapshot(locked)
                call_audit_fn(
                    audit_fn,
                    request,
                    "material.update",
                    locked,
                    title=locked.title[:120],
                    **build_audit_diff(before_map, after_map),
                )
                vids = [locked.current_version_id] if locked.current_version_id else []
                transaction.on_commit(
                    lambda mid=locked.pk, version_ids=vids, fn=enqueue_idx_fn: fn([mid], version_ids=version_ids)
                )
            from .. import search as search_views

            search_views.bump_facet_catalog_version()
            if is_json:
                return JsonResponse(
                    {
                        "ok": True,
                        "title": locked.title,
                        "tags": locked.tags,
                        "tag_list": split_tags(locked.tags),
                        "category_id": locked.category_id or "",
                        "category_name": locked.category.name if locked.category else "",
                        "document_date": locked.document_date.isoformat() if locked.document_date else "",
                        "expected_updated_at": _version_token(locked.updated_at),
                    }
                )
            messages.success(request, "资料信息已更新。")
            return redirect("material_detail", material_id=material.pk)
        except _ConcurrencyConflict as exc:
            latest = exc.latest
            latest_token = _version_token(latest.updated_at)
            msg = "该资料在你编辑期间已被他人更新，请确认是否刷新或覆盖。"
            if is_json:
                return JsonResponse(
                    {
                        "ok": False,
                        "conflict": True,
                        "error": msg,
                        "expected_updated_at": latest_token,
                        "latest": {
                            "title": latest.title,
                            "tags": latest.tags,
                            "category_id": latest.category_id or "",
                            "document_date": latest.document_date.isoformat() if latest.document_date else "",
                        },
                    },
                    status=409,
                )
            return render(
                request,
                "library/detail.html",
                _build_material_detail_context(
                    request,
                    latest,
                    quick_edit_conflict=True,
                    expected_updated_at=latest_token,
                ),
                status=409,
            )

    if request.method == "POST" and request.POST.get("action") == "review_metadata":
        is_json = _is_json_request(request)
        due_date_raw = strip_nul(request.POST.get("due_date") or "").strip()
        due_note_raw = strip_nul(request.POST.get("due_note") or "")
        reviewer_raw = strip_nul(request.POST.get("assigned_reviewer") or "").strip()
        submitted_token = (request.POST.get("expected_updated_at") or "").strip()
        force_overwrite = request.POST.get("force_overwrite") == "1"
        enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
        update_review_fn = _pkg_attr("update_material_review_metadata", update_material_review_metadata)
        try:
            updated = update_review_fn(
                request.user,
                material,
                due_date=due_date_raw or None,
                due_note=due_note_raw,
                assigned_reviewer=reviewer_raw or None,
                expected_updated_at=None if force_overwrite else (submitted_token or None),
                enqueue_index_fn=enqueue_idx_fn,
            )
        except BulkOrganizeNotFoundError:
            raise Http404
        except BulkOrganizePermissionError as exc:
            if is_json:
                return JsonResponse({"ok": False, "error": str(exc)}, status=403)
            messages.error(request, str(exc))
            return review_detail(request, material.pk)
        except BulkOrganizeValidationError as exc:
            if is_json:
                return JsonResponse({"ok": False, "error": str(exc)}, status=400)
            return render(
                request,
                "library/detail.html",
                _build_material_detail_context(request, material, review_error=str(exc)),
                status=400,
            )
        except BulkOrganizeConflictError:
            latest = get_object_or_404(
                accessible_materials(request.user)
                .select_related(
                    "folder",
                    "folder__group",
                    "folder__parent",
                    "category",
                    "uploaded_by",
                    "assigned_reviewer",
                    "current_version",
                    "publication",
                    "publication__journal",
                )
                .defer("current_version__extracted_text")
                .prefetch_related("collections", "groups"),
                pk=material.pk,
            )
            latest_token = _version_token(latest.updated_at)
            msg = "该资料在你修改审阅设置期间已被他人更新，请确认后再提交。"
            if is_json:
                return JsonResponse(
                    {
                        "ok": False,
                        "conflict": True,
                        "error": msg,
                        "expected_updated_at": latest_token,
                    },
                    status=409,
                )
            return render(
                request,
                "library/detail.html",
                _build_material_detail_context(
                    request,
                    latest,
                    review_conflict=True,
                    expected_updated_at=latest_token,
                ),
                status=409,
            )
        if is_json:
            return JsonResponse(
                {
                    "ok": True,
                    "due_date": updated.due_date.isoformat() if updated.due_date else "",
                    "due_note": updated.due_note,
                    "assigned_reviewer_id": updated.assigned_reviewer_id,
                    "expected_updated_at": _version_token(updated.updated_at),
                }
            )
        messages.success(request, "审阅信息与截止日期已更新。")
        if request.GET.get("focus") == "1" and request.POST.get("review_position"):
            return advance(request, material)
        return review_detail(request, material.pk)

    recent_cls = _pkg_attr("RecentMaterialAccess", RecentMaterialAccess)
    orig_recent_record = _pkg_attr("_ORIG_RECENT_RECORD", _ORIG_RECENT_RECORD)
    recent_entry_arg = _UNSET
    if recent_cls.record.__func__ is orig_recent_record:
        if connection.vendor in {"sqlite", "postgresql"}:
            table = connection.ops.quote_name(recent_cls._meta.db_table)
            now_param = connection.ops.adapt_datetimefield_value(timezone.now())
            with connection.cursor() as cursor:
                cursor.execute(
                    f"INSERT INTO {table} (user_id, material_id, accessed_at, last_scale) "
                    "VALUES (%s, %s, %s, '') "
                    "ON CONFLICT (user_id, material_id) DO UPDATE SET accessed_at = EXCLUDED.accessed_at "
                    "RETURNING last_page, last_scale, last_version_id, progress_updated_at",
                    [request.user.pk, material.pk, now_param],
                )
                row = cursor.fetchone()
            if row is not None:
                prog_ts = row[3]
                if isinstance(prog_ts, str):
                    prog_ts = parse_datetime(prog_ts)
                if prog_ts is not None and settings.USE_TZ and timezone.is_naive(prog_ts):
                    prog_ts = timezone.make_aware(prog_ts, UTC)
                recent_entry_arg = {
                    "last_page": row[0],
                    "last_scale": row[1] or "",
                    "last_version_id": row[2],
                    "progress_updated_at": prog_ts,
                }
            else:
                recent_entry_arg = None
        else:
            recent_cls.objects.bulk_create(
                [recent_cls(user=request.user, material=material, accessed_at=timezone.now())],
                update_conflicts=True,
                unique_fields=["user", "material"],
                update_fields=["accessed_at"],
            )
    else:
        recent_cls.record(request.user, material)
    return render(
        request,
        "library/detail.html",
        _build_material_detail_context(request, material, recent_entry=recent_entry_arg),
    )


@login_required
@never_cache
def preview_diagram_frame(request, material_id=None, pk=None):
    target_id = material_id if material_id is not None else pk
    if target_id is None:
        raise Http404
    material = get_object_or_404(accessible_materials(request.user), pk=target_id)
    check_rate_fn = _pkg_attr("check_preview_rate_limit", check_preview_rate_limit)
    try:
        check_rate_fn(request.user.pk)
    except PreviewRateLimitError:
        raise Http404 from None

    raw_version_id = (request.GET.get("version_id") or "").strip()
    version_id = None
    if raw_version_id:
        version_id = _parse_ascii_int(raw_version_id, min_value=1)
        if version_id is None:
            raise Http404
    version = (
        get_object_or_404(material.versions.defer("extracted_text"), pk=version_id)
        if version_id
        else material.current_version
    )
    if not version or not version.original_file:
        raise Http404

    blocks = _pkg_attr("extract_version_mermaid_blocks", extract_version_mermaid_blocks)(version)
    idx = _parse_ascii_int(request.GET.get("idx"), min_value=0, max_value=200)
    if idx is None:
        idx = 0
    if idx >= len(blocks):
        raise Http404

    theme = strip_nul(request.GET.get("theme") or "").strip().lower()
    if theme not in {"light", "dark"}:
        theme = ""

    response = render(
        request,
        "library/preview_diagram_frame.html",
        {
            "material": material,
            "diagram_index": idx,
            "diagram_source": blocks[idx],
            "diagram_theme": theme,
        },
    )
    nonce = getattr(request, "csp_nonce", "")
    response["Content-Security-Policy"] = (
        "default-src 'none'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self'; "
        "frame-ancestors 'self'"
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


__all__ = [
    "_build_material_detail_context",
    "material_detail",
    "preview_diagram_frame",
]
