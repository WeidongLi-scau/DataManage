from collections import Counter
from pathlib import Path
import tempfile
from urllib.parse import urlencode
import uuid
import zipfile

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from ..models import ArchiveGroup, Folder, FolderTemplate, Material
from ..permissions import (
    RESTRICTED_SECURITY_ROLES,
    accessible_groups,
    accessible_materials,
    can_apply_folder_template,
    can_create_folder_in_group,
    can_cross_group_move,
    can_lock_object,
    can_manage_group_membership,
    can_manage_material,
    can_publish_to_group,
    can_write_folder,
    is_restricted_security_role,
    is_unrestricted_staff,
    manageable_material_ids,
    managed_group_id_set,
    requires_public_exposure_confirmation,
    requires_public_upload_confirmation,
)
from ..services.audit import build_audit_diff
from ..services.directory_sections import directory_page_queries, directory_root_sections, directory_template_context
from ..services.exports import _format_skipped_readme, _write_archive_material_file, build_folder_archive_zip
from ..services.folders import (
    annotate_folder_material_counts,
    apply_folder_template,
    backfill_missing_template_folders,
    build_folder_path_map,
    can_create,
    can_manage_folder,
    clean_name,
    compute_deliverable_checklist,
    create_folder,
    descendants,
    validate_subtree_depth_and_path,
    visible_folders,
)
from ..services.folders import (
    folder_choices as choices,
)
from ..services.material_ops import (
    MAX_BULK_ORGANIZE_ITEMS,
    BulkOrganizeError,
    BulkOrganizePublicConfirmationError,
    cross_group_move_material,
    restore_folder_batch,
    set_object_lock,
    soft_delete_folder_subtree,
)
from ..services.material_query import (
    annotate_material_display_flags,
    apply_material_queryset_sort,
    map_sort_to_meili,
    resolve_folder_filter_ids,
)
from ..services.project_files import InventoryOrigin, inventory_targets
from ..services.search import search_materials_page
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..services.validation import strip_nul
from ..services.watermark import EncryptedPdfWatermarkError
from ..templatetags.library_extras import split_tags
from . import search as search_views
from ._helpers import (
    _call_enqueue_index_materials,
    _call_public_audit,
    _call_search_materials,
    _call_selected_materials,
    _compat,
    _is_search_materials_patched,
    _version_token,
    audit,
    selected_materials,
)
from .projects import inventory_selection_page
from .search import _PagedSearchPage, _PagedSearchPaginator


class _FolderConcurrencyConflict(Exception):
    def __init__(self, latest):
        super().__init__("folder_concurrency_conflict")
        self.latest = latest


class _PublicConfirmRequired(Exception):
    def __init__(self, group_names):
        super().__init__("public_confirm_required")
        self.group_names = group_names


class _MaterialMoveConflict(Exception):
    def __init__(self, latest, conflict_ids):
        super().__init__("material_move_conflict")
        self.latest = latest
        self.conflict_ids = conflict_ids


@login_required
def browse(request, group_id, folder_id=None):
    group = get_object_or_404(accessible_groups(request.user), pk=group_id)
    all_folders = choices(request.user, group, group_verified=True)
    by_id = {item.pk: item for item in all_folders}
    folder = None
    if folder_id is not None:
        folder = by_id.get(folder_id)
        if folder is None:
            raise Http404

    origin = InventoryOrigin.read(request.GET.get("from_files"), request.user, group)
    resume_url = origin.resume_url() if origin and folder and origin.destination == folder.pk else None

    # Compute breadcrumbs in-memory from already-loaded all_folders (zero N+1 queries)
    breadcrumbs = []
    if folder:
        seen_anc = set()
        curr = folder
        while curr and curr.pk not in seen_anc:
            seen_anc.add(curr.pk)
            breadcrumbs.append(curr)
            curr = by_id.get(curr.parent_id)
        breadcrumbs.reverse()

    active_ids = {item.pk for item in breadcrumbs}
    nodes = {
        item.pk: {
            "folder": item,
            "children": [],
            "expanded": not folder or item.pk in active_ids,
            "in_path": item.pk in active_ids,
        }
        for item in all_folders
    }
    tree_nodes = []
    for item in all_folders:
        if item.parent_id in nodes:
            nodes[item.parent_id]["children"].append(nodes[item.pk])
        else:
            tree_nodes.append(nodes[item.pk])

    query = strip_nul(request.GET.get("q", "")).strip()[:200]
    scope = strip_nul(request.GET.get("scope", "subtree"))
    if scope not in {"current", "subtree", "all"}:
        scope = "subtree"
    allowed_sorts = {
        "-updated_at",
        "updated_at",
        "original_name",
        "-original_name",
        "file_size",
        "-file_size",
        "document_date",
        "-document_date",
    }
    raw_sort = strip_nul(request.GET.get("sort", "-updated_at")).strip()
    sort_key = raw_sort if raw_sort in allowed_sorts else "-updated_at"

    folder_ids = resolve_folder_filter_ids(folder.pk, all_folders) if folder else set(by_id)

    is_admin = is_unrestricted_staff(request.user)
    allowed_group_ids = None
    if not is_admin:
        allowed_group_ids = list(accessible_groups(request.user).values_list("pk", flat=True))

    materials = accessible_materials(request.user, allowed_group_ids=allowed_group_ids).select_related(
        "folder__group", "category", "uploaded_by", "publication", "publication__journal", "current_version"
    )
    ordered_materials = None
    requested_page = _parse_ascii_int(request.GET.get("page"), min_value=1) or 1
    page_obj = None
    if query:
        results = None
        if not _is_search_materials_patched() and settings.MEILI_ENABLED:
            if scope == "current":
                target_fids = [folder.pk] if folder else [item.pk for item in all_folders if item.parent_id is None]
                if not target_fids:
                    page_obj = _PagedSearchPage([], 1, _PagedSearchPaginator(0, 30))
                else:
                    meili_filters = [f"folder_id IN [{','.join(str(fid) for fid in sorted(target_fids))}]"]
            elif scope == "subtree":
                if not folder_ids:
                    page_obj = _PagedSearchPage([], 1, _PagedSearchPaginator(0, 30))
                else:
                    meili_filters = [f"folder_id IN [{','.join(str(fid) for fid in sorted(folder_ids))}]"]
            else:
                meili_filters = []
            if page_obj is None:
                paged_res = search_materials_page(
                    request.user,
                    query,
                    page=requested_page,
                    page_size=30,
                    meili_filters=meili_filters,
                    meili_sort=map_sort_to_meili(sort_key, has_query=False),
                    allowed_group_ids=allowed_group_ids,
                    folder_map=(None if scope == "all" else by_id),
                    include_snippets=False,
                )
                if paged_res is not None and paged_res["mode"] == "paged":
                    page_obj = _PagedSearchPage(
                        paged_res["items"],
                        paged_res["page"],
                        _PagedSearchPaginator(paged_res["total_hits"], 30),
                    )
                elif paged_res is not None:
                    results = paged_res["items"]
                else:
                    results = _call_search_materials(request.user, query, allowed_group_ids=allowed_group_ids)
        else:
            results = _call_search_materials(request.user, query)

        if page_obj is None:
            if isinstance(results, list):
                if scope == "current":
                    if folder:
                        scoped = [item for item in results if item.folder_id == folder.pk]
                    else:
                        root_ids = {item.pk for item in all_folders if item.parent_id is None}
                        scoped = [item for item in results if item.folder_id in root_ids]
                elif scope == "subtree":
                    scoped = [item for item in results if item.folder_id in folder_ids]
                else:
                    scoped = list(results)
                ids = [item.pk for item in scoped]
                if len(ids) <= 900:
                    materials = materials.filter(pk__in=ids)
                elif sort_key == "-updated_at":
                    acl_rows = []
                    acl_qs = materials.select_related(None).prefetch_related(None).defer(None)
                    for idx in range(0, len(ids), 900):
                        acl_rows.extend(acl_qs.filter(pk__in=ids[idx : idx + 900]).values_list("pk", "updated_at"))
                    acl_rows.sort(key=lambda row: row[0])
                    acl_rows.sort(key=lambda row: row[1], reverse=True)
                    total_count = len(acl_rows)
                    total_pages = max(1, (total_count + 29) // 30)
                    clamped_page = min(max(1, requested_page), total_pages)
                    start = (clamped_page - 1) * 30
                    page_ids = [pk for pk, _ in acl_rows[start : start + 30]]
                    page_items = (
                        list(materials.filter(pk__in=page_ids).order_by("-updated_at", "pk")) if page_ids else []
                    )
                    page_obj = _PagedSearchPage(page_items, clamped_page, _PagedSearchPaginator(total_count, 30))
                else:
                    pk_q = Q()
                    for idx in range(0, len(ids), 900):
                        pk_q |= Q(pk__in=ids[idx : idx + 900])
                    materials = materials.filter(pk_q)
            elif results is not None:
                ids = results.values("pk")
                materials = materials.filter(pk__in=ids)

        query_cf = query.casefold()
        if scope == "current":
            if page_obj is None and ordered_materials is None:
                materials = (
                    materials.filter(folder=folder)
                    if folder
                    else materials.filter(folder__group=group, folder__parent__isnull=True)
                )
            parent_target = folder.pk if folder else None
            matching_pks = [
                item.pk
                for item in all_folders
                if item.parent_id == parent_target
                and (query_cf in item.name.casefold() or query_cf in (item.description or "").casefold())
            ]
            found_folders = (
                Folder.objects.filter(pk__in=matching_pks).select_related("group").order_by("name", "pk")
                if matching_pks
                else Folder.objects.none()
            )
        elif scope == "subtree":
            if page_obj is None and ordered_materials is None:
                materials = materials.filter(folder_id__in=folder_ids)
            matching_pks = [
                item.pk
                for item in all_folders
                if item.pk in folder_ids
                and (query_cf in item.name.casefold() or query_cf in (item.description or "").casefold())
            ]
            found_folders = (
                Folder.objects.filter(pk__in=matching_pks).select_related("group").order_by("name", "pk")
                if matching_pks
                else Folder.objects.none()
            )
        else:
            found_folders = (
                visible_folders(request.user, allowed_group_ids=allowed_group_ids)
                .filter(Q(name__icontains=query) | Q(description__icontains=query))
                .order_by("name", "pk")
            )
    else:
        materials = materials.filter(folder=folder) if folder else materials.none()
        parent_target = folder.pk if folder else None
        matching_pks = [item.pk for item in all_folders if item.parent_id == parent_target]
        found_folders = (
            Folder.objects.filter(pk__in=matching_pks).select_related("group").order_by("name", "pk")
            if matching_pks
            else Folder.objects.none()
        )

    page = (
        page_obj
        if page_obj is not None
        else Paginator(
            ordered_materials if ordered_materials is not None else apply_material_queryset_sort(materials, sort_key),
            30,
        ).get_page(requested_page)
    )
    requested_folder_page = _parse_ascii_int(request.GET.get("folder_page"), min_value=1) or 1
    folder_page_obj = Paginator(found_folders, 30).get_page(requested_folder_page)
    page_folders = list(folder_page_obj.object_list)
    folder_page_obj.object_list = page_folders
    folder_count_targets = [*all_folders, *page_folders]
    direct_counts, subtree_counts = annotate_folder_material_counts(
        request.user,
        folder_count_targets,
        all_folders=(None if (query and scope == "all") else all_folders),
        allowed_group_ids=allowed_group_ids,
    )
    deliverable_progress = compute_deliverable_checklist(
        request.user,
        group,
        all_folders=all_folders,
        direct_counts=direct_counts,
        subtree_counts=subtree_counts,
        parent_folder=folder,
        allowed_group_ids=allowed_group_ids,
    )

    if allowed_group_ids is None:
        if query and scope == "all":
            allowed_group_id_set = set(accessible_groups(request.user).values_list("pk", flat=True))
        else:
            allowed_group_id_set = {group.pk}
    else:
        allowed_group_id_set = set(allowed_group_ids)

    managed_ids = managed_group_id_set(request.user)
    folder_path_map = {item.pk: f"{item.group.name} / {item.display_path}" for item in all_folders}
    page_items = list(page.object_list)
    if query and scope == "all" and page_items:
        extra_folder_ids = [
            item.folder_id for item in page_items if item.folder_id and item.folder_id not in folder_path_map
        ]
        if extra_folder_ids:
            folder_path_map.update(build_folder_path_map(extra_folder_ids))
    annotate_material_display_flags(
        page_items,
        request.user,
        allowed_group_id_set=allowed_group_id_set,
        managed_ids=managed_ids,
        folder_path_map=folder_path_map,
    )
    for item in page_items:
        item.tag_list = split_tags(item.tags)
        item.expected_updated_token = _version_token(item.updated_at)

    user_can_create = can_create(request.user, group, parent=folder)
    user_can_manage_folder = bool(folder and can_manage_folder(request.user, folder))
    user_can_publish = can_write_folder(request.user, folder) if folder else can_publish_to_group(request.user, group)
    is_group_mgr = bool(is_unrestricted_staff(request.user) or (managed_ids is not None and group.pk in managed_ids))
    can_publish_group = (
        True
        if (is_group_mgr or user_can_publish)
        else (False if folder is None else can_publish_to_group(request.user, group))
    )
    for node in nodes.values():
        node["can_write"] = is_group_mgr or (can_publish_group and not node["folder"].tree_is_locked)
    user_can_lock_folder = bool(folder and can_lock_object(request.user, folder))
    user_can_manage_group = can_manage_group_membership(request.user, group)
    template_context = directory_template_context(
        request.user, group, request.GET, deliverable_progress, folder=folder, all_folders=all_folders
    )
    can_bulk_manage_page = bool(page_items and (is_group_mgr or any(item.can_manage for item in page_items)))
    reviewable_users = []
    if can_bulk_manage_page:
        user_model = get_user_model()
        if group.is_public:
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
                    | Q(archive_groups=group)
                    | Q(managed_archive_groups=group)
                    | Q(group_memberships__group=group)
                )
                .exclude(account_state__security_role__in=RESTRICTED_SECURITY_ROLES)
                .distinct()
                .only("id", "username", "first_name", "last_name")
                .order_by("username", "pk")[:200]
            )
    allowed_groups_qs = accessible_groups(request.user)
    has_private_groups = allowed_groups_qs.filter(is_public=False).exists()
    public_confirm_required = requires_public_upload_confirmation(allowed_groups_qs, [group])
    max_files_cap = max(1, int(getattr(settings, "MAX_UPLOAD_FILES", 500)))
    max_batch_mb_cap = max(1, int(getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024)) // (1024 * 1024))
    chunk_max_files = max(1, min(int(getattr(settings, "UPLOAD_CHUNK_MAX_FILES", 50)), max_files_cap))
    chunk_max_size_mb = max(1, min(int(getattr(settings, "UPLOAD_CHUNK_MAX_SIZE_MB", 200)), max_batch_mb_cap))
    max_upload_size_bytes = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    max_chunked_file_size = max(
        max_upload_size_bytes, int(getattr(settings, "MAX_CHUNKED_FILE_SIZE", 2 * 1024 * 1024 * 1024))
    )
    chunked_part_size_bytes = max(1024 * 1024, int(getattr(settings, "UPLOAD_CHUNKED_PART_SIZE", 20 * 1024 * 1024)))
    chunked_init_url = reverse("chunked_upload_init")

    root_sections = {"unfiled_page_obj": None, "unfiled_count": 0, "cross_page_obj": None, "cross_materials": []}
    if not folder and not query:
        root_sections = directory_root_sections(
            request.user,
            group,
            request.GET,
            sort_key=sort_key,
            allowed_group_ids=allowed_group_ids,
            managed_ids=managed_ids,
            folder_path_map=folder_path_map,
            writable_folders=(node["folder"] for node in nodes.values() if node["can_write"]),
        )
    folder_move_targets = [item for item in all_folders if item.pk not in folder_ids] if folder else []
    folder_updated_token = str(int(folder.updated_at.timestamp() * 1_000_000)) if folder and folder.updated_at else ""
    return render(
        request,
        "library/directory.html",
        {
            "group": group,
            "folder": folder,
            "breadcrumbs": breadcrumbs,
            "resume_url": resume_url,
            "tree_nodes": tree_nodes,
            "folders": found_folders,
            "folder_page_obj": folder_page_obj,
            "page_obj": page,
            "query": query,
            "scope": scope,
            "sort_key": sort_key,
            **directory_page_queries(request.GET, query=query, scope=scope, sort_key=sort_key),
            "can_create": user_can_create,
            "can_publish": user_can_publish,
            "can_manage_folder": user_can_manage_folder,
            "can_lock_folder": user_can_lock_folder,
            "can_manage_group": user_can_manage_group,
            **template_context,
            "template_error": request.GET.get("template_error") == "1",
            "can_bulk_manage_page": can_bulk_manage_page,
            "reviewable_users": reviewable_users,
            "lifecycle_choices": Material.LifecycleStatus.choices,
            "has_private_groups": has_private_groups,
            "public_confirm_required": public_confirm_required,
            "chunk_max_files": chunk_max_files,
            "chunk_max_size_mb": chunk_max_size_mb,
            "max_upload_size_bytes": max_upload_size_bytes,
            "max_chunked_file_size": max_chunked_file_size,
            "chunked_part_size_bytes": chunked_part_size_bytes,
            "chunked_init_url": chunked_init_url,
            **root_sections,
            "folder_targets": all_folders,
            "folder_move_targets": folder_move_targets,
            "folder_updated_token": folder_updated_token,
        },
    )


def subtree_records(folder):
    ids = descendants(folder)
    return ids, Material.objects.filter(folder_id__in=ids, deleted_at__isnull=True).prefetch_related("groups")


_ORIG_SUBTREE_RECORDS = subtree_records


@login_required
def folder_action(request, group_id, folder_id=None, action="create"):
    group = get_object_or_404(accessible_groups(request.user), pk=group_id)
    folder = get_object_or_404(visible_folders(request.user), pk=folder_id, group=group) if folder_id else None
    if action == "create":
        if not can_create(request.user, group, parent=folder):
            raise Http404
    elif not folder or not can_manage_folder(request.user, folder):
        raise Http404
    managed_ids = managed_group_id_set(request.user)
    is_mgr_or_admin = is_unrestricted_staff(request.user) or (managed_ids is not None and group.pk in managed_ids)
    affected_ids, records = (
        _compat("subtree_records", subtree_records, _ORIG_SUBTREE_RECORDS, "library.views")(folder)
        if folder
        else (set(), Material.objects.none())
    )
    if action in {"move", "delete"} and any(
        not can_manage_material(request.user, item, managed_group_ids=managed_ids) for item in records
    ):
        messages.error(
            request,
            "此目录包含跨其他分组共享或你无权管理的资料，请联系系统管理员处理。"
            if is_mgr_or_admin
            else "此目录包含他人上传或跨分组共享的资料，请联系项目负责人或管理员处理。",
        )
        return redirect("folder_browse", group_id=group.pk, folder_id=folder.pk)
    targets = (
        choices(request.user)
        if action == "move" and is_unrestricted_staff(request.user)
        else choices(request.user, group)
    )
    targets = [item for item in targets if item.pk not in affected_ids]
    error = None
    concurrency_conflict = False
    latest_folder = None
    expected_updated_at = _version_token(folder.updated_at) if folder else ""
    if request.method == "POST":
        target_raw = request.POST.get("parent", "") if action == "move" else ""
        target_preview = None
        if action == "move" and target_raw:
            target_pk = _parse_ascii_int(target_raw)
            if target_pk is None:
                raise Http404
            target_preview = get_object_or_404(visible_folders(request.user), pk=target_pk)
        try:
            with transaction.atomic():
                group_ids_to_lock = sorted({group.pk} | ({target_preview.group_id} if target_preview else set()))
                list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))
                if action == "create":
                    if folder:
                        folder = get_object_or_404(
                            Folder.objects.select_for_update(), pk=folder.pk, group=group, deleted_at__isnull=True
                        )
                    new_folder = create_folder(
                        group,
                        folder,
                        request.POST.get("name", ""),
                        request.user,
                        strip_nul(request.POST.get("description", ""))[:500],
                    )
                    _call_public_audit(audit, request.user, "folder.create", new_folder)
                    return redirect("folder_browse", group_id=group.pk, folder_id=new_folder.pk)

                affected_ids = descendants(folder)
                lock_folder_ids = sorted(affected_ids | ({target_preview.pk} if target_preview else set()))
                locked_folders = {
                    item.pk: item
                    for item in Folder.objects.select_for_update().filter(pk__in=lock_folder_ids).order_by("pk")
                }
                folder = locked_folders.get(folder.pk)
                if (
                    not folder
                    or folder.deleted_at is not None
                    or folder.group_id != group.pk
                    or not can_manage_folder(request.user, folder)
                ):
                    raise Http404
                if action in {"rename", "move"}:
                    submitted_token = request.POST.get("expected_updated_at", "").strip()
                    if (
                        submitted_token
                        and request.POST.get("force_overwrite") != "1"
                        and submitted_token != _version_token(folder.updated_at)
                    ):
                        raise _FolderConcurrencyConflict(folder)
                locked_records = list(
                    Material.objects.select_for_update()
                    .prefetch_related("groups")
                    .filter(folder_id__in=affected_ids, deleted_at__isnull=True)
                    .order_by("pk")
                )
                if action in {"move", "delete"} and any(
                    not can_manage_material(request.user, item, managed_group_ids=managed_ids)
                    for item in locked_records
                ):
                    messages.error(
                        request,
                        "此目录包含跨其他分组共享或你无权管理的资料，请联系系统管理员处理。"
                        if is_mgr_or_admin
                        else "此目录包含他人上传或跨分组共享的资料，请联系项目负责人或管理员处理。",
                    )
                    return redirect("folder_browse", group_id=group.pk, folder_id=folder.pk)

                if action in {"rename", "move"}:
                    before_folder = {
                        "name": folder.name,
                        "description": folder.description,
                        "parent_id": folder.parent_id,
                        "group_id": folder.group_id,
                    }
                    name = clean_name(request.POST.get("name", folder.name))
                    parent = folder.parent
                    if action == "move":
                        if target_preview:
                            parent = locked_folders.get(target_preview.pk)
                            if (
                                not parent
                                or parent.deleted_at is not None
                                or parent.group_id != target_preview.group_id
                                or not accessible_groups(request.user).filter(pk=parent.group_id).exists()
                            ):
                                raise Http404
                        else:
                            parent = None
                        if parent and parent.pk in affected_ids:
                            raise ValidationError("不能移动到自身或自己的子文件夹。")
                    target_group = parent.group if parent else group
                    cross = target_group.pk != group.pk
                    if cross and (
                        not can_cross_group_move(request.user, group, target_group)
                        or request.POST.get("authorization_confirmed") != "yes"
                    ):
                        raise ValidationError("跨项目移动需要管理员或双方项目负责人明确确认授权变化。")
                    if (
                        action == "move"
                        and not cross
                        and parent is not None
                        and not can_create_folder_in_group(request.user, target_group, parent=parent)
                    ):
                        raise ValidationError("目标目录已锁定，仅项目组负责人或管理员可移入子目录。")
                    if (
                        Folder.objects.filter(
                            group=target_group, parent=parent, normalized_name=name.casefold(), deleted_at__isnull=True
                        )
                        .exclude(pk=folder.pk)
                        .exists()
                    ):
                        raise ValidationError("目标位置已有同名文件夹，请更换名称。")
                    if cross:
                        if Folder.objects.filter(
                            pk__in=descendants(folder, include_deleted=True), deleted_at__isnull=False
                        ).exists():
                            raise ValidationError("请先恢复目录内已删除的子文件夹，再执行跨项目移动。")
                        Folder.objects.filter(pk__in=affected_ids).update(group=target_group)
                        material_ids = []
                        version_ids = []
                        for item in locked_records:
                            item.groups.set([target_group])
                            item.collections.clear()
                            material_ids.append(item.pk)
                            if item.current_version_id:
                                version_ids.append(item.current_version_id)
                        if material_ids:
                            Material.objects.filter(pk__in=material_ids).update(updated_at=timezone.now())
                            transaction.on_commit(
                                lambda mids=material_ids, vids=version_ids: _call_enqueue_index_materials(
                                    mids, version_ids=vids
                                )
                            )
                        folder.group = target_group
                    validate_subtree_depth_and_path(folder, parent, name)
                    folder.name, folder.parent = name, parent
                    if action == "rename":
                        folder.description = strip_nul(request.POST.get("description", ""))[:500]
                    folder.save()
                    after_folder = {
                        "name": folder.name,
                        "description": folder.description,
                        "parent_id": folder.parent_id,
                        "group_id": folder.group_id,
                    }
                    _call_public_audit(
                        audit,
                        request.user,
                        f"folder.{action}",
                        folder,
                        cross_project=bool(cross),
                        **build_audit_diff(before_folder, after_folder),
                    )
                elif action == "delete":
                    now = timezone.now()
                    token, material_ids, version_ids = soft_delete_folder_subtree(
                        affected_ids, locked_records, actor=request.user, now=now
                    )
                    if material_ids:
                        transaction.on_commit(
                            lambda mids=material_ids, vids=version_ids: _call_enqueue_index_materials(
                                mids, version_ids=vids
                            )
                        )
                    transaction.on_commit(lambda: search_views.bump_facet_catalog_version())
                    _call_public_audit(
                        audit,
                        request.user,
                        "folder.delete",
                        folder,
                        name=folder.name,
                        group_id=folder.group_id,
                        deletion_batch=(str(token) if token else None),
                        folders=len(affected_ids),
                        materials=len(locked_records),
                        before={"deleted_at": None},
                        after={"deleted_at": now.isoformat()},
                    )
                    messages.success(request, "目录及其资料已移入回收站。")
                    return redirect("folder_root", group_id=group.pk)
            return redirect("folder_browse", group_id=folder.group_id, folder_id=folder.pk)
        except _FolderConcurrencyConflict as exc:
            concurrency_conflict = True
            latest_folder = exc.latest
            expected_updated_at = _version_token(exc.latest.updated_at)
            error = "该目录刚刚被其他页面或成员修改，请确认最新状态后再决定是否覆盖保存。"
        except (ValidationError, IntegrityError) as exc:
            error = "；".join(exc.messages) if isinstance(exc, ValidationError) else "同级已有同名文件夹，请更换名称。"
    form_name = (
        request.POST.get("name", "")
        if request.method == "POST"
        else (folder.name if folder and action != "create" else "")
    )
    form_description = (
        request.POST.get("description", "")
        if request.method == "POST"
        else (folder.description if folder and action != "create" else "")
    )
    form_parent = (
        request.POST.get("parent", "")
        if request.method == "POST"
        else (str(folder.parent_id) if folder and folder.parent_id else "")
    )
    return render(
        request,
        "library/folder_action.html",
        {
            "group": group,
            "folder": folder,
            "action": action,
            "targets": targets,
            "error": error,
            "affected_count": records.count(),
            "folder_count": len(affected_ids),
            "expected_updated_at": expected_updated_at,
            "concurrency_conflict": concurrency_conflict,
            "latest_folder": latest_folder,
            "form_name": form_name,
            "form_description": form_description,
            "form_parent": form_parent,
            "authorization_confirmed": request.POST.get("authorization_confirmed") == "yes"
            if request.method == "POST"
            else False,
        },
        status=409 if concurrency_conflict else 200,
    )


@login_required
def move_materials(request):
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get(
        "Accept", ""
    )
    inventory_group = None
    origin = None
    if "project_files_group" in request.POST:
        group_pk = _parse_ascii_int(request.POST["project_files_group"], min_value=1)
        inventory_group = get_object_or_404(accessible_groups(request.user), pk=group_pk)

        origin = InventoryOrigin.read(request.POST.get("files_origin"), request.user, inventory_group)
        if (
            origin
            and not is_ajax
            and request.POST.get("confirmed") != "yes"
            and len(request.POST.getlist("materials")) > MAX_BULK_ORGANIZE_ITEMS
        ):
            return inventory_selection_page(request, inventory_group, origin)
        if not is_ajax and "materials" not in request.POST and request.POST.get("confirmed") != "yes":
            messages.warning(request, "请先选择至少一份可移动资料。")
            if origin:
                return redirect(origin.resolve(request.user, inventory_group))
            return redirect("project_files", group_id=inventory_group.pk)
    items = _call_selected_materials(selected_materials, request) if request.method == "POST" else None
    managed_ids = managed_group_id_set(request.user)
    if not items or len(manageable_material_ids(request.user, items, managed_group_ids=managed_ids)) != len(items):
        if is_ajax:
            return JsonResponse({"ok": False, "error": "资料不存在或无移动权限。"}, status=404)
        raise Http404

    def in_inventory(item):
        return inventory_group is None or (
            (not item.folder_id or item.folder.group_id == inventory_group.pk)
            and any(group.pk == inventory_group.pk for group in item.groups.all())
        )

    if not all(in_inventory(item) for item in items):
        raise Http404
    if origin:
        origin = origin.for_selection(items)
    error = None
    conflict_ids = set()
    selected_folder_id = None
    authorization_confirmed = request.POST.get("authorization_confirmed") == "yes"
    shared_group_mode = (request.POST.get("shared_group_mode") or "replace").strip()
    if shared_group_mode not in {"replace", "preserve", "append_source"}:
        shared_group_mode = "replace"
    public_confirm_required = False
    public_group_names = []
    # Directory forms include hidden inputs for unchecked rows too. Only compare
    # the selected rows, but never fill in a missing version from the database.
    expected_tokens = {}
    if inventory_group or any(key.startswith("expected_updated_at_") for key in request.POST):
        expected_tokens = {
            item.pk: strip_nul(request.POST.get(f"expected_updated_at_{item.pk}", "")).strip() for item in items
        }
    elif "expected_updated_at" in request.POST:
        if len(items) > 1:
            expected_tokens = dict.fromkeys((item.pk for item in items), "")
        elif request.POST.get("force_overwrite") != "1":
            expected_tokens[items[0].pk] = strip_nul(request.POST["expected_updated_at"]).strip()
    if request.POST.get("confirmed") == "yes":
        target_id = request.POST.get("folder", "")
        if not str(target_id).strip():
            error = "请选择目标文件夹。"
        else:
            target_pk = _parse_ascii_int(target_id)
            if target_pk is None:
                if is_ajax:
                    return JsonResponse({"ok": False, "error": "目标文件夹无效。"}, status=404)
                raise Http404
            selected_folder_id = target_pk
            target_preview = get_object_or_404(visible_folders(request.user), pk=target_pk)
            if inventory_group and target_preview.group_id != inventory_group.pk:
                raise Http404
    # The conflict page carries new item snapshots. Require an explicit review
    # before using them, even on clients without native form validation.
    if inventory_group and "review_changes" in request.POST:
        changed = request.POST["review_changes"].split(",")
        conflict_ids = {item.pk for item in items if str(item.pk) in changed}
        if request.POST.get("reviewed") != "yes":
            error = "请先核对标记资料的最新版本和位置，本次未移动任何资料。"
    if request.POST.get("confirmed") == "yes" and not error:
        try:
            if not can_write_folder(request.user, target_preview):
                raise ValidationError("你没有权限将资料移入该目标项目目录（或目标目录已锁定）。")
            with transaction.atomic():
                item_pks = sorted(item.pk for item in items)
                group_ids_to_lock = sorted(
                    {target_preview.group_id}
                    | {item.folder.group_id for item in items if item.folder_id}
                    | set(ArchiveGroup.objects.filter(materials__in=item_pks).values_list("pk", flat=True))
                )
                list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))
                folder_ids_to_lock = sorted({target_preview.pk} | {item.folder_id for item in items if item.folder_id})
                locked_folders = {
                    f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk")
                }
                target = locked_folders.get(target_preview.pk)
                if (
                    not target
                    or target.deleted_at is not None
                    or (inventory_group and target.group_id != inventory_group.pk)
                    or not accessible_groups(request.user).filter(pk=target.group_id).exists()
                ):
                    raise Http404
                if not can_write_folder(request.user, target):
                    raise ValidationError("你没有权限将资料移入该目标项目目录（或目标目录已锁定）。")
                locked_items = list(
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder", "folder__group", "current_version")
                    .defer("current_version__extracted_text")
                    .prefetch_related("groups")
                    .filter(pk__in=item_pks, deleted_at__isnull=True)
                    .order_by("pk")
                )
                visible_ids = set(
                    accessible_materials(request.user).filter(pk__in=item_pks).values_list("pk", flat=True)
                )
                # Management can change between the preview and acquisition of the group locks.
                managed_ids = managed_group_id_set(request.user)
                if (
                    len(locked_items) != len(items)
                    or len(visible_ids) != len(items)
                    or not all(in_inventory(item) for item in locked_items)
                    or len(manageable_material_ids(request.user, locked_items, managed_group_ids=managed_ids))
                    != len(locked_items)
                    or any(locked.folder_id and locked.folder.deleted_at is not None for locked in locked_items)
                ):
                    raise Http404
                if expected_tokens:
                    mismatches = {
                        item.pk for item in locked_items if expected_tokens[item.pk] != _version_token(item.updated_at)
                    }
                    if mismatches:
                        raise _MaterialMoveConflict(locked_items, mismatches)
                cross_items = [
                    locked for locked in locked_items if locked.folder_id and locked.folder.group_id != target.group_id
                ]
                # Even rows already in the destination must pass the whole-batch snapshot check.
                same_items = [
                    locked
                    for locked in locked_items
                    if locked.folder_id != target.pk
                    and (not locked.folder_id or locked.folder.group_id == target.group_id)
                ]
                moved_count = len(same_items) + len(cross_items)
                if cross_items:
                    for locked in cross_items:
                        if not can_cross_group_move(request.user, locked.folder.group, target.group):
                            raise ValidationError(
                                "跨项目移动需要同时具备源项目与目标项目负责人权限，或由系统管理员操作。"
                            )
                    if request.POST.get("authorization_confirmed") != "yes":
                        raise ValidationError("跨项目移动将调整项目授权边界，请明确确认后再操作。")

                confirm_public = request.POST.get("confirm_public") == "yes"
                for locked in cross_items:
                    try:
                        moved = cross_group_move_material(
                            request.user,
                            locked,
                            target.group,
                            target_folder=target,
                            shared_group_mode=shared_group_mode,
                            confirm_public=confirm_public,
                            enqueue_index_fn=_call_enqueue_index_materials,
                        )
                        locked.updated_at = moved["material"].updated_at
                    except BulkOrganizePublicConfirmationError as exc:
                        raise _PublicConfirmRequired([g.name for g in exc.public_groups]) from exc
                    except BulkOrganizeError as exc:
                        raise ValidationError(str(exc)) from exc

                planned = []
                for locked in same_items:
                    before_groups = list(locked.groups.all())
                    if not locked.folder:
                        existing_group_ids = {g.pk for g in before_groups}
                        after_groups = before_groups + (
                            [target.group] if target.group_id not in existing_group_ids else []
                        )
                    else:
                        after_groups = before_groups
                    planned.append((locked, before_groups, after_groups))
                exposing_public = any(
                    requires_public_exposure_confirmation(before_groups, after_groups)
                    for _, before_groups, after_groups in planned
                )
                if exposing_public and not confirm_public:
                    raise _PublicConfirmRequired([target.group.name])
                now = timezone.now()
                material_ids = []
                version_ids = []
                for locked, before_groups, after_groups in planned:
                    before_folder_id = locked.folder_id
                    before_group_ids = sorted(g.pk for g in before_groups)
                    if not locked.folder_id and target.group_id not in before_group_ids:
                        locked.groups.add(target.group)
                    after_group_ids = sorted(g.pk for g in after_groups)
                    locked.folder = target
                    locked.updated_at = now
                    _call_public_audit(
                        audit,
                        request.user,
                        "material.folder.move",
                        locked,
                        folder_id=target.pk,
                        cross_project=False,
                        before={"folder_id": before_folder_id, "group_ids": before_group_ids},
                        after={"folder_id": target.pk, "group_ids": after_group_ids},
                    )
                    material_ids.append(locked.pk)
                    if locked.current_version_id:
                        version_ids.append(locked.current_version_id)
                if same_items:
                    Material.objects.bulk_update(same_items, ["folder", "updated_at"])
                if material_ids:
                    transaction.on_commit(
                        lambda mids=material_ids, vids=version_ids: _call_enqueue_index_materials(
                            mids, version_ids=vids
                        )
                    )
                if moved_count:
                    transaction.on_commit(lambda: search_views.bump_facet_catalog_version())
            if is_ajax:
                return JsonResponse(
                    {
                        "ok": True,
                        "moved_count": moved_count,
                        "target_folder_id": target.pk,
                        "target_folder_name": target.name,
                        "target_url": reverse("folder_browse", args=[target.group_id, target.pk]),
                        "expected_updated_at": _version_token(locked_items[0].updated_at),
                    }
                )
            if moved_count:
                skipped = len(items) - moved_count
                note = f"，{skipped} 份已在目标文件夹" if skipped else ""
                messages.success(request, f"已移动 {moved_count} 份资料{note}，历史版本保留。")
            else:
                messages.info(request, "所选资料已在目标文件夹，无需移动。")
            if origin:
                return redirect(origin.destination_url(target))
            return redirect("folder_browse", group_id=target.group_id, folder_id=target.pk)
        except _MaterialMoveConflict as exc:
            if is_ajax:
                first_conflict = next(item for item in exc.latest if item.pk in exc.conflict_ids)
                return JsonResponse(
                    {
                        "ok": False,
                        "conflict": True,
                        "error": "资料状态已变更（可能被他人编辑或移动），请刷新页面后重试。",
                        "expected_updated_at": _version_token(first_conflict.updated_at),
                        "conflict_ids": sorted(exc.conflict_ids),
                    },
                    status=409,
                )
            items = exc.latest
            conflict_ids = exc.conflict_ids
            expected_tokens = {}
            authorization_confirmed = False
            error = "部分资料已变更或缺少版本信息，本次未移动任何资料。请核对下方标记的资料和最新位置，再确认移动。"
        except _PublicConfirmRequired as exc:
            public_confirm_required = True
            public_group_names = exc.group_names
            error = "所选资料将从私有状态加入公共资料组并向全站成员公开，请勾选下方公开访问确认框后再提交。"
            if is_ajax:
                return JsonResponse(
                    {
                        "ok": False,
                        "confirm_public_required": True,
                        "public_group_names": public_group_names,
                        "error": error,
                    },
                    status=409,
                )
        except ValidationError as exc:
            error = "；".join(exc.messages)
            if is_ajax:
                return JsonResponse({"ok": False, "error": error}, status=400)
    if is_ajax and error:
        return JsonResponse({"ok": False, "error": error}, status=400)
    targets = choices(request.user, inventory_group, group_verified=inventory_group is not None)
    visible_paths = {folder.pk: f"{folder.group.name} / {folder.display_path}" for folder in targets}
    if inventory_group:
        targets = inventory_targets(request.user, inventory_group, targets, managed_ids)
        # Estimates for the native selector. The commit recomputes after locking all selected rows.
        by_folder = Counter(item.folder_id for item in items)
        for target in targets:
            target.unchanged_count = by_folder[target.pk]
            target.move_count = len(items) - target.unchanged_count
    for item in items:
        item.expected_updated_token = expected_tokens.get(item.pk, _version_token(item.updated_at))
        item.move_conflict = item.pk in conflict_ids
        item.visible_path = visible_paths.get(item.folder_id, "来源目录受限") if item.folder_id else "未指定文件夹"
    return render(
        request,
        "library/move_materials.html",
        {
            "materials": items,
            "inventory_group": inventory_group,
            "files_origin": origin.token() if origin else None,
            "review_changes": sorted(conflict_ids) if inventory_group else None,
            "resume_url": origin.resume_url() if origin else None,
            "targets": targets,
            "error": error,
            "selected_folder_id": selected_folder_id,
            "authorization_confirmed": authorization_confirmed,
            "shared_group_mode": shared_group_mode,
            "public_confirm_required": public_confirm_required,
            "public_group_names": public_group_names,
        },
        status=409 if conflict_ids else 200,
    )


@login_required
def folder_download(request, folder_id, selected_roots=None):
    folder = get_object_or_404(visible_folders(request.user), pk=folder_id)
    params = request.POST if request.method == "POST" else request.GET
    include_manifest = params.get("include_manifest") in {"1", "true", "on", "yes"}
    include_bib = params.get("include_bib") in {"1", "true", "on", "yes"}
    if include_manifest or include_bib:
        try:
            output, items = build_folder_archive_zip(
                request.user,
                folder,
                selected_roots=selected_roots,
                include_manifest=include_manifest,
                include_bib=include_bib,
            )
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("folder_browse", group_id=folder.group_id, folder_id=folder.pk)
        except OSError:
            messages.error(request, "部分原文件暂时无法读取，请检查后重试。")
            return redirect("folder_browse", group_id=folder.group_id, folder_id=folder.pk)
        _call_public_audit(
            audit,
            request.user,
            "folder.download",
            folder,
            count=len(items),
            include_manifest=include_manifest,
            include_bib=include_bib,
        )
        response = FileResponse(
            output, as_attachment=True, filename=f"{folder.name}.zip", content_type="application/zip"
        )
        response["Cache-Control"] = "private, no-store"
        return response

    folder_ids = set().union(*(descendants(root) for root in (selected_roots or [folder])))
    items = list(
        accessible_materials(request.user)
        .filter(folder_id__in=folder_ids)
        .select_related("folder", "folder__group", "current_version")
    )
    if len(items) > 2000 or sum(item.current_version.file_size for item in items if item.current_version_id) > 1024**3:
        messages.error(request, "目录打包超过 2000 份或 1 GB，请选择子目录分批下载。")
        return redirect("folder_browse", group_id=folder.group_id, folder_id=folder.pk)
    output = tempfile.TemporaryFile()
    try:
        folders = {item.pk: item for item in Folder.objects.filter(pk__in=folder_ids)}

        def relative(item):
            names = []
            root_id = item.pk
            while item:
                root_id = item.pk
                names.append(item.name)
                item = folders.get(item.parent_id)
            path = "/".join(reversed(names))
            if selected_roots and len(selected_roots) > 1:
                path = f"目录{root_id}/" + path
            return path

        with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
            for node in folders.values():
                archive.writestr(relative(node) + "/", b"")
            used = set()
            skipped_files = []
            included_count = 0
            req_id = getattr(request, "request_id", "") or request.META.get("HTTP_X_REQUEST_ID", "")
            for item in items:
                version = item.current_version
                if not version or not version.original_file:
                    continue
                name = Path(version.original_name.replace("\\", "/")).name
                archive_name = relative(folders[item.folder_id]) + "/" + name
                if archive_name.casefold() in used:
                    archive_name = relative(folders[item.folder_id]) + f"/{item.pk}-" + name
                while archive_name.casefold() in used:
                    archive_name = relative(folders[item.folder_id]) + f"/{uuid.uuid4().hex[:8]}-" + name
                try:
                    _write_archive_material_file(
                        archive,
                        archive_name,
                        item,
                        version,
                        user=request.user,
                        request_id=req_id,
                    )
                except EncryptedPdfWatermarkError:
                    skipped_files.append(
                        {
                            "material_id": item.pk,
                            "title": item.title,
                            "original_name": version.original_name,
                            "archive_path": archive_name,
                            "reason": "encrypted_pdf_watermark_unsupported",
                        }
                    )
                    continue
                used.add(archive_name.casefold())
                included_count += 1
            if skipped_files:
                skip_name = "README_SKIPPED.txt" if "readme_skipped.txt" not in used else "_README_SKIPPED.txt"
                archive.writestr(
                    skip_name,
                    _format_skipped_readme(skipped_files).encode("utf-8"),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
        output.seek(0)
    except OSError:
        output.close()
        messages.error(request, "部分原文件暂时无法读取，请检查后重试。")
        return redirect("folder_browse", group_id=folder.group_id, folder_id=folder.pk)
    _call_public_audit(audit, request.user, "folder.download", folder, count=included_count)
    response = FileResponse(output, as_attachment=True, filename=f"{folder.name}.zip", content_type="application/zip")
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
def folder_lock_toggle(request, group_id, folder_id):
    group = get_object_or_404(accessible_groups(request.user), pk=group_id)
    folder = get_object_or_404(visible_folders(request.user), pk=folder_id, group=group)
    if not can_lock_object(request.user, folder):
        raise Http404
    target_locked = request.POST.get("is_locked") in {"1", "true", "on", "yes"}
    try:
        updated = set_object_lock(request.user, folder, is_locked=target_locked)
        state_text = "已锁定（仅管理员/负责人可修改）" if updated.is_locked else "已解锁"
        messages.success(request, f"目录「{updated.name}」{state_text}。")
    except BulkOrganizeError as exc:
        messages.error(request, str(exc))
    return redirect("folder_browse", group_id=group.pk, folder_id=folder.pk)


def _safe_template_redirect(request, group, folder, *, extra_query: dict | None = None):
    raw_next = strip_nul(request.POST.get("next") or request.GET.get("next") or "").strip()
    if raw_next and url_has_allowed_host_and_scheme(
        raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        base_url = raw_next.split("?", 1)[0]
    elif folder:
        base_url = reverse("folder_browse", args=[group.pk, folder.pk])
    else:
        base_url = reverse("folder_root", args=[group.pk])
    if extra_query:
        return redirect(f"{base_url}?{urlencode(extra_query)}")
    return redirect(base_url)


@login_required
@require_POST
def apply_group_folder_template(request, group_id, folder_id=None):
    group = get_object_or_404(accessible_groups(request.user), pk=group_id)
    folder = get_object_or_404(visible_folders(request.user), pk=folder_id, group=group) if folder_id else None
    if not can_apply_folder_template(request.user, group, target_folder=folder):
        raise Http404
    action = strip_nul(request.POST.get("action") or "apply").strip().lower()
    template_id = _parse_ascii_int(request.POST.get("template_id"), min_value=1)
    if not template_id:
        messages.error(request, "请选择有效的目录模板。")
        return _safe_template_redirect(request, group, folder, extra_query={"template_error": 1})
    elif action == "preview":
        return _safe_template_redirect(request, group, folder, extra_query={"preview_template_id": template_id})
    else:
        template = get_object_or_404(FolderTemplate, pk=template_id, is_active=True)
        try:
            result = apply_folder_template(request.user, group, template, parent_folder=folder)
            messages.success(
                request,
                f"已应用目录模板「{template.name}」：新建 {result['created_count']} 个目录，关联复用 {result['reused_count']} 个已有目录。",
            )
        except (ValidationError, PermissionDenied, BulkOrganizeError) as exc:
            err_msg = getattr(exc, "message", None) or (exc.messages[0] if getattr(exc, "messages", None) else str(exc))
            messages.error(request, err_msg)
            return _safe_template_redirect(request, group, folder, extra_query={"template_error": 1})
    return _safe_template_redirect(request, group, folder)


@login_required
@require_POST
def backfill_group_folder_template(request, group_id, folder_id=None):
    group = get_object_or_404(accessible_groups(request.user), pk=group_id)
    folder = get_object_or_404(visible_folders(request.user), pk=folder_id, group=group) if folder_id else None
    if not can_apply_folder_template(request.user, group, target_folder=folder):
        raise Http404
    template_id = _parse_ascii_int(request.POST.get("template_id"), min_value=1)
    template = get_object_or_404(FolderTemplate, pk=template_id, is_active=True) if template_id else None
    try:
        result = backfill_missing_template_folders(request.user, group, template=template, parent_folder=folder)
        messages.success(
            request,
            f"已完成必交目录补齐：新建 {result['created_count']} 个缺失目录，关联复用 {result['reused_count']} 个已有目录。",
        )
    except (ValidationError, PermissionDenied, BulkOrganizeError) as exc:
        err_msg = getattr(exc, "message", None) or (exc.messages[0] if getattr(exc, "messages", None) else str(exc))
        messages.error(request, err_msg)
        return _safe_template_redirect(request, group, folder, extra_query={"template_error": 1})
    return _safe_template_redirect(request, group, folder)


@login_required
def folder_restore(request, folder_id):
    if is_restricted_security_role(request.user):
        raise Http404
    is_admin = is_unrestricted_staff(request.user)
    managed_ids = None if is_admin else managed_group_id_set(request.user)
    folder = get_object_or_404(
        Folder.objects.select_related("group", "parent"),
        pk=folder_id,
        deleted_at__isnull=False,
    )
    if not accessible_groups(request.user).filter(pk=folder.group_id).exists():
        raise Http404
    if not is_admin and (not managed_ids or folder.group_id not in managed_ids):
        raise Http404
    if folder.parent and folder.deletion_batch is not None and folder.parent.deletion_batch == folder.deletion_batch:
        messages.error(request, "请先恢复本批次的最上层文件夹。")
        return redirect("recycle_bin")
    error = None
    if request.method == "POST":
        parent_id = request.POST.get("parent", "")
        parent_pk = _parse_ascii_int(parent_id)
        if parent_id and parent_pk is None:
            raise Http404
        try:
            with transaction.atomic():
                ArchiveGroup.objects.select_for_update().get(pk=folder.group_id)
                token = folder.deletion_batch
                if token is not None:
                    batch_folder_ids = set(
                        Folder.objects.filter(deletion_batch=token, deleted_at__isnull=False).values_list(
                            "pk", flat=True
                        )
                    )
                else:
                    batch_folder_ids = {folder.pk}
                lock_folder_ids = sorted(
                    batch_folder_ids | {folder.pk} | ({parent_pk} if parent_pk is not None else set())
                )
                locked_folders = {
                    f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=lock_folder_ids).order_by("pk")
                }
                folder = locked_folders.get(folder.pk)
                if not folder or folder.deleted_at is None or (not is_admin and folder.group_id not in managed_ids):
                    raise Http404
                parent = None
                if parent_pk is not None:
                    parent = locked_folders.get(parent_pk)
                    if (
                        not parent
                        or parent.deleted_at is not None
                        or parent.group_id != folder.group_id
                        or not accessible_groups(request.user).filter(pk=parent.group_id).exists()
                    ):
                        raise Http404
                name = clean_name(request.POST.get("name", folder.name))
                if Folder.objects.filter(
                    group_id=folder.group_id, parent=parent, normalized_name=name.casefold(), deleted_at__isnull=True
                ).exists():
                    raise ValidationError("恢复位置已有同名目录，请修改名称或选择其他位置。")
                locked_materials = (
                    list(
                        Material.objects.select_for_update(of=("self",))
                        .prefetch_related("groups")
                        .filter(folder_deletion_batch=token)
                        .order_by("pk")
                    )
                    if token is not None
                    else []
                )
                if not is_admin and any(
                    not can_manage_material(request.user, item, managed_group_ids=managed_ids)
                    for item in locked_materials
                ):
                    raise ValidationError(
                        "此目录的删除批次包含跨其他分组共享或你无权恢复的资料，请联系系统管理员处理。"
                    )
                before_restore = {
                    "name": folder.name,
                    "parent_id": folder.parent_id,
                    "deleted_at": folder.deleted_at.isoformat() if folder.deleted_at else None,
                }
                now = timezone.now()
                material_ids, version_ids = restore_folder_batch(
                    folder,
                    final_name=name,
                    target_parent=parent,
                    batch_folder_ids=batch_folder_ids,
                    locked_materials=locked_materials,
                    now=now,
                )
                if material_ids:
                    transaction.on_commit(
                        lambda mids=material_ids, vids=version_ids: _call_enqueue_index_materials(
                            mids, version_ids=vids
                        )
                    )
                _call_public_audit(
                    audit,
                    request.user,
                    "folder.restore",
                    folder,
                    name=folder.name,
                    group_id=folder.group_id,
                    deletion_batch=(str(token) if token else None),
                    folders=len(batch_folder_ids),
                    materials=len(locked_materials),
                    before=before_restore,
                    after={"name": folder.name, "parent_id": folder.parent_id, "deleted_at": None},
                )
            messages.success(request, "目录层级及本次删除的资料已恢复。")
            return redirect("folder_browse", group_id=folder.group_id, folder_id=folder.pk)
        except (ValidationError, IntegrityError) as exc:
            error = "；".join(exc.messages) if isinstance(exc, ValidationError) else "恢复位置发生名称冲突。"
    return render(
        request,
        "library/folder_restore.html",
        {"folder": folder, "targets": choices(request.user, folder.group), "error": error},
    )


@login_required
def batch_folders(request):
    if request.method != "POST":
        raise Http404
    raw = request.POST.getlist("folders")
    parsed_ids = [_parse_ascii_int(value) for value in raw]
    if not raw or len(raw) > 100 or any(value is None for value in parsed_ids):
        messages.error(request, "请选择 1–100 个文件夹。")
        return redirect("projects")

    selected_ids = set(parsed_ids)
    all_visible = list(visible_folders(request.user))
    visible_by_id = {item.pk: item for item in all_visible}
    if not selected_ids.issubset(visible_by_id):
        raise Http404
    selected = [visible_by_id[pk] for pk in sorted(selected_ids)]

    def _has_selected_ancestor(node):
        seen = {node.pk}
        parent_id = node.parent_id
        while parent_id and parent_id not in seen:
            seen.add(parent_id)
            if parent_id in selected_ids:
                return True
            parent = visible_by_id.get(parent_id)
            parent_id = parent.parent_id if parent else None
        return False

    roots = [item for item in selected if not _has_selected_ancestor(item)]
    operation = strip_nul(request.POST.get("operation", ""))
    if operation == "download":
        return folder_download(request, roots[0].pk, roots)

    is_admin = is_unrestricted_staff(request.user)
    managed_group_ids = None if is_admin else managed_group_id_set(request.user)
    if not is_admin:
        if any(not can_manage_folder(request.user, item) for item in roots):
            raise Http404

    children_map = {}
    for item in all_visible:
        children_map.setdefault(item.parent_id, []).append(item.pk)

    descendants_map = {}
    excluded = set()
    for root in roots:
        found, pending = set(), [root.pk]
        while pending:
            pk = pending.pop()
            if pk in found:
                continue
            found.add(pk)
            pending.extend(children_map.get(pk, []))
        descendants_map[root.pk] = found
        excluded |= found

    if not is_admin and excluded:
        subtree_mats = Material.objects.filter(folder_id__in=excluded, deleted_at__isnull=True).prefetch_related(
            "groups"
        )
        if any(
            not can_manage_material(request.user, record, managed_group_ids=managed_group_ids)
            for record in subtree_mats
        ):
            raise Http404

    targets = []
    for item in all_visible:
        if item.pk in excluded:
            continue
        names, seen, current = [], set(), item
        while current and current.pk not in seen:
            seen.add(current.pk)
            names.append(current.name)
            current = visible_by_id.get(current.parent_id)
        item.display_path = " / ".join(reversed(names))
        targets.append(item)
    targets.sort(key=lambda item: (item.group_id, item.display_path.casefold()))

    error = None
    if request.POST.get("confirmed") == "yes":
        target_id = request.POST.get("parent", "") if operation == "move" else ""
        target_pk = _parse_ascii_int(target_id)
        target_preview = visible_by_id.get(target_pk) if target_pk is not None else None
        try:
            with transaction.atomic():
                expected_root_groups = {item.pk: item.group_id for item in roots}
                group_ids_to_lock = sorted(
                    set(expected_root_groups.values()) | ({target_preview.group_id} if target_preview else set())
                )
                list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))

                fresh_roots = {
                    item.pk: item
                    for item in Folder.objects.filter(pk__in=expected_root_groups.keys(), deleted_at__isnull=True)
                }
                if len(fresh_roots) != len(roots) or any(
                    fresh_roots[pk].group_id != group_id for pk, group_id in expected_root_groups.items()
                ):
                    raise Http404

                descendants_map = {root.pk: descendants(fresh_roots[root.pk]) for root in roots}
                excluded = set().union(*descendants_map.values()) if descendants_map else set()

                lock_folder_ids = sorted(excluded | ({target_pk} if target_pk is not None else set()))
                locked_folders = {
                    f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=lock_folder_ids).order_by("pk")
                }
                locked_roots = [locked_folders.get(item.pk) for item in roots]
                if any(
                    not item or item.deleted_at is not None or item.group_id != expected_root_groups[item.pk]
                    for item in locked_roots
                ):
                    raise Http404
                if not is_admin:
                    managed_group_ids = managed_group_id_set(request.user)
                    if any(not can_manage_folder(request.user, item) for item in locked_roots):
                        raise Http404
                locked_materials = list(
                    Material.objects.select_for_update(of=("self",))
                    .prefetch_related("groups")
                    .filter(folder_id__in=excluded, deleted_at__isnull=True)
                    .order_by("pk")
                )
                if not is_admin and any(
                    not can_manage_material(request.user, record, managed_group_ids=managed_group_ids)
                    for record in locked_materials
                ):
                    raise Http404

                if operation == "move":
                    if target_pk is None:
                        raise ValidationError("请选择目标文件夹。")
                    if target_preview is None:
                        raise Http404
                    target = locked_folders.get(target_pk)
                    if (
                        not target
                        or target.deleted_at is not None
                        or (target_preview and target.group_id != target_preview.group_id)
                        or not accessible_groups(request.user).filter(pk=target.group_id).exists()
                    ):
                        raise Http404
                    if target.pk in excluded:
                        raise ValidationError("不能移动到所选文件夹或其子目录。")
                    if any(item.group_id != target.group_id for item in locked_roots):
                        raise ValidationError("批量目录移动仅限同一项目，跨项目请逐目录确认授权。")
                    if not is_admin and not can_create_folder_in_group(request.user, target.group, parent=target):
                        raise ValidationError("目标目录已锁定，仅项目组负责人或管理员可移入子目录。")
                    existing_names = set(
                        Folder.objects.filter(
                            group=target.group,
                            parent=target,
                            normalized_name__in=[item.normalized_name for item in locked_roots],
                            deleted_at__isnull=True,
                        )
                        .exclude(pk__in=selected_ids)
                        .values_list("normalized_name", flat=True)
                    )
                    names = set()
                    for item in locked_roots:
                        if item.normalized_name in names or item.normalized_name in existing_names:
                            raise ValidationError("目标位置存在同名目录，请重命名后再移动。")
                        names.add(item.normalized_name)
                    for item in locked_roots:
                        validate_subtree_depth_and_path(item, target, item.name)
                    for item in locked_roots:
                        before_parent_id = item.parent_id
                        item.parent = target
                        item.save()
                        _call_public_audit(
                            audit,
                            request.user,
                            "folder.batch.move",
                            item,
                            parent_id=target.pk,
                            before={"parent_id": before_parent_id},
                            after={"parent_id": target.pk},
                        )
                    transaction.on_commit(lambda: search_views.bump_facet_catalog_version())
                elif operation == "delete":
                    now = timezone.now()
                    by_folder_id = {}
                    for record in locked_materials:
                        by_folder_id.setdefault(record.folder_id, []).append(record)
                    material_ids = []
                    version_ids = []
                    records_to_update = []
                    deleted_folder_ids = set()
                    deleted_record_ids = set()
                    for item in locked_roots:
                        ids = descendants_map[item.pk] - deleted_folder_ids
                        if not ids:
                            continue
                        deleted_folder_ids |= ids
                        token = uuid.uuid4()
                        Folder.objects.filter(pk__in=ids).update(deleted_at=now, deletion_batch=token)
                        for fid in ids:
                            for record in by_folder_id.get(fid, []):
                                if record.pk in deleted_record_ids:
                                    continue
                                deleted_record_ids.add(record.pk)
                                (
                                    record.deleted_at,
                                    record.deleted_by,
                                    record.folder_deletion_batch,
                                    record.updated_at,
                                ) = (
                                    now,
                                    request.user,
                                    token,
                                    now,
                                )
                                records_to_update.append(record)
                                material_ids.append(record.pk)
                                if record.current_version_id:
                                    version_ids.append(record.current_version_id)
                        _call_public_audit(
                            audit,
                            request.user,
                            "folder.batch.delete",
                            item,
                            name=item.name,
                            group_id=item.group_id,
                            deletion_batch=(str(token) if token else None),
                            folders=len(ids),
                            before={"deleted_at": None},
                            after={"deleted_at": now.isoformat()},
                        )
                    if records_to_update:
                        Material.objects.bulk_update(
                            records_to_update,
                            ["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"],
                        )
                    if material_ids:
                        transaction.on_commit(
                            lambda mids=material_ids, vids=version_ids: _call_enqueue_index_materials(
                                mids, version_ids=vids
                            )
                        )
                    transaction.on_commit(lambda: search_views.bump_facet_catalog_version())
                else:
                    raise ValidationError("请选择移动、删除或下载操作。")
            messages.success(request, f"已处理 {len(roots)} 个文件夹，子目录和资料一起处理。")
            return redirect("folder_root", group_id=roots[0].group_id)
        except (ValidationError, IntegrityError) as exc:
            error = "；".join(exc.messages) if isinstance(exc, ValidationError) else "文件夹名称冲突，请检查目标位置。"
    return render(
        request,
        "library/batch_folders.html",
        {"folders": roots, "targets": targets, "operation": operation, "error": error},
    )
