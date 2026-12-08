from datetime import date

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import F, Q, prefetch_related_objects
from django.db.models.functions import Length, Substr
from django.http import FileResponse, HttpResponse

from ..models import (
    Material,
    MaterialRelation,
    MaterialVersion,
    RecentMaterialAccess,
    SavedFilter,
    StarredMaterial,
    UploadBatch,
)
from ..permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    accessible_recycle_bin_materials,
    can_manage_material,
    can_restore_deleted_material,
    managed_group_id_set,
)
from ..services.audit import audit_agent_api
from ..services.bibliography import (
    AUTHOR_ROLE_FILTER_VALUES,
    build_author_filter_q,
    build_author_role_filter_q,
    build_journal_filter_q,
    match_author_roles_from_query,
    matched_journals_for_query,
    publication_matches_author,
    publication_matches_author_role,
    publication_matches_journal,
)
from ..services.diff import diff_material_versions
from ..services.exports import bibliography, build_folder_archive_zip, format_citation_apa, format_citation_gbt7714
from ..services.folders import (
    build_folder_path_map,
    can_create,
    folder_choices,
    folder_material_counts,
    visible_folders,
)
from ..services.material_query import (
    MATERIAL_SORT_KEYS,
    VALID_LIFECYCLE_STATUS_FILTERS,
    VALID_MATERIAL_STATUS_FILTERS,
    apply_material_list_filters,
    apply_material_list_sort,
    apply_material_queryset_filters,
    apply_material_queryset_sort,
    build_meili_material_filters,
    compute_contextual_facets,
    effective_document_date,
    map_sort_to_meili,
    resolve_material_snippets,
    resolve_starred_ids,
    year_date_bounds,
)
from ..services.material_query import (
    SAFE_EXTENSION_RE as _SAFE_EXTENSION_RE,
)
from ..services.preview import (
    TEXT_PREVIEW_EXTENSIONS,
    build_zip_member_response,
    list_zip_entries,
    read_bounded_text,
)
from ..services.search import (
    search_materials,
    search_materials_page,
)
from ..services.validation import MAX_DB_INT32, parse_ascii_int, parse_safe_date, strip_nul
from ..templatetags.library_extras import split_tags
from ..views._helpers import _is_search_materials_patched
from ..views.files import _build_file_response, _should_record_file_access
from .auth import agent_method_dispatch, api_error, api_json_response
from .serializers import (
    MATERIAL_SUMMARY_FIELDS,
    PUBLICATION_SUMMARY_FIELDS,
    STARRED_SUMMARY_FIELDS,
    FieldsValidationError,
    iso_dt,
    parse_fields_param,
    serialize_citations,
    serialize_folder,
    serialize_group_summary,
    serialize_material_detail,
    serialize_material_summary,
    serialize_saved_filter,
    serialize_user_summary,
)

_MATERIAL_ALLOWED_SORTS = MATERIAL_SORT_KEYS - {"relevance"}
_PUBLICATION_EXPORT_FORMATS = frozenset({"json", "bibtex", "gbt7714", "apa"})
_RECENT_TABS = frozenset({"all", "personal", "team"})
_MATERIAL_LIST_FIELDS = MATERIAL_SUMMARY_FIELDS | frozenset({"has_file", "status", "lifecycle_status", "is_locked"})
_DELETED_MATERIAL_FIELDS = _MATERIAL_LIST_FIELDS | frozenset({"deleted_at", "deleted_by", "can_restore"})


def _enrich_version_payload(ver_dict: dict | None, version_obj) -> dict | None:
    if ver_dict is not None and version_obj is not None:
        ver_dict["change_note"] = version_obj.change_note or ""
        ver_dict["version_label"] = version_obj.version_label or ""
    return ver_dict


def _material_status_value(material) -> str:
    return material.current_version.status if material.current_version_id else "none"


def _parse_optional_int(request, param_name: str, *, min_value: int = 1, max_value: int = MAX_DB_INT32):
    if param_name not in request.GET:
        return None, None
    raw = request.GET.get(param_name, "")
    if not raw.strip():
        return None, None
    parsed = parse_ascii_int(raw, min_value=min_value, max_value=max_value)
    if parsed is None:
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid integer parameter: {param_name}.",
            details={"field": param_name, "min": min_value, "max": max_value},
        )
    return parsed, None


def _parse_optional_bool(raw_val: str | None, *, field_name: str, default=None):
    if raw_val is None or not raw_val.strip():
        return default, None
    lowered = raw_val.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True, None
    if lowered in {"0", "false", "no", "off"}:
        return False, None
    return None, api_error(
        "VALIDATION_ERROR",
        f"Invalid boolean parameter: {field_name}.",
        details={"field": field_name},
    )


def _parse_optional_date(request, param_name: str):
    if param_name not in request.GET:
        return None, None
    raw = request.GET.get(param_name, "")
    if not raw.strip():
        return None, None
    parsed = parse_safe_date(raw)
    if parsed is None:
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid date parameter: {param_name} (expected YYYY-MM-DD).",
            details={"field": param_name},
        )
    return parsed, None


def _parse_pagination(request, *, default_page_size: int = 20, max_page_size: int = 100):
    page, err = _parse_optional_int(request, "page", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return None, err
    page_size, err = _parse_optional_int(request, "page_size", min_value=1, max_value=max_page_size)
    if err is not None:
        return None, err
    return (page if page is not None else 1, page_size if page_size is not None else default_page_size), None


def _paginate_sequence(items, page: int, page_size: int):
    paginator = Paginator(items, page_size)
    if paginator.count == 0 or page > paginator.num_pages:
        page_items = []
        has_next = False
        has_previous = paginator.count > 0 and page > 1
    else:
        page_obj = paginator.page(page)
        page_items = list(page_obj.object_list)
        has_next = page_obj.has_next()
        has_previous = page_obj.has_previous()
    pagination = {
        "page": page,
        "page_size": page_size,
        "total_items": paginator.count,
        "total_pages": paginator.num_pages,
        "has_next": has_next,
        "has_previous": has_previous,
    }
    return page_items, pagination


def _parse_fields_or_error(request, *, allowed_fields=MATERIAL_SUMMARY_FIELDS):
    raw_fields = request.GET.get("fields")
    if raw_fields is not None:
        raw_fields = strip_nul(raw_fields)
    try:
        return parse_fields_param(raw_fields, allowed_fields=allowed_fields), None
    except FieldsValidationError as exc:
        return None, api_error(
            "VALIDATION_ERROR",
            str(exc),
            details={"field": "fields", "invalid_fields": exc.invalid_fields, "allowed_fields": exc.allowed_fields},
        )


def _user_access_context(user, *, token=None):
    is_unrestricted = bool((user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped))
    if is_unrestricted:
        return True, None, None, None
    allowed_group_ids = list(accessible_groups(user, token=token).values_list("pk", flat=True))
    allowed_group_id_set = set(allowed_group_ids)
    allowed_collection_id_set = set(
        accessible_collections(user, allowed_group_ids=allowed_group_ids, token=token).values_list("pk", flat=True)
    )
    return False, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set


_item_document_date = effective_document_date


def _parse_tag_filters(request) -> list[str]:
    raw_values = [strip_nul(v) for v in (request.GET.getlist("tag") + request.GET.getlist("tags"))]
    parsed = []
    seen = set()
    for raw in raw_values:
        for tag in split_tags(raw):
            key = tag.casefold()
            if key not in seen:
                seen.add(key)
                parsed.append(key)
    return parsed


_apply_list_sort = apply_material_list_sort


def _materials_list_view(request):
    user = request.agent_user
    token = request.agent_token
    is_admin, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(
        user, token=token
    )

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    fields, err = _parse_fields_or_error(request, allowed_fields=_MATERIAL_LIST_FIELDS)
    if err is not None:
        return err

    query = strip_nul(request.GET.get("q", "")).strip()[:200]
    raw_type_param = strip_nul(request.GET.get("type", "")).strip().lower()
    raw_ext = raw_type_param.lstrip(".")
    if raw_type_param and (not raw_ext or not _SAFE_EXTENSION_RE.fullmatch(raw_ext)):
        return api_error("VALIDATION_ERROR", "Invalid file extension filter.", status=400, details={"field": "type"})

    raw_record_type = strip_nul(request.GET.get("record_type", "")).strip()
    if raw_record_type and raw_record_type not in dict(Material.RecordType.choices):
        return api_error("VALIDATION_ERROR", "Invalid record_type filter.", details={"field": "record_type"})

    raw_sort = strip_nul(request.GET.get("sort", "")).strip()
    if raw_sort and raw_sort not in _MATERIAL_ALLOWED_SORTS:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid sort parameter.",
            details={"field": "sort", "allowed_sorts": sorted(_MATERIAL_ALLOWED_SORTS)},
        )
    effective_sort = raw_sort or ("" if query else "-created_at")

    recursive, err = _parse_optional_bool(request.GET.get("recursive"), field_name="recursive", default=True)
    if err is not None:
        return err
    starred_filter, err = _parse_optional_bool(request.GET.get("starred"), field_name="starred", default=None)
    if err is not None:
        return err
    has_file, err = _parse_optional_bool(request.GET.get("has_file"), field_name="has_file", default=None)
    if err is not None:
        return err
    raw_status = strip_nul(request.GET.get("status", "")).strip().lower()
    if raw_status and raw_status not in VALID_MATERIAL_STATUS_FILTERS:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid status filter.",
            details={"field": "status", "allowed_values": sorted(VALID_MATERIAL_STATUS_FILTERS)},
        )
    lifecycle_status = strip_nul(request.GET.get("lifecycle_status", "")).strip().lower()
    if lifecycle_status and lifecycle_status not in VALID_LIFECYCLE_STATUS_FILTERS:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid lifecycle_status filter.",
            details={"field": "lifecycle_status", "allowed_values": sorted(VALID_LIFECYCLE_STATUS_FILTERS)},
        )
    legal_status = strip_nul(request.GET.get("legal_status", "")).strip()[:80]
    project_stage = strip_nul(request.GET.get("project_stage", "")).strip()[:80]
    degree_level = strip_nul(request.GET.get("degree_level", "")).strip()[:80]
    semester = strip_nul(request.GET.get("semester", "")).strip()[:80]
    include_facets, err = _parse_optional_bool(
        request.GET.get("include_facets"), field_name="include_facets", default=False
    )
    if err is not None:
        return err

    group_pk, err = _parse_optional_int(request, "group")
    if err is not None:
        return err
    folder_pk, err = _parse_optional_int(request, "folder")
    if err is not None:
        return err
    category_pk, err = _parse_optional_int(request, "category")
    if err is not None:
        return err
    collection_pk, err = _parse_optional_int(request, "collection")
    if err is not None:
        return err
    uploader_pk, err = _parse_optional_int(request, "uploader")
    if err is not None:
        return err
    year_int, err = _parse_optional_int(request, "year", min_value=1, max_value=9999)
    if err is not None:
        return err

    uploaded_after, err = _parse_optional_date(request, "after")
    if err is not None:
        return err
    uploaded_before, err = _parse_optional_date(request, "before")
    if err is not None:
        return err
    document_after, err = _parse_optional_date(request, "document_after")
    if err is not None:
        return err
    document_before, err = _parse_optional_date(request, "document_before")
    if err is not None:
        return err

    author_filter = strip_nul(request.GET.get("author", "")).strip()[:200]
    author_role_filter = strip_nul(request.GET.get("author_role", "")).strip()
    if author_role_filter and author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid author_role filter.",
            details={"field": "author_role", "allowed_values": sorted(AUTHOR_ROLE_FILTER_VALUES)},
        )
    journal_filter = strip_nul(request.GET.get("journal", "")).strip()[:200]
    volume_filter = strip_nul(request.GET.get("volume", "")).strip()[:80]
    issue_filter = strip_nul(request.GET.get("issue", "")).strip()[:80]
    doi_filter = strip_nul(request.GET.get("doi", "")).strip()[:255]
    tag_filters = _parse_tag_filters(request)

    if group_pk is not None:
        group_ok = (
            accessible_groups(user, token=token).filter(pk=group_pk).exists()
            if is_admin
            else (group_pk in allowed_group_id_set)
        )
        if not group_ok:
            return api_error("NOT_FOUND", "Project group not found.", status=404)

    need_folder = fields is None or "folder" in fields
    folder_ids = set()
    if folder_pk is not None:
        folder_options = folder_choices(user, allowed_group_ids=allowed_group_ids, token=token)
        folder_map = {f.pk: f for f in folder_options}
        folder_path_map = {f.pk: f"{f.group.name} / {f.display_path}" for f in folder_options}
        selected_folder = folder_map.get(folder_pk)
        if selected_folder is None or (group_pk is not None and selected_folder.group_id != group_pk):
            return api_error("NOT_FOUND", "Folder not found.", status=404)
        if recursive:
            children_map = {}
            for folder in folder_options:
                children_map.setdefault(folder.parent_id, []).append(folder.pk)
            pending = [selected_folder.pk]
            while pending:
                pk = pending.pop()
                if pk in folder_ids:
                    continue
                folder_ids.add(pk)
                pending.extend(children_map.get(pk, []))
        else:
            folder_ids = {selected_folder.pk}
    else:
        folder_map = None
        folder_path_map = {}

    if collection_pk is not None:
        collection_ok = (
            accessible_collections(user, token=token).filter(pk=collection_pk).exists()
            if is_admin
            else (collection_pk in allowed_collection_id_set)
        )
        if not collection_ok:
            return api_error("NOT_FOUND", "Collection not found.", status=404)

    meili_filters = build_meili_material_filters(
        folder_ids=(folder_ids if folder_pk is not None else None),
        raw_ext=raw_ext,
        category_pk=category_pk,
        group_pk=group_pk,
        uploader_pk=uploader_pk,
        uploaded_after=uploaded_after,
        uploaded_before=uploaded_before,
        collection_pk=collection_pk,
        record_type=raw_record_type,
        document_after=document_after,
        document_before=document_before,
        year_int=year_int,
        author_role_filter=author_role_filter,
        has_file=has_file,
        status_filter=raw_status,
        lifecycle_status=lifecycle_status,
        legal_status=legal_status,
        project_stage=project_stage,
        degree_level=degree_level,
        semester=semester,
        tag_filters=tag_filters,
    )
    meili_sort = map_sort_to_meili(effective_sort, has_query=bool(query))

    has_db_only_filters = (
        any((author_filter, journal_filter, volume_filter, issue_filter, doi_filter, tag_filters))
        or starred_filter is not None
        or (bool(raw_ext) and not _SAFE_EXTENSION_RE.fullmatch(raw_ext))
    )
    supported_meili_sorts = {"", *_MATERIAL_ALLOWED_SORTS}
    need_snippets = fields is None or "snippet" in fields or "snippet_source" in fields

    page_items = None
    pagination = None
    meili_snippets = {}
    results = None

    if (
        query
        and not has_db_only_filters
        and effective_sort in supported_meili_sorts
        and not _is_search_materials_patched()
        and settings.MEILI_ENABLED
    ):
        paged_res = search_materials_page(
            user,
            query,
            page=page,
            page_size=page_size,
            meili_filters=meili_filters,
            meili_sort=meili_sort,
            token=token,
            allowed_group_ids=allowed_group_ids,
            folder_map=folder_map,
            include_snippets=need_snippets,
            clamp_page=False,
            prefetch_collections=(fields is None or "collections" in fields or "collection_ids" in fields),
        )
        if paged_res is not None and paged_res["mode"] == "paged":
            total_hits = paged_res["total_hits"]
            total_pages = max(1, (total_hits + page_size - 1) // page_size)
            pagination = {
                "page": page,
                "page_size": page_size,
                "total_items": total_hits,
                "total_pages": total_pages,
                "has_next": (total_hits > 0 and page < total_pages),
                "has_previous": (total_hits > 0 and page > 1),
            }
            page_items = paged_res["items"]
            meili_snippets = paged_res.get("snippets", {})
        elif paged_res is not None:
            results = paged_res["items"]

    if page_items is None and results is None:
        if query:
            results = search_materials(user, query, meili_filters=meili_filters, meili_sort=meili_sort, token=token)
        else:
            results = search_materials(user, "", token=token)

    if page_items is None and isinstance(results, list):
        results = apply_material_list_filters(
            results,
            user=user,
            folder_ids=(folder_ids if folder_pk is not None else None),
            raw_ext=raw_ext,
            category_pk=category_pk,
            group_pk=group_pk,
            uploader_pk=uploader_pk,
            uploaded_after=uploaded_after,
            uploaded_before=uploaded_before,
            collection_pk=collection_pk,
            record_type=raw_record_type,
            document_after=document_after,
            document_before=document_before,
            year_int=year_int,
            author_filter=author_filter,
            author_role_filter=author_role_filter,
            journal_filter=journal_filter,
            volume_filter=volume_filter,
            issue_filter=issue_filter,
            doi_filter=doi_filter,
            starred_filter=starred_filter,
            has_file=has_file,
            status_filter=raw_status,
            lifecycle_status=lifecycle_status,
            legal_status=legal_status,
            project_stage=project_stage,
            degree_level=degree_level,
            semester=semester,
            tag_filters=tag_filters,
        )
        if effective_sort:
            results = _apply_list_sort(results, effective_sort)
    elif page_items is None:
        results = apply_material_queryset_filters(
            results,
            user=user,
            folder_ids=(folder_ids if folder_pk is not None else None),
            raw_ext=raw_ext,
            category_pk=category_pk,
            group_pk=group_pk,
            uploader_pk=uploader_pk,
            uploaded_after=uploaded_after,
            uploaded_before=uploaded_before,
            collection_pk=collection_pk,
            record_type=raw_record_type,
            document_after=document_after,
            document_before=document_before,
            year_int=year_int,
            author_filter=author_filter,
            author_role_filter=author_role_filter,
            journal_filter=journal_filter,
            volume_filter=volume_filter,
            issue_filter=issue_filter,
            doi_filter=doi_filter,
            starred_filter=starred_filter,
            has_file=has_file,
            status_filter=raw_status,
            lifecycle_status=lifecycle_status,
            legal_status=legal_status,
            project_stage=project_stage,
            degree_level=degree_level,
            semester=semester,
            tag_filters=tag_filters,
        )
        db_sort = effective_sort or "-created_at"
        results = apply_material_queryset_sort(results, db_sort)
        results = results.select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        ).prefetch_related("groups", "collections")
        if tag_filters:
            results = [
                item
                for item in results
                if all(tf in {t.casefold() for t in split_tags(item.tags)} for tf in tag_filters)
            ]

    if page_items is None:
        page_items, pagination = _paginate_sequence(results, page, page_size)
        if isinstance(results, list) and page_items:
            prefetch_related_objects(page_items, "groups", "current_version__created_by")

    if folder_pk is None and need_folder and page_items:
        folder_path_map = build_folder_path_map([item.folder_id for item in page_items if item.folder_id])

    starred_ids = resolve_starred_ids(user, page_items)
    compute_snippets = bool(query and page_items and need_snippets)
    resolved_snippets = (
        resolve_material_snippets(page_items, query, meili_snippets=meili_snippets) if compute_snippets else {}
    )

    serialized_items = []
    for item in page_items:
        snippet, snippet_source = resolved_snippets.get(item.pk, (None, None))
        entry = serialize_material_summary(
            item,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            snippet=snippet,
            snippet_source=snippet_source,
            fields=fields,
            extra_fields={
                "has_file": item.current_version_id is not None,
                "status": _material_status_value(item),
                "lifecycle_status": item.lifecycle_status,
                "is_locked": bool(item.is_locked),
            },
        )
        if "current_version" in entry:
            _enrich_version_payload(entry["current_version"], item.current_version)
        serialized_items.append(entry)

    payload = {"items": serialized_items, "pagination": pagination}
    if include_facets:
        payload["facets"] = compute_contextual_facets(
            user,
            record_type=raw_record_type,
            allowed_group_ids=allowed_group_ids,
            token=token,
        )
    return api_json_response(payload)


def _material_detail_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    _, _, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

    material = (
        accessible_materials(user, token=token)
        .select_related(
            "folder",
            "folder__group",
            "folder__parent",
            "category",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        )
        .prefetch_related("groups", "collections")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    ann_version, err = _parse_optional_int(request, "ann_version", min_value=1, max_value=100000)
    if err is not None:
        return err

    RecentMaterialAccess.record(user, material)
    can_manage = can_manage_material(user, material, token=token)
    versions = list(
        material.versions.select_related("created_by").defer("extracted_text").order_by("-version_number", "-pk")
    )
    is_starred = StarredMaterial.objects.filter(user=user, material=material).exists()
    star_count = StarredMaterial.objects.filter(material=material).count()

    annotations_qs = (
        material.annotations.select_related("author", "edited_by", "resolved_by", "version")
        .defer("version__extracted_text")
        .order_by("created_at", "pk")
    )
    if ann_version is not None:
        annotations_qs = annotations_qs.filter(version_number=ann_version)
    annotations = list(annotations_qs)

    relation_pairs = MaterialRelation.relation_pairs_for(material, accessible_materials(user, token=token))

    detail_payload = serialize_material_detail(
        material,
        user=user,
        allowed_group_id_set=allowed_group_id_set,
        allowed_collection_id_set=allowed_collection_id_set,
        versions=versions,
        is_starred=is_starred,
        star_count=star_count,
        can_manage=can_manage,
        annotations=annotations,
        relation_pairs=relation_pairs,
    )
    detail_payload["has_file"] = material.current_version_id is not None
    detail_payload["status"] = _material_status_value(material)
    detail_payload["lifecycle_status"] = material.lifecycle_status
    detail_payload["is_locked"] = bool(material.is_locked)
    for ann_dict, ann_obj in zip(detail_payload.get("annotations", []), annotations, strict=False):
        ann_dict["parent_id"] = ann_obj.parent_id
        ann_dict["location_hint"] = ann_obj.location_hint or ""
        ann_dict["is_resolved"] = bool(ann_obj.is_resolved)
        ann_dict["resolved_by"] = serialize_user_summary(ann_obj.resolved_by) if ann_obj.resolved_by_id else None
        ann_dict["resolved_at"] = iso_dt(ann_obj.resolved_at)
    _enrich_version_payload(detail_payload.get("current_version"), material.current_version)
    for ver_dict, ver_obj in zip(detail_payload.get("versions", []), versions, strict=False):
        _enrich_version_payload(ver_dict, ver_obj)
    return api_json_response(detail_payload)


def _material_text_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        accessible_materials(user, include_extracted_text=False, token=token)
        .select_related("current_version")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    version_pk, err = _parse_optional_int(request, "version_id", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err

    if version_pk is not None:
        version = material.versions.filter(pk=version_pk).defer("extracted_text").first()
    else:
        version = material.current_version
    if version is None:
        return api_error("NOT_FOUND", "Material version not found.", status=404)

    max_slice = max(1, int(getattr(settings, "AGENT_API_MAX_TEXT_SLICE", 50000)))
    offset, err = _parse_optional_int(request, "offset", min_value=0, max_value=MAX_DB_INT32 - 1)
    if err is not None:
        return err
    if offset is None:
        offset = 0

    limit, err = _parse_optional_int(request, "limit", min_value=1, max_value=max_slice)
    if err is not None:
        return err
    if limit is None:
        limit = max_slice

    row = (
        MaterialVersion.objects.filter(pk=version.pk)
        .annotate(_len=Length("extracted_text"), _slice=Substr("extracted_text", offset + 1, limit))
        .values_list("_len", "_slice")
        .first()
    )
    stored_len = int(row[0] or 0) if row is not None else 0
    if stored_len > 0:
        sliced = (row[1] or "").replace("\x00", "")
        total_length = stored_len
        truncated_at_extraction = stored_len >= 1_000_000
    elif (version.extension or "").lower() in TEXT_PREVIEW_EXTENSIONS and version.original_file:
        try:
            full_text, truncated_at_extraction, _ = read_bounded_text(version.original_file)
        except (OSError, ValueError):
            full_text, truncated_at_extraction = "", False
        total_length = len(full_text)
        sliced = full_text[offset : offset + limit]
    else:
        sliced = ""
        total_length = 0
        truncated_at_extraction = False
    has_more = (offset + len(sliced)) < total_length

    return api_json_response(
        {
            "material_id": material.pk,
            "version_id": version.pk,
            "version_number": version.version_number,
            "text": sliced,
            "offset": offset,
            "limit": limit,
            "total_length": total_length,
            "has_more": has_more,
            "truncated_at_extraction": truncated_at_extraction,
        }
    )


def _material_download_view(request, material_id: int, version_id: int | None = None):
    user = request.agent_user
    token = request.agent_token
    material = accessible_materials(user, token=token).select_related("current_version").filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    if version_id is not None:
        version = material.versions.filter(pk=version_id).defer("extracted_text").first()
    else:
        version = material.current_version
    if not version or not version.original_file:
        return api_error("NOT_FOUND", "Material file not found.", status=404)

    try:
        response = _build_file_response(
            request,
            version.original_file,
            version=version,
            filename=version.original_name,
            content_type="application/octet-stream",
            as_attachment=True,
            is_preview=False,
        )
    except OSError:
        return api_error("NOT_FOUND", "Material file is unavailable.", status=404)

    if _should_record_file_access(response, user_id=user.pk, version_id=version.pk, kind="api_download"):
        RecentMaterialAccess.record(user, material)
        audit_agent_api(
            request,
            "material.download",
            material,
            details={"version": version.version_number, "version_id": version.pk},
        )
    return response


def _project_tree_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = accessible_groups(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)

    root_folder_pk, err = _parse_optional_int(request, "folder_id", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err

    all_folders = folder_choices(user, group, group_verified=True, token=token)
    by_id = {folder.pk: folder for folder in all_folders}
    if root_folder_pk is not None and root_folder_pk not in by_id:
        return api_error("NOT_FOUND", "Folder not found.", status=404)

    direct_counts, subtree_counts = folder_material_counts(user, all_folders, token=token)

    children_by_parent = {}
    for folder in all_folders:
        parent_key = folder.parent_id if folder.parent_id in by_id else None
        children_by_parent.setdefault(parent_key, []).append(folder)
    for bucket in children_by_parent.values():
        bucket.sort(key=lambda item: (item.name.casefold(), item.pk))

    def _build_node(folder, seen: set[int]):
        seen.add(folder.pk)
        child_nodes = [
            _build_node(child, seen) for child in children_by_parent.get(folder.pk, []) if child.pk not in seen
        ]
        node = serialize_folder(
            folder,
            display_path=folder.display_path,
            material_count=direct_counts.get(folder.pk, 0),
            children=child_nodes,
        )
        node["direct_material_count"] = direct_counts.get(folder.pk, 0)
        node["subtree_material_count"] = subtree_counts.get(folder.pk, 0)
        node["is_locked"] = bool(folder.is_locked)
        return node

    if root_folder_pk is not None:
        tree = [_build_node(by_id[root_folder_pk], set())]
    else:
        seen_roots = set()
        tree = [_build_node(root, seen_roots) for root in children_by_parent.get(None, [])]

    group_summary = serialize_group_summary(group)
    group_summary["allow_public_write"] = bool(group.allow_public_write)
    return api_json_response(
        {
            "group": group_summary,
            "can_create_folder": can_create(user, group, token=token),
            "root_folder_id": root_folder_pk,
            "total_folders": len(all_folders),
            "tree": tree,
        }
    )


def _workspace_starred_view(request):
    user = request.agent_user
    token = request.agent_token
    _, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    fields, err = _parse_fields_or_error(request, allowed_fields=STARRED_SUMMARY_FIELDS)
    if err is not None:
        return err

    query = strip_nul(request.GET.get("q", "")).strip()[:120]
    qs = (
        accessible_materials(user, token=token)
        .filter(starred_by__user=user)
        .select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        )
        .prefetch_related("groups", "collections")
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

    page_items, pagination = _paginate_sequence(qs, page, page_size)
    need_folder = fields is None or "folder" in fields
    folder_path_map = (
        build_folder_path_map([item.folder_id for item in page_items if item.folder_id])
        if need_folder and page_items
        else {}
    )
    starred_ids = {item.pk for item in page_items}
    items = [
        serialize_material_summary(
            item,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            fields=fields,
            extra_fields={"starred_at": iso_dt(getattr(item, "starred_at", None))},
        )
        for item in page_items
    ]
    return api_json_response({"items": items, "pagination": pagination})


def _workspace_recent_view(request):
    user = request.agent_user
    token = request.agent_token
    _, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

    tab = strip_nul(request.GET.get("tab", "all")).strip().lower()
    if tab not in _RECENT_TABS:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid tab parameter (expected all, personal, or team).",
            details={"field": "tab", "allowed_tabs": sorted(_RECENT_TABS)},
        )

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    limit, err = _parse_optional_int(request, "limit", min_value=1, max_value=50)
    if err is not None:
        return err
    if limit is None:
        limit = 20

    fields, err = _parse_fields_or_error(request, allowed_fields=_MATERIAL_LIST_FIELDS)
    if err is not None:
        return err

    accessible_qs = accessible_materials(user, token=token)
    personal_qs = (
        RecentMaterialAccess.objects.filter(user=user, material__in=accessible_qs)
        .select_related(
            "material",
            "material__current_version",
            "material__current_version__created_by",
            "material__uploaded_by",
            "material__folder",
            "material__folder__group",
            "material__category",
            "material__publication",
            "material__publication__journal",
        )
        .defer("material__current_version__extracted_text")
        .prefetch_related("material__groups", "material__collections")
        .order_by("-accessed_at", "-pk")
    )
    team_accesses_qs = (
        RecentMaterialAccess.objects.filter(material__in=accessible_qs)
        .select_related(
            "user",
            "material",
            "material__current_version",
            "material__current_version__created_by",
            "material__uploaded_by",
            "material__folder",
            "material__folder__group",
            "material__category",
            "material__publication",
            "material__publication__journal",
        )
        .defer("material__current_version__extracted_text")
        .prefetch_related("material__groups", "material__collections")
        .order_by("-accessed_at", "-pk")
    )
    team_updates_qs = (
        accessible_qs.select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        )
        .prefetch_related("groups", "collections")
        .order_by("-updated_at", "-pk")
    )

    pagination = None
    if tab == "personal":
        personal_rows, pagination = _paginate_sequence(personal_qs, page, page_size)
        team_access_rows = []
        team_update_rows = []
    elif tab == "team":
        personal_rows = []
        team_access_rows, pagination = _paginate_sequence(team_accesses_qs, page, page_size)
        team_update_rows = list(team_updates_qs[:limit])
    else:
        personal_rows = list(personal_qs[:limit])
        team_access_rows = list(team_accesses_qs[:limit])
        team_update_rows = list(team_updates_qs[:limit])

    all_mat_ids = (
        {row.material_id for row in personal_rows}
        | {row.material_id for row in team_access_rows}
        | {item.pk for item in team_update_rows}
    )
    starred_ids = (
        set(
            StarredMaterial.objects.filter(user=user, material_id__in=all_mat_ids).values_list("material_id", flat=True)
        )
        if all_mat_ids
        else set()
    )

    need_folder = fields is None or "folder" in fields
    if need_folder:
        recent_folder_ids = [
            *(row.material.folder_id for row in personal_rows if row.material.folder_id),
            *(row.material.folder_id for row in team_access_rows if row.material.folder_id),
            *(item.folder_id for item in team_update_rows if item.folder_id),
        ]
        folder_path_map = build_folder_path_map(recent_folder_ids)
    else:
        folder_path_map = {}

    def _serialize_material(mat):
        return serialize_material_summary(
            mat,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            fields=fields,
        )

    return api_json_response(
        {
            "tab": tab,
            "personal_items": [
                {"accessed_at": iso_dt(row.accessed_at), "material": _serialize_material(row.material)}
                for row in personal_rows
            ],
            "team_accesses": [
                {
                    "accessed_at": iso_dt(row.accessed_at),
                    "user": serialize_user_summary(row.user),
                    "material": _serialize_material(row.material),
                }
                for row in team_access_rows
            ],
            "team_updates": [_serialize_material(item) for item in team_update_rows],
            "pagination": pagination,
        }
    )


def _saved_filters_list_view(request):
    filters = list(SavedFilter.objects.filter(user=request.agent_user).order_by("-updated_at", "-pk"))
    return api_json_response(
        {
            "items": [serialize_saved_filter(sf) for sf in filters],
            "count": len(filters),
        }
    )


def _format_citations_response(request, items, fmt: str, *, requested_ids: list[int] | None = None):
    if fmt == "bibtex":
        content = "\n".join(bibliography(item) for item in items)
        content_type = "application/x-bibtex; charset=utf-8"
    elif fmt == "gbt7714":
        content = "\n".join(format_citation_gbt7714(item) for item in items)
        content_type = "text/plain; charset=utf-8"
    else:
        content = "\n".join(format_citation_apa(item) for item in items)
        content_type = "text/plain; charset=utf-8"

    audit_agent_api(
        request,
        "publication.export",
        details={
            "format": fmt,
            "material_ids": requested_ids if requested_ids is not None else [item.pk for item in items],
            "count": len(items),
        },
    )
    return HttpResponse(content, content_type=content_type)


def _parse_publication_ids(request) -> tuple[list[int] | None, HttpResponse | None]:
    raw_list = request.GET.getlist("ids")
    tokens = []
    for raw in raw_list:
        parts = [p.strip() for p in raw.split(",")]
        if any(not p for p in parts):
            return None, api_error(
                "VALIDATION_ERROR",
                "Invalid ids parameter: empty ID token.",
                details={"field": "ids"},
            )
        tokens.extend(parts)
    if not tokens:
        return None, api_error("VALIDATION_ERROR", "ids parameter must not be empty.", details={"field": "ids"})
    if len(tokens) > 200:
        return None, api_error(
            "VALIDATION_ERROR",
            "Too many publication IDs requested (max 200).",
            details={"field": "ids", "max_count": 200},
        )
    unique_ids = []
    seen = set()
    for token in tokens:
        parsed = parse_ascii_int(token, min_value=1, max_value=MAX_DB_INT32)
        if parsed is None:
            return None, api_error(
                "VALIDATION_ERROR",
                f"Invalid publication ID: {token!r}.",
                details={"field": "ids"},
            )
        if parsed not in seen:
            seen.add(parsed)
            unique_ids.append(parsed)
    return unique_ids, None


def _publications_list_view(request):
    user = request.agent_user
    token = request.agent_token
    is_admin, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(
        user, token=token
    )

    fmt = strip_nul(request.GET.get("format") or "json").strip().lower()
    if fmt not in _PUBLICATION_EXPORT_FORMATS:
        return api_error(
            "VALIDATION_ERROR",
            f"Unsupported format: {fmt!r}.",
            details={"field": "format", "allowed_formats": sorted(_PUBLICATION_EXPORT_FORMATS)},
        )

    fields, err = _parse_fields_or_error(request, allowed_fields=PUBLICATION_SUMMARY_FIELDS)
    if err is not None:
        return err

    base_qs = (
        accessible_materials(user, token=token)
        .filter(record_type=Material.RecordType.PUBLICATION)
        .select_related(
            "publication",
            "publication__journal",
            "category",
            "folder",
            "folder__group",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
        )
        .prefetch_related("groups", "collections")
    )

    need_folder = fmt == "json" and (fields is None or "folder" in fields)

    if "ids" in request.GET:
        unique_ids, err = _parse_publication_ids(request)
        if err is not None:
            return err

        found = {m.pk: m for m in base_qs.filter(pk__in=unique_ids)}
        if len(found) != len(unique_ids):
            return api_error("NOT_FOUND", "One or more publications were not found.", status=404)
        items = [found[pk] for pk in unique_ids]

        if fmt != "json":
            return _format_citations_response(request, items, fmt, requested_ids=unique_ids)

        folder_path_map = (
            build_folder_path_map([item.folder_id for item in items if item.folder_id]) if need_folder else {}
        )
        starred_ids = set(
            StarredMaterial.objects.filter(user=user, material_id__in=unique_ids).values_list("material_id", flat=True)
        )
        serialized = [
            serialize_material_summary(
                item,
                allowed_group_id_set=allowed_group_id_set,
                allowed_collection_id_set=allowed_collection_id_set,
                starred_ids=starred_ids,
                folder_path_map=folder_path_map,
                fields=fields,
                extra_fields={"citations": serialize_citations(item)},
            )
            for item in items
        ]
        return api_json_response({"format": "json", "count": len(serialized), "items": serialized})

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    group_pk, err = _parse_optional_int(request, "group")
    if err is not None:
        return err
    year_int, err = _parse_optional_int(request, "year", min_value=1, max_value=9999)
    if err is not None:
        return err

    if group_pk is not None:
        group_ok = (
            accessible_groups(user, token=token).filter(pk=group_pk).exists()
            if is_admin
            else (group_pk in allowed_group_id_set)
        )
        if not group_ok:
            return api_error("NOT_FOUND", "Project group not found.", status=404)

    author_filter = strip_nul(request.GET.get("author", "")).strip()[:200]
    author_role_filter = strip_nul(request.GET.get("author_role", "")).strip()
    if author_role_filter and author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid author_role filter.",
            details={"field": "author_role", "allowed_values": sorted(AUTHOR_ROLE_FILTER_VALUES)},
        )
    journal_filter = strip_nul(request.GET.get("journal", "")).strip()[:200]
    query = strip_nul(request.GET.get("q", "")).strip()[:200]

    if query:
        meili_filters = [f'record_type = "{Material.RecordType.PUBLICATION}"']
        if group_pk is not None:
            meili_filters.append(f"group_ids = {group_pk}")
        if year_int is not None:
            meili_filters.append(f"publication_year = {year_int}")
        if author_role_filter:
            role_values = ", ".join(f'"{r}"' for r in AUTHOR_ROLE_FILTER_VALUES[author_role_filter])
            meili_filters.append(f"author_role IN [{role_values}]")
        results = search_materials(user, query, meili_filters=meili_filters, token=token)
    else:
        results = base_qs.order_by("-publication__publication_year", "-created_at", "-pk")

    if isinstance(results, list):
        results = [item for item in results if item.record_type == Material.RecordType.PUBLICATION]
        if group_pk is not None and results:
            matching_group_mat_ids = set(
                Material.groups.through.objects.filter(
                    archivegroup_id=group_pk, material_id__in=[item.pk for item in results]
                ).values_list("material_id", flat=True)
            )
            results = [item for item in results if item.pk in matching_group_mat_ids]
        if year_int is not None:
            results = [
                item
                for item in results
                if hasattr(item, "publication")
                and (
                    item.publication.publication_year == year_int
                    or (item.publication.publication_date and item.publication.publication_date.year == year_int)
                )
            ]
        if author_filter:
            results = [
                item
                for item in results
                if hasattr(item, "publication") and publication_matches_author(item.publication, author_filter)
            ]
        if author_role_filter:
            results = [
                item
                for item in results
                if hasattr(item, "publication")
                and publication_matches_author_role(item.publication, author_role_filter)
            ]
        if journal_filter:
            matched_journals = matched_journals_for_query(journal_filter)
            results = [
                item
                for item in results
                if hasattr(item, "publication")
                and publication_matches_journal(item.publication, journal_filter, matched_journals=matched_journals)
            ]
    else:
        results = results.filter(record_type=Material.RecordType.PUBLICATION)
        if group_pk is not None:
            results = results.filter(groups__id=group_pk).distinct()
        if year_int is not None:
            if year_int < 9999:
                year_start, year_end = year_date_bounds(year_int)
                pub_date_q = Q(
                    publication__publication_date__gte=year_start,
                    publication__publication_date__lt=year_end,
                )
            else:
                pub_date_q = Q(
                    publication__publication_date__gte=date(9999, 1, 1),
                    publication__publication_date__lte=date(9999, 12, 31),
                )
            results = results.filter(Q(publication__publication_year=year_int) | pub_date_q)
        if author_filter:
            results = results.filter(build_author_filter_q(author_filter))
        if author_role_filter:
            results = results.filter(build_author_role_filter_q(author_role_filter))
        if journal_filter:
            results = results.filter(build_journal_filter_q(journal_filter))
        if query:
            results = results.order_by("-publication__publication_year", "-created_at", "-pk")
        results = results.select_related(
            "publication",
            "publication__journal",
            "category",
            "folder",
            "folder__group",
            "uploaded_by",
            "current_version",
            "current_version__created_by",
        ).prefetch_related("groups", "collections")

    if fmt != "json":
        matched_items = list(results[:500]) if not isinstance(results, list) else results[:500]
        if isinstance(results, list) and matched_items:
            prefetch_related_objects(matched_items, "groups")
        return _format_citations_response(request, matched_items, fmt)

    page_items, pagination = _paginate_sequence(results, page, page_size)
    if isinstance(results, list) and page_items:
        prefetch_related_objects(page_items, "groups", "current_version__created_by")

    folder_path_map = (
        build_folder_path_map([item.folder_id for item in page_items if item.folder_id])
        if need_folder and page_items
        else {}
    )
    starred_ids = (
        set(
            StarredMaterial.objects.filter(user=user, material_id__in=[item.pk for item in page_items]).values_list(
                "material_id", flat=True
            )
        )
        if page_items
        else set()
    )

    serialized = [
        serialize_material_summary(
            item,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            fields=fields,
            extra_fields={"citations": serialize_citations(item)},
        )
        for item in page_items
    ]
    return api_json_response({"format": "json", "items": serialized, "pagination": pagination})


def _materials_deleted_view(request):
    user = request.agent_user
    token = request.agent_token
    _, _, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    fields, err = _parse_fields_or_error(request, allowed_fields=_DELETED_MATERIAL_FIELDS)
    if err is not None:
        return err

    query = strip_nul(request.GET.get("q", "")).strip()[:120]
    qs = (
        accessible_recycle_bin_materials(user, token=token)
        .select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "deleted_by",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        )
        .prefetch_related("groups", "collections")
        .order_by("-deleted_at", "-pk")
    )
    if query:
        qs = qs.filter(
            Q(title__icontains=query) | Q(current_version__original_name__icontains=query) | Q(tags__icontains=query)
        )

    page_items, pagination = _paginate_sequence(qs, page, page_size)
    need_folder = fields is None or "folder" in fields
    folder_path_map = (
        build_folder_path_map(
            [item.folder_id for item in page_items if item.folder_id and item.folder and item.folder.deleted_at is None]
        )
        if need_folder and page_items
        else {}
    )
    starred_ids = resolve_starred_ids(user, page_items)
    managed_ids = managed_group_id_set(user, token=token)

    serialized_items = []
    for item in page_items:
        entry = serialize_material_summary(
            item,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            fields=fields,
            extra_fields={
                "has_file": item.current_version_id is not None,
                "status": _material_status_value(item),
                "lifecycle_status": item.lifecycle_status,
                "is_locked": bool(item.is_locked),
                "deleted_at": iso_dt(item.deleted_at),
                "deleted_by": serialize_user_summary(item.deleted_by),
                "can_restore": can_restore_deleted_material(user, item, managed_group_ids=managed_ids, token=token),
            },
        )
        if "current_version" in entry:
            _enrich_version_payload(entry["current_version"], item.current_version)
        serialized_items.append(entry)

    return api_json_response({"items": serialized_items, "pagination": pagination})


def _batch_status_view(request, batch_id: int):
    user = request.agent_user
    token = request.agent_token
    batch = UploadBatch.objects.select_related("created_by").filter(pk=batch_id).first()
    is_unrestricted_admin = bool(
        (user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped)
    )
    if batch is None or (not is_unrestricted_admin and batch.created_by_id != user.pk):
        return api_error("NOT_FOUND", "Upload batch not found.", status=404)

    items = list(
        batch.items.select_related("material", "material__current_version")
        .defer("material__current_version__extracted_text")
        .prefetch_related("material__groups")
        .order_by("id")
    )
    mat_ids = [item.material_id for item in items if item.material_id]
    accessible_mat_ids = (
        set(
            accessible_materials(user, include_deleted=True, token=token)
            .filter(pk__in=mat_ids)
            .values_list("pk", flat=True)
        )
        if mat_ids
        else set()
    )
    managed_ids = None if is_unrestricted_admin else managed_group_id_set(user, token=token)
    status_labels = dict(MaterialVersion.Status.choices)

    ready_count = 0
    pending_count = 0
    failed_count = 0
    serialized_items = []
    for item in items:
        mat_visible = bool(item.material_id and item.material_id in accessible_mat_ids)
        ver = item.material.current_version if mat_visible and item.material.current_version_id else None
        effective_status = ver.status if ver is not None else item.status
        err_msg = (ver.error_message if ver is not None else item.error_message) or ""
        if effective_status == MaterialVersion.Status.READY:
            ready_count += 1
        elif effective_status == MaterialVersion.Status.FAILED:
            failed_count += 1
        else:
            pending_count += 1
        can_retry = bool(
            mat_visible
            and item.material.deleted_at is None
            and ver is not None
            and ver.status == MaterialVersion.Status.FAILED
            and (
                is_unrestricted_admin
                or can_manage_material(user, item.material, managed_group_ids=managed_ids, token=token)
            )
        )
        serialized_items.append(
            {
                "id": item.pk,
                "material_id": item.material_id if mat_visible else None,
                "version_id": ver.pk if ver is not None else None,
                "version_number": ver.version_number if ver is not None else None,
                "original_name": item.original_name,
                "status": effective_status,
                "status_label": status_labels.get(effective_status, effective_status),
                "error_message": err_msg,
                "can_retry": can_retry,
            }
        )

    return api_json_response(
        {
            "batch_id": batch.pk,
            "title": batch.title,
            "created_at": iso_dt(batch.created_at),
            "total_count": len(serialized_items),
            "ready_count": ready_count,
            "pending_count": pending_count,
            "failed_count": failed_count,
            "is_terminal": pending_count == 0,
            "is_complete": pending_count == 0,
            "items": serialized_items,
        }
    )


def _folder_download_view(request, folder_id: int):
    user = request.agent_user
    token = request.agent_token
    folder = visible_folders(user, token=token).filter(pk=folder_id).first()
    if folder is None:
        return api_error("NOT_FOUND", "Folder not found.", status=404)

    include_manifest, err = _parse_optional_bool(
        request.GET.get("include_manifest"), field_name="include_manifest", default=False
    )
    if err is not None:
        return err
    include_bib, err = _parse_optional_bool(request.GET.get("include_bib"), field_name="include_bib", default=False)
    if err is not None:
        return err

    try:
        output, items = build_folder_archive_zip(
            user,
            folder,
            include_manifest=bool(include_manifest),
            include_bib=bool(include_bib),
            token=token,
        )
    except ValueError as exc:
        return api_error("PAYLOAD_TOO_LARGE", str(exc), status=413)
    except OSError:
        return api_error("NOT_FOUND", "One or more source files are unavailable.", status=404)

    audit_agent_api(
        request,
        "folder.download",
        folder,
        details={
            "count": len(items),
            "include_manifest": bool(include_manifest),
            "include_bib": bool(include_bib),
        },
    )
    response = FileResponse(output, as_attachment=True, filename=f"{folder.name}.zip", content_type="application/zip")
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _material_zip_entries_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = accessible_materials(user, token=token).select_related("current_version").filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    version = material.current_version
    if version is None or not version.original_file:
        return api_error("VALIDATION_ERROR", "Material has no attached file.", details={"material_id": material.pk})

    try:
        listing = list_zip_entries(version.original_file)
    except ValueError as exc:
        return api_error("VALIDATION_ERROR", str(exc), details={"material_id": material.pk})
    except OSError:
        return api_error("NOT_FOUND", "Material file is unavailable.", status=404)

    return api_json_response(
        {
            "material_id": material.pk,
            "version_id": version.pk,
            "version_number": version.version_number,
            **listing,
        }
    )


def _material_zip_entry_download_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = accessible_materials(user, token=token).select_related("current_version").filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    version = material.current_version
    if version is None or not version.original_file:
        return api_error("VALIDATION_ERROR", "Material has no attached file.", details={"material_id": material.pk})

    raw_path = strip_nul(request.GET.get("path", "")).strip()
    if not raw_path:
        return api_error("VALIDATION_ERROR", "Query parameter 'path' is required.", details={"field": "path"})

    as_download, err = _parse_optional_bool(request.GET.get("download"), field_name="download", default=True)
    if err is not None:
        return err

    try:
        response = build_zip_member_response(version.original_file, raw_path, download=bool(as_download))
    except FileNotFoundError:
        return api_error("NOT_FOUND", "Archive member not found.", status=404)
    except ValueError as exc:
        return api_error("VALIDATION_ERROR", str(exc), details={"field": "path"})
    except OSError:
        return api_error("NOT_FOUND", "Material file is unavailable.", status=404)

    audit_agent_api(
        request,
        "material.zip.member_download",
        material,
        details={"material_id": material.pk, "version_id": version.pk, "path": raw_path},
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _material_diff_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = accessible_materials(user, token=token).select_related("current_version").filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    versions = list(material.versions.defer("extracted_text").order_by("version_number", "pk"))
    by_num = {v.version_number: v for v in versions}

    v1_num, err = _parse_optional_int(request, "v1", min_value=1, max_value=100000)
    if err is not None:
        return err
    v2_num, err = _parse_optional_int(request, "v2", min_value=1, max_value=100000)
    if err is not None:
        return err
    context_lines, err = _parse_optional_int(request, "context", min_value=0, max_value=20)
    if err is not None:
        return err
    if context_lines is None:
        context_lines = 3

    if v1_num is None and v2_num is None:
        if len(versions) < 2:
            return api_error(
                "VALIDATION_ERROR",
                "At least two versions are required to diff, or pass v1 and v2.",
                details={"material_id": material.pk},
            )
        left_version = versions[-2]
        right_version = versions[-1]
    elif v1_num is None or v2_num is None:
        return api_error(
            "VALIDATION_ERROR",
            "Both v1 and v2 version numbers must be provided together.",
            details={"fields": ["v1", "v2"]},
        )
    else:
        left_version = by_num.get(v1_num)
        right_version = by_num.get(v2_num)
        if left_version is None or right_version is None:
            return api_error("NOT_FOUND", "Requested material version not found.", status=404)

    try:
        diff_payload = diff_material_versions(material, left_version, right_version, context_lines=context_lines)
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), status=400)
    except OSError:
        return api_error("NOT_FOUND", "One or more version files are unavailable.", status=404)

    return api_json_response({"material_id": material.pk, **diff_payload})


materials_list = agent_method_dispatch({"GET": ("read", _materials_list_view)})
materials_deleted = agent_method_dispatch({"GET": ("read", _materials_deleted_view)})
material_detail = agent_method_dispatch({"GET": ("read", _material_detail_view)})
material_text = agent_method_dispatch({"GET": ("read", _material_text_view)})
material_download = agent_method_dispatch({"GET": ("read", _material_download_view)})
material_zip_entries = agent_method_dispatch({"GET": ("read", _material_zip_entries_view)})
material_zip_entry_download = agent_method_dispatch({"GET": ("read", _material_zip_entry_download_view)})
material_diff = agent_method_dispatch({"GET": ("read", _material_diff_view)})
batch_detail = agent_method_dispatch({"GET": ("read", _batch_status_view)})
batch_status = agent_method_dispatch({"GET": ("read", _batch_status_view)})
project_tree = agent_method_dispatch({"GET": ("read", _project_tree_view)})
folder_download = agent_method_dispatch({"GET": ("read", _folder_download_view)})
workspace_starred = agent_method_dispatch({"GET": ("read", _workspace_starred_view)})
workspace_recent = agent_method_dispatch({"GET": ("read", _workspace_recent_view)})
saved_filters_list = agent_method_dispatch({"GET": ("read", _saved_filters_list_view)})
publications_list = agent_method_dispatch({"GET": ("read", _publications_list_view)})
