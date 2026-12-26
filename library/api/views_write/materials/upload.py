import json
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from ....models import ArchiveGroup, Folder, Material, MaterialCategory, MaterialVersion, UploadBatch
from ....permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_edit_material,
    can_manage_material,
    can_modify_material_content,
    can_publish_to_group,
    can_write_folder,
    requires_public_upload_confirmation,
)
from ....services import uploads as uploads_service
from ....services.audit import audit_agent_api
from ....services.folders import (
    DEFAULT_INBOX_NAME,
    ancestors,
    folder_path,
    get_or_create_folder,
    resolve_upload_folder,
    upload_parts,
    visible_folders,
)
from ....services.metadata_schemas import normalize_extra_metadata
from ....services.uploads import (
    ChunkUploadError,
    ContentSecurityBlockedError,
    abort_chunked_upload,
    clean_upload_filename,
    complete_chunked_upload,
    create_material_with_initial_version,
    get_chunked_upload_status,
    init_chunked_upload,
    record_security_flag_audit,
    rollback_blob_cleanup,
    scan_upload_content_security,
    serialize_chunked_session_status,
    store_chunk,
)
from ....services.validation import parse_ascii_int, parse_safe_date, strip_nul
from ....views._helpers import _call_enqueue_processing
from ...auth import (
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
from ...serializers import (
    serialize_folder,
    serialize_material_detail_for_user,
    serialize_material_summary,
)
from .._common import (
    _MAX_BATCH_ITEMS,
    _MAX_FOLDER_DEPTH,
    _MAX_FOLDER_PATH_LEN,
    _SHA256_RE,
    _normalize_tags_input,
    _parse_int_list,
    _parse_int_value,
    _parse_multipart_int_list,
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


class _UploadTxRollback(Exception):
    def __init__(self, response):
        super().__init__("upload_tx_rollback")
        self.response = response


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
        max_batch = _mat_pkg_attr("_MAX_BATCH_ITEMS", _MAX_BATCH_ITEMS)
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
    accessible_qs = _mat_pkg_attr("accessible_materials", accessible_materials)(user, token=token)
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
            upload_parts_fn = _mat_pkg_attr("upload_parts", upload_parts)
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

    visible_folders_fn = _mat_pkg_attr("visible_folders", visible_folders)
    accessible_groups_fn = _mat_pkg_attr("accessible_groups", accessible_groups)
    accessible_collections_fn = _mat_pkg_attr("accessible_collections", accessible_collections)
    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_publish_to_group_fn = _mat_pkg_attr("can_publish_to_group", can_publish_to_group)
    can_write_folder_fn = _mat_pkg_attr("can_write_folder", can_write_folder)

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

    ancestors_fn = _mat_pkg_attr("ancestors", ancestors)
    base_ancestors = ancestors_fn(selected_folder) if selected_folder is not None else []
    base_depth = len(base_ancestors) if selected_folder is not None else 1
    base_path = "/".join(item.name for item in base_ancestors) if selected_folder is not None else DEFAULT_INBOX_NAME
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

    uploads_mod = _mat_pkg_attr("uploads_service", uploads_service)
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

    needs_public_confirm = _mat_pkg_attr("requires_public_upload_confirmation", requires_public_upload_confirmation)(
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

    get_or_create_folder_fn = _mat_pkg_attr("get_or_create_folder", get_or_create_folder)
    resolve_upload_folder_fn = _mat_pkg_attr("resolve_upload_folder", resolve_upload_folder)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _mat_pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
    rollback_cleanup_fn = _mat_pkg_attr("rollback_blob_cleanup", rollback_blob_cleanup)

    file_sec_flags = []
    for uploaded in files:
        clean_name_str = clean_upload_filename(uploaded.name)
        try:
            sec_flags = scan_upload_content_security(
                uploaded,
                filename=clean_name_str,
                content_type=getattr(uploaded, "content_type", "") or "application/octet-stream",
            )
        except ContentSecurityBlockedError as sec_exc:
            record_security_flag_audit(
                actor=user,
                flags=sec_exc.flags,
                filename=clean_name_str,
            )
            return api_error(
                "CONTENT_SECURITY_BLOCKED",
                sec_exc.detail_message,
                status=400,
                details={"filename": clean_name_str, "security_flags": sec_exc.flags},
            )
        file_sec_flags.append(sec_flags)

    created_materials = []
    try:
        with rollback_cleanup_fn(), transaction.atomic():
            locked_groups = list(
                ArchiveGroup.objects.select_for_update()
                .filter(pk__in=selected_group_ids, is_active=True)
                .order_by("pk")
            )
            if len(locked_groups) != len(selected_group_ids):
                raise _UploadTxRollback(
                    api_error("NOT_FOUND", "One or more target groups are unavailable.", status=404)
                )
            for grp in locked_groups:
                if not can_publish_to_group_fn(user, grp, token=token):
                    raise _UploadTxRollback(
                        api_error(
                            "PERMISSION_DENIED",
                            f"You do not have permission to create materials in group {grp.pk}.",
                            status=403,
                        )
                    )
            if (
                _mat_pkg_attr("requires_public_upload_confirmation", requires_public_upload_confirmation)(
                    accessible_groups_fn(user, token=token), locked_groups
                )
                and not confirm_public
            ):
                raise _UploadTxRollback(
                    api_error(
                        "VALIDATION_ERROR",
                        "Uploading into a public group exposes materials to all active users; set confirm_public=true.",
                        details={
                            "field": "confirm_public",
                            "reason": "public_exposure_confirmation_required",
                            "public_group_ids": [g.pk for g in locked_groups if g.is_public],
                        },
                    )
                )

            locked_folder = None
            if selected_folder is not None:
                locked_folder = (
                    Folder.objects.select_for_update(of=("self",))
                    .select_related("group")
                    .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                    .first()
                )
                if locked_folder is None or not locked_folder.group.is_active:
                    raise _UploadTxRollback(
                        api_error("NOT_FOUND", "Target folder was deleted or is unavailable.", status=404)
                    )
                if locked_folder.group_id != selected_folder.group_id:
                    raise _UploadTxRollback(
                        optimistic_lock_error(
                            None,
                            locked_folder.updated_at,
                            latest_snapshot=serialize_folder(locked_folder, display_path=folder_path(locked_folder)),
                            reason="target_folder_group_changed",
                        )
                    )
                if not can_publish_to_group_fn(user, locked_folder.group, token=token) or not can_write_folder_fn(
                    user, locked_folder, token=token
                ):
                    raise _UploadTxRollback(
                        api_error(
                            "PERMISSION_DENIED",
                            "You do not have permission to upload into this folder.",
                            status=403,
                        )
                    )
            else:
                primary = sorted(locked_groups, key=lambda g: (g.is_public, g.pk))[0]

            batch = UploadBatch.objects.create(
                created_by=user,
                title=f"Agent API 上传 {timezone.localtime():%Y-%m-%d %H:%M}",
            )
            flat_inbox_folder = None
            nested_inbox_folder = None
            for idx, uploaded in enumerate(files):
                clean_name_str = clean_upload_filename(uploaded.name)
                rel_parts = relative_paths[idx]
                try:
                    if selected_folder is not None:
                        target_folder = resolve_upload_folder_fn(locked_folder, rel_parts, user)
                    elif len(rel_parts) <= 1:
                        if flat_inbox_folder is None:
                            flat_inbox_folder, _ = get_or_create_folder_fn(
                                primary, None, DEFAULT_INBOX_NAME, user, allow_public_root_inbox=True
                            )
                        target_folder = flat_inbox_folder
                    else:
                        if nested_inbox_folder is None:
                            nested_inbox_folder, _ = get_or_create_folder_fn(
                                primary, None, DEFAULT_INBOX_NAME, user, allow_public_root_inbox=False
                            )
                        target_folder = resolve_upload_folder_fn(nested_inbox_folder, rel_parts, user)
                except PermissionDenied as exc:
                    raise _UploadTxRollback(
                        api_error(
                            "PERMISSION_DENIED",
                            str(exc) or "You do not have permission to create or write target folders.",
                            status=403,
                        )
                    ) from exc
                except ValidationError as exc:
                    raise _UploadTxRollback(
                        api_error(
                            "VALIDATION_ERROR",
                            "; ".join(exc.messages),
                            details={"field": "relative_paths", "index": idx},
                        )
                    ) from exc
                if target_folder is not None and not can_write_folder_fn(user, target_folder, token=token):
                    raise _UploadTxRollback(
                        api_error(
                            "PERMISSION_DENIED",
                            "You do not have permission to upload into this folder.",
                            status=403,
                        )
                    )
                item_title = (shared_title or Path(clean_name_str).stem or clean_name_str)[:255]
                material, version = create_material_with_initial_version(
                    user=user,
                    locked_groups=locked_groups,
                    target_folder=target_folder,
                    collections=list(selected_collections),
                    batch=batch,
                    title=item_title,
                    description=shared_description,
                    category=selected_category,
                    tags=shared_tags,
                    record_type=record_type,
                    document_date=shared_doc_date,
                    extra_metadata=dict(shared_extra_metadata),
                    uploaded_file=uploaded,
                    security_flags=file_sec_flags[idx],
                    change_note=cleaned_change_note,
                    version_label=cleaned_version_label,
                    publication_values=pub_values,
                    save_publication_fn=_call_api_save_publication,
                    create_version_fn=uploads_mod.create_version,
                )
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
    except _UploadTxRollback as tx_abort:
        return tx_abort.response

    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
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

    accessible_materials_fn = _mat_pkg_attr("accessible_materials", accessible_materials)
    can_manage_material_fn = _mat_pkg_attr("can_manage_material", can_manage_material)
    can_edit_material_fn = _mat_pkg_attr("can_edit_material", can_edit_material)
    can_modify_fn = _mat_pkg_attr("can_modify_material_content", can_modify_material_content)
    uploads_mod = _mat_pkg_attr("uploads_service", uploads_service)
    audit_fn = _mat_pkg_attr("audit_agent_api", audit_agent_api)
    enqueue_proc_fn = _mat_pkg_attr("_call_enqueue_processing", _call_enqueue_processing)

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
        else (
            can_edit_material_fn(user, preview, token=token)
            if can_edit_material_fn is not can_edit_material
            else can_modify_fn(user, preview, token=token)
        )
    )
    if not can_replace:
        return api_error("PERMISSION_DENIED", "You do not have permission to replace this material.", status=403)

    raw_expected = post_data.get("expected_updated_at")
    _, allowed_group_id_set, allowed_collection_id_set = _mat_pkg_attr("_user_access_sets", _user_access_sets)(
        user, token=token
    )
    rollback_cleanup_fn = _mat_pkg_attr("rollback_blob_cleanup", rollback_blob_cleanup)

    try:
        sec_flags = scan_upload_content_security(
            uploaded,
            filename=clean_upload_filename(uploaded.name),
            content_type=getattr(uploaded, "content_type", "") or "application/octet-stream",
        )
    except ContentSecurityBlockedError as sec_exc:
        record_security_flag_audit(
            actor=user,
            obj=preview,
            flags=sec_exc.flags,
            filename=clean_upload_filename(uploaded.name),
            material_id=preview.pk,
        )
        return api_error(
            "CONTENT_SECURITY_BLOCKED",
            sec_exc.detail_message,
            status=400,
            details={"security_flags": sec_exc.flags},
        )

    with rollback_cleanup_fn(), transaction.atomic():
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
            else (
                can_edit_material_fn(user, locked, token=token)
                if can_edit_material_fn is not can_edit_material
                else can_modify_fn(user, locked, token=token)
            )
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
        if isinstance(sec_flags, dict) and sec_flags.get("risk_level") == "warning":
            version.security_flags = dict(sec_flags)
            version.save(update_fields=["security_flags", "updated_at"])
            record_security_flag_audit(
                actor=user,
                obj=version,
                flags=sec_flags,
                filename=version.original_name,
                material_id=locked.pk,
                version_number=version.version_number,
            )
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


def _chunk_api_error(exc: ChunkUploadError):
    return api_error(exc.code, exc.message, status=exc.status, details=exc.details or None)


def _chunked_upload_init_view(request):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_filename = payload.get("filename")
    if not isinstance(raw_filename, str) or not raw_filename.strip():
        return api_error("VALIDATION_ERROR", "filename is required.", details={"field": "filename"})

    raw_total_size = payload.get("total_size")
    if isinstance(raw_total_size, bool) or not isinstance(raw_total_size, int) or raw_total_size < 0:
        return api_error(
            "VALIDATION_ERROR",
            "total_size must be a non-negative integer.",
            details={"field": "total_size"},
        )

    chunk_size = None
    if payload.get("chunk_size") is not None:
        chunk_size, err = _parse_int_value(payload.get("chunk_size"), field_name="chunk_size", min_value=1)
        if err is not None:
            return err

    expected_sha256 = payload.get("expected_sha256", "")
    if expected_sha256 is None:
        expected_sha256 = ""
    if not isinstance(expected_sha256, str):
        return api_error("VALIDATION_ERROR", "expected_sha256 must be a string.", details={"field": "expected_sha256"})

    target_material = None
    if payload.get("material_id") is not None:
        mat_id, err = _parse_int_value(payload.get("material_id"), field_name="material_id")
        if err is not None:
            return err
        target_material = Material.objects.filter(pk=mat_id, deleted_at__isnull=True).first()
        if target_material is None:
            return api_error("NOT_FOUND", "Material not found.", status=404)

    target_folder = None
    if payload.get("folder_id") is not None:
        fld_id, err = _parse_int_value(payload.get("folder_id"), field_name="folder_id")
        if err is not None:
            return err
        target_folder = Folder.objects.filter(pk=fld_id, deleted_at__isnull=True).first()
        if target_folder is None:
            return api_error("NOT_FOUND", "Target folder not found.", status=404)

    target_group = None
    if payload.get("group_id") is not None:
        grp_id, err = _parse_int_value(payload.get("group_id"), field_name="group_id")
        if err is not None:
            return err
        target_group = ArchiveGroup.objects.filter(pk=grp_id, is_active=True).first()
        if target_group is None:
            return api_error("NOT_FOUND", "Target group not found.", status=404)

    group_ids: list[int] | None = None
    if payload.get("group_ids") is not None:
        group_ids, err = _parse_int_list(payload.get("group_ids"), field_name="group_ids")
        if err is not None:
            return err

    raw_meta = payload.get("metadata")
    if raw_meta is not None and not isinstance(raw_meta, dict):
        return api_error("VALIDATION_ERROR", "metadata must be a JSON object.", details={"field": "metadata"})
    metadata = dict(raw_meta or {})
    for meta_key in (
        "title",
        "description",
        "tags",
        "record_type",
        "lifecycle_status",
        "category_id",
        "document_date",
        "extra_metadata",
        "change_note",
        "version_label",
        "relative_path",
        "content_type",
        "batch_id",
        "collection_ids",
        "publication",
        "expected_updated_at",
    ):
        if meta_key not in metadata and payload.get(meta_key) is not None:
            metadata[meta_key] = payload.get(meta_key)

    confirm_public, err = parse_bool_value(payload.get("confirm_public"), field_name="confirm_public", default=False)
    if err is not None:
        return err

    try:
        session = init_chunked_upload(
            user,
            filename=raw_filename,
            total_size=raw_total_size,
            group=target_group,
            group_ids=group_ids,
            folder=target_folder,
            material=target_material,
            chunk_size=chunk_size,
            expected_sha256=expected_sha256,
            metadata=metadata,
            token=token,
            confirm_public=confirm_public,
        )
    except ChunkUploadError as exc:
        return _chunk_api_error(exc)

    return api_json_response(serialize_chunked_session_status(session, is_api=True), status=201)


def _chunked_upload_part_view(request, upload_id, chunk_index):
    user = request.agent_user
    token = request.agent_token
    chunk_idx = parse_ascii_int(chunk_index, min_value=0)
    if chunk_idx is None:
        return api_error("VALIDATION_ERROR", "chunk_index must be a non-negative integer.")

    ctype = (request.content_type or "").split(";")[0].strip().lower()
    if ctype.startswith("multipart/"):
        post_data, files_data, err = parse_multipart_request(request)
        if err is not None:
            return err
        chunk_file = files_data.get("chunk") or files_data.get("file")
        if chunk_file is None:
            return api_error("VALIDATION_ERROR", "Chunk file field 'chunk' is required.", details={"field": "chunk"})
        chunk_data = chunk_file
        chunk_sha256 = strip_nul(
            request.META.get("HTTP_X_CHUNK_SHA256")
            or request.GET.get("chunk_sha256")
            or post_data.get("chunk_sha256")
            or ""
        ).strip()
    else:
        preloaded_body = getattr(request, "_body", None)
        chunk_data = preloaded_body if preloaded_body is not None else request
        chunk_sha256 = strip_nul(
            request.META.get("HTTP_X_CHUNK_SHA256") or request.GET.get("chunk_sha256") or ""
        ).strip()

    try:
        status_payload = store_chunk(
            user,
            upload_id,
            chunk_idx,
            chunk_data,
            chunk_sha256=chunk_sha256,
            token=token,
            is_api=True,
        )
    except ChunkUploadError as exc:
        return _chunk_api_error(exc)
    return api_json_response(status_payload, status=200)


def _chunked_upload_status_view(request, upload_id):
    try:
        status_payload = get_chunked_upload_status(
            request.agent_user,
            upload_id,
            token=request.agent_token,
            is_api=True,
        )
    except ChunkUploadError as exc:
        return _chunk_api_error(exc)
    return api_json_response(status_payload, status=200)


def _chunked_upload_complete_view(request, upload_id):
    user = request.agent_user
    token = request.agent_token
    if request.body:
        payload, err = parse_json_body(request, required=False)
        if err is not None:
            return err
    else:
        payload = {}

    expected_sha256 = payload.get("expected_sha256", "")
    if expected_sha256 is None:
        expected_sha256 = ""
    if not isinstance(expected_sha256, str):
        return api_error("VALIDATION_ERROR", "expected_sha256 must be a string.", details={"field": "expected_sha256"})

    allow_duplicate, err = parse_bool_value(payload.get("allow_duplicate"), field_name="allow_duplicate", default=False)
    if err is not None:
        return err
    confirm_public, err = parse_bool_value(payload.get("confirm_public"), field_name="confirm_public", default=False)
    if err is not None:
        return err

    duplicate_resolution = payload.get("duplicate_resolution", "")
    if duplicate_resolution is None:
        duplicate_resolution = ""
    if not isinstance(duplicate_resolution, str):
        return api_error(
            "VALIDATION_ERROR",
            "duplicate_resolution must be a string.",
            details={"field": "duplicate_resolution"},
        )

    duplicate_target_material_id = None
    if payload.get("duplicate_target_material_id") is not None:
        duplicate_target_material_id, err = _parse_int_value(
            payload.get("duplicate_target_material_id"),
            field_name="duplicate_target_material_id",
        )
        if err is not None:
            return err

    enqueue_proc_fn = _mat_pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
    try:
        result = complete_chunked_upload(
            user,
            upload_id,
            expected_sha256=expected_sha256,
            allow_duplicate=allow_duplicate,
            duplicate_resolution=duplicate_resolution,
            duplicate_target_material_id=duplicate_target_material_id,
            confirm_public=confirm_public,
            token=token,
            enqueue_processing_fn=enqueue_proc_fn,
            save_publication_fn=_call_api_save_publication,
            is_api=True,
        )
    except ChunkUploadError as exc:
        return _chunk_api_error(exc)

    response_payload = {k: v for k, v in result.items() if k not in {"material", "version", "session"}}
    return api_json_response(response_payload, status=200)


def _chunked_upload_abort_view(request, upload_id):
    try:
        status_payload = abort_chunked_upload(
            request.agent_user,
            upload_id,
            token=request.agent_token,
            is_api=True,
        )
    except ChunkUploadError as exc:
        return _chunk_api_error(exc)
    return api_json_response(status_payload, status=200)


chunked_upload_init = agent_method_dispatch({"POST": ("write", _chunked_upload_init_view)})
chunked_upload_part = agent_method_dispatch(
    {
        "PUT": ("write", _chunked_upload_part_view),
        "POST": ("write", _chunked_upload_part_view),
    }
)
chunked_upload_status = agent_method_dispatch({"GET": ("read", _chunked_upload_status_view)})
chunked_upload_complete = agent_method_dispatch({"POST": ("write", _chunked_upload_complete_view)})
chunked_upload_abort = agent_method_dispatch(
    {
        "POST": ("write", _chunked_upload_abort_view),
        "DELETE": ("write", _chunked_upload_abort_view),
    }
)
