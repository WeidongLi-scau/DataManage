from pathlib import Path
import tempfile
from urllib.parse import urlencode
import uuid
import zipfile

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from ..models import ArchiveGroup, Folder, Material, MaterialVersion, StarredMaterial
from ..permissions import (
    accessible_groups,
    accessible_materials,
    can_manage_material,
    managed_group_id_set,
)
from ..services.audit import build_audit_diff
from ..services.folders import (
    can_create,
    can_manage_folder,
    clean_name,
    create_folder,
    descendants,
    folder_path,
    visible_folders,
)
from ..services.folders import (
    folder_choices as choices,
)
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..templatetags.library_extras import can_preview_version
from ._helpers import (
    _call_enqueue_index_versions,
    _call_public_audit,
    _call_search_materials,
    _call_selected_materials,
    _compat,
    _version_token,
    audit,
    selected_materials,
)


class _FolderConcurrencyConflict(Exception):
    def __init__(self, latest):
        super().__init__("folder_concurrency_conflict")
        self.latest = latest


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
    children_id_map = {}
    tree_nodes = []
    for item in all_folders:
        children_id_map.setdefault(item.parent_id, []).append(item.pk)
        if item.parent_id in nodes:
            nodes[item.parent_id]["children"].append(nodes[item.pk])
        else:
            tree_nodes.append(nodes[item.pk])

    query = request.GET.get("q", "").replace("\x00", "").strip()[:200]
    scope = request.GET.get("scope", "subtree")
    if scope not in {"current", "subtree", "all"}:
        scope = "subtree"

    # Compute descendants in-memory (zero extra DB queries)
    if folder:
        folder_ids = set()
        pending = [folder.pk]
        while pending:
            pk = pending.pop()
            if pk in folder_ids:
                continue
            folder_ids.add(pk)
            pending.extend(children_id_map.get(pk, []))
    else:
        folder_ids = set(by_id.keys())

    is_admin = request.user.is_staff or request.user.is_superuser
    allowed_group_ids = None
    if not is_admin:
        allowed_group_ids = list(accessible_groups(request.user).values_list("pk", flat=True))

    materials = accessible_materials(request.user, allowed_group_ids=allowed_group_ids).select_related(
        "folder__group", "category", "publication", "publication__journal"
    )
    ordered_materials = None
    if query:
        results = _call_search_materials(request.user, query)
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
            else:
                hydrated = []
                for idx in range(0, len(ids), 900):
                    hydrated.extend(materials.filter(pk__in=ids[idx : idx + 900]))
                hydrated.sort(key=lambda item: item.pk)
                hydrated.sort(key=lambda item: item.updated_at, reverse=True)
                ordered_materials = hydrated
        else:
            ids = results.values("pk")
            materials = materials.filter(pk__in=ids)
        query_cf = query.casefold()
        if scope == "current":
            if ordered_materials is None:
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
            if ordered_materials is None:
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

    page = Paginator(
        ordered_materials if ordered_materials is not None else materials.order_by("-updated_at", "pk"),
        30,
    ).get_page(request.GET.get("page"))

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
    if page_items and request.user.is_authenticated:
        starred_ids = set(
            StarredMaterial.objects.filter(
                user=request.user,
                material_id__in=[item.pk for item in page_items],
            ).values_list("material_id", flat=True)
        )
    else:
        starred_ids = set()
    for item in page_items:
        item.can_open_folder = bool(
            item.folder and item.folder.group_id in allowed_group_id_set and item.folder.deleted_at is None
        )
        if item.can_open_folder:
            item.visible_path = folder_path_map.get(item.folder_id) or folder_path(item.folder)
        else:
            item.visible_path = "原归档项目不可访问，可按现有资料授权查看"
        item.can_manage = can_manage_material(request.user, item, managed_group_ids=managed_ids)
        item.is_starred = item.pk in starred_ids
        item.is_previewable = bool(
            item.current_version_id
            and item.current_version.status != MaterialVersion.Status.FAILED
            and can_preview_version(item.current_version)
        )

    if is_admin:
        user_can_create = True
        user_can_manage_folder = bool(folder)
    else:
        is_group_manager = group.managers.filter(pk=request.user.pk).exists()
        user_can_create = is_group_manager or group.members.filter(pk=request.user.pk).exists()
        user_can_manage_folder = bool(folder and (folder.created_by_id == request.user.pk or is_group_manager))

    cross = (
        accessible_materials(request.user, allowed_group_ids=allowed_group_ids)
        .filter(groups=group)
        .exclude(folder__group=group)
        if not folder and not query
        else Material.objects.none()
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
            "tree_nodes": tree_nodes,
            "folders": found_folders,
            "page_obj": page,
            "query": query,
            "scope": scope,
            "filter_query": urlencode({"q": query, "scope": scope}),
            "can_create": user_can_create,
            "can_manage_folder": user_can_manage_folder,
            "cross_materials": cross,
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
        if not can_create(request.user, group):
            raise Http404
    elif not folder or not can_manage_folder(request.user, folder):
        raise Http404
    managed_ids = managed_group_id_set(request.user)
    is_mgr_or_admin = (
        request.user.is_staff or request.user.is_superuser or (managed_ids is not None and group.pk in managed_ids)
    )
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
        if action == "move" and (request.user.is_staff or request.user.is_superuser)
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
                        request.POST.get("description", "")[:500],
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
                        not (request.user.is_staff or request.user.is_superuser)
                        or request.POST.get("authorization_confirmed") != "yes"
                    ):
                        raise ValidationError("跨项目移动需要管理员明确确认授权变化。")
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
                        version_ids = []
                        for item in locked_records:
                            item.groups.set([target_group])
                            item.collections.clear()
                            item.save(update_fields=["updated_at"])
                            if item.current_version_id:
                                version_ids.append(item.current_version_id)
                        if version_ids:
                            transaction.on_commit(lambda ids=version_ids: _call_enqueue_index_versions(ids))
                        folder.group = target_group
                    folder.name, folder.parent = name, parent
                    if action == "rename":
                        folder.description = request.POST.get("description", "")[:500]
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
                    token, now = uuid.uuid4(), timezone.now()
                    Folder.objects.filter(pk__in=affected_ids).update(deleted_at=now, deletion_batch=token)
                    version_ids = []
                    for item in locked_records:
                        item.deleted_at, item.deleted_by, item.folder_deletion_batch = now, request.user, token
                        item.save(update_fields=["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"])
                        if item.current_version_id:
                            version_ids.append(item.current_version_id)
                    if version_ids:
                        transaction.on_commit(lambda ids=version_ids: _call_enqueue_index_versions(ids))
                    _call_public_audit(
                        audit,
                        request.user,
                        "folder.delete",
                        folder,
                        name=folder.name,
                        group_id=folder.group_id,
                        deletion_batch=str(token),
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
    items = _call_selected_materials(selected_materials, request) if request.method == "POST" else None
    managed_ids = managed_group_id_set(request.user)
    if not items or any(not can_manage_material(request.user, item, managed_group_ids=managed_ids) for item in items):
        raise Http404
    targets = choices(request.user)
    error = None
    if request.POST.get("confirmed") == "yes":
        target_id = request.POST.get("folder", "")
        target_pk = _parse_ascii_int(target_id)
        if target_pk is None:
            raise Http404
        target_preview = get_object_or_404(visible_folders(request.user), pk=target_pk)
        try:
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
                    or not accessible_groups(request.user).filter(pk=target.group_id).exists()
                ):
                    raise Http404
                locked_items = list(
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder")
                    .prefetch_related("groups")
                    .filter(pk__in=item_pks, deleted_at__isnull=True)
                    .order_by("pk")
                )
                visible_ids = set(
                    accessible_materials(request.user).filter(pk__in=item_pks).values_list("pk", flat=True)
                )
                if (
                    len(locked_items) != len(items)
                    or len(visible_ids) != len(items)
                    or any(
                        not can_manage_material(request.user, locked, managed_group_ids=managed_ids)
                        for locked in locked_items
                    )
                    or any(locked.folder_id and locked.folder.deleted_at is not None for locked in locked_items)
                ):
                    raise Http404
                cross = any(locked.folder and locked.folder.group_id != target.group_id for locked in locked_items)
                if cross and not (request.user.is_staff or request.user.is_superuser):
                    raise ValidationError("跨项目移动需要管理员操作。")
                if cross and request.POST.get("authorization_confirmed") != "yes":
                    raise ValidationError("跨项目移动将替换原项目授权，请明确确认后再操作。")
                version_ids = []
                for locked in locked_items:
                    before_folder_id = locked.folder_id
                    before_group_ids = sorted(g.pk for g in locked.groups.all())
                    item_cross = bool(locked.folder and locked.folder.group_id != target.group_id)
                    if item_cross:
                        locked.groups.set([target.group])
                        locked.collections.clear()
                        after_group_ids = [target.group_id]
                    elif not locked.folder:
                        locked.groups.add(target.group)
                        after_group_ids = sorted(set(before_group_ids) | {target.group_id})
                    else:
                        after_group_ids = before_group_ids
                    locked.folder = target
                    locked.save(update_fields=["folder", "updated_at"])
                    _call_public_audit(
                        audit,
                        request.user,
                        "material.folder.move",
                        locked,
                        folder_id=target.pk,
                        cross_project=item_cross,
                        before={"folder_id": before_folder_id, "group_ids": before_group_ids},
                        after={"folder_id": target.pk, "group_ids": after_group_ids},
                    )
                    if locked.current_version_id:
                        version_ids.append(locked.current_version_id)
                if version_ids:
                    transaction.on_commit(lambda ids=version_ids: _call_enqueue_index_versions(ids))
            messages.success(request, f"已移动 {len(items)} 份资料，历史版本保留。")
            return redirect("folder_browse", group_id=target.group_id, folder_id=target.pk)
        except ValidationError as exc:
            error = "；".join(exc.messages)
    return render(request, "library/move_materials.html", {"materials": items, "targets": targets, "error": error})


@login_required
def folder_download(request, folder_id, selected_roots=None):
    folder = get_object_or_404(visible_folders(request.user), pk=folder_id)
    folder_ids = set().union(*(descendants(root) for root in (selected_roots or [folder])))
    items = list(
        accessible_materials(request.user).filter(folder_id__in=folder_ids).select_related("folder", "current_version")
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
            for item in items:
                version = item.current_version
                if not version:
                    continue
                name = Path(version.original_name.replace("\\", "/")).name
                archive_name = relative(folders[item.folder_id]) + "/" + name
                if archive_name.casefold() in used:
                    archive_name = relative(folders[item.folder_id]) + f"/{item.pk}-" + name
                while archive_name.casefold() in used:
                    archive_name = relative(folders[item.folder_id]) + f"/{uuid.uuid4().hex[:8]}-" + name
                used.add(archive_name.casefold())
                with (
                    version.original_file.open("rb") as source,
                    archive.open(archive_name, "w", force_zip64=True) as destination,
                ):
                    while chunk := source.read(1024 * 1024):
                        destination.write(chunk)
        output.seek(0)
    except OSError:
        output.close()
        messages.error(request, "部分原文件暂时无法读取，请检查后重试。")
        return redirect("folder_browse", group_id=folder.group_id, folder_id=folder.pk)
    _call_public_audit(audit, request.user, "folder.download", folder, count=len(items))
    response = FileResponse(output, as_attachment=True, filename=f"{folder.name}.zip", content_type="application/zip")
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def folder_restore(request, folder_id):
    is_admin = request.user.is_staff or request.user.is_superuser
    managed_ids = None if is_admin else managed_group_id_set(request.user)
    folder = get_object_or_404(
        Folder.objects.select_related("group", "parent"),
        pk=folder_id,
        deleted_at__isnull=False,
    )
    if not is_admin and (not managed_ids or folder.group_id not in managed_ids):
        raise Http404
    if folder.parent and folder.parent.deletion_batch == folder.deletion_batch:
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
                if not token:
                    raise ValidationError("目录缺少恢复批次，请联系管理员检查。")
                batch_folder_ids = set(
                    Folder.objects.filter(deletion_batch=token, deleted_at__isnull=False).values_list("pk", flat=True)
                )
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
                locked_materials = list(
                    Material.objects.select_for_update(of=("self",))
                    .prefetch_related("groups")
                    .filter(folder_deletion_batch=token)
                    .order_by("pk")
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
                folder.name, folder.parent = name, parent
                folder.save()
                Folder.objects.filter(pk__in=batch_folder_ids).update(deleted_at=None, deletion_batch=None)
                version_ids = []
                for item in locked_materials:
                    item.deleted_at = item.deleted_by = item.folder_deletion_batch = None
                    item.save(update_fields=["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"])
                    if item.current_version_id:
                        version_ids.append(item.current_version_id)
                if version_ids:
                    transaction.on_commit(lambda ids=version_ids: _call_enqueue_index_versions(ids))
                _call_public_audit(
                    audit,
                    request.user,
                    "folder.restore",
                    folder,
                    name=folder.name,
                    group_id=folder.group_id,
                    deletion_batch=str(token),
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
    operation = request.POST.get("operation", "")
    if operation == "download":
        return folder_download(request, roots[0].pk, roots)

    is_admin = request.user.is_staff or request.user.is_superuser
    managed_group_ids = None if is_admin else managed_group_id_set(request.user)
    if not is_admin:
        if any(item.created_by_id != request.user.pk and item.group_id not in managed_group_ids for item in roots):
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
                    if any(
                        item.created_by_id != request.user.pk and item.group_id not in managed_group_ids
                        for item in locked_roots
                    ):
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
                elif operation == "delete":
                    now = timezone.now()
                    by_folder_id = {}
                    for record in locked_materials:
                        by_folder_id.setdefault(record.folder_id, []).append(record)
                    version_ids = []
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
                                record.deleted_at, record.deleted_by, record.folder_deletion_batch = (
                                    now,
                                    request.user,
                                    token,
                                )
                                record.save(
                                    update_fields=["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"]
                                )
                                if record.current_version_id:
                                    version_ids.append(record.current_version_id)
                        _call_public_audit(
                            audit,
                            request.user,
                            "folder.batch.delete",
                            item,
                            name=item.name,
                            group_id=item.group_id,
                            deletion_batch=str(token),
                            folders=len(ids),
                            before={"deleted_at": None},
                            after={"deleted_at": now.isoformat()},
                        )
                    if version_ids:
                        transaction.on_commit(lambda ids=version_ids: _call_enqueue_index_versions(ids))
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
