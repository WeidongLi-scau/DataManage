from django.conf import settings
from django.db.models import Q, prefetch_related_objects
from django.db.models.functions import Length, Substr

from ...models import (
    Material,
    MaterialRelation,
    MaterialVersion,
    RecentMaterialAccess,
    StarredMaterial,
)
from ...permissions import (
    _material_is_locked,
    accessible_collections,
    accessible_groups,
    accessible_materials,
    accessible_recycle_bin_materials,
    can_edit_material,
    can_manage_material,
    can_restore_deleted_material,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
)
from ...services.audit import audit_agent_api
from ...services.exports import search_export_response
from ...services.folders import build_folder_path_map
from ...services.graph import build_material_relation_graph
from ...services.material_query import (
    compute_contextual_facets,
    resolve_material_snippets,
    resolve_starred_ids,
)
from ...services.preview import TEXT_PREVIEW_EXTENSIONS, read_bounded_text
from ...services.search import (
    find_similar_materials,
    search_collection_candidate_materials,
)
from ...services.search.passages import get_version_matched_pages
from ...services.validation import MAX_DB_INT32, strip_nul
from ...services.watermark import is_watermark_required_for_material
from ...views._helpers import _version_token
from ...views.files import _build_file_response, _build_watermarked_pdf_response, _should_record_file_access
from ...views.materials._helpers import _build_suggested_metadata_card
from ..auth import api_error, api_json_response
from ..serializers import (
    iso_dt,
    serialize_material_detail,
    serialize_material_summary,
    serialize_user_summary,
)
from ._common import (
    _DELETED_MATERIAL_FIELDS,
    _MATERIAL_LIST_FIELDS,
    _enrich_publication_payload,
    _enrich_version_payload,
    _material_status_value,
    _paginate_sequence,
    _parse_fields_or_error,
    _parse_optional_bool,
    _parse_optional_int,
    _parse_pagination,
    _pkg_attr,
    _query_and_filter_materials,
    _user_access_context,
)


def _materials_list_view(request):
    user = request.agent_user
    token = request.agent_token
    _, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)
    is_admin = allowed_group_ids is None

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    fields, err = _parse_fields_or_error(request, allowed_fields=_MATERIAL_LIST_FIELDS)
    if err is not None:
        return err

    include_facets, err = _parse_optional_bool(
        request.GET.get("include_facets"), field_name="include_facets", default=False
    )
    if err is not None:
        return err

    res, err = _pkg_attr("_query_and_filter_materials", _query_and_filter_materials)(
        request,
        user=user,
        token=token,
        is_admin=is_admin,
        allowed_group_ids=allowed_group_ids,
        allowed_group_id_set=allowed_group_id_set,
        allowed_collection_id_set=allowed_collection_id_set,
        fields=fields,
        paginate=True,
        page=page,
        page_size=page_size,
    )
    if err is not None:
        return err

    query = res["query"]
    raw_record_type = res["raw_record_type"]
    folder_pk = res["folder_pk"]
    folder_path_map = res["folder_path_map"]
    need_folder = res["need_folder"]
    need_snippets = res["need_snippets"]
    page_items = res["page_items"]
    pagination = res["pagination"]
    meili_snippets = res["meili_snippets"]
    results = res["results"]

    if page_items is None:
        page_items, pagination = _paginate_sequence(results, page, page_size)
        if isinstance(results, list) and page_items:
            prefetch_related_objects(page_items, "groups", "current_version__created_by")

    if folder_pk is None and need_folder and page_items:
        folder_path_map = _pkg_attr("build_folder_path_map", build_folder_path_map)(
            [item.folder_id for item in page_items if item.folder_id]
        )

    starred_ids = _pkg_attr("resolve_starred_ids", resolve_starred_ids)(user, page_items)
    compute_snippets = bool(query and page_items and need_snippets)
    resolved_snippets = (
        _pkg_attr("resolve_material_snippets", resolve_material_snippets)(
            page_items, query, meili_snippets=meili_snippets
        )
        if compute_snippets
        else {}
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
        _enrich_publication_payload(entry, item)
        serialized_items.append(entry)

    payload = {"items": serialized_items, "pagination": pagination}
    if include_facets:
        payload["facets"] = _pkg_attr("compute_contextual_facets", compute_contextual_facets)(
            user,
            record_type=raw_record_type,
            allowed_group_ids=allowed_group_ids,
            token=token,
        )
    return api_json_response(payload)


def _materials_export_view(request):
    user = request.agent_user
    token = request.agent_token
    is_admin, allowed_group_ids, allowed_group_id_set, allowed_collection_id_set = _user_access_context(
        user, token=token
    )

    fmt = strip_nul(request.GET.get("format") or "csv").strip().lower()
    if fmt not in {"csv", "xlsx"}:
        return api_error(
            "VALIDATION_ERROR",
            f"Unsupported export format: {fmt!r}.",
            details={"field": "format", "allowed_formats": ["csv", "xlsx"]},
        )

    res, err = _pkg_attr("_query_and_filter_materials", _query_and_filter_materials)(
        request,
        user=user,
        token=token,
        is_admin=is_admin,
        allowed_group_ids=allowed_group_ids,
        allowed_group_id_set=allowed_group_id_set,
        allowed_collection_id_set=allowed_collection_id_set,
        fields=None,
        paginate=False,
    )
    if err is not None:
        return err

    results = res["results"]
    folder_pk = res["folder_pk"]
    folder_path_map = res["folder_path_map"]
    cfg = _pkg_attr("settings", settings)
    max_rows = max(1, int(getattr(cfg, "SEARCH_EXPORT_MAX_ROWS", 2000)))

    acc_mats_fn = _pkg_attr("accessible_materials", accessible_materials)
    if isinstance(results, list):
        if len(results) > max_rows:
            return api_error(
                "VALIDATION_ERROR",
                f"Too many materials to export (max {max_rows}).",
                details={"max_rows": max_rows, "total": len(results)},
            )
        matched_ids = [item.pk for item in results]
        hydrated_by_id = {
            m.pk: m
            for m in acc_mats_fn(user, token=token)
            .filter(pk__in=matched_ids)
            .select_related(
                "current_version",
                "uploaded_by",
                "category",
                "folder",
                "folder__group",
                "publication",
                "publication__journal",
            )
            .defer("current_version__extracted_text")
            .prefetch_related("groups")
        }
        export_items = [hydrated_by_id[mid] for mid in matched_ids if mid in hydrated_by_id]
    else:
        export_qs = results.defer("current_version__extracted_text")
        export_items = list(export_qs[: max_rows + 1])
        if len(export_items) > max_rows:
            return api_error(
                "VALIDATION_ERROR",
                f"Too many materials to export (max {max_rows}).",
                details={"max_rows": max_rows},
            )

    if folder_pk is None and export_items:
        folder_path_map = _pkg_attr("build_folder_path_map", build_folder_path_map)(
            [item.folder_id for item in export_items if item.folder_id]
        )

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "publication.export",
        details={
            "scope": "search",
            "format": fmt,
            "count": len(export_items),
        },
    )
    return _pkg_attr("search_export_response", search_export_response)(
        export_items,
        fmt,
        user=user,
        allowed_group_ids=allowed_group_id_set,
        folder_path_map=folder_path_map,
    )


def _material_detail_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    _, _, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

    material = (
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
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

    _pkg_attr("RecentMaterialAccess", RecentMaterialAccess).record(user, material)
    can_manage = _pkg_attr("can_manage_material", can_manage_material)(user, material, token=token)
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

    relation_pairs = MaterialRelation.relation_pairs_for(
        material, _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    )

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
    _enrich_publication_payload(detail_payload, material)
    return api_json_response(detail_payload)


def _material_text_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        _pkg_attr("accessible_materials", accessible_materials)(user, include_extracted_text=False, token=token)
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

    cfg = _pkg_attr("settings", settings)
    max_slice = max(1, int(getattr(cfg, "AGENT_API_MAX_TEXT_SLICE", 50000)))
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
            full_text, truncated_at_extraction, _ = _pkg_attr("read_bounded_text", read_bounded_text)(
                version.original_file
            )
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
    material = (
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
        .select_related("current_version", "folder__group")
        .prefetch_related("groups")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    if version_id is not None:
        version = material.versions.filter(pk=version_id).defer("extracted_text").first()
    else:
        version = material.current_version
    if not version or not version.original_file:
        return api_error("NOT_FOUND", "Material file not found.", status=404)

    try:
        if (version.extension or "").lower() == ".pdf" and _pkg_attr(
            "is_watermark_required_for_material", is_watermark_required_for_material
        )(material):
            response = _pkg_attr("_build_watermarked_pdf_response", _build_watermarked_pdf_response)(
                request,
                version.original_file,
                filename=version.original_name,
                as_attachment=True,
            )
        else:
            response = _pkg_attr("_build_file_response", _build_file_response)(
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

    if _pkg_attr("_should_record_file_access", _should_record_file_access)(
        response, user_id=user.pk, version_id=version.pk, kind="api_download"
    ):
        _pkg_attr("RecentMaterialAccess", RecentMaterialAccess).record(user, material)
        _pkg_attr("audit_agent_api", audit_agent_api)(
            request,
            "material.download",
            material,
            details={"version": version.version_number, "version_id": version.pk},
        )
    return response


def _material_preview_page_matches_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
        .select_related(None)
        .prefetch_related(None)
        .only("id", "current_version_id")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    version_id, err = _parse_optional_int(request, "version_id", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err

    q = strip_nul(request.GET.get("q") or "").strip()[:200]
    if version_id is not None:
        if not MaterialVersion.objects.filter(pk=version_id, material_id=material.pk).exists():
            return api_error("NOT_FOUND", "Material version not found.", status=404)
        target_version_id = version_id
    else:
        if material.current_version_id is None:
            return api_json_response(
                {
                    "material_id": material.pk,
                    "version_id": None,
                    "query": q,
                    "total_matched_pages": 0,
                    "matches": [],
                }
            )
        target_version_id = material.current_version_id

    matches = _pkg_attr("get_version_matched_pages", get_version_matched_pages)(target_version_id, q) if q else []
    return api_json_response(
        {
            "material_id": material.pk,
            "version_id": target_version_id,
            "query": q,
            "total_matched_pages": len(matches),
            "matches": matches,
        }
    )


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
        _pkg_attr("accessible_recycle_bin_materials", accessible_recycle_bin_materials)(user, token=token)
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
        _pkg_attr("build_folder_path_map", build_folder_path_map)(
            [item.folder_id for item in page_items if item.folder_id and item.folder and item.folder.deleted_at is None]
        )
        if need_folder and page_items
        else {}
    )
    starred_ids = _pkg_attr("resolve_starred_ids", resolve_starred_ids)(user, page_items)
    managed_ids = _pkg_attr("managed_group_id_set", managed_group_id_set)(user, token=token)
    can_restore_fn = _pkg_attr("can_restore_deleted_material", can_restore_deleted_material)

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
                "can_restore": can_restore_fn(user, item, managed_group_ids=managed_ids, token=token),
            },
        )
        if "current_version" in entry:
            _enrich_version_payload(entry["current_version"], item.current_version)
        serialized_items.append(entry)

    return api_json_response({"items": serialized_items, "pagination": pagination})


def _material_similar_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = _pkg_attr("accessible_materials", accessible_materials)(user, token=token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    limit, err = _parse_optional_int(request, "limit", min_value=1, max_value=20)
    if err is not None:
        return err
    eff_limit = limit if limit is not None else 5

    similar = _pkg_attr("find_similar_materials", find_similar_materials)(material, user, token=token, limit=eff_limit)
    allowed_group_id_set = set(
        _pkg_attr("accessible_groups", accessible_groups)(user, token=token).values_list("pk", flat=True)
    )
    allowed_collection_id_set = set(
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token).values_list("pk", flat=True)
    )
    if similar:
        prefetch_related_objects(similar, "collections", "current_version__created_by")
    folder_path_map = _pkg_attr("build_folder_path_map", build_folder_path_map)(
        [item.folder_id for item in similar if item.folder_id]
    )
    starred_ids = _pkg_attr("resolve_starred_ids", resolve_starred_ids)(user, similar)

    items = []
    for item in similar:
        entry = serialize_material_summary(
            item,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            extra_fields={
                "has_file": item.current_version_id is not None,
                "status": _material_status_value(item),
                "lifecycle_status": item.lifecycle_status,
                "is_locked": bool(item.is_locked),
            },
        )
        if "current_version" in entry:
            _enrich_version_payload(entry["current_version"], item.current_version)
        _enrich_publication_payload(entry, item)
        items.append(entry)

    return api_json_response({"material_id": material.pk, "items": items})


def _material_graph_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = _pkg_attr("accessible_materials", accessible_materials)(user, token=token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    hops, err = _parse_optional_int(request, "hops", min_value=1, max_value=2)
    if err is not None:
        return err
    graph = _pkg_attr("build_material_relation_graph", build_material_relation_graph)(
        material, user, token=token, hops=hops or 1
    )
    return api_json_response({"material_id": material.pk, **graph})


def _collection_candidate_materials_view(request, collection_id: int):
    user = request.agent_user
    token = request.agent_token
    collection = (
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token).filter(pk=collection_id).first()
    )
    if collection is None:
        return api_error("NOT_FOUND", "Collection not found.", status=404)

    q = strip_nul(request.GET.get("q") or "").strip()[:120]
    limit, err = _parse_optional_int(request, "limit", min_value=1, max_value=50)
    if err is not None:
        return err
    eff_limit = limit if limit is not None else 20

    candidates = _pkg_attr("search_collection_candidate_materials", search_collection_candidate_materials)(
        collection, user, query=q, token=token, limit=eff_limit
    )
    allowed_group_id_set = set(
        _pkg_attr("accessible_groups", accessible_groups)(user, token=token).values_list("pk", flat=True)
    )
    allowed_collection_id_set = set(
        _pkg_attr("accessible_collections", accessible_collections)(user, token=token).values_list("pk", flat=True)
    )
    if candidates:
        prefetch_related_objects(candidates, "groups", "collections", "current_version__created_by")
    folder_path_map = _pkg_attr("build_folder_path_map", build_folder_path_map)(
        [item.folder_id for item in candidates if item.folder_id]
    )
    starred_ids = _pkg_attr("resolve_starred_ids", resolve_starred_ids)(user, candidates)

    items = []
    for item in candidates:
        entry = serialize_material_summary(
            item,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            starred_ids=starred_ids,
            folder_path_map=folder_path_map,
            extra_fields={
                "has_file": item.current_version_id is not None,
                "status": _material_status_value(item),
                "lifecycle_status": item.lifecycle_status,
                "is_locked": bool(item.is_locked),
                "extension": item.extension,
                "original_name": item.original_name,
            },
        )
        if "current_version" in entry:
            _enrich_version_payload(entry["current_version"], item.current_version)
        _enrich_publication_payload(entry, item)
        items.append(entry)

    return api_json_response(
        {
            "collection_id": collection.pk,
            "query": q,
            "items": items,
            "results": items,
        }
    )


def _materials_suggested_metadata_view(request):
    user = request.agent_user
    token = request.agent_token
    if _pkg_attr("is_restricted_security_role", is_restricted_security_role)(user):
        return api_error(
            "PERMISSION_DENIED",
            "Security roles cannot access or review the suggested metadata queue.",
            status=403,
        )

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    group_pk, err = _parse_optional_int(request, "group")
    if err is not None:
        return err

    _, allowed_group_ids, allowed_group_id_set, _ = _user_access_context(user, token=token)
    is_admin = is_unrestricted_staff(user, token=token)
    if group_pk is not None:
        group_ok = (
            _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_pk).exists()
            if is_admin
            else (group_pk in allowed_group_id_set)
        )
        if not group_ok:
            return api_error("NOT_FOUND", "Project group not found.", status=404)

    query_text = strip_nul(request.GET.get("q") or "").strip()[:120]
    managed_ids = (
        None if is_admin else (_pkg_attr("managed_group_id_set", managed_group_id_set)(user, token=token) or set())
    )

    qs = (
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
        .filter(deleted_at__isnull=True, current_version__isnull=False)
        .exclude(current_version__suggested_metadata={})
        .exclude(current_version__suggested_metadata__isnull=True)
        .select_related(
            "folder",
            "folder__group",
            "folder__parent",
            "current_version",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
        .order_by("-updated_at", "-pk")
    )
    if group_pk is not None:
        qs = qs.filter(groups__id=group_pk).distinct()
    if query_text:
        qs = qs.filter(Q(title__icontains=query_text) | Q(publication__authors__icontains=query_text))

    entries = []
    for mat in qs[:250]:
        ver = mat.current_version
        sugg_raw = getattr(ver, "suggested_metadata", None)
        if not isinstance(sugg_raw, dict) or not sugg_raw or sugg_raw.get("queue_dismissed"):
            continue
        if not can_edit_material(user, mat, managed_group_ids=managed_ids, token=token):
            continue
        card = _build_suggested_metadata_card(mat, ver)
        if not card or not card.get("fields"):
            continue
        blank_fields = [f for f in card["fields"] if f["is_blank"]]
        if not blank_fields:
            continue
        existing_fields = [f for f in card["fields"] if not f["is_blank"]]
        is_archived = mat.lifecycle_status == Material.LifecycleStatus.ARCHIVED
        is_locked = _material_is_locked(mat) or (
            is_archived
            and not _pkg_attr("can_manage_material", can_manage_material)(
                user, mat, managed_group_ids=managed_ids, token=token
            )
        )
        visible_gids = sorted(
            g.pk for g in mat.groups.all() if allowed_group_id_set is None or g.pk in allowed_group_id_set
        )
        entries.append(
            {
                "material_id": mat.pk,
                "title": mat.title,
                "record_type": mat.record_type,
                "version_id": ver.pk,
                "version_number": ver.version_number,
                "group_ids": visible_gids,
                "source_label": str(sugg_raw.get("enriched_source") or sugg_raw.get("source") or "提取"),
                "is_locked": is_locked,
                "updated_at": iso_dt(mat.updated_at),
                "expected_updated_at": _version_token(mat.updated_at),
                "version_token": _version_token(mat.updated_at),
                "blank_fields": [
                    {
                        "key": f["key"],
                        "label": f["label"],
                        "suggested_value": f["suggested_value"],
                        "current_value": f.get("current_value", ""),
                        "is_blank": True,
                    }
                    for f in blank_fields
                ],
                "existing_fields": [
                    {
                        "key": f["key"],
                        "label": f["label"],
                        "suggested_value": f["suggested_value"],
                        "current_value": f.get("current_value", ""),
                        "is_blank": False,
                    }
                    for f in existing_fields
                ],
            }
        )

    page_items, pagination = _paginate_sequence(entries, page, page_size)
    return api_json_response({"ok": True, "items": page_items, "pagination": pagination})


__all__ = [
    "_collection_candidate_materials_view",
    "_material_detail_view",
    "_material_download_view",
    "_material_graph_view",
    "_material_preview_page_matches_view",
    "_material_similar_view",
    "_material_text_view",
    "_materials_deleted_view",
    "_materials_export_view",
    "_materials_list_view",
    "_materials_suggested_metadata_view",
]
