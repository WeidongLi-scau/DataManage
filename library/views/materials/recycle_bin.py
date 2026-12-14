from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from ...models import ArchiveGroup, Folder, Material
from ...permissions import (
    accessible_materials,
    accessible_recycle_bin_folders,
    accessible_recycle_bin_materials,
    can_access_recycle_bin,
    can_purge_recycle_bin,
    can_restore_deleted_material,
    is_unrestricted_staff,
    managed_group_id_set,
)
from ...services.material_ops import restore_single_material
from ...services.validation import parse_ascii_int as _parse_ascii_int
from ...services.validation import strip_nul
from .._helpers import _audit, _call_audit, _call_delete_index_materials, _call_enqueue_index_materials
from ._helpers import _cleanup_previews, _pkg_attr


@login_required
@never_cache
def recycle_bin(request):
    if not can_access_recycle_bin(request.user):
        raise Http404
    is_admin = is_unrestricted_staff(request.user)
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
    is_admin = is_unrestricted_staff(request.user)
    managed_ids = set() if is_admin else managed_group_id_set(request.user)
    operation = strip_nul(request.POST.get("operation", "")).strip()
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    delete_idx_fn = _pkg_attr("_call_delete_index_materials", _call_delete_index_materials)
    cleanup_previews_fn = _pkg_attr("_cleanup_previews", _cleanup_previews)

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
                call_audit_fn(
                    audit_fn,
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
                    lambda mids=material_ids, vids=version_ids, fn=enqueue_idx_fn: fn(mids, version_ids=vids)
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
        unique_ids = sorted(set(parsed_ids))
        with transaction.atomic():
            purge_qs = Material.objects.select_for_update().filter(pk__in=unique_ids, deleted_at__isnull=False)
            if not is_admin:
                visible_ids = set(
                    accessible_recycle_bin_materials(request.user, managed_group_ids=managed_ids)
                    .filter(pk__in=unique_ids)
                    .exclude(groups__sensitivity=ArchiveGroup.Sensitivity.SECRET)
                    .exclude(folder__group__sensitivity=ArchiveGroup.Sensitivity.SECRET)
                    .values_list("pk", flat=True)
                )
                if len(visible_ids) != len(unique_ids):
                    raise Http404
                purge_qs = purge_qs.filter(pk__in=visible_ids)
            locked_items = list(purge_qs.order_by("pk"))
            if not is_admin and len(locked_items) != len(unique_ids):
                raise Http404
            for item in locked_items:
                versions = list(item.versions.only("id", "preview_file"))
                preview_names.extend(v.preview_file.name for v in versions if v.preview_file)
                item_pk, item_title = item.pk, item.title
                purged_material_ids.append(item_pk)
                item.current_version = None
                item.save(update_fields=["current_version"])
                item.delete()
                call_audit_fn(audit_fn, request, "material.purge", None, material_id=item_pk, title=item_title[:120])
                purged += 1
            if preview_names:
                transaction.on_commit(lambda previews=list(preview_names), fn=cleanup_previews_fn: fn(previews))
            if purged_material_ids:
                transaction.on_commit(lambda ids=list(purged_material_ids), fn=delete_idx_fn: fn(ids))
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
        root_qs = (
            Folder.objects.filter(deleted_at__isnull=False)
            if is_admin
            else accessible_recycle_bin_folders(request.user, managed_group_ids=managed_ids)
        )
        root_preview = get_object_or_404(root_qs, pk=folder_pk)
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
            locked_folders_qs = (
                Folder.objects.select_for_update(of=("self",))
                .select_related("group")
                .filter(
                    pk__in=sorted(set(candidate_folder_ids)),
                    deleted_at__isnull=False,
                )
            )
            if not is_admin:
                locked_folders_qs = locked_folders_qs.exclude(group__sensitivity=ArchiveGroup.Sensitivity.SECRET)
            locked_folders = list(locked_folders_qs.order_by("pk"))
            locked_map = {f.pk: f for f in locked_folders}
            root = locked_map.get(folder_pk)
            if root is None:
                raise Http404
            if not is_admin and (
                root.group.sensitivity == ArchiveGroup.Sensitivity.SECRET
                or Material.objects.filter(
                    folder_id__in=[f.pk for f in locked_folders],
                    groups__sensitivity=ArchiveGroup.Sensitivity.SECRET,
                ).exists()
            ):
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
            call_audit_fn(
                audit_fn,
                request,
                "folder.purge",
                None,
                folder_id=folder_pk,
                folder_count=len(folder_ids),
                material_count=len(deleted_mats),
            )
            if preview_names:
                transaction.on_commit(lambda previews=list(preview_names), fn=cleanup_previews_fn: fn(previews))
            if purged_material_ids:
                transaction.on_commit(lambda ids=list(purged_material_ids), fn=delete_idx_fn: fn(ids))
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
    restore_fn = _pkg_attr("restore_single_material", restore_single_material)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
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
        before_deleted_at, _, _ = restore_fn(locked, clear_folder_batch=False)
        call_audit_fn(
            audit_fn,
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
            lambda mid=locked.pk, version_ids=vids, fn=enqueue_idx_fn: fn([mid], version_ids=version_ids)
        )
    messages.success(request, "资料已恢复。")
    return redirect("recycle_bin" if can_access_recycle_bin(request.user) else "home")


__all__ = [
    "recycle_bin",
    "recycle_bin_batch",
    "restore_material",
]
