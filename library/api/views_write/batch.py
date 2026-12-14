import inspect

from django.db import transaction

from ...models import Folder, Material
from ...permissions import accessible_groups
from ...services.audit import audit_agent_api
from ...services.folders import folder_path, visible_folders
from ...services.material_ops import (
    _UNSET as _OPS_UNSET,
)
from ...services.material_ops import (
    BulkOrganizeConflictError,
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizePublicConfirmationError,
    BulkOrganizeValidationError,
    execute_bulk_organize,
)
from ...templatetags.library_extras import split_tags
from ...views._helpers import _call_enqueue_index_materials
from ..auth import (
    api_error,
    api_json_response,
    optimistic_lock_error,
    parse_bool_value,
    parse_json_body,
)
from ..serializers import serialize_folder, serialize_material_summary, serialize_user_summary
from ._common import (
    _MAX_BATCH_ITEMS,
    _parse_int_list,
    _parse_int_value,
    _pkg_attr,
    _user_access_sets,
)


def _materials_batch_organize_view(request):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return api_error("VALIDATION_ERROR", "items must be a non-empty list.", details={"field": "items"})
    max_batch = _pkg_attr("_MAX_BATCH_ITEMS", _MAX_BATCH_ITEMS)
    if len(raw_items) > max_batch:
        return api_error(
            "VALIDATION_ERROR",
            f"Maximum {max_batch} items per batch-organize request.",
            details={"field": "items", "max_items": max_batch},
        )

    parsed_items = []
    seen_ids = set()
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            return api_error(
                "VALIDATION_ERROR",
                f"Item at index {idx} must be an object.",
                details={"field": "items", "index": idx},
            )
        raw_id = entry.get("material_id", entry.get("id"))
        mat_id, err = _parse_int_value(raw_id, field_name="material_id")
        if err is not None:
            return err
        if mat_id in seen_ids:
            return api_error(
                "VALIDATION_ERROR",
                f"Duplicate material_id {mat_id} in items.",
                details={"field": "items", "material_id": mat_id},
            )
        seen_ids.add(mat_id)
        parsed_items.append((mat_id, entry.get("expected_updated_at")))

    operations = payload.get("operations")
    if not isinstance(operations, dict) or not operations:
        return api_error("VALIDATION_ERROR", "operations must be a non-empty object.", details={"field": "operations"})

    dry_run, err = parse_bool_value(payload.get("dry_run"), field_name="dry_run", default=False)
    if err is not None:
        return err

    raw_auth_conf = payload.get("authorization_confirmed", operations.get("authorization_confirmed"))
    authorization_confirmed, err = parse_bool_value(raw_auth_conf, field_name="authorization_confirmed", default=False)
    if err is not None:
        return err

    raw_pub_conf = payload.get("confirm_public", operations.get("confirm_public"))
    confirm_public, err = parse_bool_value(raw_pub_conf, field_name="confirm_public", default=False)
    if err is not None:
        return err

    allowed_op_keys = {
        "folder_id",
        "move_folder_id",
        "category_id",
        "record_type",
        "document_date",
        "lifecycle_status",
        "assigned_reviewer",
        "clear_assigned_reviewer",
        "due_date",
        "clear_due_date",
        "due_note",
        "clear_due_note",
        "add_group_ids",
        "remove_group_ids",
        "set_group_ids",
        "add_collection_ids",
        "remove_collection_ids",
        "add_tags",
        "remove_tags",
        "set_tags",
        "tags_mode",
        "tags",
        "authorization_confirmed",
        "confirm_public",
    }
    unknown_ops = sorted(set(operations.keys()) - allowed_op_keys)
    if unknown_ops:
        return api_error(
            "VALIDATION_ERROR",
            f"Unsupported operation keys: {', '.join(unknown_ops)}.",
            details={"field": "operations", "unknown_keys": unknown_ops},
        )

    visible_folders_fn = _pkg_attr("visible_folders", visible_folders)
    accessible_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    access_sets_fn = _pkg_attr("_user_access_sets", _user_access_sets)
    supports_access_sets = "access_sets" in inspect.signature(execute_bulk_organize).parameters
    precomputed_access_sets = access_sets_fn(user, token=token) if supports_access_sets else None

    has_folder_id = "folder_id" in operations and operations["folder_id"] is not None
    has_move_folder_id = "move_folder_id" in operations and operations["move_folder_id"] is not None
    if has_folder_id and has_move_folder_id and operations["folder_id"] != operations["move_folder_id"]:
        return api_error(
            "VALIDATION_ERROR",
            "folder_id and move_folder_id conflict.",
            details={"field": "operations"},
        )
    raw_target_folder = operations.get("folder_id") if has_folder_id else operations.get("move_folder_id")
    target_folder_pk = _OPS_UNSET
    preview_folder = None
    if raw_target_folder is not None:
        target_folder_pk, err = _parse_int_value(raw_target_folder, field_name="operations.folder_id")
        if err is not None:
            return err
        preview_folder = visible_folders_fn(user, token=token).filter(pk=target_folder_pk).first()
        if preview_folder is None:
            return api_error("NOT_FOUND", "Target folder not found.", status=404)

    category_id = _OPS_UNSET
    if "category_id" in operations:
        raw_cat = operations["category_id"]
        if raw_cat is None or raw_cat == "":
            category_id = None
        else:
            category_id, err = _parse_int_value(raw_cat, field_name="operations.category_id")
            if err is not None:
                return err

    record_type = operations["record_type"] if "record_type" in operations else _OPS_UNSET
    document_date = operations["document_date"] if "document_date" in operations else _OPS_UNSET
    lifecycle_status = operations["lifecycle_status"] if "lifecycle_status" in operations else _OPS_UNSET

    clear_reviewer, err = parse_bool_value(
        operations.get("clear_assigned_reviewer"), field_name="operations.clear_assigned_reviewer", default=False
    )
    if err is not None:
        return err
    if clear_reviewer and operations.get("assigned_reviewer") not in (None, ""):
        return api_error(
            "VALIDATION_ERROR",
            "assigned_reviewer and clear_assigned_reviewer conflict.",
            details={"field": "operations"},
        )
    assigned_reviewer = (
        None
        if clear_reviewer
        else (operations["assigned_reviewer"] if "assigned_reviewer" in operations else _OPS_UNSET)
    )

    clear_due_date, err = parse_bool_value(
        operations.get("clear_due_date"), field_name="operations.clear_due_date", default=False
    )
    if err is not None:
        return err
    if clear_due_date and operations.get("due_date") not in (None, ""):
        return api_error(
            "VALIDATION_ERROR",
            "due_date and clear_due_date conflict.",
            details={"field": "operations"},
        )
    due_date = None if clear_due_date else (operations["due_date"] if "due_date" in operations else _OPS_UNSET)

    clear_due_note, err = parse_bool_value(
        operations.get("clear_due_note"), field_name="operations.clear_due_note", default=False
    )
    if err is not None:
        return err
    if clear_due_note and operations.get("due_note") not in (None, ""):
        return api_error(
            "VALIDATION_ERROR",
            "due_note and clear_due_note conflict.",
            details={"field": "operations"},
        )
    due_note = "" if clear_due_note else (operations["due_note"] if "due_note" in operations else _OPS_UNSET)

    add_group_ids, err = _parse_int_list(operations.get("add_group_ids"), field_name="operations.add_group_ids")
    if err is not None:
        return err
    remove_group_ids, err = _parse_int_list(
        operations.get("remove_group_ids"), field_name="operations.remove_group_ids"
    )
    if err is not None:
        return err
    set_group_ids = _OPS_UNSET
    if "set_group_ids" in operations:
        set_group_ids, err = _parse_int_list(operations.get("set_group_ids"), field_name="operations.set_group_ids")
        if err is not None:
            return err

    add_col_ids, err = _parse_int_list(operations.get("add_collection_ids"), field_name="operations.add_collection_ids")
    if err is not None:
        return err
    remove_col_ids, err = _parse_int_list(
        operations.get("remove_collection_ids"), field_name="operations.remove_collection_ids"
    )
    if err is not None:
        return err

    add_tags = operations.get("add_tags")
    remove_tags = operations.get("remove_tags")
    set_tags = operations["set_tags"] if "set_tags" in operations else _OPS_UNSET
    if set_tags is None:
        set_tags = ""

    tags_mode = operations.get("tags_mode")
    tags_value = operations.get("tags")
    if "tags" in operations and not tags_mode and add_tags is None and remove_tags is None and set_tags is _OPS_UNSET:
        tags_mode = "overwrite"

    try:
        with transaction.atomic():
            if preview_folder is not None:
                locked_target = Folder.objects.select_for_update().filter(pk=target_folder_pk).first()
                if (
                    locked_target is None
                    or locked_target.deleted_at is not None
                    or not accessible_groups_fn(user, token=token).filter(pk=locked_target.group_id).exists()
                ):
                    return api_error("NOT_FOUND", "Target folder not found.", status=404)
                if locked_target.group_id != preview_folder.group_id:
                    return optimistic_lock_error(
                        None,
                        locked_target.updated_at,
                        latest_snapshot=serialize_folder(locked_target, display_path=folder_path(locked_target)),
                        reason="target_folder_group_changed",
                    )

            exec_kwargs = {
                "folder_id": target_folder_pk,
                "category_id": category_id,
                "record_type": record_type,
                "document_date": document_date,
                "lifecycle_status": lifecycle_status,
                "assigned_reviewer": assigned_reviewer,
                "due_date": due_date,
                "due_note": due_note,
                "add_tags": add_tags,
                "remove_tags": remove_tags,
                "set_tags": set_tags,
                "tags_mode": tags_mode,
                "tags_value": tags_value,
                "add_group_ids": add_group_ids,
                "remove_group_ids": remove_group_ids,
                "set_group_ids": set_group_ids,
                "add_collection_ids": add_col_ids,
                "remove_collection_ids": remove_col_ids,
                "authorization_confirmed": bool(authorization_confirmed),
                "confirm_public": bool(confirm_public),
                "dry_run": bool(dry_run),
                "require_expected_updated_at": True,
                "token": token,
                "audit_fn": lambda item, details: audit_fn(request, "material.batch_organize", item, details=details),
                "enqueue_index_fn": enqueue_index_fn,
            }
            if supports_access_sets:
                exec_kwargs["access_sets"] = precomputed_access_sets
            res = execute_bulk_organize(user, parsed_items, **exec_kwargs)
    except BulkOrganizeConflictError as exc:
        first_raw = exc.conflicts[0]
        if "material" in first_raw:
            if precomputed_access_sets is None:
                precomputed_access_sets = access_sets_fn(user, token=token)
            _, allowed_group_id_set, allowed_collection_id_set = precomputed_access_sets
            api_conflicts = []
            for c in exc.conflicts:
                mat = c["material"]
                latest_item = serialize_material_summary(
                    mat,
                    allowed_group_id_set=allowed_group_id_set,
                    allowed_collection_id_set=allowed_collection_id_set,
                )
                api_conflicts.append(
                    {
                        "material_id": c["material_id"],
                        "reason": c["reason"],
                        "expected_updated_at": c["expected_updated_at"],
                        "current_updated_at": c["current_updated_at"],
                        "current_version_token": c["current_version_token"],
                        "latest": latest_item,
                    }
                )
            first = api_conflicts[0]
            return optimistic_lock_error(
                first["expected_updated_at"],
                first_raw["material"].updated_at,
                latest_snapshot=first["latest"],
                reason=first["reason"],
                extra_details={"conflicts": api_conflicts},
            )
        return optimistic_lock_error(
            None,
            None,
            latest_snapshot=first_raw,
            reason=first_raw.get("reason", "stale_expected_updated_at"),
            extra_details={"conflicts": exc.conflicts},
        )
    except (BulkOrganizeValidationError, BulkOrganizePublicConfirmationError) as exc:
        return api_error("VALIDATION_ERROR", exc.message, status=400, details=exc.details)
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", exc.message, status=404, details=exc.details)
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", exc.message, status=403, details=exc.details)

    if res["dry_run"]:
        return api_json_response(
            {
                "dry_run": True,
                "item_count": res["item_count"],
                "public_exposure_confirmation_required": res["public_exposure_confirmation_required"],
                "exposed_material_ids": res["exposed_material_ids"],
                "items": [
                    {
                        "material_id": plan["item"].pk,
                        "title": plan["item"].title,
                        "folder_id": plan["final_folder"].pk if plan["final_folder"] else None,
                        "category_id": plan["final_category"].pk if plan["final_category"] else None,
                        "record_type": plan["final_record_type"],
                        "document_date": plan["final_document_date"].isoformat()
                        if plan["final_document_date"]
                        else None,
                        "lifecycle_status": plan["final_lifecycle_status"],
                        "assigned_reviewer": (
                            serialize_user_summary(plan["final_reviewer"]) if plan["final_reviewer"] else None
                        ),
                        "due_date": plan["final_due_date"].isoformat() if plan["final_due_date"] else None,
                        "due_note": plan["final_due_note"],
                        "group_ids": sorted(g.pk for g in plan["final_groups"]),
                        "collection_ids": sorted(c.pk for c in plan["final_cols"]),
                        "tags": split_tags(plan["final_tags"]),
                    }
                    for plan in res["planned_items"]
                ],
            }
        )

    if precomputed_access_sets is None:
        precomputed_access_sets = res.get("access_sets") or access_sets_fn(user, token=token)
    _, allowed_group_id_set, allowed_collection_id_set = precomputed_access_sets

    item_pks = [mat_id for mat_id, _ in parsed_items]
    refreshed = {
        m.pk: m
        for m in Material.objects.filter(pk__in=item_pks)
        .select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "assigned_reviewer",
            "current_version",
            "current_version__created_by",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("groups", "collections")
    }
    serialized_items = []
    for mat_id, _ in parsed_items:
        mat_obj = refreshed[mat_id]
        entry = serialize_material_summary(
            mat_obj,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            extra_fields={
                "has_file": mat_obj.current_version_id is not None,
                "status": mat_obj.current_version.status if mat_obj.current_version_id else "none",
                "lifecycle_status": mat_obj.lifecycle_status,
                "assigned_reviewer": (
                    serialize_user_summary(mat_obj.assigned_reviewer) if mat_obj.assigned_reviewer_id else None
                ),
                "due_date": mat_obj.due_date.isoformat() if mat_obj.due_date else None,
                "due_note": mat_obj.due_note,
            },
        )
        cur_ver = entry.get("current_version")
        if isinstance(cur_ver, dict) and mat_obj.current_version_id:
            cur_ver["change_note"] = mat_obj.current_version.change_note or ""
            cur_ver["version_label"] = mat_obj.current_version.version_label or ""
        serialized_items.append(entry)
    return api_json_response(
        {
            "dry_run": False,
            "updated_count": res["updated_count"],
            "items": serialized_items,
        }
    )
