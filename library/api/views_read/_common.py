import sys

from django.conf import settings
from django.core.paginator import Paginator

from ...models import Material
from ...permissions import (
    accessible_collections,
    accessible_groups,
    is_restricted_security_role,
)
from ...services.bibliography import AUTHOR_ROLE_FILTER_VALUES
from ...services.folders import folder_choices
from ...services.material_query import (
    MATERIAL_SORT_KEYS,
    VALID_LIFECYCLE_STATUS_FILTERS,
    VALID_MATERIAL_STATUS_FILTERS,
    PublicationFilterValidationError,
    apply_material_list_filters,
    apply_material_list_sort,
    apply_material_queryset_filters,
    apply_material_queryset_sort,
    build_meili_material_filters,
    effective_document_date,
    map_sort_to_meili,
    normalize_cas_partition,
    normalize_ccf_rank,
    parse_year_bound,
    validate_year_range,
)
from ...services.material_query import SAFE_EXTENSION_RE as _SAFE_EXTENSION_RE
from ...services.search import search_materials, search_materials_page
from ...services.validation import MAX_DB_INT32, parse_ascii_int, parse_safe_date, strip_nul
from ...templatetags.library_extras import split_tags
from ...views._helpers import _is_search_materials_patched
from ..auth import api_error
from ..serializers import MATERIAL_SUMMARY_FIELDS, FieldsValidationError, parse_fields_param

_MATERIAL_ALLOWED_SORTS = MATERIAL_SORT_KEYS - {"relevance"}
_PUBLICATION_EXPORT_FORMATS = frozenset({"json", "bibtex", "gbt7714", "apa", "ris", "csljson", "ieee", "csv", "xlsx"})
_RECENT_TABS = frozenset({"all", "personal", "team"})
_MATERIAL_LIST_FIELDS = MATERIAL_SUMMARY_FIELDS | frozenset({"has_file", "status", "lifecycle_status", "is_locked"})
_DELETED_MATERIAL_FIELDS = _MATERIAL_LIST_FIELDS | frozenset({"deleted_at", "deleted_by", "can_restore"})

_item_document_date = effective_document_date
_apply_list_sort = apply_material_list_sort


def _pkg_attr(name: str, default=None):
    pkg = sys.modules.get("library.api.views_read")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    return default


def _enrich_version_payload(ver_dict: dict | None, version_obj) -> dict | None:
    if ver_dict is not None and version_obj is not None:
        ver_dict["change_note"] = version_obj.change_note or ""
        ver_dict["version_label"] = version_obj.version_label or ""
    return ver_dict


def _enrich_publication_payload(entry: dict, material) -> dict:
    pub_payload = entry.get("publication")
    if not isinstance(pub_payload, dict) or material.record_type != Material.RecordType.PUBLICATION:
        return entry
    pub = getattr(material, "publication", None)
    if pub is None:
        return entry
    journal = getattr(pub, "journal", None) if getattr(pub, "journal_id", None) else None
    pub_payload["cas_partition"] = journal.cas_partition if journal else ""
    pub_payload["ccf_rank"] = journal.ccf_rank if journal else ""
    pub_payload["impact_factor"] = (
        float(journal.impact_factor) if (journal and journal.impact_factor is not None) else None
    )
    pub_payload["issn"] = journal.issn if journal else ""
    pub_payload["entry_type"] = getattr(pub, "entry_type", "") or ""
    pub_payload["citation_key"] = getattr(pub, "citation_key", "") or ""
    pub_payload["booktitle"] = getattr(pub, "booktitle", "") or ""
    pub_payload["publisher"] = getattr(pub, "publisher", "") or ""
    pub_payload["journal"] = (
        {
            "id": journal.pk,
            "name": journal.name,
            "abbreviation": journal.abbreviation,
            "cas_partition": journal.cas_partition,
            "ccf_rank": journal.ccf_rank,
            "impact_factor": float(journal.impact_factor) if journal.impact_factor is not None else None,
            "issn": journal.issn,
        }
        if journal
        else None
    )
    return entry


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
    is_unrestricted = bool(
        (user.is_staff or user.is_superuser)
        and not (token is not None and token.is_group_scoped)
        and not _pkg_attr("is_restricted_security_role", is_restricted_security_role)(user)
    )
    if is_unrestricted:
        return True, None, None, None
    allowed_group_ids = list(
        _pkg_attr("accessible_groups", accessible_groups)(user, token=token).values_list("pk", flat=True)
    )
    allowed_group_id_set = set(allowed_group_ids)
    allowed_collection_id_set = set(
        _pkg_attr("accessible_collections", accessible_collections)(
            user, allowed_group_ids=allowed_group_ids, token=token
        ).values_list("pk", flat=True)
    )
    return False, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set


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


def _query_and_filter_materials(
    request,
    *,
    user,
    token,
    is_admin: bool,
    allowed_group_ids,
    allowed_group_id_set,
    allowed_collection_id_set,
    fields=None,
    paginate: bool = True,
    page: int = 1,
    page_size: int = 20,
):
    query = strip_nul(request.GET.get("q", "")).strip()[:200]
    raw_type_param = strip_nul(request.GET.get("type", "")).strip().lower()
    raw_ext = raw_type_param.lstrip(".")
    if raw_type_param and (not raw_ext or not _SAFE_EXTENSION_RE.fullmatch(raw_ext)):
        return None, api_error(
            "VALIDATION_ERROR", "Invalid file extension filter.", status=400, details={"field": "type"}
        )

    raw_record_type = strip_nul(request.GET.get("record_type", "")).strip()
    if raw_record_type and raw_record_type not in dict(Material.RecordType.choices):
        return None, api_error("VALIDATION_ERROR", "Invalid record_type filter.", details={"field": "record_type"})

    raw_sort = strip_nul(request.GET.get("sort", "")).strip()
    if raw_sort and raw_sort not in _MATERIAL_ALLOWED_SORTS:
        return None, api_error(
            "VALIDATION_ERROR",
            "Invalid sort parameter.",
            details={"field": "sort", "allowed_sorts": sorted(_MATERIAL_ALLOWED_SORTS)},
        )
    effective_sort = raw_sort or ("" if query else "-created_at")

    recursive, err = _parse_optional_bool(request.GET.get("recursive"), field_name="recursive", default=True)
    if err is not None:
        return None, err
    starred_filter, err = _parse_optional_bool(request.GET.get("starred"), field_name="starred", default=None)
    if err is not None:
        return None, err
    has_file, err = _parse_optional_bool(request.GET.get("has_file"), field_name="has_file", default=None)
    if err is not None:
        return None, err
    raw_status = strip_nul(request.GET.get("status", "")).strip().lower()
    if raw_status and raw_status not in VALID_MATERIAL_STATUS_FILTERS:
        return None, api_error(
            "VALIDATION_ERROR",
            "Invalid status filter.",
            details={"field": "status", "allowed_values": sorted(VALID_MATERIAL_STATUS_FILTERS)},
        )
    lifecycle_status = strip_nul(request.GET.get("lifecycle_status", "")).strip().lower()
    if lifecycle_status and lifecycle_status not in VALID_LIFECYCLE_STATUS_FILTERS:
        return None, api_error(
            "VALIDATION_ERROR",
            "Invalid lifecycle_status filter.",
            details={"field": "lifecycle_status", "allowed_values": sorted(VALID_LIFECYCLE_STATUS_FILTERS)},
        )
    legal_status = strip_nul(request.GET.get("legal_status", "")).strip()[:80]
    project_stage = strip_nul(request.GET.get("project_stage", "")).strip()[:80]
    degree_level = strip_nul(request.GET.get("degree_level", "")).strip()[:80]
    semester = strip_nul(request.GET.get("semester", "")).strip()[:80]

    group_pk, err = _parse_optional_int(request, "group")
    if err is not None:
        return None, err
    folder_pk, err = _parse_optional_int(request, "folder")
    if err is not None:
        return None, err
    category_pk, err = _parse_optional_int(request, "category")
    if err is not None:
        return None, err
    collection_pk, err = _parse_optional_int(request, "collection")
    if err is not None:
        return None, err
    uploader_pk, err = _parse_optional_int(request, "uploader")
    if err is not None:
        return None, err
    year_int, err = _parse_optional_int(request, "year", min_value=1, max_value=9999)
    if err is not None:
        return None, err

    uploaded_after, err = _parse_optional_date(request, "after")
    if err is not None:
        return None, err
    uploaded_before, err = _parse_optional_date(request, "before")
    if err is not None:
        return None, err
    document_after, err = _parse_optional_date(request, "document_after")
    if err is not None:
        return None, err
    document_before, err = _parse_optional_date(request, "document_before")
    if err is not None:
        return None, err

    author_filter = strip_nul(request.GET.get("author", "")).strip()[:200]
    author_role_filter = strip_nul(request.GET.get("author_role", "")).strip()
    if author_role_filter and author_role_filter not in AUTHOR_ROLE_FILTER_VALUES:
        return None, api_error(
            "VALIDATION_ERROR",
            "Invalid author_role filter.",
            details={"field": "author_role", "allowed_values": sorted(AUTHOR_ROLE_FILTER_VALUES)},
        )
    journal_filter = strip_nul(request.GET.get("journal", "")).strip()[:200]
    try:
        cas_partition, _ = normalize_cas_partition(request.GET.get("cas_partition", ""), allow_unclassified=True)
        ccf_rank = normalize_ccf_rank(request.GET.get("ccf_rank", ""), allow_unclassified=True)
        year_from = parse_year_bound(request.GET.get("year_from"), field_name="year_from")
        year_to = parse_year_bound(request.GET.get("year_to"), field_name="year_to")
        validate_year_range(year_from, year_to)
    except PublicationFilterValidationError as exc:
        return None, api_error("VALIDATION_ERROR", exc.message, details={"field": exc.field})
    volume_filter = strip_nul(request.GET.get("volume", "")).strip()[:80]
    issue_filter = strip_nul(request.GET.get("issue", "")).strip()[:80]
    doi_filter = strip_nul(request.GET.get("doi", "")).strip()[:255]
    tag_filters = _parse_tag_filters(request)

    acc_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    acc_cols_fn = _pkg_attr("accessible_collections", accessible_collections)
    folder_choices_fn = _pkg_attr("folder_choices", folder_choices)

    if group_pk is not None:
        group_ok = (
            acc_groups_fn(user, token=token).filter(pk=group_pk).exists()
            if is_admin
            else (group_pk in allowed_group_id_set)
        )
        if not group_ok:
            return None, api_error("NOT_FOUND", "Project group not found.", status=404)

    need_folder = fields is None or "folder" in fields
    folder_ids = set()
    if folder_pk is not None:
        folder_options = folder_choices_fn(user, allowed_group_ids=allowed_group_ids, token=token)
        folder_map = {f.pk: f for f in folder_options}
        folder_path_map = {f.pk: f"{f.group.name} / {f.display_path}" for f in folder_options}
        selected_folder = folder_map.get(folder_pk)
        if selected_folder is None or (group_pk is not None and selected_folder.group_id != group_pk):
            return None, api_error("NOT_FOUND", "Folder not found.", status=404)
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
            acc_cols_fn(user, token=token).filter(pk=collection_pk).exists()
            if is_admin
            else (collection_pk in allowed_collection_id_set)
        )
        if not collection_ok:
            return None, api_error("NOT_FOUND", "Collection not found.", status=404)

    meili_filters = _pkg_attr("build_meili_material_filters", build_meili_material_filters)(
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
        year_from=year_from,
        year_to=year_to,
        author_role_filter=author_role_filter,
        cas_partition=cas_partition,
        ccf_rank=ccf_rank,
        has_file=has_file,
        status_filter=raw_status,
        lifecycle_status=lifecycle_status,
        legal_status=legal_status,
        project_stage=project_stage,
        degree_level=degree_level,
        semester=semester,
        tag_filters=tag_filters,
    )
    meili_sort = _pkg_attr("map_sort_to_meili", map_sort_to_meili)(effective_sort, has_query=bool(query))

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

    cfg = _pkg_attr("settings", settings)
    is_patched_fn = _pkg_attr("_is_search_materials_patched", _is_search_materials_patched)
    search_page_fn = _pkg_attr("search_materials_page", search_materials_page)
    search_fn = _pkg_attr("search_materials", search_materials)

    if (
        paginate
        and query
        and not has_db_only_filters
        and effective_sort in supported_meili_sorts
        and not is_patched_fn()
        and cfg.MEILI_ENABLED
    ):
        paged_res = search_page_fn(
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
            results = search_fn(user, query, meili_filters=meili_filters, meili_sort=meili_sort, token=token)
        else:
            results = search_fn(user, "", token=token)

    if page_items is None and isinstance(results, list):
        results = _pkg_attr("apply_material_list_filters", apply_material_list_filters)(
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
            year_from=year_from,
            year_to=year_to,
            author_filter=author_filter,
            author_role_filter=author_role_filter,
            journal_filter=journal_filter,
            cas_partition=cas_partition,
            ccf_rank=ccf_rank,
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
            results = _pkg_attr("_apply_list_sort", _apply_list_sort)(results, effective_sort)
    elif page_items is None:
        results = _pkg_attr("apply_material_queryset_filters", apply_material_queryset_filters)(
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
            year_from=year_from,
            year_to=year_to,
            author_filter=author_filter,
            author_role_filter=author_role_filter,
            journal_filter=journal_filter,
            cas_partition=cas_partition,
            ccf_rank=ccf_rank,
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
        results = _pkg_attr("apply_material_queryset_sort", apply_material_queryset_sort)(results, db_sort)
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

    return {
        "query": query,
        "raw_record_type": raw_record_type,
        "folder_pk": folder_pk,
        "folder_path_map": folder_path_map,
        "need_folder": need_folder,
        "need_snippets": need_snippets,
        "page_items": page_items,
        "pagination": pagination,
        "meili_snippets": meili_snippets,
        "results": results,
    }, None


__all__ = [
    "MAX_DB_INT32",
    "_DELETED_MATERIAL_FIELDS",
    "_MATERIAL_ALLOWED_SORTS",
    "_MATERIAL_LIST_FIELDS",
    "_PUBLICATION_EXPORT_FORMATS",
    "_RECENT_TABS",
    "_SAFE_EXTENSION_RE",
    "_apply_list_sort",
    "_enrich_publication_payload",
    "_enrich_version_payload",
    "_item_document_date",
    "_material_status_value",
    "_paginate_sequence",
    "_parse_fields_or_error",
    "_parse_optional_bool",
    "_parse_optional_date",
    "_parse_optional_int",
    "_parse_pagination",
    "_parse_tag_filters",
    "_pkg_attr",
    "_query_and_filter_materials",
    "_user_access_context",
]
