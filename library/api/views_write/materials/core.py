from django.core.exceptions import ValidationError
from django.db import transaction

from ....models import ArchiveGroup, Folder, Material, MaterialCategory, MaterialVersion, UploadBatchItem
from ....permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_edit_material,
    can_manage_material,
    can_modify_material_content,
    can_publish_to_group,
    requires_public_exposure_confirmation,
)
from ....services.audit import audit_agent_api, build_audit_diff
from ....services.material_ops import (
    apply_material_star,
    can_retry_material_version,
    restore_material_version,
    restore_single_material,
    soft_delete_material,
)
from ....services.metadata_schemas import normalize_extra_metadata
from ....services.validation import parse_safe_date
from ....views._helpers import _call_enqueue_index_materials, _call_enqueue_processing
from ...auth import (
    agent_method_dispatch,
    api_error,
    api_json_response,
    matches_expected_updated_at,
    optimistic_lock_error,
    parse_bool_value,
    parse_json_body,
)
from ...serializers import (
    iso_dt,
    serialize_material_detail_for_user,
    serialize_version,
)
from .._common import (
    _UNSET,
    _normalize_tags_input,
    _parse_int_list,
    _parse_int_value,
    _parse_publication_dict,
    _user_access_sets,
)
from ._helpers import (
    _call_api_save_publication,
    _enrich_detail_payload,
    _enrich_version_dict,
    _mat_pkg_attr,
    _parse_optional_version_notes,
)


def _material_update_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    accessible_groups_fn = _mat_pkg_attr("accessible_groups", accessible_groups)
    accessible_collections_fn = _mat_pkg_attr("accessible_collections", accessible_collections)
    can_manage_material_fn = _mat_pkg_attr("can_manage_material", can_manage_material)
    can_edit_material_fn = _mat_pkg_attr("can_edit_material", can_edit_material)
    can_modify_material_content_fn = _mat_pkg_attr("can_modify_material_content", can_modify_material_content)
    can_publish_to_group_fn = _mat_pkg_attr("can_publish_to_group", can_publish_to_group)

    preview = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group", "publication")
        .prefetch_related("groups", "collections")
        .filter(pk=material_id)
        .first()
    )
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if can_manage_material_fn is not can_manage_material:
        can_edit_preview = can_manage_material_fn(user, preview, token=token)
    elif can_edit_material_fn is not can_edit_material:
        can_edit_preview = can_edit_material_fn(user, preview, token=token)
    else:
        can_edit_preview = can_modify_material_content_fn(user, preview, token=token)
    if not can_edit_preview:
        return api_error("PERMISSION_DENIED", "You do not have permission to update this material.", status=403)

    is_admin, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    allowed_groups_qs = (
        ArchiveGroup.objects.filter(is_active=True) if is_admin else accessible_groups_fn(user, token=token)
    )
    allowed_collections_qs = (
        accessible_collections_fn(user, token=token).filter(groups__in=allowed_groups_qs).distinct()
    )

    requested_group_ids = None
    if "group_ids" in payload:
        requested_group_ids, err = _parse_int_list(payload["group_ids"], field_name="group_ids")
        if err is not None:
            return err
        if not requested_group_ids:
            return api_error(
                "VALIDATION_ERROR",
                "group_ids cannot be empty.",
                details={"field": "group_ids"},
            )
        found_groups = {g.pk: g for g in allowed_groups_qs.filter(pk__in=requested_group_ids)}
        if len(found_groups) != len(requested_group_ids):
            return api_error("NOT_FOUND", "One or more groups not found.", status=404)
        if not is_admin:
            preview_group_ids = {g.pk for g in preview.groups.all()}
            for gid, grp in found_groups.items():
                if gid not in preview_group_ids and not can_publish_to_group_fn(user, grp, token=token):
                    return api_error(
                        "PERMISSION_DENIED",
                        f"You do not have permission to publish or add materials to group {grp.pk}.",
                        status=403,
                        details={"field": "group_ids", "group_id": grp.pk},
                    )

    requested_collection_ids = None
    if "collection_ids" in payload:
        requested_collection_ids, err = _parse_int_list(payload["collection_ids"], field_name="collection_ids")
        if err is not None:
            return err
        if requested_collection_ids:
            found_cols = {c.pk: c for c in allowed_collections_qs.filter(pk__in=requested_collection_ids)}
            if len(found_cols) != len(requested_collection_ids):
                return api_error("NOT_FOUND", "One or more collections not found.", status=404)

    new_category = _UNSET
    if "category_id" in payload:
        raw_cat = payload["category_id"]
        if raw_cat is None or raw_cat == "":
            new_category = None
        else:
            cat_pk, err = _parse_int_value(raw_cat, field_name="category_id")
            if err is not None:
                return err
            cat_obj = MaterialCategory.objects.filter(pk=cat_pk, is_active=True).first()
            if cat_obj is None:
                return api_error(
                    "VALIDATION_ERROR",
                    "Category does not exist or is inactive.",
                    details={"field": "category_id"},
                )
            new_category = cat_obj

    new_title = _UNSET
    if "title" in payload:
        raw_t = payload["title"]
        if not isinstance(raw_t, str) or not raw_t.strip():
            return api_error("VALIDATION_ERROR", "title must be a non-empty string.", details={"field": "title"})
        cleaned_t = raw_t.strip()
        if len(cleaned_t) > 255:
            return api_error("VALIDATION_ERROR", "title exceeds 255 characters.", details={"field": "title"})
        new_title = cleaned_t

    new_description = _UNSET
    if "description" in payload:
        raw_d = payload["description"]
        if raw_d is None:
            new_description = ""
        elif not isinstance(raw_d, str):
            return api_error("VALIDATION_ERROR", "description must be a string.", details={"field": "description"})
        else:
            new_description = raw_d.strip()

    new_tags = _UNSET
    if "tags" in payload:
        new_tags, err = _normalize_tags_input(payload["tags"], field_name="tags")
        if err is not None:
            return err

    new_record_type = _UNSET
    if "record_type" in payload:
        raw_rt = payload["record_type"]
        if not isinstance(raw_rt, str) or raw_rt.strip() not in Material.RecordType.values:
            return api_error(
                "VALIDATION_ERROR",
                "Invalid record_type.",
                details={"field": "record_type", "allowed": list(Material.RecordType.values)},
            )
        new_record_type = raw_rt.strip()

    new_doc_date = _UNSET
    if "document_date" in payload:
        raw_dd = payload["document_date"]
        if raw_dd in (None, ""):
            new_doc_date = None
        elif not isinstance(raw_dd, str):
            return api_error(
                "VALIDATION_ERROR", "document_date must be YYYY-MM-DD.", details={"field": "document_date"}
            )
        else:
            parsed_dd = parse_safe_date(raw_dd)
            if parsed_dd is None:
                return api_error(
                    "VALIDATION_ERROR", "document_date must be YYYY-MM-DD.", details={"field": "document_date"}
                )
            new_doc_date = parsed_dd

    raw_extra_patch = _UNSET
    if "extra_metadata" in payload:
        raw_extra = payload["extra_metadata"]
        if raw_extra is None:
            raw_extra_patch = {}
        elif not isinstance(raw_extra, dict):
            return api_error(
                "VALIDATION_ERROR",
                "extra_metadata must be an object.",
                details={"field": "extra_metadata"},
            )
        else:
            _, extra_errs = normalize_extra_metadata(raw_extra, strict=True)
            if extra_errs:
                return api_error(
                    "VALIDATION_ERROR",
                    "Invalid extra_metadata.",
                    details={"field": "extra_metadata", "errors": extra_errs},
                )
            raw_extra_patch = raw_extra

    confirm_public, err = parse_bool_value(payload.get("confirm_public"), field_name="confirm_public", default=False)
    if err is not None:
        return err

    raw_expected = payload.get("expected_updated_at")
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    diff_fn = _mat_pkg_attr("build_audit_diff", build_audit_diff)
    enqueue_index_fn = _mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    pub_expose_fn = _mat_pkg_attr("requires_public_exposure_confirmation", requires_public_exposure_confirmation)

    with transaction.atomic():
        group_ids_to_lock = sorted(
            set(requested_group_ids or [])
            | ({preview.folder.group_id} if preview.folder_id else set())
            | set(preview.groups.values_list("pk", flat=True))
        )
        if group_ids_to_lock:
            list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))
        if preview.folder_id:
            Folder.objects.select_for_update().filter(pk=preview.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "publication")
            .prefetch_related("groups", "collections")
            .filter(pk=material_id, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials_fn(user, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if can_manage_material_fn is not can_manage_material:
            can_edit_locked = can_manage_material_fn(user, locked, token=token)
        elif can_edit_material_fn is not can_edit_material:
            can_edit_locked = can_edit_material_fn(user, locked, token=token)
        else:
            can_edit_locked = can_modify_material_content_fn(user, locked, token=token)
        if not can_edit_locked:
            return api_error("PERMISSION_DENIED", "You do not have permission to update this material.", status=403)
        if requested_group_ids is not None and not is_admin:
            existing_group_ids = set(locked.groups.values_list("pk", flat=True))
            for grp in allowed_groups_qs.filter(pk__in=requested_group_ids):
                if grp.pk not in existing_group_ids and not can_publish_to_group_fn(user, grp, token=token):
                    return api_error(
                        "PERMISSION_DENIED",
                        f"You do not have permission to publish or add materials to group {grp.pk}.",
                        status=403,
                        details={"field": "group_ids", "group_id": grp.pk},
                    )

        matched, reason = matches_expected_updated_at(raw_expected, locked.updated_at)
        if not matched:
            latest = serialize_material_detail_for_user(
                locked,
                user=user,
                allowed_group_id_set=allowed_group_id_set,
                allowed_collection_id_set=allowed_collection_id_set,
                token=token,
            )
            return optimistic_lock_error(raw_expected, locked.updated_at, latest_snapshot=latest, reason=reason)

        existing_groups = list(locked.groups.all())
        if requested_group_ids is not None:
            preserved_groups = [g for g in existing_groups if not allowed_groups_qs.filter(pk=g.pk).exists()]
            selected_groups = list(allowed_groups_qs.filter(pk__in=requested_group_ids)) + preserved_groups
        else:
            selected_groups = existing_groups

        if requested_collection_ids is not None:
            preserved_collections = list(locked.collections.exclude(pk__in=allowed_collections_qs))
            selected_collections = (
                list(allowed_collections_qs.filter(pk__in=requested_collection_ids)) + preserved_collections
            )
        else:
            selected_collections = list(locked.collections.all())

        selected_group_id_set = {g.pk for g in selected_groups}
        if not selected_groups:
            return api_error(
                "VALIDATION_ERROR", "Material must belong to at least one group.", details={"field": "group_ids"}
            )
        if locked.folder_id and locked.folder.group_id not in selected_group_id_set:
            return api_error(
                "VALIDATION_ERROR",
                "Cannot remove the folder's owning group via PATCH; use batch-organize for cross-project moves.",
                details={"field": "group_ids", "folder_group_id": locked.folder.group_id},
            )
        for col in selected_collections:
            if col.groups.exists() and not col.groups.filter(pk__in=selected_group_id_set).exists():
                return api_error(
                    "VALIDATION_ERROR",
                    f"Collection {col.pk} does not belong to any selected group.",
                    details={"field": "collection_ids", "collection_id": col.pk},
                )
        if pub_expose_fn(existing_groups, selected_groups) and not confirm_public:
            return api_error(
                "VALIDATION_ERROR",
                "Adding a private material to a public group exposes it to all active users; set confirm_public=true.",
                details={
                    "field": "confirm_public",
                    "reason": "public_exposure_confirmation_required",
                    "public_group_ids": [g.pk for g in selected_groups if g.is_public],
                },
            )

        pub_values = None
        final_record_type = new_record_type if new_record_type is not _UNSET else locked.record_type
        if "publication" in payload and payload["publication"] is not None:
            if final_record_type != Material.RecordType.PUBLICATION:
                return api_error(
                    "VALIDATION_ERROR",
                    "publication metadata can only be set when record_type is 'publication'.",
                    details={"field": "publication"},
                )
            existing_pub = getattr(locked, "publication", None)
            pub_values, err = _parse_publication_dict(payload["publication"], existing_pub=existing_pub)
            if err is not None:
                return err

        before_snapshot = {
            "title": locked.title,
            "description": locked.description,
            "category_id": locked.category_id,
            "tags": locked.tags,
            "record_type": locked.record_type,
            "document_date": locked.document_date.isoformat() if locked.document_date else None,
            "extra_metadata": dict(locked.extra_metadata or {}),
            "group_ids": sorted(g.pk for g in existing_groups),
            "collection_ids": sorted(c.pk for c in locked.collections.all()),
        }
        update_fields = ["updated_at"]
        changed_names = set()
        if new_title is not _UNSET:
            locked.title = new_title
            update_fields.append("title")
            changed_names.add("title")
        if new_description is not _UNSET:
            locked.description = new_description
            update_fields.append("description")
            changed_names.add("description")
        if new_category is not _UNSET:
            locked.category = new_category
            update_fields.append("category")
            changed_names.add("category_id")
        if new_tags is not _UNSET:
            locked.tags = new_tags
            update_fields.append("tags")
            changed_names.add("tags")
        if new_record_type is not _UNSET:
            locked.record_type = new_record_type
            update_fields.append("record_type")
            changed_names.add("record_type")
        if final_record_type == Material.RecordType.PUBLICATION:
            if locked.document_date is not None:
                locked.document_date = None
                update_fields.append("document_date")
        elif new_doc_date is not _UNSET:
            locked.document_date = new_doc_date
            update_fields.append("document_date")
            changed_names.add("document_date")
        if raw_extra_patch is not _UNSET:
            if not raw_extra_patch:
                merged_extra = {}
            else:
                merged_raw = dict(locked.extra_metadata or {})
                merged_raw.update(raw_extra_patch)
                merged_extra, _ = normalize_extra_metadata(merged_raw, strict=False)
            locked.extra_metadata = merged_extra
            update_fields.append("extra_metadata")
            changed_names.add("extra_metadata")

        locked.save(update_fields=update_fields)
        if requested_group_ids is not None:
            locked.groups.set(selected_groups)
            changed_names.add("group_ids")
        if requested_collection_ids is not None:
            locked.collections.set(selected_collections)
            changed_names.add("collection_ids")
        if final_record_type == Material.RecordType.PUBLICATION and pub_values is not None:
            _call_api_save_publication(locked, pub_values)
            changed_names.add("publication")

        after_snapshot = {
            "title": locked.title,
            "description": locked.description,
            "category_id": locked.category_id,
            "tags": locked.tags,
            "record_type": locked.record_type,
            "document_date": locked.document_date.isoformat() if locked.document_date else None,
            "extra_metadata": dict(locked.extra_metadata or {}),
            "group_ids": sorted(g.pk for g in selected_groups),
            "collection_ids": sorted(c.pk for c in selected_collections),
        }
        audit_fn(
            request,
            "material.update",
            locked,
            details={"fields": sorted(changed_names), **diff_fn(before_snapshot, after_snapshot)},
        )
        vids = [locked.current_version_id] if locked.current_version_id else []
        transaction.on_commit(
            lambda mid=locked.pk, version_ids=vids, fn=enqueue_index_fn: fn([mid], version_ids=version_ids)
        )

    return api_json_response(
        _enrich_detail_payload(
            serialize_material_detail_for_user(
                locked,
                user=user,
                allowed_group_id_set=allowed_group_id_set,
                allowed_collection_id_set=allowed_collection_id_set,
                token=token,
            ),
            locked,
        )
    )


def _material_star_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        _mat_pkg_attr("accessible_materials", accessible_materials)(user, token=token).filter(pk=material_id).first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    desired, err = parse_bool_value(payload.get("starred"), field_name="starred", default=True)
    if err is not None:
        return err

    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    changed, star_count = apply_material_star(user, material, starred=bool(desired))
    if changed:
        audit_fn(request, "material.star" if desired else "material.unstar", material)

    return api_json_response(
        {
            "material_id": material.pk,
            "starred": bool(desired),
            "star_count": star_count,
        }
    )


def _material_unstar_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = (
        _mat_pkg_attr("accessible_materials", accessible_materials)(user, token=token).filter(pk=material_id).first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    changed, star_count = apply_material_star(user, material, starred=False)
    if changed:
        audit_fn(request, "material.unstar", material)

    return api_json_response(
        {
            "material_id": material.pk,
            "starred": False,
            "star_count": star_count,
        }
    )


def _material_delete_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _mat_pkg_attr("can_manage_material", can_manage_material)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    preview = accessible_materials_fn(user, token=token).select_related("folder").filter(pk=material_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_manage_material_fn(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to delete this material.", status=403)

    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    with transaction.atomic():
        if preview.folder_id:
            Folder.objects.select_for_update().filter(pk=preview.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .prefetch_related("groups")
            .filter(pk=material_id, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials_fn(user, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if not can_manage_material_fn(user, locked, token=token):
            return api_error("PERMISSION_DENIED", "You do not have permission to delete this material.", status=403)

        if "expected_updated_at" in payload:
            matched, reason = matches_expected_updated_at(payload.get("expected_updated_at"), locked.updated_at)
            if not matched:
                latest = serialize_material_detail_for_user(
                    locked,
                    user=user,
                    allowed_group_id_set=allowed_group_id_set,
                    allowed_collection_id_set=allowed_collection_id_set,
                    token=token,
                )
                return optimistic_lock_error(
                    payload.get("expected_updated_at"),
                    locked.updated_at,
                    latest_snapshot=latest,
                    reason=reason,
                )

        group_ids = sorted(g.pk for g in locked.groups.all())
        _, mids, vids = soft_delete_material(locked, actor=user)
        audit_fn(
            request,
            "material.delete",
            locked,
            details={
                "title": locked.title[:120],
                "folder_id": locked.folder_id,
                "group_ids": group_ids,
                "before": {"deleted_at": None},
                "after": {"deleted_at": locked.deleted_at.isoformat()},
            },
        )
        transaction.on_commit(
            lambda mids=mids, version_ids=vids, fn=enqueue_index_fn: fn(mids, version_ids=version_ids)
        )

    return api_json_response(
        {
            "deleted": True,
            "id": locked.pk,
            "deleted_at": iso_dt(locked.deleted_at),
            "restore_url": f"/api/v1/materials/{locked.pk}/restore/",
        }
    )


def _material_restore_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _mat_pkg_attr("can_manage_material", can_manage_material)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    preview = (
        accessible_materials_fn(user, include_deleted=True, token=token)
        .select_related("folder")
        .filter(pk=material_id, deleted_at__isnull=False)
        .first()
    )
    if preview is None:
        return api_error("NOT_FOUND", "Deleted material not found.", status=404)
    if not can_manage_material_fn(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to restore this material.", status=403)

    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    with transaction.atomic():
        if preview.folder_id:
            Folder.objects.select_for_update().filter(pk=preview.folder_id).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .prefetch_related("groups")
            .filter(pk=material_id, deleted_at__isnull=False)
            .first()
        )
        if (
            locked is None
            or not accessible_materials_fn(user, include_deleted=True, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Deleted material not found.", status=404)
        if not can_manage_material_fn(user, locked, token=token):
            return api_error("PERMISSION_DENIED", "You do not have permission to restore this material.", status=403)

        if locked.folder and locked.folder.deleted_at is not None:
            return api_error(
                "VALIDATION_ERROR",
                "Parent folder is still deleted; restore the parent folder first.",
                details={
                    "reason": "parent_folder_deleted",
                    "folder_id": locked.folder_id,
                    "folder_restore_url": f"/api/v1/folders/{locked.folder_id}/restore/",
                },
            )

        group_ids = sorted(g.pk for g in locked.groups.all())
        before_deleted_at, mids, vids = restore_single_material(locked, clear_folder_batch=True)
        audit_fn(
            request,
            "material.restore",
            locked,
            details={
                "title": locked.title[:120],
                "folder_id": locked.folder_id,
                "group_ids": group_ids,
                "before": {"deleted_at": before_deleted_at},
                "after": {"deleted_at": None},
            },
        )
        transaction.on_commit(
            lambda mids=mids, version_ids=vids, fn=enqueue_index_fn: fn(mids, version_ids=version_ids)
        )

    return api_json_response(
        _enrich_detail_payload(
            serialize_material_detail_for_user(
                locked,
                user=user,
                allowed_group_id_set=allowed_group_id_set,
                allowed_collection_id_set=allowed_collection_id_set,
                token=token,
            ),
            locked,
        )
    )


def _material_version_restore_view(request, material_id: int, version_id: int):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    notes_pair, err = _parse_optional_version_notes(
        payload.get("change_note", ""),
        payload.get("version_label", ""),
    )
    if err is not None:
        return err
    cleaned_change_note, cleaned_version_label = notes_pair

    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _mat_pkg_attr("can_manage_material", can_manage_material)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _mat_pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

    preview = accessible_materials_fn(user, token=token).select_related("folder").filter(pk=material_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_manage_material_fn(user, preview, token=token):
        return api_error(
            "PERMISSION_DENIED",
            "You do not have permission to restore versions on this material.",
            status=403,
        )

    raw_expected = payload.get("expected_updated_at")
    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )

    with transaction.atomic():
        if preview.folder_id:
            Folder.objects.select_for_update().filter(pk=preview.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .prefetch_related("groups")
            .filter(pk=material_id, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials_fn(user, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if not can_manage_material_fn(user, locked, token=token):
            return api_error(
                "PERMISSION_DENIED",
                "You do not have permission to restore versions on this material.",
                status=403,
            )

        matched, reason = matches_expected_updated_at(raw_expected, locked.updated_at)
        if not matched:
            latest = _enrich_detail_payload(
                serialize_material_detail_for_user(
                    locked,
                    user=user,
                    allowed_group_id_set=allowed_group_id_set,
                    allowed_collection_id_set=allowed_collection_id_set,
                    token=token,
                ),
                locked,
            )
            return optimistic_lock_error(raw_expected, locked.updated_at, latest_snapshot=latest, reason=reason)

        source = locked.versions.select_for_update().filter(pk=version_id).first()
        if source is None:
            return api_error("NOT_FOUND", "Material version not found.", status=404)

        try:
            new_version = restore_material_version(
                locked,
                source,
                user=user,
                change_note=cleaned_change_note,
                version_label=cleaned_version_label,
            )
        except ValidationError as exc:
            return api_error("VALIDATION_ERROR", "; ".join(exc.messages))

        restore_audit_details = {
            "source_version": source.version_number,
            "new_version": new_version.version_number,
            "version_id": new_version.pk,
        }
        if cleaned_change_note:
            restore_audit_details["change_note"] = cleaned_change_note
        if cleaned_version_label:
            restore_audit_details["version_label"] = cleaned_version_label
        audit_fn(
            request,
            "material.version.restore",
            locked,
            details=restore_audit_details,
        )
        transaction.on_commit(lambda version_id=new_version.pk, fn=enqueue_proc_fn: fn(version_id))

    return api_json_response(
        _enrich_detail_payload(
            serialize_material_detail_for_user(
                locked,
                user=user,
                allowed_group_id_set=allowed_group_id_set,
                allowed_collection_id_set=allowed_collection_id_set,
                token=token,
            ),
            locked,
        )
    )


def _material_version_retry_view(request, material_id: int, version_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _mat_pkg_attr("can_manage_material", can_manage_material)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _mat_pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

    preview = accessible_materials_fn(user, token=token).select_related("folder").filter(pk=material_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_manage_material_fn(user, preview, token=token):
        return api_error(
            "PERMISSION_DENIED",
            "You do not have permission to retry processing on this material.",
            status=403,
        )

    with transaction.atomic():
        if preview.folder_id:
            Folder.objects.select_for_update().filter(pk=preview.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .prefetch_related("groups")
            .filter(pk=material_id, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials_fn(user, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if not can_manage_material_fn(user, locked, token=token):
            return api_error(
                "PERMISSION_DENIED",
                "You do not have permission to retry processing on this material.",
                status=403,
            )

        version = (
            MaterialVersion.objects.select_for_update()
            .select_related("created_by")
            .defer("extracted_text")
            .filter(pk=version_id, material=locked)
            .first()
        )
        if version is None:
            return api_error("NOT_FOUND", "Material version not found.", status=404)

        if not can_retry_material_version(user, locked, version, token=token):
            return api_error(
                "VALIDATION_ERROR",
                "This version cannot be retried in its current status.",
                details={"status": version.status, "version_id": version.pk},
            )

        version.status = MaterialVersion.Status.PENDING
        version.error_message = ""
        version.save(update_fields=["status", "error_message", "updated_at"])
        if locked.current_version_id == version.pk:
            UploadBatchItem.objects.filter(material=locked).update(
                status=MaterialVersion.Status.PENDING,
                error_message="",
            )
        audit_fn(
            request,
            "material.processing.retry",
            locked,
            details={"version": version.version_number, "version_id": version.pk},
        )
        transaction.on_commit(lambda vid=version.pk, fn=enqueue_proc_fn: fn(vid))

    ver_dict = _enrich_version_dict(
        serialize_version(version, current_version_id=locked.current_version_id, include_created_by=True),
        version,
    )
    return api_json_response(
        {
            "ok": True,
            "material_id": locked.pk,
            "version_id": version.pk,
            "version_number": version.version_number,
            "status": version.status,
            "version": ver_dict,
        }
    )


material_version_restore = agent_method_dispatch({"POST": ("write", _material_version_restore_view)})
material_version_retry = agent_method_dispatch({"POST": ("write", _material_version_retry_view)})
