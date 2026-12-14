from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from ...models import ArchiveGroup, Folder, Material
from ...permissions import (
    accessible_groups,
    can_create_folder_in_group,
    can_manage_material,
    can_write_folder,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
)
from ...services.audit import audit_agent_api, build_audit_diff
from ...services.folders import (
    can_create,
    can_manage_folder,
    clean_name,
    create_folder,
    descendants,
    folder_path,
    visible_folders,
)
from ...services.material_ops import (
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizeValidationError,
    restore_folder_batch,
    set_object_lock,
    soft_delete_folder_subtree,
)
from ...views._helpers import _call_enqueue_index_materials
from ..auth import (
    agent_method_dispatch,
    api_error,
    api_json_response,
    matches_expected_updated_at,
    optimistic_lock_error,
    parse_bool_value,
    parse_json_body,
)
from ..serializers import serialize_folder
from ._common import (
    _MAX_FOLDER_DEPTH,
    _MAX_FOLDER_PATH_LEN,
    _UNSET,
    _folder_depth_and_path,
    _parse_int_value,
    _pkg_attr,
    _subtree_max_depth_and_path,
)


def _project_folders_create_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    can_create_fn = _pkg_attr("can_create", can_create)
    clean_name_fn = _pkg_attr("clean_name", clean_name)
    visible_folders_fn = _pkg_attr("visible_folders", visible_folders)
    create_folder_fn = _pkg_attr("create_folder", create_folder)
    folder_path_fn = _pkg_attr("folder_path", folder_path)
    depth_path_fn = _pkg_attr("_folder_depth_and_path", _folder_depth_and_path)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)

    group = accessible_groups_fn(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)
    if not can_create_fn(user, group, token=token):
        return api_error(
            "PERMISSION_DENIED",
            "You do not have permission to create folders in this project group.",
            status=403,
        )

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_name = payload.get("name")
    if not isinstance(raw_name, str):
        return api_error("VALIDATION_ERROR", "Folder name must be a string.", details={"field": "name"})
    try:
        cleaned_name = clean_name_fn(raw_name)
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "name"})

    raw_desc = payload.get("description", "")
    if raw_desc is None:
        raw_desc = ""
    if not isinstance(raw_desc, str):
        return api_error("VALIDATION_ERROR", "Folder description must be a string.", details={"field": "description"})
    cleaned_desc = raw_desc.strip()
    if len(cleaned_desc) > 500:
        return api_error(
            "VALIDATION_ERROR",
            "Folder description exceeds 500 characters.",
            details={"field": "description", "max_length": 500},
        )

    group_folders = visible_folders_fn(user, token=token).filter(group=group)
    parent = None
    raw_parent_id = payload.get("parent_id")
    if raw_parent_id is not None:
        parent_pk, err = _parse_int_value(raw_parent_id, field_name="parent_id")
        if err is not None:
            return err
        parent = group_folders.filter(pk=parent_pk).first()
        if parent is None:
            return api_error("NOT_FOUND", "Parent folder not found in this project group.", status=404)
        if not can_write_folder(user, parent, token=token):
            return api_error(
                "PERMISSION_DENIED",
                "You do not have permission to create subfolders in this locked folder.",
                status=403,
            )

    depth, rel_path = depth_path_fn(parent, cleaned_name)
    if depth > _MAX_FOLDER_DEPTH or len(rel_path) > _MAX_FOLDER_PATH_LEN:
        return api_error(
            "VALIDATION_ERROR",
            f"Folder depth (max {_MAX_FOLDER_DEPTH}) or path length (max {_MAX_FOLDER_PATH_LEN}) exceeded.",
            details={"depth": depth, "path_length": len(rel_path)},
        )

    try:
        new_folder = create_folder_fn(group, parent, cleaned_name, user, cleaned_desc)
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "name"})

    audit_fn(request, "folder.create", new_folder, details={"group_id": group.pk, "parent_id": new_folder.parent_id})
    created_payload = serialize_folder(new_folder, display_path=folder_path_fn(new_folder), material_count=0)
    created_payload["is_locked"] = bool(new_folder.is_locked)
    return api_json_response(
        created_payload,
        status=201,
    )


def _folder_update_view(request, folder_id: int):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    visible_folders_fn = _pkg_attr("visible_folders", visible_folders)
    can_manage_folder_fn = _pkg_attr("can_manage_folder", can_manage_folder)
    accessible_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    clean_name_fn = _pkg_attr("clean_name", clean_name)
    descendants_fn = _pkg_attr("descendants", descendants)
    folder_path_fn = _pkg_attr("folder_path", folder_path)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    managed_group_id_set_fn = _pkg_attr("managed_group_id_set", managed_group_id_set)
    subtree_bounds_fn = _pkg_attr("_subtree_max_depth_and_path", _subtree_max_depth_and_path)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)
    enqueue_index_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    preview = visible_folders_fn(user, token=token).filter(pk=folder_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Folder not found.", status=404)
    if not can_manage_folder_fn(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to manage this folder.", status=403)

    is_admin = is_unrestricted_staff(user, token=token)
    has_parent_change = "parent_id" in payload
    target_parent_preview = None
    if has_parent_change and payload["parent_id"] is not None:
        parent_pk, err = _parse_int_value(payload["parent_id"], field_name="parent_id")
        if err is not None:
            return err
        target_parent_preview = visible_folders_fn(user, token=token).filter(pk=parent_pk).first()
        if target_parent_preview is None:
            return api_error("NOT_FOUND", "Target parent folder not found.", status=404)

    authorization_confirmed, err = parse_bool_value(
        payload.get("authorization_confirmed"), field_name="authorization_confirmed", default=False
    )
    if err is not None:
        return err

    raw_desc = payload.get("description") if "description" in payload else _UNSET
    if raw_desc is not _UNSET:
        if raw_desc is None:
            raw_desc = ""
        elif not isinstance(raw_desc, str):
            return api_error("VALIDATION_ERROR", "description must be a string.", details={"field": "description"})
        else:
            raw_desc = raw_desc.strip()
            if len(raw_desc) > 500:
                return api_error(
                    "VALIDATION_ERROR",
                    "Folder description exceeds 500 characters.",
                    details={"field": "description", "max_length": 500},
                )

    raw_name = payload.get("name") if "name" in payload else _UNSET
    if raw_name is not _UNSET:
        if not isinstance(raw_name, str):
            return api_error("VALIDATION_ERROR", "name must be a string.", details={"field": "name"})
        try:
            raw_name = clean_name_fn(raw_name)
        except ValidationError as exc:
            return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "name"})

    raw_expected = payload.get("expected_updated_at")
    with transaction.atomic():
        group_ids_to_lock = sorted(
            {preview.group_id} | ({target_parent_preview.group_id} if target_parent_preview else set())
        )
        list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))

        affected_ids = descendants_fn(preview)
        lock_folder_ids = sorted(affected_ids | ({target_parent_preview.pk} if target_parent_preview else set()))
        locked_folders = {
            f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=lock_folder_ids).order_by("pk")
        }
        folder = locked_folders.get(preview.pk)
        if (
            folder is None
            or folder.deleted_at is not None
            or not accessible_groups_fn(user, token=token).filter(pk=folder.group_id).exists()
        ):
            return api_error("NOT_FOUND", "Folder not found.", status=404)
        if not can_manage_folder_fn(user, folder, token=token):
            return api_error("PERMISSION_DENIED", "You do not have permission to manage this folder.", status=403)
        if folder.group_id != preview.group_id:
            return optimistic_lock_error(
                raw_expected,
                folder.updated_at,
                latest_snapshot=serialize_folder(folder, display_path=folder_path_fn(folder)),
                reason="folder_group_changed",
            )

        locked_records = list(
            Material.objects.select_for_update(of=("self",))
            .prefetch_related("groups")
            .filter(folder_id__in=affected_ids, deleted_at__isnull=True)
            .order_by("pk")
        )

        matched, reason = matches_expected_updated_at(raw_expected, folder.updated_at)
        if not matched:
            latest = serialize_folder(folder, display_path=folder_path_fn(folder))
            return optimistic_lock_error(raw_expected, folder.updated_at, latest_snapshot=latest, reason=reason)

        before_folder = {
            "name": folder.name,
            "description": folder.description,
            "parent_id": folder.parent_id,
            "group_id": folder.group_id,
        }
        new_name = raw_name if raw_name is not _UNSET else folder.name
        new_parent = folder.parent
        if has_parent_change:
            if target_parent_preview is not None:
                new_parent = locked_folders.get(target_parent_preview.pk)
                if (
                    new_parent is None
                    or new_parent.deleted_at is not None
                    or not accessible_groups_fn(user, token=token).filter(pk=new_parent.group_id).exists()
                ):
                    return api_error("NOT_FOUND", "Target parent folder not found.", status=404)
                if new_parent.group_id != target_parent_preview.group_id:
                    return optimistic_lock_error(
                        raw_expected,
                        folder.updated_at,
                        latest_snapshot=serialize_folder(folder, display_path=folder_path_fn(folder)),
                        reason="target_parent_group_changed",
                    )
                if new_parent.pk in affected_ids:
                    return api_error(
                        "VALIDATION_ERROR",
                        "Cannot move a folder into itself or one of its descendants.",
                        details={"field": "parent_id"},
                    )
            else:
                new_parent = None

        moved = has_parent_change and (new_parent.pk if new_parent else None) != folder.parent_id
        managed_ids = managed_group_id_set_fn(user, token=token)
        if moved and any(
            not can_manage_material_fn(user, item, managed_group_ids=managed_ids, token=token)
            for item in locked_records
        ):
            return api_error(
                "PERMISSION_DENIED",
                "Subtree contains materials you do not have permission to move.",
                status=403,
            )

        target_group = new_parent.group if new_parent else folder.group
        cross_group = target_group.pk != folder.group_id
        if moved and not cross_group and new_parent is not None:
            if not can_create_folder_in_group(user, target_group, parent=new_parent, token=token):
                return api_error(
                    "PERMISSION_DENIED",
                    "You do not have permission to move folders into this locked parent folder.",
                    status=403,
                )
        if cross_group:
            if not is_admin:
                return api_error(
                    "PERMISSION_DENIED",
                    "Cross-project folder moves require staff or superuser privileges.",
                    status=403,
                )
            if not authorization_confirmed:
                return api_error(
                    "VALIDATION_ERROR",
                    "Cross-project folder move changes group authorization; set authorization_confirmed=true.",
                    details={"reason": "authorization_confirmation_required"},
                )
            if Folder.objects.filter(
                pk__in=descendants_fn(folder, include_deleted=True), deleted_at__isnull=False
            ).exists():
                return api_error(
                    "VALIDATION_ERROR",
                    "Restore deleted subfolders before moving this folder across projects.",
                    details={"reason": "deleted_subfolders_present"},
                )

        max_depth, max_path_len = subtree_bounds_fn(folder, new_parent, new_name)
        if max_depth > _MAX_FOLDER_DEPTH or max_path_len > _MAX_FOLDER_PATH_LEN:
            return api_error(
                "VALIDATION_ERROR",
                f"Resulting folder depth (max {_MAX_FOLDER_DEPTH}) or path length (max {_MAX_FOLDER_PATH_LEN}) exceeded.",
                details={"depth": max_depth, "path_length": max_path_len},
            )

        if (
            Folder.objects.filter(
                group=target_group,
                parent=new_parent,
                normalized_name=new_name.casefold(),
                deleted_at__isnull=True,
            )
            .exclude(pk=folder.pk)
            .exists()
        ):
            return api_error(
                "VALIDATION_ERROR",
                "An active folder with the same name already exists at the target location.",
                details={"field": "name"},
            )

        if cross_group:
            Folder.objects.filter(pk__in=affected_ids).update(group=target_group, updated_at=timezone.now())
            material_ids = []
            version_ids = []
            for item in locked_records:
                item.groups.set([target_group])
                item.collections.clear()
                item.save(update_fields=["updated_at"])
                material_ids.append(item.pk)
                if item.current_version_id:
                    version_ids.append(item.current_version_id)
            if material_ids:
                transaction.on_commit(
                    lambda mids=material_ids, vids=version_ids, fn=enqueue_index_fn: fn(mids, version_ids=vids)
                )
            folder.group = target_group

        folder.name = new_name
        folder.parent = new_parent
        if raw_desc is not _UNSET:
            folder.description = raw_desc
        try:
            folder.save()
        except IntegrityError:
            return api_error(
                "VALIDATION_ERROR",
                "An active folder with the same name already exists at the target location.",
                details={"field": "name"},
            )
        after_folder = {
            "name": folder.name,
            "description": folder.description,
            "parent_id": folder.parent_id,
            "group_id": folder.group_id,
        }
        audit_fn(
            request,
            "folder.move" if moved else "folder.rename",
            folder,
            details={
                "group_id": folder.group_id,
                "parent_id": folder.parent_id,
                "cross_project": bool(cross_group),
                **diff_fn(before_folder, after_folder),
            },
        )

    folder.refresh_from_db()
    return api_json_response(serialize_folder(folder, display_path=folder_path_fn(folder)))


def _folder_delete_view(request, folder_id: int):
    user = request.agent_user
    token = request.agent_token
    visible_folders_fn = _pkg_attr("visible_folders", visible_folders)
    can_manage_folder_fn = _pkg_attr("can_manage_folder", can_manage_folder)
    accessible_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    descendants_fn = _pkg_attr("descendants", descendants)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    managed_group_id_set_fn = _pkg_attr("managed_group_id_set", managed_group_id_set)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    preview = visible_folders_fn(user, token=token).filter(pk=folder_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Folder not found.", status=404)
    if not can_manage_folder_fn(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to delete this folder.", status=403)

    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=preview.group_id)
        affected_ids = descendants_fn(preview)
        locked_folders = {
            f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=sorted(affected_ids)).order_by("pk")
        }
        folder = locked_folders.get(preview.pk)
        if (
            folder is None
            or folder.deleted_at is not None
            or not accessible_groups_fn(user, token=token).filter(pk=folder.group_id).exists()
        ):
            return api_error("NOT_FOUND", "Folder not found.", status=404)
        if not can_manage_folder_fn(user, folder, token=token):
            return api_error("PERMISSION_DENIED", "You do not have permission to delete this folder.", status=403)

        locked_records = list(
            Material.objects.select_for_update(of=("self",))
            .prefetch_related("groups")
            .filter(folder_id__in=affected_ids, deleted_at__isnull=True)
            .order_by("pk")
        )
        managed_ids = managed_group_id_set_fn(user, token=token)
        if any(
            not can_manage_material_fn(user, item, managed_group_ids=managed_ids, token=token)
            for item in locked_records
        ):
            return api_error(
                "PERMISSION_DENIED",
                "Folder contains materials you do not have permission to delete.",
                status=403,
            )

        now = timezone.now()
        del_token, material_ids, version_ids = soft_delete_folder_subtree(
            affected_ids, locked_records, actor=user, now=now
        )
        if material_ids:
            transaction.on_commit(
                lambda mids=material_ids, vids=version_ids, fn=enqueue_index_fn: fn(mids, version_ids=vids)
            )
        audit_fn(
            request,
            "folder.delete",
            folder,
            details={
                "name": folder.name,
                "group_id": folder.group_id,
                "folders": len(affected_ids),
                "materials": len(locked_records),
                "deletion_batch": str(del_token) if del_token else None,
                "before": {"deleted_at": None},
                "after": {"deleted_at": now.isoformat()},
            },
        )

    return api_json_response(
        {
            "deleted": True,
            "id": folder.pk,
            "deletion_batch": str(del_token),
            "deleted_folders_count": len(affected_ids),
            "deleted_materials_count": len(locked_records),
            "restore_url": f"/api/v1/folders/{folder.pk}/restore/",
        }
    )


def _folder_restore_view(request, folder_id: int):
    user = request.agent_user
    agent_token = request.agent_token
    accessible_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    clean_name_fn = _pkg_attr("clean_name", clean_name)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    managed_group_id_set_fn = _pkg_attr("managed_group_id_set", managed_group_id_set)
    subtree_bounds_fn = _pkg_attr("_subtree_max_depth_and_path", _subtree_max_depth_and_path)
    folder_path_fn = _pkg_attr("folder_path", folder_path)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    preview = (
        Folder.objects.select_related("group", "parent")
        .filter(pk=folder_id, deleted_at__isnull=False, group__in=accessible_groups_fn(user, token=agent_token))
        .first()
    )
    if preview is None:
        return api_error("NOT_FOUND", "Deleted folder not found.", status=404)
    if (
        preview.parent
        and preview.deletion_batch is not None
        and preview.parent.deletion_batch == preview.deletion_batch
    ):
        return api_error(
            "VALIDATION_ERROR",
            "Restore the top-most folder of this deletion batch first.",
            details={"reason": "must_restore_batch_root", "parent_id": preview.parent_id},
        )

    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    if is_restricted_security_role(user):
        return api_error("PERMISSION_DENIED", "You do not have permission to restore this folder.", status=403)

    is_unrestricted = is_unrestricted_staff(user, token=agent_token)
    managed_ids = None if is_unrestricted else managed_group_id_set_fn(user, token=agent_token)
    if not is_unrestricted and (not managed_ids or preview.group_id not in managed_ids):
        return api_error("PERMISSION_DENIED", "You do not have permission to restore this folder.", status=403)

    parent_override = _UNSET
    if "parent_id" in payload:
        if payload["parent_id"] is None:
            parent_override = None
        else:
            parent_pk, err = _parse_int_value(payload["parent_id"], field_name="parent_id")
            if err is not None:
                return err
            parent_override = parent_pk

    name_override = _UNSET
    if "name" in payload:
        if not isinstance(payload["name"], str):
            return api_error("VALIDATION_ERROR", "name must be a string.", details={"field": "name"})
        try:
            name_override = clean_name_fn(payload["name"])
        except ValidationError as exc:
            return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "name"})

    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=preview.group_id)
        del_token = preview.deletion_batch
        if del_token is not None:
            batch_folder_ids = set(
                Folder.objects.filter(deletion_batch=del_token, deleted_at__isnull=False).values_list("pk", flat=True)
            )
        else:
            batch_folder_ids = {preview.pk}
        extra_parent_pk = (
            {parent_override}
            if isinstance(parent_override, int)
            else ({preview.parent_id} if parent_override is _UNSET and preview.parent_id else set())
        )
        lock_ids = sorted(batch_folder_ids | {preview.pk} | extra_parent_pk)
        locked_folders = {f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=lock_ids).order_by("pk")}
        folder = locked_folders.get(preview.pk)
        if folder is None or folder.deleted_at is None:
            return api_error("NOT_FOUND", "Deleted folder not found.", status=404)
        managed_ids = None if is_unrestricted else managed_group_id_set_fn(user, token=agent_token)
        if not is_unrestricted and (not managed_ids or folder.group_id not in managed_ids):
            return api_error("PERMISSION_DENIED", "You do not have permission to restore this folder.", status=403)

        if del_token is not None:
            locked_materials = list(
                Material.objects.select_for_update(of=("self",))
                .prefetch_related("groups")
                .filter(folder_deletion_batch=del_token)
                .order_by("pk")
            )
        else:
            locked_materials = []
        if not is_unrestricted and any(
            not can_manage_material_fn(user, item, managed_group_ids=managed_ids, token=agent_token)
            for item in locked_materials
        ):
            return api_error(
                "PERMISSION_DENIED",
                "Deletion batch contains materials you do not have permission to restore.",
                status=403,
            )

        if parent_override is _UNSET:
            target_parent = locked_folders.get(folder.parent_id) if folder.parent_id else None
            if target_parent is not None and target_parent.deleted_at is not None:
                return api_error(
                    "VALIDATION_ERROR",
                    "Parent folder is still deleted; restore parent folder first or specify parent_id.",
                    details={"reason": "parent_folder_deleted", "parent_id": target_parent.pk},
                )
        elif parent_override is None:
            target_parent = None
        else:
            target_parent = locked_folders.get(parent_override)
            if (
                target_parent is None
                or target_parent.deleted_at is not None
                or target_parent.group_id != folder.group_id
                or target_parent.pk in batch_folder_ids
            ):
                return api_error("NOT_FOUND", "Target parent folder not found in project group.", status=404)

        final_name = name_override if name_override is not _UNSET else folder.name
        max_depth, max_path_len = subtree_bounds_fn(folder, target_parent, final_name, deletion_batch=del_token)
        if max_depth > _MAX_FOLDER_DEPTH or max_path_len > _MAX_FOLDER_PATH_LEN:
            return api_error(
                "VALIDATION_ERROR",
                f"Restored folder depth (max {_MAX_FOLDER_DEPTH}) or path length (max {_MAX_FOLDER_PATH_LEN}) exceeded.",
                details={"depth": max_depth, "path_length": max_path_len},
            )
        if Folder.objects.filter(
            group_id=folder.group_id,
            parent=target_parent,
            normalized_name=final_name.casefold(),
            deleted_at__isnull=True,
        ).exists():
            return api_error(
                "VALIDATION_ERROR",
                "An active folder with the same name already exists at the restore target.",
                details={"field": "name"},
            )

        before_restore = {
            "name": folder.name,
            "parent_id": folder.parent_id,
            "deleted_at": folder.deleted_at.isoformat() if folder.deleted_at else None,
        }
        material_ids, version_ids = restore_folder_batch(
            folder,
            final_name=final_name,
            target_parent=target_parent,
            batch_folder_ids=batch_folder_ids,
            locked_materials=locked_materials,
        )
        if material_ids:
            transaction.on_commit(
                lambda mids=material_ids, vids=version_ids, fn=enqueue_index_fn: fn(mids, version_ids=vids)
            )
        audit_fn(
            request,
            "folder.restore",
            folder,
            details={
                "name": folder.name,
                "group_id": folder.group_id,
                "deletion_batch": str(del_token) if del_token else None,
                "folders": len(batch_folder_ids),
                "materials": len(locked_materials),
                "before": before_restore,
                "after": {"name": folder.name, "parent_id": folder.parent_id, "deleted_at": None},
            },
        )

    folder.refresh_from_db()
    restored_folder_payload = serialize_folder(folder, display_path=folder_path_fn(folder))
    restored_folder_payload["is_locked"] = bool(folder.is_locked)
    return api_json_response(
        {
            "restored": True,
            "folder": restored_folder_payload,
            "restored_folders_count": len(batch_folder_ids),
            "restored_materials_count": len(locked_materials),
        }
    )


def _folder_lock_view(request, folder_id: int):
    user = request.agent_user
    token = request.agent_token
    visible_folders_fn = _pkg_attr("visible_folders", visible_folders)
    folder = visible_folders_fn(user, token=token).select_related("group").filter(pk=folder_id).first()
    if folder is None:
        return api_error("NOT_FOUND", "Folder not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    target_locked, err = parse_bool_value(payload.get("is_locked"), field_name="is_locked")
    if err is not None:
        return err
    if target_locked is None:
        return api_error("VALIDATION_ERROR", "is_locked must be a boolean.", details={"field": "is_locked"})

    if "expected_updated_at" in payload and payload["expected_updated_at"] is not None:
        matched, reason = matches_expected_updated_at(payload.get("expected_updated_at"), folder.updated_at)
        if not matched:
            latest = serialize_folder(folder, display_path=folder_path(folder))
            latest["is_locked"] = bool(folder.is_locked)
            return optimistic_lock_error(
                payload.get("expected_updated_at"),
                folder.updated_at,
                latest_snapshot=latest,
                reason=reason,
            )

    try:
        updated = set_object_lock(user, folder, is_locked=bool(target_locked), token=token)
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    _pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "folder.lock" if updated.is_locked else "folder.unlock",
        updated,
        details={"folder_id": updated.pk, "is_locked": bool(updated.is_locked)},
    )
    folder_payload = serialize_folder(updated, display_path=folder_path(updated))
    folder_payload["is_locked"] = bool(updated.is_locked)
    return api_json_response(folder_payload)


folder_lock = agent_method_dispatch({"POST": ("write", _folder_lock_view)})
