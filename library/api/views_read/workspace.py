from django.db.models import F, Q
from django.http import FileResponse

from ...models import Material, MaterialVersion, RecentMaterialAccess, SavedFilter, UploadBatch
from ...permissions import (
    accessible_groups,
    accessible_materials,
    can_manage_material,
    is_restricted_security_role,
    managed_group_id_set,
)
from ...services.audit import audit_agent_api
from ...services.bibliography import build_author_filter_q, build_journal_filter_q, match_author_roles_from_query
from ...services.exports import build_folder_archive_zip
from ...services.folders import (
    build_folder_path_map,
    can_create,
    folder_choices,
    folder_material_counts,
    visible_folders,
)
from ...services.notifications import (
    accessible_notifications,
    sanitize_notifications_for_user,
    unread_notification_count,
)
from ...services.search import search_passages_page
from ...services.validation import MAX_DB_INT32, strip_nul
from ...views.workspace import VALID_SAVED_FILTER_SCOPES, parse_saved_filter_scope
from ..auth import api_error, api_json_response
from ..serializers import (
    STARRED_SUMMARY_FIELDS,
    iso_dt,
    serialize_folder,
    serialize_group_summary,
    serialize_material_summary,
    serialize_saved_filter,
    serialize_user_summary,
)
from ._common import (
    _MATERIAL_LIST_FIELDS,
    _RECENT_TABS,
    _paginate_sequence,
    _parse_fields_or_error,
    _parse_optional_bool,
    _parse_optional_int,
    _parse_pagination,
    _pkg_attr,
    _user_access_context,
)


def _project_tree_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)

    root_folder_pk, err = _parse_optional_int(request, "folder_id", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err

    all_folders = _pkg_attr("folder_choices", folder_choices)(user, group, group_verified=True, token=token)
    by_id = {folder.pk: folder for folder in all_folders}
    if root_folder_pk is not None and root_folder_pk not in by_id:
        return api_error("NOT_FOUND", "Folder not found.", status=404)

    direct_counts, subtree_counts = _pkg_attr("folder_material_counts", folder_material_counts)(
        user, all_folders, token=token
    )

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
            "can_create_folder": _pkg_attr("can_create", can_create)(user, group, token=token),
            "root_folder_id": root_folder_pk,
            "total_folders": len(all_folders),
            "tree": tree,
        }
    )


def _workspace_starred_view(request):
    user = request.agent_user
    token = request.agent_token
    _, _, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    fields, err = _parse_fields_or_error(request, allowed_fields=STARRED_SUMMARY_FIELDS)
    if err is not None:
        return err

    query = strip_nul(request.GET.get("q", "")).strip()[:120]
    qs = (
        _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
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
        _pkg_attr("build_folder_path_map", build_folder_path_map)(
            [item.folder_id for item in page_items if item.folder_id]
        )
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
    _, _, allowed_group_id_set, allowed_collection_id_set = _user_access_context(user, token=token)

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

    accessible_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    recent_cls = _pkg_attr("RecentMaterialAccess", RecentMaterialAccess)
    personal_qs = (
        recent_cls.objects.filter(user=user, material__in=accessible_qs)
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
        recent_cls.objects.filter(material__in=accessible_qs)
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
    from ...models import StarredMaterial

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
        folder_path_map = _pkg_attr("build_folder_path_map", build_folder_path_map)(recent_folder_ids)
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
    qs = SavedFilter.objects.filter(user=request.agent_user)
    raw_scope = request.GET.get("scope")
    if raw_scope is not None and strip_nul(raw_scope).strip():
        scope_val = parse_saved_filter_scope(raw_scope, default=None)
        if scope_val is None:
            return api_error(
                "VALIDATION_ERROR",
                "Invalid scope parameter (expected home or publications).",
                details={"field": "scope", "allowed_values": sorted(VALID_SAVED_FILTER_SCOPES)},
            )
        qs = qs.filter(scope=scope_val)
    filters = list(qs.order_by("-updated_at", "-pk"))
    return api_json_response(
        {
            "items": [serialize_saved_filter(sf) for sf in filters],
            "count": len(filters),
        }
    )


def _batch_status_view(request, batch_id: int):
    user = request.agent_user
    token = request.agent_token
    batch = UploadBatch.objects.select_related("created_by").filter(pk=batch_id).first()
    is_unrestricted_admin = bool(
        (user.is_staff or user.is_superuser)
        and not _pkg_attr("is_restricted_security_role", is_restricted_security_role)(user)
        and not (token is not None and token.is_group_scoped)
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
            _pkg_attr("accessible_materials", accessible_materials)(user, include_deleted=True, token=token)
            .filter(pk__in=mat_ids)
            .values_list("pk", flat=True)
        )
        if mat_ids
        else set()
    )
    managed_ids = (
        None if is_unrestricted_admin else _pkg_attr("managed_group_id_set", managed_group_id_set)(user, token=token)
    )
    status_labels = dict(MaterialVersion.Status.choices)
    can_manage_fn = _pkg_attr("can_manage_material", can_manage_material)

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
                is_unrestricted_admin or can_manage_fn(user, item.material, managed_group_ids=managed_ids, token=token)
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
    folder = _pkg_attr("visible_folders", visible_folders)(user, token=token).filter(pk=folder_id).first()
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
        output, items = _pkg_attr("build_folder_archive_zip", build_folder_archive_zip)(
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

    _pkg_attr("audit_agent_api", audit_agent_api)(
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


def _notifications_list_view(request):
    user = request.agent_user
    token = request.agent_token
    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    unread_only, err = _parse_optional_bool(request.GET.get("unread_only"), field_name="unread_only", default=False)
    if err is not None:
        return err

    qs = _pkg_attr("accessible_notifications", accessible_notifications)(user, token=token).select_related(
        "actor", "group", "material"
    )
    if unread_only:
        qs = qs.filter(is_read=False)

    page_items, pagination = _paginate_sequence(qs, page, page_size)
    items = _pkg_attr("sanitize_notifications_for_user", sanitize_notifications_for_user)(user, page_items, token=token)
    unread_count = _pkg_attr("unread_notification_count", unread_notification_count)(user, token=token)
    return api_json_response(
        {
            "items": items,
            "unread_count": unread_count,
            "pagination": pagination,
        }
    )


def _search_passages_view(request):
    user = request.agent_user
    token = request.agent_token
    pagination_params, err = _parse_pagination(request)
    if err is not None:
        return err
    page, page_size = pagination_params

    q = strip_nul(request.GET.get("q") or "").strip()[:200]
    group_id, err = _parse_optional_int(request, "group", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err
    material_id, err = _parse_optional_int(request, "material_id", min_value=1, max_value=MAX_DB_INT32)
    if err is not None:
        return err
    raw_record_type = strip_nul(request.GET.get("record_type") or "").strip()
    if raw_record_type and raw_record_type not in Material.RecordType.values:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid record_type.",
            details={"field": "record_type", "allowed": list(Material.RecordType.values)},
        )

    offset = (page - 1) * page_size
    result = _pkg_attr("search_passages_page", search_passages_page)(
        q,
        user,
        token=token,
        group_id=group_id,
        record_type=raw_record_type,
        material_id=material_id,
        limit=page_size,
        offset=offset,
    )
    total_items = int(result.get("total_items") or 0)
    total_pages = (total_items + page_size - 1) // page_size if total_items else 0
    return api_json_response(
        {
            "query": result.get("query", q),
            "items": result.get("items", []),
            "total_items": total_items,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total_items": total_items,
                "total_pages": total_pages,
                "has_next": offset + page_size < total_items,
                "has_previous": total_items > 0 and page > 1,
            },
        }
    )


__all__ = [
    "_batch_status_view",
    "_folder_download_view",
    "_notifications_list_view",
    "_project_tree_view",
    "_saved_filters_list_view",
    "_search_passages_view",
    "_workspace_recent_view",
    "_workspace_starred_view",
]
