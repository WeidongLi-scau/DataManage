import json
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from ...models import (
    ArchiveGroup,
    Folder,
    Material,
    MaterialCategory,
    MaterialVersion,
    UploadBatch,
    UploadBatchItem,
)
from ...permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_edit_material,
    can_manage_material,
    can_publish_to_group,
    can_write_folder,
    requires_public_exposure_confirmation,
    requires_public_upload_confirmation,
)
from ...services import uploads as uploads_service
from ...services.audit import audit_agent_api, build_audit_diff
from ...services.folders import (
    ancestors,
    folder_path,
    get_or_create_folder,
    resolve_upload_folder,
    upload_parts,
    visible_folders,
)
from ...services.material_ops import (
    BulkOrganizeConflictError,
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizePublicConfirmationError,
    BulkOrganizeValidationError,
    apply_material_star,
    can_retry_material_version,
    cross_group_move_material,
    normalize_version_notes,
    restore_material_version,
    restore_single_material,
    set_object_lock,
    soft_delete_material,
    transition_material_lifecycle,
)
from ...services.metadata_schemas import normalize_extra_metadata
from ...services.preview import extract_zip_to_folder
from ...services.uploads import clean_upload_filename, rollback_blob_cleanup
from ...services.validation import parse_safe_date
from ...views._helpers import _call_enqueue_index_materials, _call_enqueue_processing, _compat
from ...views.uploads import _ORIG_SAVE_PUBLICATION, _save_publication
from ..auth import (
    _contains_null_byte,
    agent_method_dispatch,
    api_error,
    api_json_response,
    matches_expected_updated_at,
    optimistic_lock_error,
    parse_bool_value,
    parse_json_body,
    parse_multipart_request,
)
from ..serializers import (
    iso_dt,
    serialize_folder,
    serialize_material_detail_for_user,
    serialize_material_summary,
    serialize_version,
)
from ._common import (
    _MAX_BATCH_ITEMS,
    _MAX_FOLDER_DEPTH,
    _MAX_FOLDER_PATH_LEN,
    _SHA256_RE,
    _UNSET,
    _normalize_tags_input,
    _parse_int_list,
    _parse_int_value,
    _parse_multipart_int_list,
    _parse_publication_dict,
    _pkg_attr,
    _user_access_sets,
)


def _parse_optional_version_notes(raw_change_note, raw_version_label):
    try:
        return normalize_version_notes(raw_change_note, raw_version_label), None
    except ValidationError as exc:
        err_dict = exc.message_dict if hasattr(exc, "message_dict") else {}
        field = next(iter(err_dict), "change_note")
        msg = "; ".join(exc.messages)
        return None, api_error("VALIDATION_ERROR", msg, details={"field": field, "errors": err_dict})


def _enrich_version_dict(ver_dict: dict | None, version_obj) -> dict | None:
    if ver_dict is not None and version_obj is not None:
        ver_dict["change_note"] = version_obj.change_note or ""
        ver_dict["version_label"] = version_obj.version_label or ""
    return ver_dict


def _enrich_detail_payload(detail_payload: dict, material) -> dict:
    notes_by_id = {
        vid: (note or "", label or "")
        for vid, note, label in material.versions.values_list("pk", "change_note", "version_label")
    }
    cur_ver = detail_payload.get("current_version")
    if isinstance(cur_ver, dict):
        note, label = notes_by_id.get(cur_ver.get("id"), ("", ""))
        cur_ver["change_note"] = note
        cur_ver["version_label"] = label
    for ver_dict in detail_payload.get("versions") or ():
        if isinstance(ver_dict, dict):
            note, label = notes_by_id.get(ver_dict.get("id"), ("", ""))
            ver_dict["change_note"] = note
            ver_dict["version_label"] = label
    detail_payload["has_file"] = detail_payload.get("current_version_id") is not None
    detail_payload["status"] = cur_ver.get("status", "none") if isinstance(cur_ver, dict) else "none"
    detail_payload["lifecycle_status"] = material.lifecycle_status
    detail_payload["is_locked"] = bool(material.is_locked)
    return detail_payload


def _materials_check_hash_view(request):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    has_hashes = "hashes" in payload
    has_single = "sha256" in payload
    if has_hashes == has_single:
        return api_error(
            "VALIDATION_ERROR",
            "Provide either 'hashes' (list) or 'sha256' (string).",
            details={"fields": ["hashes", "sha256"]},
        )

    if has_single:
        raw_hashes = [payload["sha256"]]
    else:
        raw_hashes = payload["hashes"]
        if not isinstance(raw_hashes, list) or not raw_hashes:
            return api_error(
                "VALIDATION_ERROR",
                "'hashes' must be a non-empty list of SHA-256 hex strings.",
                details={"field": "hashes"},
            )
        max_batch = _pkg_attr("_MAX_BATCH_ITEMS", _MAX_BATCH_ITEMS)
        if len(raw_hashes) > max_batch:
            return api_error(
                "VALIDATION_ERROR",
                f"Maximum {max_batch} hashes per request.",
                details={"field": "hashes", "max_items": max_batch},
            )

    normalized_hashes = []
    for idx, raw_h in enumerate(raw_hashes):
        if not isinstance(raw_h, str):
            return api_error(
                "VALIDATION_ERROR",
                "Each hash must be a 64-character hex string.",
                details={"field": "hashes", "index": idx},
            )
        cleaned = raw_h.strip().lower()
        if not _SHA256_RE.match(cleaned):
            return api_error(
                "VALIDATION_ERROR",
                f"Invalid SHA-256 hex digest at index {idx}.",
                details={"field": "hashes", "index": idx},
            )
        normalized_hashes.append(cleaned)

    unique_hashes = list(dict.fromkeys(normalized_hashes))
    accessible_qs = _pkg_attr("accessible_materials", accessible_materials)(user, token=token)
    matched_versions = (
        MaterialVersion.objects.filter(material__in=accessible_qs, sha256__in=unique_hashes)
        .select_related("material")
        .defer("extracted_text")
        .order_by("material_id", "-version_number", "-pk")
    )

    matches_by_hash: dict[str, list[dict]] = {h: [] for h in unique_hashes}
    seen_per_hash: dict[str, set[int]] = {h: set() for h in unique_hashes}
    for ver in matched_versions:
        if ver.material_id in seen_per_hash[ver.sha256]:
            continue
        seen_per_hash[ver.sha256].add(ver.material_id)
        matches_by_hash[ver.sha256].append(
            {
                "material_id": ver.material_id,
                "title": ver.material.title,
                "version_id": ver.pk,
                "version_number": ver.version_number,
                "is_current": ver.pk == ver.material.current_version_id,
            }
        )

    results = []
    for h in normalized_hashes:
        hits = matches_by_hash[h]
        results.append(
            {
                "sha256": h,
                "duplicate": bool(hits),
                "matches": hits,
            }
        )

    duplicate_count = sum(1 for item in results if item["duplicate"])
    return api_json_response(
        {
            "results": results,
            "has_duplicates": duplicate_count > 0,
            "duplicate_count": duplicate_count,
        }
    )


def _parse_upload_manifests(raw_manifests, *, field_name: str = "file_manifests"):
    if isinstance(raw_manifests, str):
        try:
            raw_manifests = json.loads(raw_manifests)
        except json.JSONDecodeError:
            return None, api_error(
                "VALIDATION_ERROR",
                f"Invalid JSON in {field_name}.",
                details={"field": field_name},
            )
    if not isinstance(raw_manifests, list) or not raw_manifests:
        return None, api_error(
            "VALIDATION_ERROR",
            f"'{field_name}' must be a non-empty list of file metadata objects.",
            details={"field": field_name},
        )
    if _contains_null_byte(raw_manifests):
        return None, api_error(
            "VALIDATION_ERROR",
            f"Field '{field_name}' must not contain null bytes.",
            details={"field": field_name, "reason": "null_byte"},
        )

    parsed: list[dict] = []
    for idx, entry in enumerate(raw_manifests):
        if not isinstance(entry, dict):
            return None, api_error(
                "VALIDATION_ERROR",
                f"Each entry in '{field_name}' must be an object.",
                details={"field": field_name, "index": idx},
            )
        raw_name = entry.get("filename")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return None, api_error(
                "VALIDATION_ERROR",
                f"Manifest entry at index {idx} requires a non-empty filename.",
                details={"field": field_name, "index": idx},
            )
        leaf_name = Path(raw_name.replace("\\", "/")).name.strip()
        if not leaf_name or leaf_name in (".", ".."):
            return None, api_error(
                "VALIDATION_ERROR",
                f"Manifest filename at index {idx} is invalid.",
                details={"field": field_name, "index": idx},
            )
        cleaned_name = clean_upload_filename(raw_name).strip()
        if not cleaned_name or cleaned_name in (".", ".."):
            return None, api_error(
                "VALIDATION_ERROR",
                f"Manifest filename at index {idx} is invalid.",
                details={"field": field_name, "index": idx},
            )
        raw_size = entry.get("size")
        if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0:
            return None, api_error(
                "VALIDATION_ERROR",
                f"Manifest size at index {idx} must be a non-negative integer.",
                details={"field": field_name, "index": idx},
            )
        raw_sha = entry.get("sha256", "")
        if raw_sha is None:
            raw_sha = ""
        if not isinstance(raw_sha, str):
            return None, api_error(
                "VALIDATION_ERROR",
                f"Manifest sha256 at index {idx} must be a string.",
                details={"field": field_name, "index": idx},
            )
        sha = raw_sha.strip().lower()
        if sha and not _SHA256_RE.match(sha):
            return None, api_error(
                "VALIDATION_ERROR",
                f"Manifest sha256 at index {idx} must be a 64-character hex digest.",
                details={"field": field_name, "index": idx},
            )
        parsed.append({"filename": cleaned_name, "size": raw_size, "sha256": sha})
    return parsed, None


def _materials_upload_view(request):
    user = request.agent_user
    token = request.agent_token
    content_type = (request.content_type or "").split(";")[0].strip().lower()
    is_json_body = content_type == "application/json"

    meta = {}
    if is_json_body:
        payload, err = parse_json_body(request, required=True)
        if err is not None:
            return err
        post_data = payload
        files = []
        dry_run, err = parse_bool_value(payload.get("dry_run"), field_name="dry_run", default=False)
        if err is not None:
            return err
        if not dry_run:
            return api_error(
                "VALIDATION_ERROR",
                "JSON upload is only supported with dry_run=true; use multipart/form-data to upload file bytes.",
                details={"field": "dry_run"},
            )
        if isinstance(payload.get("metadata"), dict):
            meta = payload["metadata"]
    else:
        post_data, files_data, err = parse_multipart_request(request)
        if err is not None:
            return err
        files = files_data.getlist("files") + files_data.getlist("file")
        raw_meta = post_data.get("metadata")
        if raw_meta:
            try:
                loaded_meta = json.loads(raw_meta)
            except json.JSONDecodeError:
                return api_error("VALIDATION_ERROR", "Invalid JSON in metadata field.", details={"field": "metadata"})
            if not isinstance(loaded_meta, dict):
                return api_error("VALIDATION_ERROR", "metadata must be a JSON object.", details={"field": "metadata"})
            if _contains_null_byte(loaded_meta):
                return api_error(
                    "VALIDATION_ERROR",
                    "Field 'metadata' must not contain null bytes.",
                    details={"field": "metadata", "reason": "null_byte"},
                )
            meta = loaded_meta

    def _get_param(key, default=None):
        if key in post_data:
            return post_data.get(key)
        return meta.get(key, default)

    if not is_json_body:
        dry_run, err = parse_bool_value(_get_param("dry_run"), field_name="dry_run", default=False)
        if err is not None:
            return err

    max_upload_files = max(1, int(getattr(settings, "MAX_UPLOAD_FILES", 500)))
    max_upload_size = int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024))
    max_batch_size = int(getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024))

    manifests = None
    if files:
        if len(files) > max_upload_files:
            return api_error(
                "PAYLOAD_TOO_LARGE",
                f"Too many files; maximum {max_upload_files} per upload.",
                status=413,
                details={"max_upload_files": max_upload_files, "received_files": len(files)},
            )
        oversized = [item.name for item in files if item.size > max_upload_size]
        if oversized:
            return api_error(
                "PAYLOAD_TOO_LARGE",
                f"File exceeds maximum single-file upload limit ({max_upload_size} bytes).",
                status=413,
                details={"max_upload_size": max_upload_size, "oversized_files": oversized[:10]},
            )
        total_size = sum(item.size for item in files)
        if total_size > max_batch_size:
            return api_error(
                "PAYLOAD_TOO_LARGE",
                f"Total batch upload size exceeds limit ({max_batch_size} bytes).",
                status=413,
                details={"max_batch_upload_size": max_batch_size, "total_size": total_size},
            )
    else:
        if not dry_run:
            return api_error(
                "VALIDATION_ERROR",
                "At least one file ('files' or 'file') is required.",
                details={"field": "files"},
            )
        manifest_field = "file_manifests"
        raw_manifests = _get_param("file_manifests")
        if raw_manifests is None and is_json_body and "files" in post_data:
            raw_manifests = post_data.get("files")
            manifest_field = "files"
        if raw_manifests in (None, ""):
            return api_error(
                "VALIDATION_ERROR",
                "dry_run metadata pre-flight requires 'file_manifests' (or 'files').",
                details={"field": manifest_field},
            )
        manifests, err = _parse_upload_manifests(raw_manifests, field_name=manifest_field)
        if err is not None:
            return err
        if len(manifests) > max_upload_files:
            return api_error(
                "PAYLOAD_TOO_LARGE",
                f"Too many files; maximum {max_upload_files} per upload.",
                status=413,
                details={"max_upload_files": max_upload_files, "received_files": len(manifests)},
            )
        oversized = [item["filename"] for item in manifests if item["size"] > max_upload_size]
        if oversized:
            return api_error(
                "PAYLOAD_TOO_LARGE",
                f"File exceeds maximum single-file upload limit ({max_upload_size} bytes).",
                status=413,
                details={"max_upload_size": max_upload_size, "oversized_files": oversized[:10]},
            )
        total_size = sum(item["size"] for item in manifests)
        if total_size > max_batch_size:
            return api_error(
                "PAYLOAD_TOO_LARGE",
                f"Total batch upload size exceeds limit ({max_batch_size} bytes).",
                status=413,
                details={"max_batch_upload_size": max_batch_size, "total_size": total_size},
            )

    item_count = len(files) if files else len(manifests)

    allow_dup_1, err = parse_bool_value(_get_param("allow_duplicate"), field_name="allow_duplicate", default=False)
    if err is not None:
        return err
    allow_dup_2, err = parse_bool_value(
        _get_param("allow_duplicate_hash"), field_name="allow_duplicate_hash", default=False
    )
    if err is not None:
        return err
    allow_duplicate = bool(allow_dup_1 or allow_dup_2)

    confirm_public, err = parse_bool_value(_get_param("confirm_public"), field_name="confirm_public", default=False)
    if err is not None:
        return err

    raw_rel_paths = post_data.get("relative_paths") if "relative_paths" in post_data else meta.get("relative_paths")
    relative_paths = [[] for _ in range(item_count)]
    if raw_rel_paths not in (None, ""):
        if isinstance(raw_rel_paths, str):
            try:
                parsed_paths = json.loads(raw_rel_paths)
            except json.JSONDecodeError:
                return api_error(
                    "VALIDATION_ERROR",
                    "Invalid JSON in relative_paths.",
                    details={"field": "relative_paths"},
                )
        else:
            parsed_paths = raw_rel_paths
        if (
            not isinstance(parsed_paths, list)
            or (parsed_paths and len(parsed_paths) != item_count)
            or any(not isinstance(p, str) for p in parsed_paths)
        ):
            return api_error(
                "VALIDATION_ERROR",
                "relative_paths must be a list of strings matching the number of uploaded files.",
                details={"field": "relative_paths"},
            )
        if _contains_null_byte(parsed_paths):
            return api_error(
                "VALIDATION_ERROR",
                "Field 'relative_paths' must not contain null bytes.",
                details={"field": "relative_paths", "reason": "null_byte"},
            )
        try:
            upload_parts_fn = _pkg_attr("upload_parts", upload_parts)
            relative_paths = (
                [upload_parts_fn(p) for p in parsed_paths] if parsed_paths else [[] for _ in range(item_count)]
            )
            expected_names = (
                [clean_upload_filename(uploaded.name) for uploaded in files]
                if files
                else [item["filename"] for item in manifests]
            )
            for parts, expected_name in zip(relative_paths, expected_names, strict=True):
                if parts and parts[-1] != expected_name:
                    raise ValidationError("relative_paths filename mismatch.")
        except ValidationError as exc:
            return api_error(
                "VALIDATION_ERROR",
                "; ".join(exc.messages),
                details={"field": "relative_paths"},
            )

    visible_folders_fn = _pkg_attr("visible_folders", visible_folders)
    accessible_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    accessible_collections_fn = _pkg_attr("accessible_collections", accessible_collections)
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    can_publish_to_group_fn = _pkg_attr("can_publish_to_group", can_publish_to_group)
    can_write_folder_fn = _pkg_attr("can_write_folder", can_write_folder)

    raw_folder_id = _get_param("folder_id")
    selected_folder = None
    if raw_folder_id not in (None, ""):
        folder_pk, err = _parse_int_value(raw_folder_id, field_name="folder_id")
        if err is not None:
            return err
        selected_folder = visible_folders_fn(user, token=token).filter(pk=folder_pk).first()
        if selected_folder is None:
            return api_error("NOT_FOUND", "Target folder not found.", status=404)
        if not can_publish_to_group_fn(user, selected_folder.group, token=token) or not can_write_folder_fn(
            user, selected_folder, token=token
        ):
            return api_error(
                "PERMISSION_DENIED",
                "You do not have permission to upload into this folder.",
                status=403,
            )

    if not is_json_body and "group_ids" in post_data:
        parsed_group_ids, err = _parse_multipart_int_list(post_data, "group_ids")
    elif "group_ids" in post_data:
        parsed_group_ids, err = _parse_int_list(post_data.get("group_ids"), field_name="group_ids")
    elif "group_ids" in meta:
        parsed_group_ids, err = _parse_int_list(meta.get("group_ids"), field_name="group_ids")
    else:
        parsed_group_ids, err = [], None
    if err is not None:
        return err

    if selected_folder is not None:
        if parsed_group_ids and set(parsed_group_ids) != {selected_folder.group_id}:
            return api_error(
                "VALIDATION_ERROR",
                "group_ids must match the selected folder's project group.",
                details={"field": "group_ids", "folder_group_id": selected_folder.group_id},
            )
        selected_groups = [selected_folder.group]
    else:
        if parsed_group_ids:
            groups_by_id = {g.pk: g for g in accessible_groups_fn(user, token=token).filter(pk__in=parsed_group_ids)}
            if len(groups_by_id) != len(parsed_group_ids):
                return api_error("NOT_FOUND", "One or more target groups not found.", status=404)
            selected_groups = [groups_by_id[pk] for pk in parsed_group_ids]
            for grp in selected_groups:
                if not can_publish_to_group_fn(user, grp, token=token):
                    return api_error(
                        "PERMISSION_DENIED",
                        f"You do not have permission to create materials in group {grp.pk}.",
                        status=403,
                    )
        else:
            private_creatable = [
                g
                for g in accessible_groups_fn(user, token=token).filter(is_public=False).order_by("pk")
                if can_publish_to_group_fn(user, g, token=token)
            ]
            if len(private_creatable) == 1:
                selected_groups = [private_creatable[0]]
            else:
                return api_error(
                    "VALIDATION_ERROR",
                    "group_ids is required when folder_id is omitted.",
                    details={"field": "group_ids"},
                )

    selected_group_ids = sorted(g.pk for g in selected_groups)
    selected_group_id_set = set(selected_group_ids)

    if not is_json_body and "collection_ids" in post_data:
        parsed_col_ids, err = _parse_multipart_int_list(post_data, "collection_ids")
    elif "collection_ids" in post_data:
        parsed_col_ids, err = _parse_int_list(post_data.get("collection_ids"), field_name="collection_ids")
    elif "collection_ids" in meta:
        parsed_col_ids, err = _parse_int_list(meta.get("collection_ids"), field_name="collection_ids")
    else:
        parsed_col_ids, err = [], None
    if err is not None:
        return err

    selected_collections = []
    if parsed_col_ids:
        cols_by_id = {
            c.pk: c
            for c in accessible_collections_fn(user, token=token)
            .filter(pk__in=parsed_col_ids)
            .prefetch_related("groups")
        }
        if len(cols_by_id) != len(parsed_col_ids):
            return api_error("NOT_FOUND", "One or more collections not found.", status=404)
        selected_collections = [cols_by_id[pk] for pk in parsed_col_ids]
        for col in selected_collections:
            col_groups = list(col.groups.all())
            if col_groups and not any(g.pk in selected_group_id_set for g in col_groups):
                return api_error(
                    "VALIDATION_ERROR",
                    f"Collection {col.pk} does not belong to any selected project group.",
                    details={"field": "collection_ids", "collection_id": col.pk},
                )

    raw_cat_id = _get_param("category_id")
    selected_category = None
    if raw_cat_id not in (None, ""):
        cat_pk, err = _parse_int_value(raw_cat_id, field_name="category_id")
        if err is not None:
            return err
        selected_category = MaterialCategory.objects.filter(pk=cat_pk, is_active=True).first()
        if selected_category is None:
            return api_error(
                "VALIDATION_ERROR",
                "Category does not exist or is inactive.",
                details={"field": "category_id"},
            )

    record_type = str(_get_param("record_type", Material.RecordType.MATERIAL) or Material.RecordType.MATERIAL).strip()
    if record_type not in Material.RecordType.values:
        return api_error(
            "VALIDATION_ERROR",
            f"Invalid record_type: {record_type}.",
            details={"field": "record_type", "allowed": list(Material.RecordType.values)},
        )

    raw_title = _get_param("title", "")
    if raw_title is None:
        raw_title = ""
    if not isinstance(raw_title, str):
        return api_error("VALIDATION_ERROR", "title must be a string.", details={"field": "title"})
    shared_title = raw_title.strip()
    if len(shared_title) > 255:
        return api_error("VALIDATION_ERROR", "title exceeds 255 characters.", details={"field": "title"})

    raw_desc = _get_param("description", "")
    if raw_desc is None:
        raw_desc = ""
    if not isinstance(raw_desc, str):
        return api_error("VALIDATION_ERROR", "description must be a string.", details={"field": "description"})
    shared_description = raw_desc.strip()

    raw_tags = post_data.get("tags") if "tags" in post_data else meta.get("tags", "")
    shared_tags, err = _normalize_tags_input(raw_tags, field_name="tags")
    if err is not None:
        return err

    notes_pair, err = _parse_optional_version_notes(
        _get_param("change_note", ""),
        _get_param("version_label", ""),
    )
    if err is not None:
        return err
    cleaned_change_note, cleaned_version_label = notes_pair

    raw_doc_date = _get_param("document_date")
    shared_doc_date = None
    if raw_doc_date not in (None, ""):
        if not isinstance(raw_doc_date, str):
            return api_error(
                "VALIDATION_ERROR", "document_date must be YYYY-MM-DD.", details={"field": "document_date"}
            )
        shared_doc_date = parse_safe_date(raw_doc_date)
        if shared_doc_date is None:
            return api_error(
                "VALIDATION_ERROR", "document_date must be YYYY-MM-DD.", details={"field": "document_date"}
            )

    raw_extra = post_data.get("extra_metadata") if "extra_metadata" in post_data else meta.get("extra_metadata")
    shared_extra_metadata = {}
    if raw_extra not in (None, ""):
        if isinstance(raw_extra, str):
            try:
                raw_extra = json.loads(raw_extra)
            except json.JSONDecodeError:
                return api_error(
                    "VALIDATION_ERROR",
                    "Invalid JSON in extra_metadata.",
                    details={"field": "extra_metadata"},
                )
        shared_extra_metadata, extra_errs = normalize_extra_metadata(raw_extra, strict=True)
        if extra_errs:
            return api_error(
                "VALIDATION_ERROR",
                "Invalid extra_metadata.",
                details={"field": "extra_metadata", "errors": extra_errs},
            )

    pub_values = None
    if record_type == Material.RecordType.PUBLICATION:
        raw_pub = {}
        if isinstance(meta.get("publication"), dict):
            raw_pub.update(meta["publication"])
        if "publication" in post_data:
            top_pub = post_data.get("publication")
            if isinstance(top_pub, str) and not is_json_body:
                try:
                    top_pub = json.loads(top_pub)
                except json.JSONDecodeError:
                    return api_error(
                        "VALIDATION_ERROR",
                        "Invalid JSON in publication.",
                        details={"field": "publication"},
                    )
            if top_pub is not None:
                if not isinstance(top_pub, dict):
                    return api_error(
                        "VALIDATION_ERROR",
                        "publication must be a JSON object.",
                        details={"field": "publication"},
                    )
                raw_pub.update(top_pub)
        for pub_key in (
            "bibtex_raw",
            "authors",
            "author_role",
            "corresponding_authors",
            "publication_date",
            "publication_year",
            "publication_month",
            "journal_id",
            "journal_name",
            "volume",
            "issue",
            "pages",
            "doi",
            "url",
        ):
            if pub_key in post_data:
                raw_pub[pub_key] = post_data.get(pub_key)
            elif pub_key in meta and pub_key not in raw_pub:
                raw_pub[pub_key] = meta[pub_key]
        pub_values, err = _parse_publication_dict(raw_pub)
        if err is not None:
            return err

    ancestors_fn = _pkg_attr("ancestors", ancestors)
    base_ancestors = ancestors_fn(selected_folder) if selected_folder is not None else []
    base_depth = len(base_ancestors) if selected_folder is not None else 1
    base_path = "/".join(item.name for item in base_ancestors) if selected_folder is not None else "待整理资料"
    for idx, parts in enumerate(relative_paths):
        sub_folders = parts[:-1]
        sub_levels = len(sub_folders)
        if base_depth + sub_levels > _MAX_FOLDER_DEPTH:
            return api_error(
                "VALIDATION_ERROR",
                f"Folder nesting depth exceeds maximum {_MAX_FOLDER_DEPTH} levels.",
                details={"field": "relative_paths", "index": idx, "max_depth": _MAX_FOLDER_DEPTH},
            )
        if sub_folders:
            sub_path = "/".join(sub_folders)
            combined_path_len = (len(base_path) + 1 + len(sub_path)) if base_path else len(sub_path)
            if combined_path_len > _MAX_FOLDER_PATH_LEN:
                return api_error(
                    "VALIDATION_ERROR",
                    f"Folder path length exceeds maximum {_MAX_FOLDER_PATH_LEN} characters.",
                    details={
                        "field": "relative_paths",
                        "index": idx,
                        "max_path_length": _MAX_FOLDER_PATH_LEN,
                        "path_length": combined_path_len,
                    },
                )

    uploads_mod = _pkg_attr("uploads_service", uploads_service)
    if files:
        file_entries = [
            (clean_upload_filename(uploaded.name), uploaded.size, uploads_mod.checksum(uploaded)) for uploaded in files
        ]
    else:
        file_entries = [(item["filename"], item["size"], item["sha256"]) for item in manifests]

    lookup_hashes = {sha256 for _, _, sha256 in file_entries if sha256}
    accessible_qs = accessible_materials_fn(user, token=token)
    matches_by_hash: dict[str, list[dict]] = {}
    if lookup_hashes:
        existing_versions = (
            MaterialVersion.objects.filter(material__in=accessible_qs, sha256__in=lookup_hashes)
            .select_related("material")
            .defer("extracted_text")
            .order_by("material_id", "-version_number", "-pk")
        )
        seen_mat_by_hash: dict[str, set[int]] = {}
        for ver in existing_versions:
            seen_set = seen_mat_by_hash.setdefault(ver.sha256, set())
            if ver.material_id in seen_set:
                continue
            seen_set.add(ver.material_id)
            matches_by_hash.setdefault(ver.sha256, []).append(
                {
                    "material_id": ver.material_id,
                    "title": ver.material.title,
                    "version_id": ver.pk,
                    "version_number": ver.version_number,
                }
            )

    duplicate_entries = []
    preview_items = []
    for idx, (clean_name_str, item_size, sha256) in enumerate(file_entries):
        hits = matches_by_hash.get(sha256, []) if sha256 else []
        if hits:
            duplicate_entries.append({"index": idx, "filename": clean_name_str, "sha256": sha256, "matches": hits})
        preview_items.append(
            {
                "index": idx,
                "filename": clean_name_str,
                "size": item_size,
                "sha256": sha256,
                "duplicate": bool(hits),
                "matching_materials": hits,
            }
        )

    needs_public_confirm = _pkg_attr("requires_public_upload_confirmation", requires_public_upload_confirmation)(
        accessible_groups_fn(user, token=token), selected_groups
    )
    if dry_run:
        return api_json_response(
            {
                "dry_run": True,
                "would_create_count": item_count,
                "target_group_ids": selected_group_ids,
                "target_folder_id": selected_folder.pk if selected_folder else None,
                "has_duplicates": bool(duplicate_entries),
                "public_exposure_confirmation_required": needs_public_confirm,
                "files": preview_items,
            }
        )

    if needs_public_confirm and not confirm_public:
        return api_error(
            "VALIDATION_ERROR",
            "Uploading into a public group exposes materials to all active users; set confirm_public=true.",
            details={
                "field": "confirm_public",
                "reason": "public_exposure_confirmation_required",
                "public_group_ids": [g.pk for g in selected_groups if g.is_public],
            },
        )

    if duplicate_entries and not allow_duplicate:
        return api_error(
            "HASH_DUPLICATE",
            "One or more uploaded files duplicate existing accessible materials; pass allow_duplicate=true to upload anyway.",
            status=409,
            details={"duplicates": duplicate_entries},
        )

    get_or_create_folder_fn = _pkg_attr("get_or_create_folder", get_or_create_folder)
    resolve_upload_folder_fn = _pkg_attr("resolve_upload_folder", resolve_upload_folder)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
    save_pub_fn = _pkg_attr("_save_publication", _save_publication)
    orig_save_pub_fn = _pkg_attr("_ORIG_SAVE_PUBLICATION", _ORIG_SAVE_PUBLICATION)

    created_materials = []
    with rollback_blob_cleanup(), transaction.atomic():
        locked_groups = list(
            ArchiveGroup.objects.select_for_update().filter(pk__in=selected_group_ids, is_active=True).order_by("pk")
        )
        if len(locked_groups) != len(selected_group_ids):
            return api_error("NOT_FOUND", "One or more target groups are unavailable.", status=404)
        for grp in locked_groups:
            if not can_publish_to_group_fn(user, grp, token=token):
                return api_error(
                    "PERMISSION_DENIED",
                    f"You do not have permission to create materials in group {grp.pk}.",
                    status=403,
                )
        if (
            _pkg_attr("requires_public_upload_confirmation", requires_public_upload_confirmation)(
                accessible_groups_fn(user, token=token), locked_groups
            )
            and not confirm_public
        ):
            return api_error(
                "VALIDATION_ERROR",
                "Uploading into a public group exposes materials to all active users; set confirm_public=true.",
                details={
                    "field": "confirm_public",
                    "reason": "public_exposure_confirmation_required",
                    "public_group_ids": [g.pk for g in locked_groups if g.is_public],
                },
            )

        if selected_folder is not None:
            locked_folder = (
                Folder.objects.select_for_update(of=("self",))
                .select_related("group")
                .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                .first()
            )
            if locked_folder is None or not locked_folder.group.is_active:
                return api_error("NOT_FOUND", "Target folder was deleted or is unavailable.", status=404)
            if locked_folder.group_id != selected_folder.group_id:
                return optimistic_lock_error(
                    None,
                    locked_folder.updated_at,
                    latest_snapshot=serialize_folder(locked_folder, display_path=folder_path(locked_folder)),
                    reason="target_folder_group_changed",
                )
            if not can_publish_to_group_fn(user, locked_folder.group, token=token):
                return api_error(
                    "PERMISSION_DENIED",
                    "You do not have permission to upload into this folder.",
                    status=403,
                )
        else:
            primary = sorted(locked_groups, key=lambda g: (g.is_public, g.pk))[0]
            locked_folder, _ = get_or_create_folder_fn(primary, None, "待整理资料", user)

        batch = UploadBatch.objects.create(
            created_by=user,
            title=f"Agent API 上传 {timezone.localtime():%Y-%m-%d %H:%M}",
        )
        for idx, uploaded in enumerate(files):
            clean_name_str = clean_upload_filename(uploaded.name)
            target_folder = resolve_upload_folder_fn(locked_folder, relative_paths[idx], user)
            item_title = (shared_title or Path(clean_name_str).stem or clean_name_str)[:255]
            material = Material.objects.create(
                title=item_title,
                description=shared_description,
                category=selected_category,
                tags=shared_tags,
                record_type=record_type,
                document_date=shared_doc_date if record_type != Material.RecordType.PUBLICATION else None,
                extra_metadata=dict(shared_extra_metadata),
                uploaded_by=user,
                upload_batch=batch,
                folder=target_folder,
            )
            material.groups.set(locked_groups)
            if selected_collections:
                material.collections.set(selected_collections)
            version = uploads_mod.create_version(
                material=material,
                uploaded_file=uploaded,
                user=user,
                version_number=1,
            )
            if cleaned_change_note or cleaned_version_label:
                version.change_note = cleaned_change_note
                version.version_label = cleaned_version_label
                version.save(update_fields=["change_note", "version_label"])
            material.current_version = version
            material.save(update_fields=["current_version", "updated_at"])
            if record_type == Material.RecordType.PUBLICATION and pub_values is not None:
                _compat("_save_publication", save_pub_fn, orig_save_pub_fn, "library.views", "library.views.uploads")(
                    material, pub_values
                )
            UploadBatchItem.objects.create(batch=batch, material=material, original_name=version.original_name)
            upload_audit_details = {
                "file_name": clean_name_str,
                "size": uploaded.size,
                "sha256": version.sha256,
                "batch": batch.pk,
            }
            if cleaned_change_note:
                upload_audit_details["change_note"] = cleaned_change_note
            if cleaned_version_label:
                upload_audit_details["version_label"] = cleaned_version_label
            audit_fn(
                request,
                "material.upload",
                material,
                details=upload_audit_details,
            )
            transaction.on_commit(lambda version_id=version.pk, fn=enqueue_proc_fn: fn(version_id))
            created_materials.append(material)

    _, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    refreshed = list(
        Material.objects.filter(pk__in=[m.pk for m in created_materials])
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
    )
    by_pk = {m.pk: m for m in refreshed}
    serialized = []
    for m in created_materials:
        mat_obj = by_pk[m.pk]
        entry = serialize_material_summary(
            mat_obj,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            extra_fields={
                "has_file": mat_obj.current_version_id is not None,
                "status": mat_obj.current_version.status if mat_obj.current_version_id else "none",
            },
        )
        _enrich_version_dict(entry.get("current_version"), mat_obj.current_version)
        serialized.append(entry)
    return api_json_response(
        {
            "dry_run": False,
            "batch_id": batch.pk,
            "created_count": len(serialized),
            "items": serialized,
        },
        status=201,
    )


def _material_replace_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    post_data, files_data, err = parse_multipart_request(request)
    if err is not None:
        return err
    uploaded = files_data.get("file")
    if uploaded is None:
        return api_error("VALIDATION_ERROR", "Uploaded 'file' is required.", details={"field": "file"})

    max_upload_size = int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024))
    if uploaded.size > max_upload_size:
        return api_error(
            "PAYLOAD_TOO_LARGE",
            f"File exceeds maximum upload size ({max_upload_size} bytes).",
            status=413,
            details={"max_upload_size": max_upload_size, "file_size": uploaded.size},
        )

    notes_pair, err = _parse_optional_version_notes(
        post_data.get("change_note", ""),
        post_data.get("version_label", ""),
    )
    if err is not None:
        return err
    cleaned_change_note, cleaned_version_label = notes_pair

    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    can_edit_material_fn = _pkg_attr("can_edit_material", can_edit_material)
    uploads_mod = _pkg_attr("uploads_service", uploads_service)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

    preview = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group")
        .prefetch_related("groups")
        .filter(pk=material_id)
        .first()
    )
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    can_replace = (
        can_manage_material_fn(user, preview, token=token)
        if can_manage_material_fn is not can_manage_material
        else can_edit_material_fn(user, preview, token=token)
    )
    if not can_replace:
        return api_error("PERMISSION_DENIED", "You do not have permission to replace this material.", status=403)

    raw_expected = post_data.get("expected_updated_at")
    _, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )

    with rollback_blob_cleanup(), transaction.atomic():
        if preview.folder_id:
            Folder.objects.select_for_update().filter(pk=preview.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group")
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
        can_replace_locked = (
            can_manage_material_fn(user, locked, token=token)
            if can_manage_material_fn is not can_manage_material
            else can_edit_material_fn(user, locked, token=token)
        )
        if not can_replace_locked:
            return api_error("PERMISSION_DENIED", "You do not have permission to replace this material.", status=403)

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

        next_version = (
            locked.versions.order_by("-version_number").values_list("version_number", flat=True).first() or 0
        ) + 1
        version = uploads_mod.create_version(
            material=locked,
            uploaded_file=uploaded,
            user=user,
            version_number=next_version,
        )
        if cleaned_change_note or cleaned_version_label:
            version.change_note = cleaned_change_note
            version.version_label = cleaned_version_label
            version.save(update_fields=["change_note", "version_label"])
        locked.current_version = version
        locked.save(update_fields=["current_version", "updated_at"])
        replace_audit_details = {"version": version.version_number, "version_id": version.pk, "sha256": version.sha256}
        if cleaned_change_note:
            replace_audit_details["change_note"] = cleaned_change_note
        if cleaned_version_label:
            replace_audit_details["version_label"] = cleaned_version_label
        audit_fn(
            request,
            "material.replace",
            locked,
            details=replace_audit_details,
        )
        transaction.on_commit(lambda version_id=version.pk, fn=enqueue_proc_fn: fn(version_id))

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


def _material_update_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    accessible_groups_fn = _pkg_attr("accessible_groups", accessible_groups)
    accessible_collections_fn = _pkg_attr("accessible_collections", accessible_collections)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    can_edit_material_fn = _pkg_attr("can_edit_material", can_edit_material)
    can_publish_to_group_fn = _pkg_attr("can_publish_to_group", can_publish_to_group)

    preview = (
        accessible_materials_fn(user, token=token)
        .select_related("folder", "folder__group", "publication")
        .prefetch_related("groups", "collections")
        .filter(pk=material_id)
        .first()
    )
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    can_edit_preview = (
        can_manage_material_fn(user, preview, token=token)
        if can_manage_material_fn is not can_manage_material
        else can_edit_material_fn(user, preview, token=token)
    )
    if not can_edit_preview:
        return api_error("PERMISSION_DENIED", "You do not have permission to update this material.", status=403)

    is_admin, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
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
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    diff_fn = _pkg_attr("build_audit_diff", build_audit_diff)
    enqueue_index_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    pub_expose_fn = _pkg_attr("requires_public_exposure_confirmation", requires_public_exposure_confirmation)
    save_pub_fn = _pkg_attr("_save_publication", _save_publication)
    orig_save_pub_fn = _pkg_attr("_ORIG_SAVE_PUBLICATION", _ORIG_SAVE_PUBLICATION)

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
        can_edit_locked = (
            can_manage_material_fn(user, locked, token=token)
            if can_manage_material_fn is not can_manage_material
            else can_edit_material_fn(user, locked, token=token)
        )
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
            _compat(
                "_save_publication",
                save_pub_fn,
                orig_save_pub_fn,
                "library.views",
                "library.views.uploads",
                "library.api.views_write",
            )(locked, pub_values)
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
    material = _pkg_attr("accessible_materials", accessible_materials)(user, token=token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    desired, err = parse_bool_value(payload.get("starred"), field_name="starred", default=True)
    if err is not None:
        return err

    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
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
    material = _pkg_attr("accessible_materials", accessible_materials)(user, token=token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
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
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

    preview = accessible_materials_fn(user, token=token).select_related("folder").filter(pk=material_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_manage_material_fn(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to delete this material.", status=403)

    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    _, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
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
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_index_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)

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

    _, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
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

    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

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
    _, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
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
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _pkg_attr("can_manage_material", can_manage_material)
    audit_fn = _pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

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


def _material_lock_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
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

    _pkg_attr("audit_agent_api", audit_agent_api)(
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
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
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
    _, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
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
            enqueue_index_fn=_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials),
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

    _pkg_attr("audit_agent_api", audit_agent_api)(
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
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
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
        _pkg_attr("accessible_groups", accessible_groups)(user, token=token).filter(pk=target_group_id).first()
    )
    if target_group is None:
        return api_error("NOT_FOUND", "Target project group not found.", status=404)

    target_folder = None
    if payload.get("target_folder_id") is not None:
        target_folder_id, err = _parse_int_value(payload.get("target_folder_id"), field_name="target_folder_id")
        if err is not None:
            return err
        target_folder = (
            _pkg_attr("visible_folders", visible_folders)(user, token=token)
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
    _, allowed_group_id_set, allowed_collection_id_set = _pkg_attr("_user_access_sets", _user_access_sets)(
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
            enqueue_index_fn=_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials),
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
    _pkg_attr("audit_agent_api", audit_agent_api)(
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
    accessible_materials_fn = _pkg_attr("accessible_materials", accessible_materials)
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

    accessible_grp_qs = _pkg_attr("accessible_groups", accessible_groups)(user, token=token)
    visible_folders_fn = _pkg_attr("visible_folders", visible_folders)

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

    try:
        result = extract_zip_to_folder(
            user,
            version.original_file,
            group=group,
            target_folder=target_folder,
            tags=tags_str,
            category=selected_category,
            record_type=record_type,
            lifecycle_status=lifecycle_status,
            title_prefix=title_prefix.strip(),
            token=token,
            enqueue_index_fn=_pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials),
        )
    except PermissionDenied as exc:
        return api_error("PERMISSION_DENIED", str(exc) or "Permission denied.", status=403)
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), status=400)

    created_materials = result["created_materials"]
    created_folders = result["created_folders"]
    _pkg_attr("audit_agent_api", audit_agent_api)(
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


material_lock = agent_method_dispatch({"POST": ("write", _material_lock_view)})
material_lifecycle = agent_method_dispatch({"POST": ("write", _material_lifecycle_view)})
material_cross_group_move = agent_method_dispatch({"POST": ("write", _material_cross_group_move_view)})
material_extract_zip = agent_method_dispatch({"POST": ("write", _material_extract_zip_view)})
