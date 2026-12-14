from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date

from ....context_processors import invalidate_unread_notification_cache
from ....models import Folder, Material, MaterialCategory, MaterialVersion, PublicationMetadata, UploadBatchItem
from ....permissions import (
    _material_is_locked,
    accessible_groups,
    accessible_materials,
    can_edit_material,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
)
from ....services.archives import (
    convert_archive_to_zip_bytes,
    detect_archive_format,
    extract_archive_to_folder,
    is_supported_archive,
)
from ....services.audit import audit_agent_api, build_audit_diff
from ....services.bibliography import find_publication_duplicates
from ....services.exports import (
    MAX_BULK_METADATA_ROWS,
    MAX_BULK_METADATA_UPLOAD_BYTES,
    parse_bulk_metadata_upload,
    preview_and_apply_bulk_metadata,
)
from ....services.folders import visible_folders
from ....services.material_ops import (
    _UNSET as _OPS_UNSET,
)
from ....services.material_ops import (
    BulkOrganizeConflictError,
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizePublicConfirmationError,
    BulkOrganizeValidationError,
    bulk_update_lifecycle,
    cross_group_move_material,
    normalize_tags_value,
    replace_material_version,
    set_object_lock,
    transition_material_lifecycle,
    update_material_review_metadata,
)
from ....services.metadata_extract import _match_journal_by_issn_or_name
from ....services.metadata_schemas import normalize_extra_metadata
from ....services.notifications import accessible_notifications, serialize_notification, unread_notification_count
from ....services.uploads import rollback_blob_cleanup
from ....services.validation import parse_ascii_int, strip_nul
from ....views._helpers import (
    _ORIG_RQ_QUEUE_DEPTH,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _compat,
    _rq_queue_depth,
    _version_token,
)
from ....views.materials import (
    _append_unique_note,
    _build_suggested_metadata_card,
    _extract_suggested_field_values,
    _material_audit_snapshot,
)
from ....views.search import bump_facet_catalog_version
from ...auth import (
    agent_method_dispatch,
    api_error,
    api_json_response,
    matches_expected_updated_at,
    optimistic_lock_error,
    parse_bool_value,
    parse_json_body,
    parse_multipart_request,
)
from ...serializers import iso_dt, serialize_material_detail_for_user, serialize_user_summary
from .._common import _MAX_BATCH_ITEMS, _normalize_tags_input, _parse_int_list, _parse_int_value, _user_access_sets
from ._helpers import _enrich_detail_payload, _mat_pkg_attr


def _material_lock_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    material = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group")
        .prefetch_related("groups")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    target_locked, err = parse_bool_value(payload.get("is_locked"), field_name="is_locked")
    if err is not None:
        return err
    if target_locked is None:
        return api_error("VALIDATION_ERROR", "is_locked must be a boolean.", details={"field": "is_locked"})

    if "expected_updated_at" in payload and payload["expected_updated_at"] is not None:
        matched, reason = matches_expected_updated_at(payload.get("expected_updated_at"), material.updated_at)
        if not matched:
            return optimistic_lock_error(
                payload.get("expected_updated_at"),
                material.updated_at,
                latest_snapshot={
                    "id": material.pk,
                    "is_locked": bool(material.is_locked),
                    "updated_at": material.updated_at.isoformat() if material.updated_at else None,
                },
                reason=reason,
            )

    try:
        updated = set_object_lock(user, material, is_locked=bool(target_locked), token=token)
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    _mat_pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "material.lock" if updated.is_locked else "material.unlock",
        updated,
        details={"material_id": updated.pk, "is_locked": bool(updated.is_locked)},
    )
    return api_json_response(
        {
            "id": updated.pk,
            "is_locked": bool(updated.is_locked),
            "lifecycle_status": updated.lifecycle_status,
            "updated_at": updated.updated_at.isoformat() if updated.updated_at else None,
        }
    )


def _material_lifecycle_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    material = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group")
        .prefetch_related("groups")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    new_status = payload.get("lifecycle_status")
    if new_status is None:
        new_status = payload.get("status")
    if not isinstance(new_status, str) or new_status.strip() not in Material.LifecycleStatus.values:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid lifecycle_status.",
            details={"field": "lifecycle_status", "allowed": list(Material.LifecycleStatus.values)},
        )
    new_status = new_status.strip()

    if not can_edit_material(user, material, token=token):
        return api_error(
            "PERMISSION_DENIED",
            "You do not have permission to update this material's lifecycle.",
            status=403,
        )

    raw_expected = payload.get("expected_updated_at")
    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    matched, reason = matches_expected_updated_at(raw_expected, material.updated_at)
    if not matched:
        latest = serialize_material_detail_for_user(
            material,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        )
        return optimistic_lock_error(
            raw_expected,
            material.updated_at,
            latest_snapshot=_enrich_detail_payload(latest, material),
            reason=reason,
        )

    try:
        updated = transition_material_lifecycle(
            user,
            material,
            new_status,
            expected_updated_at=raw_expected,
            token=token,
            enqueue_index_fn=_mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials),
        )
    except BulkOrganizeConflictError:
        material.refresh_from_db()
        latest = serialize_material_detail_for_user(
            material,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        )
        return optimistic_lock_error(
            raw_expected,
            material.updated_at,
            latest_snapshot=_enrich_detail_payload(latest, material),
            reason="mismatch",
        )
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400)

    _mat_pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "material.lifecycle.api",
        updated,
        details={"material_id": updated.pk, "lifecycle_status": updated.lifecycle_status},
    )
    return api_json_response(
        _enrich_detail_payload(
            serialize_material_detail_for_user(
                updated,
                user=user,
                allowed_group_id_set=allowed_group_id_set,
                allowed_collection_id_set=allowed_collection_id_set,
                token=token,
            ),
            updated,
        )
    )


def _material_cross_group_move_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    material = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group")
        .prefetch_related("groups")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    target_group_id, err = _parse_int_value(payload.get("target_group_id"), field_name="target_group_id")
    if err is not None:
        return err

    target_group = (
        _mat_pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=target_group_id).first()
    )
    if target_group is None:
        return api_error("NOT_FOUND", "Target project group not found.", status=404)

    target_folder = None
    if payload.get("target_folder_id") is not None:
        target_folder_id, err = _parse_int_value(payload.get("target_folder_id"), field_name="target_folder_id")
        if err is not None:
            return err
        target_folder = (
            _mat_pkg_attr("visible_folders", visible_folders)(user, token=token)
            .filter(group=target_group, pk=target_folder_id)
            .first()
        )
        if target_folder is None:
            return api_error("NOT_FOUND", "Target folder not found in target group.", status=404)

    shared_group_mode = str(payload.get("shared_group_mode") or "replace").strip()
    confirm_public, err = parse_bool_value(
        payload.get("confirm_public"),
        field_name="confirm_public",
        default=False,
    )
    if err is not None:
        return err

    raw_expected = payload.get("expected_updated_at")
    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    matched, reason = matches_expected_updated_at(raw_expected, material.updated_at)
    if not matched:
        latest = serialize_material_detail_for_user(
            material,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        )
        return optimistic_lock_error(
            raw_expected,
            material.updated_at,
            latest_snapshot=_enrich_detail_payload(latest, material),
            reason=reason,
        )

    try:
        result = cross_group_move_material(
            user,
            material,
            target_group,
            target_folder=target_folder,
            shared_group_mode=shared_group_mode,
            expected_updated_at=raw_expected,
            confirm_public=bool(confirm_public),
            token=token,
            enqueue_index_fn=_mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials),
        )
    except BulkOrganizeConflictError:
        material.refresh_from_db()
        latest = serialize_material_detail_for_user(
            material,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        )
        return optimistic_lock_error(
            raw_expected,
            material.updated_at,
            latest_snapshot=_enrich_detail_payload(latest, material),
            reason="mismatch",
        )
    except BulkOrganizePublicConfirmationError as exc:
        return api_error(
            "VALIDATION_ERROR",
            str(exc),
            status=400,
            details={"reason": "public_exposure_confirmation_required", **getattr(exc, "details", {})},
        )
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403)
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400, details=getattr(exc, "details", None))

    moved_material = result.pop("material", material)
    audit_details = {
        "material_id": moved_material.pk,
        "source_group_id": result.get("source_group_id"),
        "target_group_id": result.get("target_group_id"),
        "shared_group_mode": result.get("shared_group_mode"),
        "group_ids": result.get("group_ids"),
        "folder_id": result.get("folder_id"),
    }
    _mat_pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "material.cross_group_move",
        moved_material,
        details=audit_details,
    )
    payload_out = dict(audit_details)
    payload_out["material"] = _enrich_detail_payload(
        serialize_material_detail_for_user(
            moved_material,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        ),
        moved_material,
    )
    return api_json_response(payload_out)


def _material_extract_zip_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    material = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group", "current_version")
        .prefetch_related("groups")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    version = material.current_version
    if version is None or not version.original_file:
        return api_error(
            "VALIDATION_ERROR", "Material has no attached archive file.", details={"material_id": material.pk}
        )

    payload = {}
    if request.body:
        payload, err = parse_json_body(request, required=False)
        if err is not None:
            return err

    accessible_grp_qs = _mat_pkg_attr("accessible_groups", accessible_groups)(user, token=token)
    visible_folders_fn = _mat_pkg_attr("visible_folders", visible_folders)

    group = None
    target_folder = None
    if payload.get("target_folder_id") is not None:
        tf_id, err = _parse_int_value(payload.get("target_folder_id"), field_name="target_folder_id")
        if err is not None:
            return err
        target_folder = visible_folders_fn(user, token=token).select_related("group").filter(pk=tf_id).first()
        if target_folder is None:
            return api_error("NOT_FOUND", "Target folder not found.", status=404)
        group = target_folder.group

    if payload.get("group_id") is not None:
        gid, err = _parse_int_value(payload.get("group_id"), field_name="group_id")
        if err is not None:
            return err
        explicit_group = accessible_grp_qs.filter(pk=gid).first()
        if explicit_group is None:
            return api_error("NOT_FOUND", "Target project group not found.", status=404)
        if target_folder is not None and target_folder.group_id != explicit_group.pk:
            return api_error(
                "VALIDATION_ERROR",
                "target_folder_id does not belong to group_id.",
                details={"fields": ["group_id", "target_folder_id"]},
            )
        group = explicit_group
    elif group is None:
        if material.folder_id and material.folder is not None:
            group = accessible_grp_qs.filter(pk=material.folder.group_id).first()
            target_folder = material.folder
        else:
            mat_groups = list(accessible_grp_qs.filter(pk__in=material.groups.values_list("pk", flat=True)))
            if len(mat_groups) == 1:
                group = mat_groups[0]
            else:
                return api_error(
                    "VALIDATION_ERROR",
                    "group_id is required when extracting an archive shared across multiple groups.",
                    details={"field": "group_id"},
                )

    if group is None:
        return api_error("NOT_FOUND", "Target project group not found.", status=404)

    tags_str, err = _normalize_tags_input(payload.get("tags", ""), field_name="tags")
    if err is not None:
        return err

    selected_category = None
    if payload.get("category_id") is not None:
        cat_id, err = _parse_int_value(payload.get("category_id"), field_name="category_id")
        if err is not None:
            return err
        selected_category = MaterialCategory.objects.filter(pk=cat_id, is_active=True).first()
        if selected_category is None:
            return api_error(
                "VALIDATION_ERROR", "Category does not exist or is inactive.", details={"field": "category_id"}
            )

    record_type = str(payload.get("record_type") or "").strip()
    if record_type and record_type not in Material.RecordType.values:
        return api_error(
            "VALIDATION_ERROR",
            f"Invalid record_type: {record_type}.",
            details={"field": "record_type", "allowed": list(Material.RecordType.values)},
        )

    lifecycle_status = str(payload.get("lifecycle_status") or "").strip()
    if lifecycle_status and lifecycle_status not in Material.LifecycleStatus.values:
        return api_error(
            "VALIDATION_ERROR",
            f"Invalid lifecycle_status: {lifecycle_status}.",
            details={"field": "lifecycle_status", "allowed": list(Material.LifecycleStatus.values)},
        )

    title_prefix = payload.get("title_prefix", "")
    if title_prefix is None:
        title_prefix = ""
    if not isinstance(title_prefix, str):
        return api_error("VALIDATION_ERROR", "title_prefix must be a string.", details={"field": "title_prefix"})

    lower_arch_name = (version.original_name or "").strip().lower()
    arch_ext = (
        ".tar.gz"
        if lower_arch_name.endswith(".tar.gz")
        else (".tgz" if lower_arch_name.endswith(".tgz") else (version.extension or Path(lower_arch_name).suffix))
    )
    try:
        result = extract_archive_to_folder(
            user,
            version.original_file,
            filename=version.original_name or "",
            extension=arch_ext,
            group=group,
            target_folder=target_folder,
            tags=tags_str,
            category=selected_category,
            record_type=record_type,
            lifecycle_status=lifecycle_status,
            title_prefix=title_prefix.strip(),
            token=token,
            enqueue_index_fn=_mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials),
        )
    except PermissionDenied as exc:
        return api_error("PERMISSION_DENIED", str(exc) or "Permission denied.", status=403)
    except (ValidationError, ValueError, OSError) as exc:
        msg = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        return api_error("VALIDATION_ERROR", msg, status=400)

    created_materials = result["created_materials"]
    created_folders = result["created_folders"]
    _mat_pkg_attr("audit_agent_api", audit_agent_api)(
        request,
        "material.zip.extract",
        material,
        details={
            "material_id": material.pk,
            "group_id": group.pk,
            "target_folder_id": target_folder.pk if target_folder else None,
            "file_count": result["file_count"],
            "folders_created_count": len(created_folders),
        },
    )
    return api_json_response(
        {
            "source_material_id": material.pk,
            "group_id": group.pk,
            "target_folder_id": target_folder.pk if target_folder else None,
            "created_count": result["file_count"],
            "folders_created_count": len(created_folders),
            "total_bytes": result["total_bytes"],
            "created_material_ids": [m.pk for m in created_materials],
            "created_folder_ids": [f.pk for f in created_folders],
        },
        status=201,
    )


def _material_adopt_metadata_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_edit_material_fn = _mat_pkg_attr("can_edit_material", can_edit_material)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    material = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group", "category", "publication", "publication__journal", "current_version")
        .defer("current_version__extracted_text")
        .prefetch_related("groups", "collections")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_edit_material_fn(user, material, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to edit this material.", status=403)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_expected = payload.get("expected_updated_at")
    overwrite, err = parse_bool_value(payload.get("overwrite"), field_name="overwrite", default=False)
    if err is not None:
        return err
    confirm_duplicate, err = parse_bool_value(
        payload.get("confirm_duplicate"), field_name="confirm_duplicate", default=False
    )
    if err is not None:
        return err
    force_overwrite, err = parse_bool_value(payload.get("force_overwrite"), field_name="force_overwrite", default=False)
    if err is not None:
        return err
    raw_fields = payload.get("fields")
    requested_fields: list[str] = []
    if raw_fields is not None:
        if not isinstance(raw_fields, list) or not all(isinstance(f, str) and f.strip() for f in raw_fields):
            return api_error(
                "VALIDATION_ERROR",
                "fields must be a list of non-empty field names.",
                details={"field": "fields"},
            )
        requested_fields = [f.strip() for f in raw_fields]
    mode = strip_nul(str(payload.get("mode") or "")).strip().lower()
    if mode and mode not in {"blank_only", "selected"}:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid mode; expected 'blank_only' or 'selected'.",
            details={"field": "mode"},
        )

    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )

    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related(
                "folder", "folder__group", "category", "publication", "publication__journal", "current_version"
            )
            .defer("current_version__extracted_text")
            .prefetch_related("groups", "collections")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials_fn(user, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if not can_edit_material_fn(user, locked, token=token):
            return api_error("PERMISSION_DENIED", "You do not have permission to edit this material.", status=403)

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

        locked_version = locked.current_version
        sugg = _extract_suggested_field_values(getattr(locked_version, "suggested_metadata", None) or {})
        if not sugg:
            return api_error(
                "VALIDATION_ERROR",
                "Current version has no suggested metadata to adopt.",
                details={"material_id": locked.pk},
            )

        card = _build_suggested_metadata_card(locked, locked_version)
        card_fields_by_key = {f["key"]: f for f in (card["fields"] if card else [])}
        if mode == "blank_only" or not requested_fields:
            selected_keys = [key for key, f in card_fields_by_key.items() if (f["is_blank"] or overwrite)]
        else:
            invalid_keys = [key for key in requested_fields if key not in sugg]
            if invalid_keys and all(key not in sugg for key in requested_fields):
                return api_error(
                    "VALIDATION_ERROR",
                    "Requested suggested metadata fields are unavailable.",
                    details={"field": "fields", "available_fields": sorted(sugg.keys())},
                )
            selected_keys = [key for key in requested_fields if key in sugg]

        before_map = _material_audit_snapshot(locked)
        adopted_fields: list[str] = []
        mat_update_fields: set[str] = set()
        extra = dict(locked.extra_metadata or {})
        extra_changed = False
        pub = getattr(locked, "publication", None)
        pub_changed = False
        pub_created = False

        def _ensure_pub():
            nonlocal pub, pub_changed, pub_created
            if pub is None:
                pub = PublicationMetadata(material=locked)
                pub_created = True
            return pub

        for key in selected_keys:
            val = sugg.get(key, "")
            if not val:
                continue
            if key == "title":
                orig_name = (getattr(locked_version, "original_name", "") or "").strip()
                orig_stem = Path(orig_name).stem if orig_name else ""
                title_is_auto = bool(
                    orig_name and locked.title.strip().casefold() in {orig_name.casefold(), orig_stem.casefold()}
                )
                if requested_fields or overwrite or title_is_auto or not locked.title.strip():
                    if locked.title != val[:255]:
                        locked.title = val[:255]
                        mat_update_fields.add("title")
                        adopted_fields.append("title")
            elif key == "description":
                if requested_fields or overwrite or not (locked.description or "").strip():
                    if locked.description != val:
                        locked.description = val
                        mat_update_fields.add("description")
                        adopted_fields.append("description")
            elif key == "keywords":
                merged = normalize_tags_value(f"{locked.tags}, {val}" if locked.tags else val)
                if merged and merged != locked.tags:
                    locked.tags = merged[:500]
                    mat_update_fields.add("tags")
                    adopted_fields.append("keywords")
            elif key == "document_date":
                if locked.record_type != Material.RecordType.PUBLICATION:
                    parsed = parse_date(val)
                    if parsed is not None and (requested_fields or overwrite or locked.document_date is None):
                        if locked.document_date != parsed:
                            locked.document_date = parsed
                            mat_update_fields.add("document_date")
                            adopted_fields.append("document_date")
            elif key == "author":
                if locked.record_type == Material.RecordType.PUBLICATION:
                    p = _ensure_pub()
                    if requested_fields or overwrite or not (p.authors or "").strip():
                        p.authors = val
                        pub_changed = True
                        adopted_fields.append("author")
                elif locked.record_type == Material.RecordType.THESIS:
                    if requested_fields or overwrite or not str(extra.get("student_name") or "").strip():
                        extra["student_name"] = val[:120]
                        extra_changed = True
                        adopted_fields.append("author")
                else:
                    new_note = _append_unique_note(str(extra.get("source_note") or ""), f"作者: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        adopted_fields.append("author")
            elif key == "doi":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if requested_fields or overwrite or not (p.doi or "").strip():
                        p.doi = val[:255]
                        if not (p.url or "").strip():
                            p.url = f"https://doi.org/{val}"[:500]
                        pub_changed = True
                        adopted_fields.append("doi")
                else:
                    new_note = _append_unique_note(str(extra.get("source_note") or ""), f"DOI: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        adopted_fields.append("doi")
            elif key == "arxiv_id":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.url or "").strip():
                        p.url = f"https://arxiv.org/abs/{val}"[:500]
                        pub_changed = True
                new_note = _append_unique_note(str(extra.get("source_note") or ""), f"arXiv: {val}")
                if new_note != str(extra.get("source_note") or ""):
                    extra["source_note"] = new_note
                    extra_changed = True
                    adopted_fields.append("arxiv_id")
                elif pub_changed and "arxiv_id" not in adopted_fields:
                    adopted_fields.append("arxiv_id")
            elif key == "year":
                y_int = parse_ascii_int(val, min_value=1500, max_value=2200)
                if y_int is not None:
                    if locked.record_type == Material.RecordType.PUBLICATION:
                        p = _ensure_pub()
                        if requested_fields or overwrite or not p.publication_year:
                            p.publication_year = y_int
                            pub_changed = True
                            adopted_fields.append("year")
                    elif locked.record_type == Material.RecordType.PROJECT:
                        if requested_fields or overwrite or not str(extra.get("project_year") or "").strip():
                            extra["project_year"] = str(y_int)
                            extra_changed = True
                            adopted_fields.append("year")
                    elif locked.record_type == Material.RecordType.THESIS:
                        if requested_fields or overwrite or not str(extra.get("graduation_year") or "").strip():
                            extra["graduation_year"] = str(y_int)
                            extra_changed = True
                            adopted_fields.append("year")
                    else:
                        new_note = _append_unique_note(str(extra.get("source_note") or ""), f"年份: {y_int}")
                        if new_note != str(extra.get("source_note") or ""):
                            extra["source_note"] = new_note
                            extra_changed = True
                            adopted_fields.append("year")

        if (
            (locked.record_type == Material.RecordType.PUBLICATION or pub is not None)
            and any(k in adopted_fields for k in ("title", "doi", "arxiv_id"))
            and not (confirm_duplicate or force_overwrite)
        ):
            dup_hits = find_publication_duplicates(
                user,
                title=locked.title if "title" in adopted_fields else "",
                doi=(pub.doi if pub is not None else "") if "doi" in adopted_fields else "",
                arxiv_id=sugg.get("arxiv_id", "") if "arxiv_id" in adopted_fields else "",
                token=token,
                exclude_material_id=locked.pk,
            )
            if dup_hits:
                transaction.set_rollback(True)
                return api_error(
                    "CONFLICT",
                    "Duplicate publication detected for adopted title, DOI, or arXiv ID.",
                    status=409,
                    details={"duplicate_conflict": True, "duplicates": dup_hits},
                )

        if extra_changed:
            cleaned_extra, _ = normalize_extra_metadata(extra, strict=False)
            locked.extra_metadata = cleaned_extra
            mat_update_fields.add("extra_metadata")

        if pub is not None and pub_changed:
            pub.save()
            if pub_created:
                locked.publication = pub

        if mat_update_fields or pub_changed:
            mat_update_fields.add("updated_at")
            locked.save(update_fields=sorted(mat_update_fields))
            after_map = _material_audit_snapshot(locked)
            audit_fn(
                request,
                "material.metadata.adopt",
                locked,
                details={"adopted_fields": adopted_fields, **build_audit_diff(before_map, after_map)},
            )
            vids = [locked.current_version_id] if locked.current_version_id else []
            transaction.on_commit(
                lambda mid=locked.pk, version_ids=vids, fn=enqueue_index_fn: fn([mid], version_ids=version_ids)
            )
            transaction.on_commit(bump_facet_catalog_version)

    detail = _enrich_detail_payload(
        serialize_material_detail_for_user(
            locked,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        ),
        locked,
    )
    return api_json_response(
        {
            "material_id": locked.pk,
            "adopted_fields": adopted_fields,
            "updated_at": iso_dt(locked.updated_at),
            "version_token": detail.get("version_token"),
            "material": detail,
        }
    )


def _material_convert_to_zip_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_edit_material_fn = _mat_pkg_attr("can_edit_material", can_edit_material)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _mat_pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

    material = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group", "category", "publication", "publication__journal", "current_version")
        .defer("current_version__extracted_text")
        .prefetch_related("groups", "collections")
        .filter(pk=material_id)
        .first()
    )
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_edit_material_fn(user, material, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to convert this material.", status=403)

    version = material.current_version
    if not version or not version.original_file or not is_supported_archive(version):
        return api_error(
            "VALIDATION_ERROR",
            "Current version is not a supported archive file.",
            details={"material_id": material.pk},
        )
    lower_arch_name = (version.original_name or "").strip().lower()
    arch_ext = (
        ".tar.gz"
        if lower_arch_name.endswith(".tar.gz")
        else (".tgz" if lower_arch_name.endswith(".tgz") else (version.extension or Path(lower_arch_name).suffix))
    )
    if detect_archive_format(version.original_name or "", arch_ext) == "zip":
        return api_error(
            "VALIDATION_ERROR",
            "Current version is already a standard ZIP archive.",
            details={"material_id": material.pk},
        )

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err
    raw_expected = payload.get("expected_updated_at")

    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )

    try:
        with rollback_blob_cleanup(), transaction.atomic():
            if material.folder_id:
                Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
            locked = (
                Material.objects.select_for_update(of=("self",))
                .select_related(
                    "folder", "folder__group", "category", "publication", "publication__journal", "current_version"
                )
                .defer("current_version__extracted_text")
                .prefetch_related("groups", "collections")
                .filter(pk=material.pk, deleted_at__isnull=True)
                .first()
            )
            if (
                locked is None
                or (locked.folder_id and locked.folder.deleted_at is not None)
                or not accessible_materials_fn(user, token=token).filter(pk=locked.pk).exists()
            ):
                return api_error("NOT_FOUND", "Material not found.", status=404)
            if not can_edit_material_fn(user, locked, token=token):
                return api_error(
                    "PERMISSION_DENIED", "You do not have permission to convert this material.", status=403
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

            locked_version = locked.current_version
            if not locked_version or not locked_version.original_file:
                return api_error("VALIDATION_ERROR", "Current version file is unavailable.")
            zip_filename, zip_bytes = convert_archive_to_zip_bytes(
                locked_version.original_file,
                filename=locked_version.original_name or "",
                extension=arch_ext,
            )
            uploaded = SimpleUploadedFile(zip_filename, zip_bytes, content_type="application/zip")
            new_version = replace_material_version(
                locked,
                uploaded_file=uploaded,
                user=user,
                change_note=f"由 {locked_version.original_name} 转换为标准 ZIP",
                version_label="zip-converted",
            )
            audit_fn(
                request,
                "material.archive.convert_zip",
                locked,
                details={
                    "version": new_version.version_number,
                    "source_version": locked_version.version_number,
                    "source_name": locked_version.original_name,
                    "new_name": new_version.original_name,
                },
            )
            transaction.on_commit(lambda version_id=new_version.pk, fn=enqueue_proc_fn: fn(version_id))
    except (ValidationError, ValueError, OSError) as exc:
        msg = (
            "; ".join(exc.messages) if isinstance(exc, ValidationError) else (str(exc) or "Archive conversion failed.")
        )
        return api_error("VALIDATION_ERROR", msg, status=400)

    detail = _enrich_detail_payload(
        serialize_material_detail_for_user(
            locked,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        ),
        locked,
    )
    return api_json_response(
        {
            "material_id": locked.pk,
            "version_number": new_version.version_number,
            "filename": new_version.original_name,
            "updated_at": iso_dt(locked.updated_at),
            "version_token": detail.get("version_token"),
            "material": detail,
        }
    )


def _materials_bulk_metadata_view(request):
    user = request.agent_user
    token = request.agent_token
    is_admin = is_unrestricted_staff(user, token=token)
    managed_ids = None if is_admin else (managed_group_id_set(user, token=token) or set())
    if not is_admin and not managed_ids:
        return api_error(
            "PERMISSION_DENIED",
            "Only staff or project managers can run bulk metadata updates.",
            status=403,
        )

    content_type = (request.content_type or "").split(";")[0].strip().lower()
    atomic_batch = False
    if content_type.startswith("multipart/"):
        post_data, files_data, err = parse_multipart_request(request)
        if err is not None:
            return err
        dry_run, err = parse_bool_value(post_data.get("dry_run"), field_name="dry_run", default=True)
        if err is not None:
            return err
        raw_atomic = post_data.get("atomic") if "atomic" in post_data else post_data.get("atomic_batch")
        if raw_atomic is not None and str(raw_atomic).strip() != "":
            atomic_batch, err = parse_bool_value(raw_atomic, field_name="atomic", default=False)
            if err is not None:
                return err
        uploaded_file = files_data.get("metadata_file") or files_data.get("file")
        if uploaded_file is None:
            return api_error(
                "VALIDATION_ERROR",
                "Multipart bulk-metadata upload requires 'metadata_file' or 'file'.",
                details={"field": "metadata_file"},
            )
        if uploaded_file.size > MAX_BULK_METADATA_UPLOAD_BYTES:
            return api_error(
                "PAYLOAD_TOO_LARGE",
                f"Metadata file exceeds {MAX_BULK_METADATA_UPLOAD_BYTES} bytes.",
                status=413,
                details={"max_bytes": MAX_BULK_METADATA_UPLOAD_BYTES},
            )
        try:
            _, rows = parse_bulk_metadata_upload(uploaded_file, max_rows=MAX_BULK_METADATA_ROWS)
        except ValueError as exc:
            return api_error("VALIDATION_ERROR", str(exc), details={"field": "metadata_file"})
    else:
        payload, err = parse_json_body(request, required=True, max_bytes=MAX_BULK_METADATA_UPLOAD_BYTES)
        if err is not None:
            return err
        dry_run, err = parse_bool_value(payload.get("dry_run"), field_name="dry_run", default=True)
        if err is not None:
            return err
        raw_atomic = payload.get("atomic") if "atomic" in payload else payload.get("atomic_batch")
        if raw_atomic is not None:
            atomic_batch, err = parse_bool_value(raw_atomic, field_name="atomic", default=False)
            if err is not None:
                return err
        raw_rows = payload.get("rows")
        if not isinstance(raw_rows, list) or not raw_rows:
            return api_error(
                "VALIDATION_ERROR",
                "'rows' must be a non-empty list of metadata update objects.",
                details={"field": "rows"},
            )
        if len(raw_rows) > MAX_BULK_METADATA_ROWS:
            return api_error(
                "VALIDATION_ERROR",
                f"Maximum {MAX_BULK_METADATA_ROWS} rows per bulk-metadata request.",
                details={"field": "rows", "max_rows": MAX_BULK_METADATA_ROWS},
            )
        rows = []
        for idx, item in enumerate(raw_rows, start=1):
            if not isinstance(item, dict):
                return api_error(
                    "VALIDATION_ERROR",
                    f"Row {idx} must be a JSON object.",
                    details={"field": "rows", "index": idx - 1},
                )
            row_copy = dict(item)
            row_copy.setdefault("_row_num", idx)
            rows.append(row_copy)

    enqueue_index_fn = _mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)

    def _reindex(mids, version_ids=None):
        transaction.on_commit(lambda m=list(mids), v=list(version_ids or []), fn=enqueue_index_fn: fn(m, version_ids=v))

    result = preview_and_apply_bulk_metadata(
        user,
        rows,
        dry_run=bool(dry_run),
        token=token,
        enqueue_index_fn=_reindex,
        scope_group_ids=managed_ids,
        atomic_batch=bool(atomic_batch),
    )
    if not dry_run and result["updated_count"] > 0:
        bump_facet_catalog_version()
    if not dry_run:
        audit_fn(
            request,
            "material.bulk_metadata.update",
            details={
                "atomic_batch": bool(atomic_batch),
                "rolled_back": bool(result.get("rolled_back")),
                "total_rows": result["total_rows"],
                "updated_count": result["updated_count"],
                "error_count": result["error_count"],
                "conflict_count": result["conflict_count"],
                "acl_error_count": result["acl_error_count"],
                "updated_material_ids": result["updated_material_ids"],
            },
        )
    if not dry_run and result["has_conflicts"]:
        return api_error(
            "CONFLICT_OPTIMISTIC_LOCK",
            "One or more rows failed optimistic lock verification.",
            status=409,
            details=result,
        )
    if not dry_run and result.get("rolled_back"):
        if result["acl_error_count"] > 0 and result["error_count"] == 0:
            return api_error(
                "PERMISSION_DENIED",
                "Atomic bulk metadata update rolled back due to permission or lock restrictions.",
                status=403,
                details=result,
            )
        return api_error(
            "VALIDATION_ERROR",
            "Atomic bulk metadata update rolled back due to row validation errors.",
            status=400,
            details=result,
        )
    return api_json_response(result)


def _notification_mark_read_view(request, notification_id: int):
    user = request.agent_user
    token = request.agent_token
    notif = (
        accessible_notifications(user, token=token)
        .select_related("actor", "group", "material")
        .filter(pk=notification_id)
        .first()
    )
    if notif is None:
        return api_error("NOT_FOUND", "Notification not found.", status=404)

    if not notif.is_read:
        notif.is_read = True
        notif.read_at = timezone.now()
        notif.save(update_fields=["is_read", "read_at"])
        invalidate_unread_notification_cache(user.pk)

    return api_json_response(
        {
            "notification": serialize_notification(notif, user=user, token=token),
            "unread_count": unread_notification_count(user, token=token),
        }
    )


def _notification_mark_all_read_view(request):
    user = request.agent_user
    token = request.agent_token
    now = timezone.now()
    marked_count = accessible_notifications(user, token=token).filter(is_read=False).update(is_read=True, read_at=now)
    invalidate_unread_notification_cache(user.pk)
    return api_json_response(
        {
            "marked_count": marked_count,
            "unread_count": unread_notification_count(user, token=token),
        }
    )


def _materials_bulk_lifecycle_view(request):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    target_status = payload.get("lifecycle_status")
    if target_status is None:
        target_status = payload.get("target_status")
    if not isinstance(target_status, str) or not target_status.strip():
        return api_error(
            "VALIDATION_ERROR",
            "lifecycle_status is required.",
            details={"field": "lifecycle_status", "allowed": list(Material.LifecycleStatus.values)},
        )

    raw_items = payload.get("items")
    raw_ids = payload.get("material_ids")
    parsed_items = []
    if raw_items is not None:
        if not isinstance(raw_items, list) or not raw_items:
            return api_error("VALIDATION_ERROR", "items must be a non-empty list.", details={"field": "items"})
        if len(raw_items) > _MAX_BATCH_ITEMS:
            return api_error(
                "VALIDATION_ERROR",
                f"Maximum {_MAX_BATCH_ITEMS} items per batch.",
                details={"field": "items", "max_items": _MAX_BATCH_ITEMS},
            )
        for idx, entry in enumerate(raw_items):
            if not isinstance(entry, dict):
                return api_error(
                    "VALIDATION_ERROR",
                    f"items[{idx}] must be an object.",
                    details={"field": "items", "index": idx},
                )
            mid, err = _parse_int_value(entry.get("material_id"), field_name="material_id")
            if err is not None:
                return err
            exp_tok = entry.get("expected_updated_at")
            if exp_tok is not None and not isinstance(exp_tok, str):
                return api_error(
                    "VALIDATION_ERROR",
                    "expected_updated_at must be a string.",
                    details={"field": "expected_updated_at", "index": idx},
                )
            parsed_items.append({"material_id": mid, "expected_updated_at": exp_tok})
    elif raw_ids is not None:
        id_list, err = _parse_int_list(raw_ids, field_name="material_ids")
        if err is not None:
            return err
        if not id_list:
            return api_error("VALIDATION_ERROR", "material_ids must be non-empty.", details={"field": "material_ids"})
        if len(id_list) > _MAX_BATCH_ITEMS:
            return api_error(
                "VALIDATION_ERROR",
                f"Maximum {_MAX_BATCH_ITEMS} items per batch.",
                details={"field": "material_ids", "max_items": _MAX_BATCH_ITEMS},
            )
        for mid in id_list:
            parsed_items.append({"material_id": mid, "expected_updated_at": None})
    else:
        return api_error(
            "VALIDATION_ERROR",
            "Either items or material_ids is required.",
            details={"fields": ["items", "material_ids"]},
        )

    enqueue_index_fn = _mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)

    def _reindex(mids, version_ids=None):
        transaction.on_commit(lambda m=list(mids), v=list(version_ids or []), fn=enqueue_index_fn: fn(m, version_ids=v))

    try:
        result = bulk_update_lifecycle(
            parsed_items,
            target_status,
            user,
            token=token,
            audit_fn=lambda item, details: audit_fn(request, "material.bulk.lifecycle", item, details=details),
            enqueue_index_fn=_reindex,
        )
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404, details=exc.details)
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403, details=exc.details)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400, details=exc.details)
    except BulkOrganizeConflictError as exc:
        safe_conflicts = [{k: v for k, v in conflict.items() if k != "material"} for conflict in (exc.conflicts or [])]
        return api_error(
            "CONFLICT_OPTIMISTIC_LOCK",
            "One or more materials failed optimistic lock verification.",
            status=409,
            details={"conflicts": safe_conflicts},
        )

    if result["updated_count"] > 0:
        bump_facet_catalog_version()
    return api_json_response(
        {
            "target_status": result["target_status"],
            "updated_count": result["updated_count"],
            "unchanged_count": result["unchanged_count"],
            "material_ids": result["material_ids"],
        }
    )


def _material_review_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_qs = _mat_pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    material = accessible_qs.filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    due_date_arg = payload["due_date"] if "due_date" in payload else _OPS_UNSET
    due_note_arg = payload["due_note"] if "due_note" in payload else _OPS_UNSET
    reviewer_arg = payload["assigned_reviewer"] if "assigned_reviewer" in payload else _OPS_UNSET
    if due_date_arg is _OPS_UNSET and due_note_arg is _OPS_UNSET and reviewer_arg is _OPS_UNSET:
        return api_error(
            "VALIDATION_ERROR",
            "At least one of due_date, due_note, or assigned_reviewer must be provided.",
            details={"fields": ["due_date", "due_note", "assigned_reviewer"]},
        )

    expected_updated_at = payload.get("expected_updated_at")
    if expected_updated_at is not None and not isinstance(expected_updated_at, str):
        return api_error(
            "VALIDATION_ERROR",
            "expected_updated_at must be a string.",
            details={"field": "expected_updated_at"},
        )

    enqueue_index_fn = _mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    def _reindex(mids, version_ids=None):
        transaction.on_commit(lambda m=list(mids), v=list(version_ids or []), fn=enqueue_index_fn: fn(m, version_ids=v))

    try:
        updated = update_material_review_metadata(
            user,
            material,
            due_date=due_date_arg,
            due_note=due_note_arg,
            assigned_reviewer=reviewer_arg,
            expected_updated_at=expected_updated_at,
            token=token,
            enqueue_index_fn=_reindex,
        )
    except BulkOrganizeNotFoundError as exc:
        return api_error("NOT_FOUND", str(exc), status=404, details=exc.details)
    except BulkOrganizePermissionError as exc:
        return api_error("PERMISSION_DENIED", str(exc), status=403, details=exc.details)
    except BulkOrganizeValidationError as exc:
        return api_error("VALIDATION_ERROR", str(exc), status=400, details=exc.details)
    except BulkOrganizeConflictError as exc:
        safe_conflicts = [{k: v for k, v in conflict.items() if k != "material"} for conflict in (exc.conflicts or [])]
        return api_error(
            "CONFLICT_OPTIMISTIC_LOCK",
            "Material was modified concurrently.",
            status=409,
            details={"conflicts": safe_conflicts},
        )

    return api_json_response(
        {
            "material_id": updated.pk,
            "due_date": updated.due_date.isoformat() if updated.due_date else None,
            "due_note": updated.due_note,
            "assigned_reviewer": (
                serialize_user_summary(updated.assigned_reviewer) if updated.assigned_reviewer_id else None
            ),
            "expected_updated_at": _version_token(updated.updated_at),
            "updated_at": iso_dt(updated.updated_at),
        }
    )


def _review_single_suggested_metadata(
    request,
    *,
    user,
    token,
    material_id: int,
    norm_action: str,
    expected_updated_at: str = "",
    selected_fields: set[str] | None = None,
    managed_ids: set[int] | None = None,
    accessible_materials_fn,
    can_edit_material_fn,
    audit_fn,
    enqueue_index_fn,
) -> dict:
    with transaction.atomic():
        raw_folder_id = (
            Material.objects.filter(pk=material_id, deleted_at__isnull=True).values_list("folder_id", flat=True).first()
        )
        if raw_folder_id:
            Folder.objects.select_for_update().filter(pk=raw_folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related(
                "folder", "folder__group", "folder__parent", "publication", "publication__journal", "current_version"
            )
            .defer("current_version__extracted_text")
            .prefetch_related("groups", "collections")
            .filter(pk=material_id, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials_fn(user, token=token).filter(pk=locked.pk).exists()
        ):
            return {"status": "not_found", "material_id": material_id}

        if is_restricted_security_role(user):
            return {
                "status": "forbidden",
                "material_id": material_id,
                "title": locked.title,
                "error": "Security roles cannot review suggested metadata.",
            }

        if not can_edit_material_fn(user, locked, managed_group_ids=managed_ids, token=token):
            return {
                "status": "forbidden",
                "material_id": material_id,
                "title": locked.title,
                "error": "Material or folder is locked, or you lack edit permission.",
            }

        if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED and not (
            is_unrestricted_staff(user, token=token)
            or (
                managed_ids is not None
                and bool({g.pk for g in locked.groups.all() if g.is_active}.issubset(managed_ids))
            )
        ):
            return {
                "status": "forbidden",
                "material_id": material_id,
                "title": locked.title,
                "error": "Material is archived and locked; only managers or staff can edit.",
            }

        if expected_updated_at:
            matched, reason = matches_expected_updated_at(expected_updated_at, locked.updated_at)
            if not matched:
                return {
                    "status": "conflict",
                    "material_id": locked.pk,
                    "title": locked.title,
                    "reason": reason,
                    "expected_updated_at": expected_updated_at,
                    "current_updated_at": iso_dt(locked.updated_at),
                    "current_version_token": _version_token(locked.updated_at),
                    "locked": locked,
                }

        ver = locked.current_version
        if ver is None or not isinstance(ver.suggested_metadata, dict) or not ver.suggested_metadata:
            return {"status": "noop", "material_id": locked.pk, "title": locked.title, "adopted_fields": []}

        if norm_action == "dismiss":
            sugg_meta = dict(ver.suggested_metadata or {})
            if not sugg_meta.get("queue_dismissed"):
                sugg_meta["queue_dismissed"] = True
                sugg_meta["dismissed_by"] = user.pk
                sugg_meta["dismissed_at"] = timezone.now().isoformat()
                ver.suggested_metadata = sugg_meta
                ver.save(update_fields=["suggested_metadata", "updated_at"])
                audit_fn(
                    request,
                    "material.suggested_metadata.dismiss",
                    locked,
                    details={"version_id": ver.pk},
                )
            return {
                "status": "dismissed",
                "material_id": locked.pk,
                "title": locked.title,
                "adopted_fields": [],
                "expected_updated_at": _version_token(locked.updated_at),
            }

        sugg = _extract_suggested_field_values(ver.suggested_metadata)
        card = _build_suggested_metadata_card(locked, ver)
        if not sugg or not card:
            return {"status": "noop", "material_id": locked.pk, "title": locked.title, "adopted_fields": []}

        blank_keys = [f["key"] for f in card["fields"] if f["is_blank"]]
        if selected_fields is not None:
            blank_keys = [k for k in blank_keys if k in selected_fields]
        if not blank_keys:
            return {"status": "noop", "material_id": locked.pk, "title": locked.title, "adopted_fields": []}

        before_map = _material_audit_snapshot(locked)
        adopted_fields: list[str] = []
        mat_update_fields: set[str] = set()
        extra = dict(locked.extra_metadata or {})
        extra_changed = False
        pub = getattr(locked, "publication", None)
        pub_changed = False
        pub_created = False

        def _ensure_pub():
            nonlocal pub, pub_created
            if pub is None:
                pub = PublicationMetadata(material=locked)
                pub_created = True
            return pub

        for key in blank_keys:
            val = sugg.get(key, "")
            if not val:
                continue
            if key == "title":
                orig_name = (getattr(ver, "original_name", "") or "").strip()
                orig_stem = Path(orig_name).stem if orig_name else ""
                title_is_auto = bool(
                    orig_name and locked.title.strip().casefold() in {orig_name.casefold(), orig_stem.casefold()}
                )
                if (title_is_auto or not locked.title.strip()) and locked.title != val[:255]:
                    locked.title = val[:255]
                    mat_update_fields.add("title")
                    adopted_fields.append("title")
            elif key == "description":
                if not (locked.description or "").strip():
                    locked.description = val
                    mat_update_fields.add("description")
                    adopted_fields.append("description")
            elif key == "keywords":
                if not (locked.tags or "").strip():
                    merged = normalize_tags_value(val)
                    if merged:
                        locked.tags = merged[:500]
                        mat_update_fields.add("tags")
                        adopted_fields.append("keywords")
            elif key == "document_date":
                if locked.record_type != Material.RecordType.PUBLICATION and locked.document_date is None:
                    parsed = parse_date(val[:10])
                    if parsed is not None:
                        locked.document_date = parsed
                        mat_update_fields.add("document_date")
                        adopted_fields.append("document_date")
            elif key == "author":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.authors or "").strip():
                        p.authors = val
                        pub_changed = True
                        adopted_fields.append("author")
                elif locked.record_type == Material.RecordType.THESIS:
                    if not str(extra.get("student_name") or "").strip():
                        extra["student_name"] = val[:120]
                        extra_changed = True
                        adopted_fields.append("author")
                else:
                    new_note = _append_unique_note(str(extra.get("source_note") or ""), f"作者: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        adopted_fields.append("author")
            elif key == "doi":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.doi or "").strip():
                        p.doi = val[:255]
                        if not (p.url or "").strip():
                            p.url = f"https://doi.org/{val}"[:500]
                        pub_changed = True
                        adopted_fields.append("doi")
                else:
                    new_note = _append_unique_note(str(extra.get("source_note") or ""), f"DOI: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        adopted_fields.append("doi")
            elif key == "arxiv_id":
                if not str(extra.get("arxiv_id") or "").strip():
                    extra["arxiv_id"] = val[:120]
                    extra_changed = True
                    adopted_fields.append("arxiv_id")
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.url or "").strip():
                        p.url = f"https://arxiv.org/abs/{val}"[:500]
                        pub_changed = True
            elif key == "year":
                y_int = parse_ascii_int(val, min_value=1500, max_value=2200)
                if y_int is not None:
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        p = _ensure_pub()
                        if not p.publication_year:
                            p.publication_year = y_int
                            pub_changed = True
                            adopted_fields.append("year")
                    elif locked.record_type == Material.RecordType.PROJECT:
                        if not str(extra.get("project_year") or "").strip():
                            extra["project_year"] = str(y_int)
                            extra_changed = True
                            adopted_fields.append("year")
                    elif locked.record_type == Material.RecordType.THESIS:
                        if not str(extra.get("graduation_year") or "").strip():
                            extra["graduation_year"] = str(y_int)
                            extra_changed = True
                            adopted_fields.append("year")
                    else:
                        new_note = _append_unique_note(str(extra.get("source_note") or ""), f"年份: {y_int}")
                        if new_note != str(extra.get("source_note") or ""):
                            extra["source_note"] = new_note
                            extra_changed = True
                            adopted_fields.append("year")
            elif key == "publication_month":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    m_int = parse_ascii_int(val, min_value=1, max_value=12)
                    if m_int is not None:
                        p = _ensure_pub()
                        if not p.publication_month:
                            p.publication_month = m_int
                            pub_changed = True
                            adopted_fields.append("publication_month")
            elif key == "publication_date":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    parsed_pd = parse_date(val[:10])
                    if parsed_pd is not None:
                        p = _ensure_pub()
                        if p.publication_date is None:
                            p.publication_date = parsed_pd
                            if not p.publication_year:
                                p.publication_year = parsed_pd.year
                            if not p.publication_month:
                                p.publication_month = parsed_pd.month
                            pub_changed = True
                            adopted_fields.append("publication_date")
            elif key == "journal_name":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.journal_name or "").strip():
                        p.journal_name = val[:255]
                        pub_changed = True
                        adopted_fields.append("journal_name")
            elif key == "issn":
                if not str(extra.get("issn") or "").strip():
                    extra["issn"] = val[:32]
                    extra_changed = True
                    adopted_fields.append("issn")
            elif key == "volume":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.volume or "").strip():
                        p.volume = val[:80]
                        pub_changed = True
                        adopted_fields.append("volume")
            elif key == "issue":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.issue or "").strip():
                        p.issue = val[:80]
                        pub_changed = True
                        adopted_fields.append("issue")
            elif key == "pages":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.pages or "").strip():
                        p.pages = val[:120]
                        pub_changed = True
                        adopted_fields.append("pages")
            elif key == "url":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.url or "").strip():
                        p.url = val[:500]
                        pub_changed = True
                        adopted_fields.append("url")

        if (locked.record_type == Material.RecordType.PUBLICATION or pub is not None) and any(
            k in adopted_fields for k in ("journal_name", "issn")
        ):
            p = _ensure_pub()
            if p.journal_id is None:
                matched_j, clean_issn = _match_journal_by_issn_or_name(
                    issn=sugg.get("issn", "") or str(extra.get("issn") or ""),
                    journal_name=p.journal_name or sugg.get("journal_name", ""),
                )
                if matched_j is not None:
                    p.journal = matched_j
                    pub_changed = True
                    if not (p.journal_name or "").strip():
                        p.journal_name = matched_j.name[:255]
                    if clean_issn and not (matched_j.issn or "").strip():
                        matched_j.issn = clean_issn[:32]
                        matched_j.save(update_fields=["issn"])

        if extra_changed:
            cleaned_extra, _ = normalize_extra_metadata(extra, strict=False)
            locked.extra_metadata = cleaned_extra
            mat_update_fields.add("extra_metadata")

        if pub is not None and pub_changed:
            pub.save()
            if pub_created:
                locked.publication = pub

        if adopted_fields:
            sugg_meta = dict(ver.suggested_metadata or {})
            sugg_meta["queue_dismissed"] = True
            sugg_meta["queue_accepted_at"] = timezone.now().isoformat()
            ver.suggested_metadata = sugg_meta
            ver.save(update_fields=["suggested_metadata", "updated_at"])

            mat_update_fields.add("updated_at")
            locked.save(update_fields=sorted(mat_update_fields))
            after_map = _material_audit_snapshot(locked)
            audit_fn(
                request,
                "material.metadata.adopt",
                locked,
                details={
                    "queue": True,
                    "adopted_fields": adopted_fields,
                    **build_audit_diff(before_map, after_map),
                },
            )
            vids = [locked.current_version_id] if locked.current_version_id else []
            transaction.on_commit(
                lambda mid=locked.pk, version_ids=vids: enqueue_index_fn([mid], version_ids=version_ids)
            )
            transaction.on_commit(bump_facet_catalog_version)

        return {
            "status": "adopted" if adopted_fields else "noop",
            "material_id": locked.pk,
            "title": locked.title,
            "adopted_fields": adopted_fields,
            "expected_updated_at": _version_token(locked.updated_at),
        }


def _materials_suggested_metadata_review_view(request):
    user = request.agent_user
    token = request.agent_token
    if is_restricted_security_role(user):
        return api_error(
            "PERMISSION_DENIED",
            "Security roles cannot review suggested metadata.",
            status=403,
        )

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_action = strip_nul(str(payload.get("action") or "")).strip().lower()
    action_map = {
        "accept": "accept",
        "accept_one": "accept",
        "batch_accept": "accept",
        "dismiss": "dismiss",
        "dismiss_one": "dismiss",
        "batch_dismiss": "dismiss",
    }
    norm_action = action_map.get(raw_action)
    if not norm_action:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid action; expected 'accept' or 'dismiss'.",
            details={"field": "action", "allowed": ["accept", "dismiss"]},
        )

    raw_fields = payload.get("fields") if "fields" in payload else payload.get("selected_fields")
    selected_fields: set[str] | None = None
    if raw_fields is not None:
        if not isinstance(raw_fields, list) or not all(isinstance(f, str) and f.strip() for f in raw_fields):
            return api_error(
                "VALIDATION_ERROR",
                "fields must be a list of non-empty field names.",
                details={"field": "fields"},
            )
        selected_fields = {f.strip() for f in raw_fields}

    targets: list[tuple[int, str]] = []
    single_mode = False
    raw_expected_map = payload.get("expected_updated_ats")
    if raw_expected_map is not None and not isinstance(raw_expected_map, dict):
        return api_error(
            "VALIDATION_ERROR",
            "expected_updated_ats must be an object mapping material_id to token.",
            details={"field": "expected_updated_ats"},
        )

    if "items" in payload and payload["items"] is not None:
        raw_items = payload["items"]
        if not isinstance(raw_items, list) or not raw_items:
            return api_error("VALIDATION_ERROR", "items must be a non-empty list.", details={"field": "items"})
        if len(raw_items) > _MAX_BATCH_ITEMS:
            return api_error(
                "VALIDATION_ERROR",
                f"Maximum {_MAX_BATCH_ITEMS} items per request.",
                details={"field": "items", "max_items": _MAX_BATCH_ITEMS},
            )
        seen_ids: set[int] = set()
        for idx, entry in enumerate(raw_items):
            if not isinstance(entry, dict):
                return api_error(
                    "VALIDATION_ERROR",
                    f"items[{idx}] must be an object.",
                    details={"field": "items", "index": idx},
                )
            mid, err = _parse_int_value(entry.get("material_id", entry.get("id")), field_name="material_id")
            if err is not None:
                return err
            if mid not in seen_ids:
                seen_ids.add(mid)
                exp_tok = strip_nul(str(entry.get("expected_updated_at") or "")).strip()
                targets.append((mid, exp_tok))
    elif "material_ids" in payload and payload["material_ids"] is not None:
        id_list, err = _parse_int_list(payload["material_ids"], field_name="material_ids")
        if err is not None:
            return err
        if not id_list:
            return api_error(
                "VALIDATION_ERROR",
                "material_ids must be a non-empty list.",
                details={"field": "material_ids"},
            )
        if len(id_list) > _MAX_BATCH_ITEMS:
            return api_error(
                "VALIDATION_ERROR",
                f"Maximum {_MAX_BATCH_ITEMS} items per request.",
                details={"field": "material_ids", "max_items": _MAX_BATCH_ITEMS},
            )
        exp_map = raw_expected_map or {}
        for mid in id_list:
            exp_tok = strip_nul(str(exp_map.get(str(mid)) or exp_map.get(mid) or "")).strip()
            targets.append((mid, exp_tok))
    elif "material_id" in payload and payload["material_id"] is not None:
        single_mode = True
        mid, err = _parse_int_value(payload["material_id"], field_name="material_id")
        if err is not None:
            return err
        exp_tok = strip_nul(str(payload.get("expected_updated_at") or "")).strip()
        targets.append((mid, exp_tok))
    else:
        return api_error(
            "VALIDATION_ERROR",
            "Provide material_id, material_ids, or items.",
            details={"fields": ["material_id", "material_ids", "items"]},
        )

    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_edit_material_fn = _mat_pkg_attr("can_edit_material", can_edit_material)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _mat_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    is_admin = is_unrestricted_staff(user, token=token)
    managed_ids = None if is_admin else (managed_group_id_set(user, token=token) or set())
    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )

    results = []
    succeeded = 0
    adopted_count = 0
    dismissed_count = 0
    conflicts = 0
    forbidden = 0
    not_found = 0
    noop_count = 0
    conflict_details = []

    for mid, exp_tok in targets:
        res = _review_single_suggested_metadata(
            request,
            user=user,
            token=token,
            material_id=mid,
            norm_action=norm_action,
            expected_updated_at=exp_tok,
            selected_fields=selected_fields,
            managed_ids=managed_ids,
            accessible_materials_fn=accessible_materials_fn,
            can_edit_material_fn=can_edit_material_fn,
            audit_fn=audit_fn,
            enqueue_index_fn=enqueue_index_fn,
        )
        st = res.get("status")
        if st == "conflict":
            locked_obj = res.pop("locked", None)
            conflicts += 1
            if single_mode and locked_obj is not None:
                latest = _enrich_detail_payload(
                    serialize_material_detail_for_user(
                        locked_obj,
                        user=user,
                        allowed_group_id_set=allowed_group_id_set,
                        allowed_collection_id_set=allowed_collection_id_set,
                        token=token,
                    ),
                    locked_obj,
                )
                return optimistic_lock_error(
                    res["expected_updated_at"],
                    locked_obj.updated_at,
                    latest_snapshot=latest,
                    reason=res["reason"],
                )
            conflict_details.append(res)
        elif st == "adopted":
            succeeded += 1
            adopted_count += 1
        elif st == "dismissed":
            succeeded += 1
            dismissed_count += 1
        elif st == "forbidden":
            forbidden += 1
        elif st == "not_found":
            not_found += 1
        else:
            noop_count += 1
        results.append(res)

    if single_mode:
        only = results[0]
        if only["status"] == "not_found":
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if only["status"] == "forbidden":
            return api_error("PERMISSION_DENIED", only.get("error", "Permission denied."), status=403)
    elif succeeded == 0:
        if conflicts > 0 and forbidden == 0 and not_found == 0:
            return api_error(
                "CONFLICT_OPTIMISTIC_LOCK",
                "One or more materials failed optimistic lock verification.",
                status=409,
                details={"conflicts": conflict_details, "results": results},
            )
        if forbidden > 0 and conflicts == 0 and not_found == 0:
            return api_error(
                "PERMISSION_DENIED",
                "One or more materials are locked or not editable.",
                status=403,
                details={"results": results},
            )
        if not_found > 0 and conflicts == 0 and forbidden == 0:
            return api_error(
                "NOT_FOUND",
                "One or more materials were not found.",
                status=404,
                details={"results": results},
            )

    out = {
        "ok": True,
        "action": norm_action,
        "succeeded": succeeded,
        "adopted_count": adopted_count,
        "dismissed_count": dismissed_count,
        "conflicts": conflicts,
        "forbidden": forbidden,
        "not_found": not_found,
        "noop": noop_count,
        "results": results,
    }
    if single_mode:
        out["material_id"] = results[0]["material_id"]
        out["status"] = results[0]["status"]
        out["adopted_fields"] = results[0].get("adopted_fields", [])
        if results[0].get("expected_updated_at"):
            out["expected_updated_at"] = results[0]["expected_updated_at"]
    return api_json_response(out)


def _material_reextract_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_edit_material_fn = _mat_pkg_attr("can_edit_material", can_edit_material)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _mat_pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

    preview = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group", "current_version")
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
        .filter(pk=material_id)
        .first()
    )
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    if is_restricted_security_role(user) or not can_edit_material_fn(user, preview, token=token):
        msg = (
            "Material or folder is locked; only group managers or staff can trigger re-extraction."
            if _material_is_locked(preview)
            else "You do not have permission to re-extract text or trigger OCR for this material."
        )
        return api_error("PERMISSION_DENIED", msg, status=403)

    payload = {}
    if request.body:
        payload, err = parse_json_body(request, required=False)
        if err is not None:
            return err

    cur_ver_ref = preview.current_version
    if cur_ver_ref is None or (cur_ver_ref.extension or "").lower() != ".pdf":
        return api_error(
            "VALIDATION_ERROR",
            "Only PDF materials support single-file re-extraction and forced OCR.",
            details={"material_id": preview.pk},
        )

    if not settings.DEV_SYNC_FILE_PROCESSING:
        max_depth = getattr(settings, "RQ_MAX_QUEUE_DEPTH", 500)
        depth = _compat(
            "_rq_queue_depth", _rq_queue_depth, _ORIG_RQ_QUEUE_DEPTH, "library.views", "library.views._helpers"
        )()
        if max_depth > 0 and depth is not None and depth >= max_depth:
            return api_error(
                "SERVICE_UNAVAILABLE",
                "Background processing queue is busy; please retry later.",
                status=503,
                details={"queue_depth": depth, "max_depth": max_depth},
            )

    raw_expected = payload.get("expected_updated_at")
    if raw_expected is not None and not isinstance(raw_expected, str):
        return api_error(
            "VALIDATION_ERROR",
            "expected_updated_at must be a string.",
            details={"field": "expected_updated_at"},
        )
    expected_token = strip_nul(raw_expected or "").strip()

    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )

    with transaction.atomic():
        if preview.folder_id:
            Folder.objects.select_for_update().filter(pk=preview.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group")
            .prefetch_related("groups")
            .filter(pk=preview.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials_fn(user, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if is_restricted_security_role(user) or not can_edit_material_fn(user, locked, token=token):
            return api_error(
                "PERMISSION_DENIED",
                "You do not have permission to re-extract text or trigger OCR for this material.",
                status=403,
            )
        if expected_token:
            matched, reason = matches_expected_updated_at(expected_token, locked.updated_at)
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
                return optimistic_lock_error(expected_token, locked.updated_at, latest_snapshot=latest, reason=reason)
        if not locked.current_version_id:
            return api_error(
                "VALIDATION_ERROR",
                "Only PDF materials support single-file re-extraction and forced OCR.",
                details={"material_id": locked.pk},
            )
        cur_ver = (
            MaterialVersion.objects.select_for_update()
            .defer("extracted_text")
            .filter(pk=locked.current_version_id, material=locked)
            .first()
        )
        if cur_ver is None or (cur_ver.extension or "").lower() != ".pdf":
            return api_error(
                "VALIDATION_ERROR",
                "Only PDF materials support single-file re-extraction and forced OCR.",
                details={"material_id": locked.pk},
            )

        cur_ver.status = MaterialVersion.Status.PENDING
        cur_ver.error_message = ""
        cur_ver.save(update_fields=["status", "error_message", "updated_at"])
        UploadBatchItem.objects.filter(
            material=locked,
            material__current_version_id=cur_ver.pk,
        ).update(status=MaterialVersion.Status.PENDING, error_message="")
        audit_fn(
            request,
            "material.processing.reextract",
            locked,
            details={
                "version": cur_ver.version_number,
                "version_id": cur_ver.pk,
                "force": True,
                "force_ocr": True,
            },
        )
        transaction.on_commit(lambda vid=cur_ver.pk, fn=enqueue_proc_fn: fn(vid, force=True, force_ocr=True))

    cur_ver.refresh_from_db(fields=["status", "extraction_meta", "updated_at"])
    extraction_meta = dict(cur_ver.extraction_meta) if isinstance(cur_ver.extraction_meta, dict) else {}
    return api_json_response(
        {
            "ok": True,
            "material_id": locked.pk,
            "version_id": cur_ver.pk,
            "version_number": cur_ver.version_number,
            "status": cur_ver.status,
            "queued": True,
            "force": True,
            "force_ocr": True,
            "extraction_meta": extraction_meta,
        },
        status=202,
    )


material_lock = agent_method_dispatch({"POST": ("write", _material_lock_view)})
material_lifecycle = agent_method_dispatch({"POST": ("write", _material_lifecycle_view)})
material_cross_group_move = agent_method_dispatch({"POST": ("write", _material_cross_group_move_view)})
material_extract_zip = agent_method_dispatch({"POST": ("write", _material_extract_zip_view)})
material_adopt_metadata = agent_method_dispatch({"POST": ("write", _material_adopt_metadata_view)})
material_convert_to_zip = agent_method_dispatch({"POST": ("write", _material_convert_to_zip_view)})
material_reextract = agent_method_dispatch({"POST": ("write", _material_reextract_view)})
materials_suggested_metadata_review = agent_method_dispatch(
    {"POST": ("write", _materials_suggested_metadata_review_view)}
)
materials_bulk_metadata = agent_method_dispatch({"POST": ("write", _materials_bulk_metadata_view)})
materials_bulk_lifecycle = agent_method_dispatch({"POST": ("write", _materials_bulk_lifecycle_view)})
material_review = agent_method_dispatch({"POST": ("write", _material_review_view)})
notification_mark_read = agent_method_dispatch({"POST": ("write", _notification_mark_read_view)})
notification_mark_all_read = agent_method_dispatch({"POST": ("write", _notification_mark_all_read_view)})
