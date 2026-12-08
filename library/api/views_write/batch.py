from django.db import transaction

from ...models import ArchiveGroup, Folder, Material, MaterialCategory, MaterialCollection
from ...permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
    can_publish_to_group,
    managed_group_id_set,
    requires_public_exposure_confirmation,
)
from ...services.audit import audit_agent_api, build_audit_diff
from ...services.folders import folder_path, visible_folders
from ...templatetags.library_extras import split_tags
from ...views._helpers import _call_enqueue_index_materials, _version_token
from ..auth import (
    api_error,
    api_json_response,
    matches_expected_updated_at,
    optimistic_lock_error,
    parse_bool_value,
    parse_json_body,
)
from ..serializers import iso_dt, serialize_folder, serialize_material_summary
from ._common import (
    _MAX_BATCH_ITEMS,
    _UNSET,
    _merge_tags,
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
        "add_group_ids",
        "remove_group_ids",
        "set_group_ids",
        "add_collection_ids",
        "remove_collection_ids",
        "add_tags",
        "remove_tags",
        "set_tags",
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
    accessible_collections_fn = _pkg_attr("accessible_collections", accessible_collections)
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    can_publish_to_group_fn = _pkg_attr("can_publish_to_group", can_publish_to_group)
    managed_group_id_set_fn = _pkg_attr("managed_group_id_set", managed_group_id_set)
    pub_expose_fn = _pkg_attr("requires_public_exposure_confirmation", requires_public_exposure_confirmation)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)
    enqueue_index_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    version_token_fn = _pkg_attr("_version_token", _version_token)

    is_admin, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    target_folder = None
    has_folder_id = "folder_id" in operations and operations["folder_id"] is not None
    has_move_folder_id = "move_folder_id" in operations and operations["move_folder_id"] is not None
    if has_folder_id and has_move_folder_id and operations["folder_id"] != operations["move_folder_id"]:
        return api_error(
            "VALIDATION_ERROR",
            "folder_id and move_folder_id conflict.",
            details={"field": "operations"},
        )
    raw_target_folder = operations.get("folder_id") if has_folder_id else operations.get("move_folder_id")
    if raw_target_folder is not None:
        target_folder_pk, err = _parse_int_value(raw_target_folder, field_name="operations.folder_id")
        if err is not None:
            return err
        target_folder = visible_folders_fn(user, token=token).filter(pk=target_folder_pk).first()
        if target_folder is None:
            return api_error("NOT_FOUND", "Target folder not found.", status=404)
        if not is_admin and not can_publish_to_group_fn(user, target_folder.group, token=token):
            return api_error(
                "PERMISSION_DENIED",
                "You do not have permission to move materials into this folder.",
                status=403,
                details={"field": "operations.folder_id", "group_id": target_folder.group_id},
            )

    new_category = _UNSET
    if "category_id" in operations:
        raw_cat = operations["category_id"]
        if raw_cat is None or raw_cat == "":
            new_category = None
        else:
            cat_pk, err = _parse_int_value(raw_cat, field_name="operations.category_id")
            if err is not None:
                return err
            cat_obj = MaterialCategory.objects.filter(pk=cat_pk, is_active=True).first()
            if cat_obj is None:
                return api_error(
                    "VALIDATION_ERROR",
                    "Category does not exist or is inactive.",
                    details={"field": "operations.category_id"},
                )
            new_category = cat_obj

    if "set_tags" in operations and ("add_tags" in operations or "remove_tags" in operations):
        return api_error(
            "VALIDATION_ERROR",
            "Cannot combine set_tags with add_tags or remove_tags.",
            details={"field": "operations"},
        )
    if "set_group_ids" in operations and ("add_group_ids" in operations or "remove_group_ids" in operations):
        return api_error(
            "VALIDATION_ERROR",
            "Cannot combine set_group_ids with add_group_ids or remove_group_ids.",
            details={"field": "operations"},
        )

    allowed_groups_qs = (
        ArchiveGroup.objects.filter(is_active=True) if is_admin else accessible_groups_fn(user, token=token)
    )
    allowed_collections_qs = (
        accessible_collections_fn(user, token=token).filter(groups__in=allowed_groups_qs).distinct()
    )

    add_group_ids, err = _parse_int_list(operations.get("add_group_ids"), field_name="operations.add_group_ids")
    if err is not None:
        return err
    remove_group_ids, err = _parse_int_list(
        operations.get("remove_group_ids"), field_name="operations.remove_group_ids"
    )
    if err is not None:
        return err
    set_group_ids = None
    if "set_group_ids" in operations:
        set_group_ids, err = _parse_int_list(operations.get("set_group_ids"), field_name="operations.set_group_ids")
        if err is not None:
            return err
        if not set_group_ids:
            return api_error(
                "VALIDATION_ERROR",
                "operations.set_group_ids cannot be empty.",
                details={"field": "operations.set_group_ids"},
            )

    all_op_group_ids = list(dict.fromkeys(add_group_ids + remove_group_ids + (set_group_ids or [])))
    op_groups_by_id = {}
    if all_op_group_ids:
        op_groups_by_id = {g.pk: g for g in allowed_groups_qs.filter(pk__in=all_op_group_ids)}
        if len(op_groups_by_id) != len(all_op_group_ids):
            return api_error("NOT_FOUND", "One or more groups not found.", status=404)

    add_col_ids, err = _parse_int_list(operations.get("add_collection_ids"), field_name="operations.add_collection_ids")
    if err is not None:
        return err
    remove_col_ids, err = _parse_int_list(
        operations.get("remove_collection_ids"), field_name="operations.remove_collection_ids"
    )
    if err is not None:
        return err
    all_op_col_ids = list(dict.fromkeys(add_col_ids + remove_col_ids))
    op_cols_by_id = {}
    if all_op_col_ids:
        if (
            allowed_collection_id_set is not None
            and accessible_collections_fn is accessible_collections
            and accessible_groups_fn is accessible_groups
        ):
            allowed_op_col_ids = [pk for pk in all_op_col_ids if pk in allowed_collection_id_set]
            op_cols_by_id = (
                {c.pk: c for c in MaterialCollection.objects.filter(is_active=True, pk__in=allowed_op_col_ids)}
                if allowed_op_col_ids
                else {}
            )
        else:
            op_cols_by_id = {c.pk: c for c in allowed_collections_qs.filter(pk__in=all_op_col_ids)}
        if len(op_cols_by_id) != len(all_op_col_ids):
            return api_error("NOT_FOUND", "One or more collections not found.", status=404)

    has_mutation_op = bool(
        target_folder is not None
        or new_category is not _UNSET
        or all_op_group_ids
        or all_op_col_ids
        or any(k in operations for k in ("add_tags", "remove_tags", "set_tags"))
    )
    if not has_mutation_op:
        return api_error("VALIDATION_ERROR", "No organize operations specified.", details={"field": "operations"})

    item_pks = sorted(mat_id for mat_id, _ in parsed_items)
    with transaction.atomic():
        group_ids_to_lock = sorted(
            set(all_op_group_ids)
            | ({target_folder.group_id} if target_folder is not None else set())
            | set(
                Folder.objects.filter(materials__in=item_pks, deleted_at__isnull=True).values_list(
                    "group_id", flat=True
                )
            )
            | set(ArchiveGroup.objects.filter(materials__in=item_pks).values_list("pk", flat=True))
        )
        if group_ids_to_lock:
            list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))

        folder_ids_to_lock = sorted(
            ({target_folder.pk} if target_folder is not None else set())
            | set(Material.objects.filter(pk__in=item_pks, folder__isnull=False).values_list("folder_id", flat=True))
        )
        locked_folders = (
            {f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk")}
            if folder_ids_to_lock
            else {}
        )
        if target_folder is not None:
            locked_target = locked_folders.get(target_folder.pk)
            if (
                locked_target is None
                or locked_target.deleted_at is not None
                or not accessible_groups_fn(user, token=token).filter(pk=locked_target.group_id).exists()
            ):
                return api_error("NOT_FOUND", "Target folder not found.", status=404)
            if locked_target.group_id != target_folder.group_id:
                return optimistic_lock_error(
                    None,
                    locked_target.updated_at,
                    latest_snapshot=serialize_folder(locked_target, display_path=folder_path(locked_target)),
                    reason="target_folder_group_changed",
                )
            if not is_admin and not can_publish_to_group_fn(user, locked_target.group, token=token):
                return api_error(
                    "PERMISSION_DENIED",
                    "You do not have permission to move materials into this folder.",
                    status=403,
                    details={"field": "operations.folder_id", "group_id": locked_target.group_id},
                )
            target_folder = locked_target

        locked_items = list(
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "category", "uploaded_by", "current_version", "publication")
            .defer("current_version__extracted_text")
            .prefetch_related("groups", "collections")
            .filter(pk__in=item_pks, deleted_at__isnull=True)
            .order_by("pk")
        )
        visible_ids = set(
            accessible_materials_fn(user, token=token).filter(pk__in=item_pks).values_list("pk", flat=True)
        )
        if (
            len(locked_items) != len(item_pks)
            or len(visible_ids) != len(item_pks)
            or any(item.folder_id and item.folder.deleted_at is not None for item in locked_items)
        ):
            return api_error("NOT_FOUND", "One or more materials not found.", status=404)

        managed_ids = managed_group_id_set_fn(user, token=token)
        for item in locked_items:
            if not can_manage_material_fn(user, item, managed_group_ids=managed_ids, token=token):
                return api_error(
                    "PERMISSION_DENIED",
                    f"You do not have permission to manage material {item.pk}.",
                    status=403,
                    details={"material_id": item.pk},
                )

        locked_by_pk = {item.pk: item for item in locked_items}
        conflicts = []
        for mat_id, raw_expected in parsed_items:
            item = locked_by_pk[mat_id]
            matched, reason = matches_expected_updated_at(raw_expected, item.updated_at)
            if not matched:
                conflicts.append(
                    {
                        "material_id": item.pk,
                        "reason": reason,
                        "expected_updated_at": raw_expected if raw_expected not in (None, "") else None,
                        "current_updated_at": iso_dt(item.updated_at),
                        "current_version_token": version_token_fn(item.updated_at),
                        "latest": serialize_material_summary(
                            item,
                            allowed_group_id_set=allowed_group_id_set,
                            allowed_collection_id_set=allowed_collection_id_set,
                        ),
                    }
                )
        if conflicts:
            first = conflicts[0]
            return optimistic_lock_error(
                first["expected_updated_at"],
                locked_by_pk[first["material_id"]].updated_at,
                latest_snapshot=first["latest"],
                reason=first["reason"],
                extra_details={"conflicts": conflicts},
            )

        if target_folder is not None:
            cross_items = [
                item
                for item in locked_items
                if (item.folder_id is not None and item.folder.group_id != target_folder.group_id)
                or (item.folder_id is None and target_folder.group_id not in {g.pk for g in item.groups.all()})
            ]
            if cross_items:
                if not (user.is_staff or user.is_superuser):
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

        all_candidate_col_ids = set(add_col_ids) | {c.pk for item in locked_items for c in item.collections.all()}
        col_group_map: dict[int, set[int]] = {}
        if all_candidate_col_ids:
            for col_id, grp_id in MaterialCollection.groups.through.objects.filter(
                materialcollection_id__in=all_candidate_col_ids
            ).values_list("materialcollection_id", "archivegroup_id"):
                col_group_map.setdefault(col_id, set()).add(grp_id)

        planned = []
        for mat_id, _ in parsed_items:
            item = locked_by_pk[mat_id]
            final_folder = target_folder if target_folder is not None else item.folder

            existing_group_ids = {g.pk for g in item.groups.all()}
            current_groups = {g.pk: g for g in item.groups.all()}
            current_cols = {c.pk: c for c in item.collections.all()}
            if target_folder is not None:
                if item.folder_id and item.folder.group_id != target_folder.group_id:
                    current_groups = {target_folder.group.pk: target_folder.group}
                    current_cols = {}
                elif not item.folder_id:
                    current_groups[target_folder.group.pk] = target_folder.group

            if set_group_ids is not None:
                if not is_admin:
                    for pk in set_group_ids:
                        if pk not in existing_group_ids and not can_publish_to_group_fn(
                            user, op_groups_by_id[pk], token=token
                        ):
                            return api_error(
                                "PERMISSION_DENIED",
                                f"You do not have permission to publish or add materials to group {pk}.",
                                status=403,
                                details={"material_id": item.pk, "field": "operations.set_group_ids", "group_id": pk},
                            )
                preserved = {
                    pk: g for pk, g in current_groups.items() if not is_admin and pk not in allowed_group_id_set
                }
                final_groups = {**preserved, **{pk: op_groups_by_id[pk] for pk in set_group_ids}}
            else:
                if not is_admin:
                    for pk in add_group_ids:
                        if pk not in existing_group_ids and not can_publish_to_group_fn(
                            user, op_groups_by_id[pk], token=token
                        ):
                            return api_error(
                                "PERMISSION_DENIED",
                                f"You do not have permission to publish or add materials to group {pk}.",
                                status=403,
                                details={"material_id": item.pk, "field": "operations.add_group_ids", "group_id": pk},
                            )
                final_groups = dict(current_groups)
                for pk in add_group_ids:
                    final_groups[pk] = op_groups_by_id[pk]
                for pk in remove_group_ids:
                    final_groups.pop(pk, None)

            if not final_groups:
                return api_error(
                    "VALIDATION_ERROR",
                    f"Material {item.pk} would have no remaining groups.",
                    details={"material_id": item.pk, "field": "groups"},
                )
            if final_folder is not None and final_folder.group_id not in final_groups:
                return api_error(
                    "VALIDATION_ERROR",
                    f"Material {item.pk} cannot remove folder group {final_folder.group_id}.",
                    details={"material_id": item.pk, "folder_group_id": final_folder.group_id},
                )

            final_cols = dict(current_cols)
            for pk in add_col_ids:
                final_cols[pk] = op_cols_by_id[pk]
            for pk in remove_col_ids:
                final_cols.pop(pk, None)

            final_group_id_set = set(final_groups.keys())
            for col in final_cols.values():
                if not (col_group_map.get(col.pk, set()) & final_group_id_set):
                    return api_error(
                        "VALIDATION_ERROR",
                        f"Collection {col.pk} is incompatible with final groups for material {item.pk}.",
                        details={"material_id": item.pk, "collection_id": col.pk},
                    )

            final_tags = item.tags
            if any(k in operations for k in ("add_tags", "remove_tags", "set_tags")):
                final_tags, err = _merge_tags(
                    item.tags,
                    add_raw=operations.get("add_tags"),
                    remove_raw=operations.get("remove_tags"),
                    set_raw=operations.get("set_tags"),
                )
                if err is not None:
                    return err

            final_category = new_category if new_category is not _UNSET else item.category
            final_group_list = list(final_groups.values())
            final_col_list = list(final_cols.values())
            before_plan = {
                "folder_id": item.folder_id,
                "category_id": item.category_id,
                "group_ids": sorted(existing_group_ids),
                "collection_ids": sorted(c.pk for c in item.collections.all()),
                "tags": item.tags,
            }
            after_plan = {
                "folder_id": final_folder.pk if final_folder else None,
                "category_id": final_category.pk if final_category else None,
                "group_ids": sorted(g.pk for g in final_group_list),
                "collection_ids": sorted(c.pk for c in final_col_list),
                "tags": final_tags,
            }
            planned.append(
                {
                    "item": item,
                    "final_folder": final_folder,
                    "final_category": final_category,
                    "final_tags": final_tags,
                    "final_groups": final_group_list,
                    "final_cols": final_col_list,
                    "exposes_public": pub_expose_fn(list(item.groups.all()), final_group_list),
                    "before": before_plan,
                    "after": after_plan,
                }
            )

        exposed_material_ids = [plan["item"].pk for plan in planned if plan["exposes_public"]]
        if dry_run:
            return api_json_response(
                {
                    "dry_run": True,
                    "item_count": len(planned),
                    "public_exposure_confirmation_required": bool(exposed_material_ids),
                    "exposed_material_ids": exposed_material_ids,
                    "items": [
                        {
                            "material_id": plan["item"].pk,
                            "title": plan["item"].title,
                            "folder_id": plan["final_folder"].pk if plan["final_folder"] else None,
                            "category_id": plan["final_category"].pk if plan["final_category"] else None,
                            "group_ids": sorted(g.pk for g in plan["final_groups"]),
                            "collection_ids": sorted(c.pk for c in plan["final_cols"]),
                            "tags": split_tags(plan["final_tags"]),
                        }
                        for plan in planned
                    ],
                }
            )

        if exposed_material_ids and not confirm_public:
            return api_error(
                "VALIDATION_ERROR",
                "Adding private materials to a public group exposes them to all active users; set confirm_public=true.",
                details={
                    "field": "confirm_public",
                    "reason": "public_exposure_confirmation_required",
                    "exposed_material_ids": exposed_material_ids,
                },
            )

        material_ids = []
        version_ids = []
        updated_items = []
        for plan in planned:
            item = plan["item"]
            item.folder = plan["final_folder"]
            item.category = plan["final_category"]
            item.tags = plan["final_tags"]
            item.save(update_fields=["folder", "category", "tags", "updated_at"])
            item.groups.set(plan["final_groups"])
            item.collections.set(plan["final_cols"])
            audit_fn(
                request,
                "material.batch_organize",
                item,
                details={
                    "folder_id": item.folder_id,
                    "category_id": item.category_id,
                    "group_ids": sorted(g.pk for g in plan["final_groups"]),
                    "collection_ids": sorted(c.pk for c in plan["final_cols"]),
                    **diff_fn(plan["before"], plan["after"]),
                },
            )
            material_ids.append(item.pk)
            if item.current_version_id:
                version_ids.append(item.current_version_id)
            updated_items.append(item)

        if material_ids:
            transaction.on_commit(
                lambda mids=material_ids, vids=version_ids, fn=enqueue_index_fn: fn(mids, version_ids=vids)
            )

    refreshed = {
        m.pk: m
        for m in Material.objects.filter(pk__in=item_pks)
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
        .defer("current_version__extracted_text")
        .prefetch_related("groups", "collections")
    }
    return api_json_response(
        {
            "dry_run": False,
            "updated_count": len(updated_items),
            "items": [
                serialize_material_summary(
                    refreshed[mat_id],
                    allowed_group_id_set=allowed_group_id_set,
                    allowed_collection_id_set=allowed_collection_id_set,
                )
                for mat_id, _ in parsed_items
            ],
        }
    )
