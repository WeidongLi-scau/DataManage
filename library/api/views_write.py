import json
from pathlib import Path
import re
from urllib.parse import urlencode
import uuid

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from ..models import (
    ArchiveGroup,
    Folder,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialRelation,
    MaterialVersion,
    PublicationMetadata,
    SavedFilter,
    StarredMaterial,
    UploadBatch,
    UploadBatchItem,
)
from ..permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
    managed_group_id_set,
    requires_public_exposure_confirmation,
    requires_public_upload_confirmation,
)
from ..services import uploads as uploads_service
from ..services.audit import audit_agent_api, build_audit_diff
from ..services.bibliography import (
    annotate_bib_duplicates,
    build_publication_duplicate_maps,
    decode_bib_bytes,
    match_active_journal,
    parse_bibtex_batch,
)
from ..services.folders import (
    ancestors,
    can_create,
    can_manage_folder,
    clean_name,
    create_folder,
    descendants,
    folder_path,
    get_or_create_folder,
    resolve_upload_folder,
    upload_parts,
    visible_folders,
)
from ..services.metadata_schemas import normalize_extra_metadata
from ..services.uploads import clean_upload_filename, rollback_blob_cleanup
from ..services.validation import MAX_DB_INT32, parse_ascii_int, parse_safe_date
from ..templatetags.library_extras import split_tags
from ..views._helpers import _call_enqueue_index_versions, _call_enqueue_processing, _compat, _version_token
from ..views.uploads import _ORIG_SAVE_PUBLICATION, _save_publication
from ..views.workspace import sanitize_filter_query
from .auth import (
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
from .serializers import (
    iso_dt,
    serialize_annotation,
    serialize_folder,
    serialize_material_detail_for_user,
    serialize_material_summary,
    serialize_relation,
    serialize_saved_filter,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_BATCH_ITEMS = 200
_MAX_FOLDER_DEPTH = 20
_MAX_FOLDER_PATH_LEN = 2048
_MAX_ANNOTATION_LEN = 5000
_MAX_BIB_BYTES = 2 * 1024 * 1024
_UNSET = object()


def _user_access_sets(user, *, token=None):
    is_unrestricted = bool((user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped))
    if is_unrestricted:
        return True, None, None
    allowed_group_ids = list(accessible_groups(user, token=token).values_list("pk", flat=True))
    allowed_group_id_set = set(allowed_group_ids)
    allowed_collection_id_set = set(
        accessible_collections(user, allowed_group_ids=allowed_group_ids, token=token).values_list("pk", flat=True)
    )
    return False, allowed_group_id_set, allowed_collection_id_set


def _parse_int_value(raw_val, *, field_name: str, min_value: int = 1, max_value: int = MAX_DB_INT32):
    if isinstance(raw_val, bool):
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid integer for {field_name}.",
            details={"field": field_name},
        )
    parsed = parse_ascii_int(raw_val, min_value=min_value, max_value=max_value)
    if parsed is None:
        return None, api_error(
            "VALIDATION_ERROR",
            f"Invalid integer for {field_name}.",
            details={"field": field_name, "min": min_value, "max": max_value},
        )
    return parsed, None


def _parse_int_list(raw_val, *, field_name: str, min_value: int = 1, max_value: int = MAX_DB_INT32):
    if raw_val is None:
        return [], None
    if not isinstance(raw_val, list):
        return None, api_error(
            "VALIDATION_ERROR",
            f"{field_name} must be a list of integers.",
            details={"field": field_name},
        )
    result = []
    seen = set()
    for item in raw_val:
        parsed, err = _parse_int_value(item, field_name=field_name, min_value=min_value, max_value=max_value)
        if err is not None:
            return None, err
        if parsed not in seen:
            seen.add(parsed)
            result.append(parsed)
    return result, None


def _parse_multipart_int_list(post_data, key: str):
    raw_list = post_data.getlist(key)
    if not raw_list:
        return [], None
    tokens = []
    for raw in raw_list:
        stripped = (raw or "").strip()
        if not stripped:
            continue
        if stripped.startswith("["):
            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError:
                return None, api_error(
                    "VALIDATION_ERROR",
                    f"Invalid JSON list for {key}.",
                    details={"field": key},
                )
            if not isinstance(loaded, list):
                return None, api_error(
                    "VALIDATION_ERROR",
                    f"{key} must be a list of integers.",
                    details={"field": key},
                )
            tokens.extend(loaded)
        else:
            for part in stripped.split(","):
                part_s = part.strip()
                if part_s:
                    tokens.append(part_s)
    return _parse_int_list(tokens, field_name=key)


def _normalize_tags_input(raw_val, *, field_name: str = "tags"):
    if raw_val is None:
        return "", None
    if isinstance(raw_val, list):
        if any(not isinstance(item, str) for item in raw_val):
            return None, api_error(
                "VALIDATION_ERROR",
                f"{field_name} items must be strings.",
                details={"field": field_name},
            )
        items = split_tags(",".join(raw_val))
    elif isinstance(raw_val, str):
        items = split_tags(raw_val)
    else:
        return None, api_error(
            "VALIDATION_ERROR",
            f"{field_name} must be a string or list of strings.",
            details={"field": field_name},
        )
    joined = ", ".join(items)
    if len(joined) > 500:
        return None, api_error(
            "VALIDATION_ERROR",
            f"{field_name} exceeds maximum length of 500 characters.",
            details={"field": field_name, "max_length": 500},
        )
    return joined, None


def _merge_tags(existing_raw: str, *, add_raw=None, remove_raw=None, set_raw=None):
    if set_raw is not None:
        return _normalize_tags_input(set_raw, field_name="set_tags")
    current = split_tags(existing_raw or "")
    current_map = {t.casefold(): t for t in current}
    order = [t.casefold() for t in current]
    if remove_raw is not None:
        rem_norm, err = _normalize_tags_input(remove_raw, field_name="remove_tags")
        if err is not None:
            return None, err
        rem_keys = {t.casefold() for t in split_tags(rem_norm)}
        order = [k for k in order if k not in rem_keys]
        for k in rem_keys:
            current_map.pop(k, None)
    if add_raw is not None:
        add_norm, err = _normalize_tags_input(add_raw, field_name="add_tags")
        if err is not None:
            return None, err
        for tag in split_tags(add_norm):
            key = tag.casefold()
            if key not in current_map:
                current_map[key] = tag
                order.append(key)
    joined = ", ".join(current_map[k] for k in order)
    if len(joined) > 500:
        return None, api_error(
            "VALIDATION_ERROR",
            "Resulting tags exceed maximum length of 500 characters.",
            details={"field": "tags", "max_length": 500},
        )
    return joined, None


def _folder_depth_and_path(parent_folder, name: str) -> tuple[int, str]:
    if parent_folder is None:
        return 1, name
    chain = ancestors(parent_folder)
    names = [item.name for item in chain] + [name]
    return len(names), "/".join(names)


def _subtree_max_depth_and_path(folder, new_parent, new_name: str, *, deletion_batch=None) -> tuple[int, int]:
    base_depth, base_path = _folder_depth_and_path(new_parent, new_name)
    children_map: dict[int, list[tuple[int, str]]] = {}
    qs = Folder.objects.filter(group_id=folder.group_id)
    if deletion_batch is not None:
        qs = qs.filter(deletion_batch=deletion_batch, deleted_at__isnull=False)
    else:
        qs = qs.filter(deleted_at__isnull=True)
    for pk, parent_id, child_name in qs.values_list("pk", "parent_id", "name"):
        if parent_id is not None:
            children_map.setdefault(parent_id, []).append((pk, child_name))

    max_depth = base_depth
    max_path_len = len(base_path)
    stack = [(folder.pk, base_depth, len(base_path))]
    seen = {folder.pk}
    while stack:
        curr_pk, curr_depth, curr_len = stack.pop()
        for child_pk, child_name in children_map.get(curr_pk, []):
            if child_pk in seen:
                continue
            seen.add(child_pk)
            next_depth = curr_depth + 1
            next_len = curr_len + 1 + len(child_name)
            max_depth = max(max_depth, next_depth)
            max_path_len = max(max_path_len, next_len)
            stack.append((child_pk, next_depth, next_len))
    return max_depth, max_path_len


def _parse_publication_dict(raw_pub: dict, *, existing_pub: PublicationMetadata | None = None):
    if not isinstance(raw_pub, dict):
        return None, api_error(
            "VALIDATION_ERROR",
            "publication must be an object.",
            details={"field": "publication"},
        )
    url_validator = forms.URLField(required=False, max_length=500, assume_scheme="https")
    values = {
        "bibtex_raw": existing_pub.bibtex_raw if existing_pub else "",
        "authors": existing_pub.authors if existing_pub else "",
        "author_role": existing_pub.author_role if existing_pub else "",
        "corresponding_authors": existing_pub.corresponding_authors if existing_pub else "",
        "publication_date": existing_pub.publication_date if existing_pub else None,
        "publication_year": existing_pub.publication_year if existing_pub else None,
        "publication_month": existing_pub.publication_month if existing_pub else None,
        "journal": existing_pub.journal if existing_pub else None,
        "journal_name": existing_pub.journal_name if existing_pub else "",
        "volume": existing_pub.volume if existing_pub else "",
        "issue": existing_pub.issue if existing_pub else "",
        "pages": existing_pub.pages if existing_pub else "",
        "doi": existing_pub.doi if existing_pub else "",
        "url": existing_pub.url if existing_pub else "",
    }
    str_limits = {
        "bibtex_raw": None,
        "authors": None,
        "corresponding_authors": 500,
        "journal_name": 255,
        "volume": 80,
        "issue": 80,
        "pages": 120,
        "doi": 255,
    }
    for key, max_len in str_limits.items():
        if key in raw_pub:
            val = raw_pub[key]
            if val is None:
                values[key] = ""
            elif not isinstance(val, str):
                return None, api_error(
                    "VALIDATION_ERROR",
                    f"publication.{key} must be a string.",
                    details={"field": f"publication.{key}"},
                )
            else:
                cleaned = val.strip()
                if max_len is not None and len(cleaned) > max_len:
                    return None, api_error(
                        "VALIDATION_ERROR",
                        f"publication.{key} exceeds {max_len} characters.",
                        details={"field": f"publication.{key}", "max_length": max_len},
                    )
                values[key] = cleaned

    if "author_role" in raw_pub:
        raw_role = raw_pub["author_role"]
        if raw_role in (None, ""):
            values["author_role"] = ""
        elif not isinstance(raw_role, str) or raw_role.strip() not in set(PublicationMetadata.AuthorRole.values):
            return None, api_error(
                "VALIDATION_ERROR",
                "Invalid publication.author_role value.",
                details={
                    "field": "publication.author_role",
                    "allowed_values": ["", *PublicationMetadata.AuthorRole.values],
                },
            )
        else:
            values["author_role"] = raw_role.strip()

    if "journal_id" in raw_pub:
        jid = raw_pub["journal_id"]
        if jid is None or jid == "":
            values["journal"] = None
            if "journal_name" not in raw_pub:
                values["journal_name"] = ""
        else:
            parsed_jid, err = _parse_int_value(jid, field_name="publication.journal_id")
            if err is not None:
                return None, err
            journal = Journal.objects.filter(pk=parsed_jid, is_active=True).first()
            if journal is None:
                return None, api_error(
                    "VALIDATION_ERROR",
                    "Selected journal does not exist or is inactive.",
                    details={"field": "publication.journal_id"},
                )
            values["journal"] = journal
            if "journal_name" not in raw_pub or not values["journal_name"]:
                values["journal_name"] = journal.name
    elif "journal_name" in raw_pub:
        values["journal"] = None

    if "publication_date" in raw_pub:
        raw_d = raw_pub["publication_date"]
        if raw_d in (None, ""):
            values["publication_date"] = None
        elif not isinstance(raw_d, str):
            return None, api_error(
                "VALIDATION_ERROR",
                "publication.publication_date must be YYYY-MM-DD.",
                details={"field": "publication.publication_date"},
            )
        else:
            parsed_d = parse_safe_date(raw_d)
            if parsed_d is None:
                return None, api_error(
                    "VALIDATION_ERROR",
                    "publication.publication_date must be YYYY-MM-DD.",
                    details={"field": "publication.publication_date"},
                )
            values["publication_date"] = parsed_d

    if "publication_year" in raw_pub:
        raw_y = raw_pub["publication_year"]
        if raw_y in (None, ""):
            values["publication_year"] = None
        else:
            parsed_y, err = _parse_int_value(
                raw_y, field_name="publication.publication_year", min_value=1500, max_value=2200
            )
            if err is not None:
                return None, err
            values["publication_year"] = parsed_y

    if "publication_month" in raw_pub:
        raw_m = raw_pub["publication_month"]
        if raw_m in (None, ""):
            values["publication_month"] = None
        else:
            parsed_m, err = _parse_int_value(
                raw_m, field_name="publication.publication_month", min_value=1, max_value=12
            )
            if err is not None:
                return None, err
            values["publication_month"] = parsed_m

    if "url" in raw_pub:
        raw_u = raw_pub["url"]
        if raw_u in (None, ""):
            values["url"] = ""
        elif not isinstance(raw_u, str):
            return None, api_error(
                "VALIDATION_ERROR",
                "publication.url must be a string.",
                details={"field": "publication.url"},
            )
        else:
            try:
                values["url"] = url_validator.clean(raw_u.strip())
            except forms.ValidationError:
                return None, api_error(
                    "VALIDATION_ERROR",
                    "Invalid publication URL.",
                    details={"field": "publication.url"},
                )
    return values, None


# ---------------------------------------------------------------------------
# Upload, Hash Check & Optimistic-Lock Material Writes
# ---------------------------------------------------------------------------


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
        if len(raw_hashes) > _MAX_BATCH_ITEMS:
            return api_error(
                "VALIDATION_ERROR",
                f"Maximum {_MAX_BATCH_ITEMS} hashes per request.",
                details={"field": "hashes", "max_items": _MAX_BATCH_ITEMS},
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
    accessible_qs = accessible_materials(user, token=token)
    matched_versions = (
        MaterialVersion.objects.filter(material__in=accessible_qs, sha256__in=unique_hashes)
        .select_related("material")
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


def _materials_upload_view(request):
    user = request.agent_user
    token = request.agent_token
    post_data, files_data, err = parse_multipart_request(request)
    if err is not None:
        return err
    files = files_data.getlist("files") + files_data.getlist("file")
    if not files:
        return api_error(
            "VALIDATION_ERROR",
            "At least one file ('files' or 'file') is required.",
            details={"field": "files"},
        )

    max_upload_files = max(1, int(getattr(settings, "MAX_UPLOAD_FILES", 500)))
    if len(files) > max_upload_files:
        return api_error(
            "PAYLOAD_TOO_LARGE",
            f"Too many files; maximum {max_upload_files} per upload.",
            status=413,
            details={"max_upload_files": max_upload_files, "received_files": len(files)},
        )

    max_upload_size = int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024))
    oversized = [item.name for item in files if item.size > max_upload_size]
    if oversized:
        return api_error(
            "PAYLOAD_TOO_LARGE",
            f"File exceeds maximum single-file upload limit ({max_upload_size} bytes).",
            status=413,
            details={"max_upload_size": max_upload_size, "oversized_files": oversized[:10]},
        )

    max_batch_size = int(getattr(settings, "MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024))
    total_size = sum(item.size for item in files)
    if total_size > max_batch_size:
        return api_error(
            "PAYLOAD_TOO_LARGE",
            f"Total batch upload size exceeds limit ({max_batch_size} bytes).",
            status=413,
            details={"max_batch_upload_size": max_batch_size, "total_size": total_size},
        )

    meta = {}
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

    dry_run, err = parse_bool_value(_get_param("dry_run"), field_name="dry_run", default=False)
    if err is not None:
        return err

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
    relative_paths = [[] for _ in files]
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
            or (parsed_paths and len(parsed_paths) != len(files))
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
            relative_paths = [upload_parts(p) for p in parsed_paths] if parsed_paths else [[] for _ in files]
            for parts, uploaded in zip(relative_paths, files, strict=True):
                if parts and parts[-1] != clean_upload_filename(uploaded.name):
                    raise ValidationError("relative_paths filename mismatch.")
        except ValidationError as exc:
            return api_error(
                "VALIDATION_ERROR",
                "; ".join(exc.messages),
                details={"field": "relative_paths"},
            )

    raw_folder_id = _get_param("folder_id")
    selected_folder = None
    if raw_folder_id not in (None, ""):
        folder_pk, err = _parse_int_value(raw_folder_id, field_name="folder_id")
        if err is not None:
            return err
        selected_folder = visible_folders(user, token=token).filter(pk=folder_pk).first()
        if selected_folder is None:
            return api_error("NOT_FOUND", "Target folder not found.", status=404)
        if not can_create(user, selected_folder.group, token=token):
            return api_error(
                "PERMISSION_DENIED",
                "You do not have permission to upload into this folder.",
                status=403,
            )

    if "group_ids" in post_data:
        parsed_group_ids, err = _parse_multipart_int_list(post_data, "group_ids")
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
            groups_by_id = {g.pk: g for g in accessible_groups(user, token=token).filter(pk__in=parsed_group_ids)}
            if len(groups_by_id) != len(parsed_group_ids):
                return api_error("NOT_FOUND", "One or more target groups not found.", status=404)
            selected_groups = [groups_by_id[pk] for pk in parsed_group_ids]
            for grp in selected_groups:
                if not can_create(user, grp, token=token):
                    return api_error(
                        "PERMISSION_DENIED",
                        f"You do not have permission to create materials in group {grp.pk}.",
                        status=403,
                    )
        else:
            private_creatable = [
                g
                for g in accessible_groups(user, token=token).filter(is_public=False).order_by("pk")
                if can_create(user, g, token=token)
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

    if "collection_ids" in post_data:
        parsed_col_ids, err = _parse_multipart_int_list(post_data, "collection_ids")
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
            for c in accessible_collections(user, token=token).filter(pk__in=parsed_col_ids).prefetch_related("groups")
        }
        if len(cols_by_id) != len(parsed_col_ids):
            return api_error("NOT_FOUND", "One or more collections not found.", status=404)
        selected_collections = [cols_by_id[pk] for pk in parsed_col_ids]
        for col in selected_collections:
            if not any(g.pk in selected_group_id_set for g in col.groups.all()):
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

    base_ancestors = ancestors(selected_folder) if selected_folder is not None else []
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

    file_hashes = [uploads_service.checksum(uploaded) for uploaded in files]
    accessible_qs = accessible_materials(user, token=token)
    existing_versions = (
        MaterialVersion.objects.filter(material__in=accessible_qs, sha256__in=set(file_hashes))
        .select_related("material")
        .order_by("material_id", "-version_number", "-pk")
    )
    matches_by_hash: dict[str, list[dict]] = {}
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
    for idx, (uploaded, sha256) in enumerate(zip(files, file_hashes, strict=True)):
        clean_name_str = clean_upload_filename(uploaded.name)
        hits = matches_by_hash.get(sha256, [])
        if hits:
            duplicate_entries.append({"index": idx, "filename": clean_name_str, "sha256": sha256, "matches": hits})
        preview_items.append(
            {
                "index": idx,
                "filename": clean_name_str,
                "size": uploaded.size,
                "sha256": sha256,
                "duplicate": bool(hits),
                "matching_materials": hits,
            }
        )

    needs_public_confirm = requires_public_upload_confirmation(accessible_groups(user, token=token), selected_groups)
    if dry_run:
        return api_json_response(
            {
                "dry_run": True,
                "would_create_count": len(files),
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

    created_materials = []
    with rollback_blob_cleanup(), transaction.atomic():
        locked_groups = list(
            ArchiveGroup.objects.select_for_update().filter(pk__in=selected_group_ids, is_active=True).order_by("pk")
        )
        if len(locked_groups) != len(selected_group_ids):
            return api_error("NOT_FOUND", "One or more target groups are unavailable.", status=404)

        if selected_folder is not None:
            locked_folder = (
                Folder.objects.select_for_update().filter(pk=selected_folder.pk, deleted_at__isnull=True).first()
            )
            if locked_folder is None:
                return api_error("NOT_FOUND", "Target folder was deleted or is unavailable.", status=404)
            if locked_folder.group_id != selected_folder.group_id:
                return optimistic_lock_error(
                    None,
                    locked_folder.updated_at,
                    latest_snapshot=serialize_folder(locked_folder, display_path=folder_path(locked_folder)),
                    reason="target_folder_group_changed",
                )
        else:
            primary = sorted(locked_groups, key=lambda g: (g.is_public, g.pk))[0]
            locked_folder, _ = get_or_create_folder(primary, None, "待整理资料", user)

        batch = UploadBatch.objects.create(
            created_by=user,
            title=f"Agent API 上传 {timezone.localtime():%Y-%m-%d %H:%M}",
        )
        for idx, uploaded in enumerate(files):
            clean_name_str = clean_upload_filename(uploaded.name)
            target_folder = resolve_upload_folder(locked_folder, relative_paths[idx], user)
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
            version = uploads_service.create_version(
                material=material,
                uploaded_file=uploaded,
                user=user,
                version_number=1,
            )
            material.current_version = version
            material.save(update_fields=["current_version", "updated_at"])
            if record_type == Material.RecordType.PUBLICATION and pub_values is not None:
                _compat("_save_publication", _save_publication, _ORIG_SAVE_PUBLICATION, "library.views")(
                    material, pub_values
                )
            UploadBatchItem.objects.create(batch=batch, material=material, original_name=version.original_name)
            audit_agent_api(
                request,
                "material.upload",
                material,
                details={
                    "file_name": clean_name_str,
                    "size": uploaded.size,
                    "sha256": version.sha256,
                    "batch": batch.pk,
                },
            )
            transaction.on_commit(lambda version_id=version.pk: _call_enqueue_processing(version_id))
            created_materials.append(material)

    _, allowed_group_id_set, allowed_collection_id_set = _user_access_sets(user, token=token)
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
        .prefetch_related("groups", "collections")
    )
    by_pk = {m.pk: m for m in refreshed}
    serialized = [
        serialize_material_summary(
            by_pk[m.pk],
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
        )
        for m in created_materials
    ]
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

    preview = accessible_materials(user, token=token).select_related("folder").filter(pk=material_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_manage_material(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to replace this material.", status=403)

    raw_expected = post_data.get("expected_updated_at")
    _, allowed_group_id_set, allowed_collection_id_set = _user_access_sets(user, token=token)

    with rollback_blob_cleanup(), transaction.atomic():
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
            or not accessible_materials(user, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if not can_manage_material(user, locked, token=token):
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
        version = uploads_service.create_version(
            material=locked,
            uploaded_file=uploaded,
            user=user,
            version_number=next_version,
        )
        locked.current_version = version
        locked.save(update_fields=["current_version", "updated_at"])
        audit_agent_api(
            request,
            "material.replace",
            locked,
            details={"version": version.version_number, "version_id": version.pk, "sha256": version.sha256},
        )
        transaction.on_commit(lambda version_id=version.pk: _call_enqueue_processing(version_id))

    return api_json_response(
        serialize_material_detail_for_user(
            locked,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        )
    )


def _material_update_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    preview = (
        accessible_materials(user, token=token)
        .select_related("folder", "publication")
        .prefetch_related("groups", "collections")
        .filter(pk=material_id)
        .first()
    )
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_manage_material(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to update this material.", status=403)

    is_admin, allowed_group_id_set, allowed_collection_id_set = _user_access_sets(user, token=token)
    allowed_groups_qs = (
        ArchiveGroup.objects.filter(is_active=True) if is_admin else accessible_groups(user, token=token)
    )
    allowed_collections_qs = accessible_collections(user, token=token).filter(groups__in=allowed_groups_qs).distinct()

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
                if gid not in preview_group_ids and not can_create(user, grp, token=token):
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
            .select_related("folder", "publication")
            .prefetch_related("groups", "collections")
            .filter(pk=material_id, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(user, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if not can_manage_material(user, locked, token=token):
            return api_error("PERMISSION_DENIED", "You do not have permission to update this material.", status=403)
        if requested_group_ids is not None and not is_admin:
            existing_group_ids = set(locked.groups.values_list("pk", flat=True))
            for grp in allowed_groups_qs.filter(pk__in=requested_group_ids):
                if grp.pk not in existing_group_ids and not can_create(user, grp, token=token):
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
            if not col.groups.filter(pk__in=selected_group_id_set).exists():
                return api_error(
                    "VALIDATION_ERROR",
                    f"Collection {col.pk} does not belong to any selected group.",
                    details={"field": "collection_ids", "collection_id": col.pk},
                )
        if requires_public_exposure_confirmation(existing_groups, selected_groups) and not confirm_public:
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
                _save_publication,
                _ORIG_SAVE_PUBLICATION,
                "library.views",
                "library.views.uploads",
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
        audit_agent_api(
            request,
            "material.update",
            locked,
            details={"fields": sorted(changed_names), **build_audit_diff(before_snapshot, after_snapshot)},
        )
        if locked.current_version_id:
            transaction.on_commit(lambda vid=locked.current_version_id: _call_enqueue_index_versions([vid]))

    return api_json_response(
        serialize_material_detail_for_user(
            locked,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        )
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
    if len(raw_items) > _MAX_BATCH_ITEMS:
        return api_error(
            "VALIDATION_ERROR",
            f"Maximum {_MAX_BATCH_ITEMS} items per batch-organize request.",
            details={"field": "items", "max_items": _MAX_BATCH_ITEMS},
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

    is_admin, allowed_group_id_set, allowed_collection_id_set = _user_access_sets(user, token=token)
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
        target_folder = visible_folders(user, token=token).filter(pk=target_folder_pk).first()
        if target_folder is None:
            return api_error("NOT_FOUND", "Target folder not found.", status=404)
        if not is_admin and not can_create(user, target_folder.group, token=token):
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
        ArchiveGroup.objects.filter(is_active=True) if is_admin else accessible_groups(user, token=token)
    )
    allowed_collections_qs = accessible_collections(user, token=token).filter(groups__in=allowed_groups_qs).distinct()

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
        op_cols_by_id = {
            c.pk: c for c in allowed_collections_qs.filter(pk__in=all_op_col_ids).prefetch_related("groups")
        }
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
                or not accessible_groups(user, token=token).filter(pk=locked_target.group_id).exists()
            ):
                return api_error("NOT_FOUND", "Target folder not found.", status=404)
            if locked_target.group_id != target_folder.group_id:
                return optimistic_lock_error(
                    None,
                    locked_target.updated_at,
                    latest_snapshot=serialize_folder(locked_target, display_path=folder_path(locked_target)),
                    reason="target_folder_group_changed",
                )
            if not is_admin and not can_create(user, locked_target.group, token=token):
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
            .prefetch_related("groups", "collections")
            .filter(pk__in=item_pks, deleted_at__isnull=True)
            .order_by("pk")
        )
        visible_ids = set(accessible_materials(user, token=token).filter(pk__in=item_pks).values_list("pk", flat=True))
        if (
            len(locked_items) != len(item_pks)
            or len(visible_ids) != len(item_pks)
            or any(item.folder_id and item.folder.deleted_at is not None for item in locked_items)
        ):
            return api_error("NOT_FOUND", "One or more materials not found.", status=404)

        managed_ids = managed_group_id_set(user, token=token)
        for item in locked_items:
            if not can_manage_material(user, item, managed_group_ids=managed_ids, token=token):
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
                        "current_version_token": _version_token(item.updated_at),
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
                        if pk not in existing_group_ids and not can_create(user, op_groups_by_id[pk], token=token):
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
                        if pk not in existing_group_ids and not can_create(user, op_groups_by_id[pk], token=token):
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
                if not col.groups.filter(pk__in=final_group_id_set).exists():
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
                    "exposes_public": requires_public_exposure_confirmation(list(item.groups.all()), final_group_list),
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
            audit_agent_api(
                request,
                "material.batch_organize",
                item,
                details={
                    "folder_id": item.folder_id,
                    "category_id": item.category_id,
                    "group_ids": sorted(g.pk for g in plan["final_groups"]),
                    "collection_ids": sorted(c.pk for c in plan["final_cols"]),
                    **build_audit_diff(plan["before"], plan["after"]),
                },
            )
            if item.current_version_id:
                version_ids.append(item.current_version_id)
            updated_items.append(item)

        if version_ids:
            transaction.on_commit(lambda ids=version_ids: _call_enqueue_index_versions(ids))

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


# ---------------------------------------------------------------------------
# Folder Writes & Soft-Delete / Restore
# ---------------------------------------------------------------------------


def _project_folders_create_view(request, group_id: int):
    user = request.agent_user
    token = request.agent_token
    group = accessible_groups(user, token=token).filter(pk=group_id).first()
    if group is None:
        return api_error("NOT_FOUND", "Project group not found.", status=404)
    if not can_create(user, group, token=token):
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
        cleaned_name = clean_name(raw_name)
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

    parent = None
    raw_parent_id = payload.get("parent_id")
    if raw_parent_id is not None:
        parent_pk, err = _parse_int_value(raw_parent_id, field_name="parent_id")
        if err is not None:
            return err
        parent = visible_folders(user, token=token).filter(pk=parent_pk, group=group).first()
        if parent is None:
            return api_error("NOT_FOUND", "Parent folder not found in this project group.", status=404)

    depth, rel_path = _folder_depth_and_path(parent, cleaned_name)
    if depth > _MAX_FOLDER_DEPTH or len(rel_path) > _MAX_FOLDER_PATH_LEN:
        return api_error(
            "VALIDATION_ERROR",
            f"Folder depth (max {_MAX_FOLDER_DEPTH}) or path length (max {_MAX_FOLDER_PATH_LEN}) exceeded.",
            details={"depth": depth, "path_length": len(rel_path)},
        )

    try:
        new_folder = create_folder(group, parent, cleaned_name, user, cleaned_desc)
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "name"})

    audit_agent_api(
        request, "folder.create", new_folder, details={"group_id": group.pk, "parent_id": new_folder.parent_id}
    )
    return api_json_response(
        serialize_folder(new_folder, display_path=folder_path(new_folder), material_count=0),
        status=201,
    )


def _folder_update_view(request, folder_id: int):
    user = request.agent_user
    token = request.agent_token
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    preview = visible_folders(user, token=token).filter(pk=folder_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Folder not found.", status=404)
    if not can_manage_folder(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to manage this folder.", status=403)

    is_admin = bool(user.is_staff or user.is_superuser)
    has_parent_change = "parent_id" in payload
    target_parent_preview = None
    if has_parent_change and payload["parent_id"] is not None:
        parent_pk, err = _parse_int_value(payload["parent_id"], field_name="parent_id")
        if err is not None:
            return err
        target_parent_preview = visible_folders(user, token=token).filter(pk=parent_pk).first()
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
            raw_name = clean_name(raw_name)
        except ValidationError as exc:
            return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "name"})

    raw_expected = payload.get("expected_updated_at")
    with transaction.atomic():
        group_ids_to_lock = sorted(
            {preview.group_id} | ({target_parent_preview.group_id} if target_parent_preview else set())
        )
        list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))

        affected_ids = descendants(preview)
        lock_folder_ids = sorted(affected_ids | ({target_parent_preview.pk} if target_parent_preview else set()))
        locked_folders = {
            f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=lock_folder_ids).order_by("pk")
        }
        folder = locked_folders.get(preview.pk)
        if (
            folder is None
            or folder.deleted_at is not None
            or not accessible_groups(user, token=token).filter(pk=folder.group_id).exists()
        ):
            return api_error("NOT_FOUND", "Folder not found.", status=404)
        if not can_manage_folder(user, folder, token=token):
            return api_error("PERMISSION_DENIED", "You do not have permission to manage this folder.", status=403)
        if folder.group_id != preview.group_id:
            return optimistic_lock_error(
                raw_expected,
                folder.updated_at,
                latest_snapshot=serialize_folder(folder, display_path=folder_path(folder)),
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
            latest = serialize_folder(folder, display_path=folder_path(folder))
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
                    or not accessible_groups(user, token=token).filter(pk=new_parent.group_id).exists()
                ):
                    return api_error("NOT_FOUND", "Target parent folder not found.", status=404)
                if new_parent.group_id != target_parent_preview.group_id:
                    return optimistic_lock_error(
                        raw_expected,
                        folder.updated_at,
                        latest_snapshot=serialize_folder(folder, display_path=folder_path(folder)),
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
        managed_ids = managed_group_id_set(user, token=token)
        if moved and any(
            not can_manage_material(user, item, managed_group_ids=managed_ids, token=token) for item in locked_records
        ):
            return api_error(
                "PERMISSION_DENIED",
                "Subtree contains materials you do not have permission to move.",
                status=403,
            )

        target_group = new_parent.group if new_parent else folder.group
        cross_group = target_group.pk != folder.group_id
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
                pk__in=descendants(folder, include_deleted=True), deleted_at__isnull=False
            ).exists():
                return api_error(
                    "VALIDATION_ERROR",
                    "Restore deleted subfolders before moving this folder across projects.",
                    details={"reason": "deleted_subfolders_present"},
                )

        max_depth, max_path_len = _subtree_max_depth_and_path(folder, new_parent, new_name)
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
        audit_agent_api(
            request,
            "folder.move" if moved else "folder.rename",
            folder,
            details={
                "group_id": folder.group_id,
                "parent_id": folder.parent_id,
                "cross_project": bool(cross_group),
                **build_audit_diff(before_folder, after_folder),
            },
        )

    folder.refresh_from_db()
    return api_json_response(serialize_folder(folder, display_path=folder_path(folder)))


def _folder_delete_view(request, folder_id: int):
    user = request.agent_user
    token = request.agent_token
    preview = visible_folders(user, token=token).filter(pk=folder_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Folder not found.", status=404)
    if not can_manage_folder(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to delete this folder.", status=403)

    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=preview.group_id)
        affected_ids = descendants(preview)
        locked_folders = {
            f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=sorted(affected_ids)).order_by("pk")
        }
        folder = locked_folders.get(preview.pk)
        if (
            folder is None
            or folder.deleted_at is not None
            or not accessible_groups(user, token=token).filter(pk=folder.group_id).exists()
        ):
            return api_error("NOT_FOUND", "Folder not found.", status=404)
        if not can_manage_folder(user, folder, token=token):
            return api_error("PERMISSION_DENIED", "You do not have permission to delete this folder.", status=403)

        locked_records = list(
            Material.objects.select_for_update(of=("self",))
            .prefetch_related("groups")
            .filter(folder_id__in=affected_ids, deleted_at__isnull=True)
            .order_by("pk")
        )
        managed_ids = managed_group_id_set(user, token=token)
        if any(
            not can_manage_material(user, item, managed_group_ids=managed_ids, token=token) for item in locked_records
        ):
            return api_error(
                "PERMISSION_DENIED",
                "Folder contains materials you do not have permission to delete.",
                status=403,
            )

        token = uuid.uuid4()
        now = timezone.now()
        Folder.objects.filter(pk__in=affected_ids).update(deleted_at=now, deletion_batch=token)
        version_ids = []
        for item in locked_records:
            item.deleted_at = now
            item.deleted_by = user
            item.folder_deletion_batch = token
            item.save(update_fields=["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"])
            if item.current_version_id:
                version_ids.append(item.current_version_id)
        if version_ids:
            transaction.on_commit(lambda ids=version_ids: _call_enqueue_index_versions(ids))
        audit_agent_api(
            request,
            "folder.delete",
            folder,
            details={
                "name": folder.name,
                "group_id": folder.group_id,
                "folders": len(affected_ids),
                "materials": len(locked_records),
                "deletion_batch": str(token),
                "before": {"deleted_at": None},
                "after": {"deleted_at": now.isoformat()},
            },
        )

    return api_json_response(
        {
            "deleted": True,
            "id": folder.pk,
            "deletion_batch": str(token),
            "deleted_folders_count": len(affected_ids),
            "deleted_materials_count": len(locked_records),
            "restore_url": f"/api/v1/folders/{folder.pk}/restore/",
        }
    )


def _folder_restore_view(request, folder_id: int):
    user = request.agent_user
    agent_token = request.agent_token
    preview = (
        Folder.objects.select_related("group", "parent")
        .filter(pk=folder_id, deleted_at__isnull=False, group__in=accessible_groups(user, token=agent_token))
        .first()
    )
    if preview is None:
        return api_error("NOT_FOUND", "Deleted folder not found.", status=404)
    if not preview.deletion_batch:
        return api_error(
            "VALIDATION_ERROR",
            "Deleted folder is missing a deletion batch.",
            details={"reason": "missing_deletion_batch"},
        )
    if preview.parent and preview.parent.deletion_batch == preview.deletion_batch:
        return api_error(
            "VALIDATION_ERROR",
            "Restore the top-most folder of this deletion batch first.",
            details={"reason": "must_restore_batch_root", "parent_id": preview.parent_id},
        )

    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    is_unrestricted = bool(
        (user.is_staff or user.is_superuser) and not (agent_token is not None and agent_token.is_group_scoped)
    )
    managed_ids = None if is_unrestricted else managed_group_id_set(user, token=agent_token)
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
            name_override = clean_name(payload["name"])
        except ValidationError as exc:
            return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "name"})

    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=preview.group_id)
        token = preview.deletion_batch
        batch_folder_ids = set(
            Folder.objects.filter(deletion_batch=token, deleted_at__isnull=False).values_list("pk", flat=True)
        )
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
        managed_ids = None if is_unrestricted else managed_group_id_set(user, token=agent_token)
        if not is_unrestricted and (not managed_ids or folder.group_id not in managed_ids):
            return api_error("PERMISSION_DENIED", "You do not have permission to restore this folder.", status=403)

        locked_materials = list(
            Material.objects.select_for_update(of=("self",))
            .prefetch_related("groups")
            .filter(folder_deletion_batch=token)
            .order_by("pk")
        )
        if not is_unrestricted and any(
            not can_manage_material(user, item, managed_group_ids=managed_ids, token=agent_token)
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
        max_depth, max_path_len = _subtree_max_depth_and_path(folder, target_parent, final_name, deletion_batch=token)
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
        folder.name = final_name
        folder.parent = target_parent
        folder.save()
        Folder.objects.filter(pk__in=batch_folder_ids).update(deleted_at=None, deletion_batch=None)
        version_ids = []
        for item in locked_materials:
            item.deleted_at = None
            item.deleted_by = None
            item.folder_deletion_batch = None
            item.save(update_fields=["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"])
            if item.current_version_id:
                version_ids.append(item.current_version_id)
        if version_ids:
            transaction.on_commit(lambda ids=version_ids: _call_enqueue_index_versions(ids))
        audit_agent_api(
            request,
            "folder.restore",
            folder,
            details={
                "name": folder.name,
                "group_id": folder.group_id,
                "deletion_batch": str(token),
                "folders": len(batch_folder_ids),
                "materials": len(locked_materials),
                "before": before_restore,
                "after": {"name": folder.name, "parent_id": folder.parent_id, "deleted_at": None},
            },
        )

    folder.refresh_from_db()
    return api_json_response(
        {
            "restored": True,
            "folder": serialize_folder(folder, display_path=folder_path(folder)),
            "restored_folders_count": len(batch_folder_ids),
            "restored_materials_count": len(locked_materials),
        }
    )


# ---------------------------------------------------------------------------
# Workspace & Collaboration Writes
# ---------------------------------------------------------------------------


def _material_star_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = accessible_materials(user, token=token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    desired, err = parse_bool_value(payload.get("starred"), field_name="starred", default=True)
    if err is not None:
        return err

    with transaction.atomic():
        if desired:
            _, created = StarredMaterial.objects.get_or_create(user=user, material=material)
            if created:
                audit_agent_api(request, "material.star", material)
        else:
            deleted, _ = StarredMaterial.objects.filter(user=user, material=material).delete()
            if deleted:
                audit_agent_api(request, "material.unstar", material)
        star_count = StarredMaterial.objects.filter(material=material).count()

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
    material = accessible_materials(user, token=token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    with transaction.atomic():
        deleted, _ = StarredMaterial.objects.filter(user=user, material=material).delete()
        if deleted:
            audit_agent_api(request, "material.unstar", material)
        star_count = StarredMaterial.objects.filter(material=material).count()

    return api_json_response(
        {
            "material_id": material.pk,
            "starred": False,
            "star_count": star_count,
        }
    )


def _extract_filter_query(payload: dict):
    if "query_string" in payload:
        raw_qs = payload["query_string"]
        if not isinstance(raw_qs, str):
            return (
                None,
                None,
                api_error(
                    "VALIDATION_ERROR",
                    "query_string must be a string.",
                    details={"field": "query_string"},
                ),
            )
        clean_qs, clean_params = sanitize_filter_query(raw_qs)
    elif "query_params" in payload:
        raw_params = payload["query_params"]
        if not isinstance(raw_params, dict):
            return (
                None,
                None,
                api_error(
                    "VALIDATION_ERROR",
                    "query_params must be an object.",
                    details={"field": "query_params"},
                ),
            )
        encoded = urlencode({str(k): str(v) for k, v in raw_params.items() if v is not None and str(v).strip() != ""})
        clean_qs, clean_params = sanitize_filter_query(encoded)
    else:
        return (
            None,
            None,
            api_error(
                "VALIDATION_ERROR",
                "Provide query_string or query_params.",
                details={"fields": ["query_string", "query_params"]},
            ),
        )

    if not clean_qs:
        return (
            None,
            None,
            api_error(
                "VALIDATION_ERROR",
                "Filter query contains no valid filter parameters.",
                details={"field": "query_string"},
            ),
        )
    return clean_qs, clean_params, None


def _saved_filter_create_view(request):
    user = request.agent_user
    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_name = payload.get("name")
    if not isinstance(raw_name, str) or not " ".join(raw_name.split()):
        return api_error("VALIDATION_ERROR", "Saved filter name is required.", details={"field": "name"})
    collapsed = " ".join(raw_name.split())
    if len(collapsed) > 80:
        return api_error(
            "VALIDATION_ERROR",
            "Saved filter name exceeds 80 characters.",
            details={"field": "name", "max_length": 80},
        )

    clean_qs, clean_params, err = _extract_filter_query(payload)
    if err is not None:
        return err

    if SavedFilter.objects.filter(user=user, name=collapsed).exists():
        return api_error(
            "VALIDATION_ERROR",
            "A saved filter with this name already exists.",
            details={"field": "name"},
        )

    try:
        with transaction.atomic():
            sf = SavedFilter.objects.create(
                user=user,
                name=collapsed,
                query_string=clean_qs,
                query_params=clean_params,
            )
            audit_agent_api(request, "saved_filter.create", sf, details={"name": sf.name})
    except IntegrityError:
        return api_error(
            "VALIDATION_ERROR",
            "A saved filter with this name already exists.",
            details={"field": "name"},
        )

    return api_json_response(serialize_saved_filter(sf), status=201)


def _saved_filter_update_view(request, filter_id: int):
    user = request.agent_user
    sf = SavedFilter.objects.filter(pk=filter_id, user=user).first()
    if sf is None:
        return api_error("NOT_FOUND", "Saved filter not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    if "expected_updated_at" in payload:
        matched, reason = matches_expected_updated_at(payload.get("expected_updated_at"), sf.updated_at)
        if not matched:
            return optimistic_lock_error(
                payload.get("expected_updated_at"),
                sf.updated_at,
                latest_snapshot=serialize_saved_filter(sf),
                reason=reason,
            )

    update_fields = ["updated_at"]
    if "name" in payload:
        raw_name = payload["name"]
        if not isinstance(raw_name, str) or not " ".join(raw_name.split()):
            return api_error("VALIDATION_ERROR", "Saved filter name cannot be empty.", details={"field": "name"})
        collapsed = " ".join(raw_name.split())
        if len(collapsed) > 80:
            return api_error(
                "VALIDATION_ERROR",
                "Saved filter name exceeds 80 characters.",
                details={"field": "name", "max_length": 80},
            )
        if SavedFilter.objects.filter(user=user, name=collapsed).exclude(pk=sf.pk).exists():
            return api_error(
                "VALIDATION_ERROR",
                "A saved filter with this name already exists.",
                details={"field": "name"},
            )
        sf.name = collapsed
        update_fields.append("name")

    if "query_string" in payload or "query_params" in payload:
        clean_qs, clean_params, err = _extract_filter_query(payload)
        if err is not None:
            return err
        sf.query_string = clean_qs
        sf.query_params = clean_params
        update_fields.extend(["query_string", "query_params"])

    if len(update_fields) == 1:
        return api_error(
            "VALIDATION_ERROR",
            "No updatable fields provided.",
            details={"fields": ["name", "query_string", "query_params"]},
        )

    try:
        with transaction.atomic():
            sf.save(update_fields=update_fields)
            audit_agent_api(request, "saved_filter.update", sf, details={"name": sf.name})
    except IntegrityError:
        return api_error(
            "VALIDATION_ERROR",
            "A saved filter with this name already exists.",
            details={"field": "name"},
        )
    return api_json_response(serialize_saved_filter(sf))


def _saved_filter_delete_view(request, filter_id: int):
    user = request.agent_user
    sf = SavedFilter.objects.filter(pk=filter_id, user=user).first()
    if sf is None:
        return api_error("NOT_FOUND", "Saved filter not found.", status=404)

    sf_pk = sf.pk
    sf_name = sf.name
    with transaction.atomic():
        audit_agent_api(request, "saved_filter.delete", sf, details={"name": sf_name})
        sf.delete()
    return api_json_response({"deleted": True, "id": sf_pk})


def _resolve_annotation_version(material, payload: dict):
    has_vid = "version_id" in payload and payload["version_id"] is not None
    has_vnum = "version_number" in payload and payload["version_number"] is not None
    if not has_vid and not has_vnum:
        return material.current_version, None

    ver_by_id = None
    if has_vid:
        vid, err = _parse_int_value(payload["version_id"], field_name="version_id")
        if err is not None:
            return None, err
        ver_by_id = material.versions.filter(pk=vid).first()
        if ver_by_id is None:
            return None, api_error("NOT_FOUND", "Material version not found.", status=404)

    ver_by_num = None
    if has_vnum:
        vnum, err = _parse_int_value(payload["version_number"], field_name="version_number")
        if err is not None:
            return None, err
        ver_by_num = material.versions.filter(version_number=vnum).first()
        if ver_by_num is None:
            return None, api_error("NOT_FOUND", "Material version not found.", status=404)

    if ver_by_id is not None and ver_by_num is not None and ver_by_id.pk != ver_by_num.pk:
        return None, api_error(
            "VALIDATION_ERROR",
            "version_id and version_number refer to different versions.",
            details={"fields": ["version_id", "version_number"]},
        )
    return ver_by_id or ver_by_num, None


def _material_annotations_list_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = accessible_materials(user, token=token).filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    raw_ver = request.GET.get("version_number") or request.GET.get("version") or request.GET.get("ann_version")
    qs = material.annotations.select_related("author", "edited_by", "version").order_by("created_at", "pk")
    if raw_ver is not None and raw_ver.strip():
        vnum, err = _parse_int_value(raw_ver, field_name="version_number")
        if err is not None:
            return err
        qs = qs.filter(version_number=vnum)

    return api_json_response(
        {
            "material_id": material.pk,
            "annotations": [serialize_annotation(ann, user=user) for ann in qs],
        }
    )


def _material_annotation_create_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    material = accessible_materials(user, token=token).select_related("current_version").filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    raw_body = payload.get("body")
    if not isinstance(raw_body, str) or not raw_body.strip():
        return api_error("VALIDATION_ERROR", "Annotation body is required.", details={"field": "body"})
    cleaned_body = raw_body.strip()
    if len(cleaned_body) > _MAX_ANNOTATION_LEN:
        return api_error(
            "VALIDATION_ERROR",
            f"Annotation body exceeds {_MAX_ANNOTATION_LEN} characters.",
            details={"field": "body", "max_length": _MAX_ANNOTATION_LEN},
        )

    version, err = _resolve_annotation_version(material, payload)
    if err is not None:
        return err

    annotation = MaterialAnnotation(
        material=material,
        version=version,
        version_number=version.version_number if version else 1,
        author=user,
        body=cleaned_body,
    )
    annotation.full_clean()
    annotation.save()
    audit_agent_api(
        request,
        "material.annotation.create",
        material,
        details={"annotation_id": annotation.pk, "version_number": annotation.version_number},
    )
    return api_json_response(serialize_annotation(annotation, user=user), status=201)


def _annotation_update_view(request, annotation_id: int):
    user = request.agent_user
    token = request.agent_token
    ann = (
        MaterialAnnotation.objects.select_related("material", "version", "author", "edited_by")
        .filter(pk=annotation_id)
        .first()
    )
    if ann is None or not accessible_materials(user, token=token).filter(pk=ann.material_id).exists():
        return api_error("NOT_FOUND", "Annotation not found.", status=404)
    if not (user.is_staff or user.is_superuser or ann.author_id == user.pk):
        return api_error(
            "PERMISSION_DENIED",
            "Only the annotation author or an administrator may edit this annotation.",
            status=403,
        )

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    if "expected_updated_at" in payload:
        matched, reason = matches_expected_updated_at(payload.get("expected_updated_at"), ann.updated_at)
        if not matched:
            return optimistic_lock_error(
                payload.get("expected_updated_at"),
                ann.updated_at,
                latest_snapshot=serialize_annotation(ann, user=user),
                reason=reason,
            )

    changed = False
    if "body" in payload:
        raw_body = payload["body"]
        if not isinstance(raw_body, str) or not raw_body.strip():
            return api_error("VALIDATION_ERROR", "Annotation body cannot be empty.", details={"field": "body"})
        cleaned_body = raw_body.strip()
        if len(cleaned_body) > _MAX_ANNOTATION_LEN:
            return api_error(
                "VALIDATION_ERROR",
                f"Annotation body exceeds {_MAX_ANNOTATION_LEN} characters.",
                details={"field": "body", "max_length": _MAX_ANNOTATION_LEN},
            )
        ann.body = cleaned_body
        changed = True

    if "version_id" in payload or "version_number" in payload:
        version, err = _resolve_annotation_version(ann.material, payload)
        if err is not None:
            return err
        if version is not None:
            ann.version = version
            ann.version_number = version.version_number
            changed = True

    if not changed:
        return api_error(
            "VALIDATION_ERROR",
            "No updatable fields provided.",
            details={"fields": ["body", "version_id", "version_number"]},
        )

    ann.edited_by = user
    ann.full_clean()
    ann.save()
    audit_agent_api(
        request,
        "material.annotation.edit",
        ann.material,
        details={"annotation_id": ann.pk, "version_number": ann.version_number},
    )
    return api_json_response(serialize_annotation(ann, user=user))


def _annotation_delete_view(request, annotation_id: int):
    user = request.agent_user
    token = request.agent_token
    ann = MaterialAnnotation.objects.select_related("material").filter(pk=annotation_id).first()
    if ann is None or not accessible_materials(user, token=token).filter(pk=ann.material_id).exists():
        return api_error("NOT_FOUND", "Annotation not found.", status=404)
    if not (user.is_staff or user.is_superuser or ann.author_id == user.pk):
        return api_error(
            "PERMISSION_DENIED",
            "Only the annotation author or an administrator may delete this annotation.",
            status=403,
        )

    ann_pk = ann.pk
    ver_num = ann.version_number
    material = ann.material
    with transaction.atomic():
        audit_agent_api(
            request,
            "material.annotation.delete",
            material,
            details={"annotation_id": ann_pk, "version_number": ver_num},
        )
        ann.delete()
    return api_json_response({"deleted": True, "id": ann_pk})


def _material_relations_list_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_qs = accessible_materials(user, token=token)
    material = accessible_qs.filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    can_manage = can_manage_material(user, material, token=token)
    pairs = MaterialRelation.relation_pairs_for(material, accessible_qs)
    return api_json_response(
        {
            "material_id": material.pk,
            "relations": [
                serialize_relation(rel, target, material_id=material.pk, user=user, can_manage_source=can_manage)
                for rel, target in pairs
            ],
        }
    )


def _material_relation_create_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_qs = accessible_materials(user, token=token)
    material = accessible_qs.filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    payload, err = parse_json_body(request, required=True)
    if err is not None:
        return err

    target_id, err = _parse_int_value(payload.get("target_material_id"), field_name="target_material_id")
    if err is not None:
        return err
    if target_id == material.pk:
        return api_error(
            "VALIDATION_ERROR",
            "Cannot relate a material to itself.",
            details={"field": "target_material_id"},
        )

    target = accessible_qs.filter(pk=target_id).first()
    if target is None:
        return api_error("NOT_FOUND", "Target material not found.", status=404)

    relation_type = payload.get("relation_type", MaterialRelation.RelationType.RELATED)
    if not isinstance(relation_type, str) or relation_type.strip() not in MaterialRelation.RelationType.values:
        return api_error(
            "VALIDATION_ERROR",
            "Invalid relation_type.",
            details={"field": "relation_type", "allowed": list(MaterialRelation.RelationType.values)},
        )
    relation_type = relation_type.strip()

    try:
        relation, created = MaterialRelation.link(
            material,
            target,
            relation_type=relation_type,
            created_by=user,
        )
    except ValidationError as exc:
        return api_error("VALIDATION_ERROR", "; ".join(exc.messages), details={"field": "target_material_id"})

    if created:
        audit_agent_api(
            request,
            "material.relation.create",
            material,
            details={
                "relation_id": relation.pk,
                "target_id": target.pk,
                "relation_type": relation.relation_type,
            },
        )
    return api_json_response(
        {
            "created": created,
            "relation": serialize_relation(
                relation,
                target,
                material_id=material.pk,
                user=user,
                can_manage_source=can_manage_material(user, material, token=token),
            ),
        },
        status=201 if created else 200,
    )


def _material_relation_delete_view(request, material_id: int, relation_id: int):
    user = request.agent_user
    token = request.agent_token
    accessible_qs = accessible_materials(user, token=token)
    material = accessible_qs.filter(pk=material_id).first()
    if material is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)

    relation = MaterialRelation.objects.for_material(material).filter(pk=relation_id).first()
    if relation is None:
        return api_error("NOT_FOUND", "Material relation not found.", status=404)

    other_id = relation.to_material_id if relation.from_material_id == material.pk else relation.from_material_id
    if not accessible_qs.filter(pk=other_id).exists():
        return api_error("NOT_FOUND", "Material relation not found.", status=404)

    if not (relation.created_by_id == user.pk or can_manage_material(user, material, token=token)):
        return api_error(
            "PERMISSION_DENIED",
            "You do not have permission to delete this relation.",
            status=403,
        )

    rel_pk = relation.pk
    with transaction.atomic():
        audit_agent_api(
            request,
            "material.relation.delete",
            material,
            details={"relation_id": rel_pk, "target_id": other_id},
        )
        relation.delete()
    return api_json_response({"deleted": True, "id": rel_pk})


def _publications_import_bib_view(request):
    user = request.agent_user
    token = request.agent_token
    content_type = (request.content_type or "").split(";")[0].strip().lower()
    if content_type.startswith("multipart/"):
        post_data, files_data, err = parse_multipart_request(request)
        if err is not None:
            return err
        payload = {}
        bib_file = files_data.get("bib_file") or files_data.get("file")
        if bib_file is not None:
            if bib_file.size > _MAX_BIB_BYTES:
                return api_error(
                    "PAYLOAD_TOO_LARGE",
                    f"BibTeX file exceeds {_MAX_BIB_BYTES} bytes.",
                    status=413,
                    details={"max_bytes": _MAX_BIB_BYTES},
                )
            payload["bibtex"] = decode_bib_bytes(bib_file.read()).strip()
        else:
            payload["bibtex"] = post_data.get("bibtex", "")
        for key in ("dry_run", "skip_duplicates", "category_id", "confirm_public"):
            if key in post_data:
                payload[key] = post_data.get(key)
        if "group_ids" in post_data:
            group_ids_parsed, err = _parse_multipart_int_list(post_data, "group_ids")
            if err is not None:
                return err
            payload["group_ids"] = group_ids_parsed
        if "collection_ids" in post_data:
            col_ids_parsed, err = _parse_multipart_int_list(post_data, "collection_ids")
            if err is not None:
                return err
            payload["collection_ids"] = col_ids_parsed
    else:
        payload, err = parse_json_body(request, required=True, max_bytes=_MAX_BIB_BYTES)
        if err is not None:
            return err

    raw_bibtex = payload.get("bibtex")
    if not isinstance(raw_bibtex, str) or not raw_bibtex.strip():
        return api_error("VALIDATION_ERROR", "Non-empty 'bibtex' text is required.", details={"field": "bibtex"})
    if "\x00" in raw_bibtex:
        return api_error(
            "VALIDATION_ERROR",
            "BibTeX input must not contain null bytes.",
            details={"field": "bibtex", "reason": "null_byte"},
        )
    bibtex_text = raw_bibtex.strip()
    if len(bibtex_text.encode("utf-8")) > _MAX_BIB_BYTES:
        return api_error(
            "PAYLOAD_TOO_LARGE",
            f"BibTeX text exceeds {_MAX_BIB_BYTES} bytes.",
            status=413,
            details={"max_bytes": _MAX_BIB_BYTES},
        )

    dry_run, err = parse_bool_value(payload.get("dry_run"), field_name="dry_run", default=False)
    if err is not None:
        return err
    skip_duplicates, err = parse_bool_value(payload.get("skip_duplicates"), field_name="skip_duplicates", default=True)
    if err is not None:
        return err
    confirm_public, err = parse_bool_value(payload.get("confirm_public"), field_name="confirm_public", default=False)
    if err is not None:
        return err

    if "group_ids" in payload and payload["group_ids"] is not None:
        parsed_group_ids, err = _parse_int_list(payload["group_ids"], field_name="group_ids")
        if err is not None:
            return err
    else:
        parsed_group_ids = []

    if parsed_group_ids:
        groups_by_id = {g.pk: g for g in accessible_groups(user, token=token).filter(pk__in=parsed_group_ids)}
        if len(groups_by_id) != len(parsed_group_ids):
            return api_error("NOT_FOUND", "One or more target groups not found.", status=404)
        selected_groups = [groups_by_id[pk] for pk in parsed_group_ids]
        for grp in selected_groups:
            if not can_create(user, grp, token=token):
                return api_error(
                    "PERMISSION_DENIED",
                    f"You do not have permission to import into group {grp.pk}.",
                    status=403,
                )
    else:
        private_creatable = [
            g
            for g in accessible_groups(user, token=token).filter(is_public=False).order_by("pk")
            if can_create(user, g, token=token)
        ]
        if len(private_creatable) == 1:
            selected_groups = [private_creatable[0]]
        else:
            return api_error(
                "VALIDATION_ERROR",
                "group_ids is required.",
                details={"field": "group_ids"},
            )

    selected_group_ids = sorted(g.pk for g in selected_groups)
    selected_group_id_set = set(selected_group_ids)

    selected_category = None
    if payload.get("category_id") not in (None, ""):
        cat_pk, err = _parse_int_value(payload["category_id"], field_name="category_id")
        if err is not None:
            return err
        selected_category = MaterialCategory.objects.filter(pk=cat_pk, is_active=True).first()
        if selected_category is None:
            return api_error(
                "VALIDATION_ERROR",
                "Category does not exist or is inactive.",
                details={"field": "category_id"},
            )

    selected_collections = []
    if payload.get("collection_ids"):
        parsed_col_ids, err = _parse_int_list(payload["collection_ids"], field_name="collection_ids")
        if err is not None:
            return err
        cols_by_id = {
            c.pk: c
            for c in accessible_collections(user, token=token).filter(pk__in=parsed_col_ids).prefetch_related("groups")
        }
        if len(cols_by_id) != len(parsed_col_ids):
            return api_error("NOT_FOUND", "One or more collections not found.", status=404)
        selected_collections = [cols_by_id[pk] for pk in parsed_col_ids]
        for col in selected_collections:
            if not any(g.pk in selected_group_id_set for g in col.groups.all()):
                return api_error(
                    "VALIDATION_ERROR",
                    f"Collection {col.pk} does not belong to any selected group.",
                    details={"field": "collection_ids", "collection_id": col.pk},
                )

    try:
        parsed_batch = parse_bibtex_batch(bibtex_text, max_entries=_MAX_BATCH_ITEMS)
    except ValueError as exc:
        return api_error("VALIDATION_ERROR", str(exc), details={"field": "bibtex"})
    except Exception:
        return api_error("VALIDATION_ERROR", "Failed to parse BibTeX input.", details={"field": "bibtex"})

    entries = parsed_batch["entries"]
    for entry in entries:
        journal = match_active_journal(entry.get("journal_name", ""))
        if journal is not None:
            entry["journal_id"] = journal.pk
            entry["journal_name"] = journal.name
            entry["journal_matched"] = True
        else:
            entry["journal_id"] = None
            entry["journal_matched"] = False
        entry["publication_date_obj"] = entry.get("publication_date")
        entry["publication_date"] = entry["publication_date_obj"].isoformat() if entry["publication_date_obj"] else None

    doi_map, title_map = build_publication_duplicate_maps(user, token=token)
    annotate_bib_duplicates(entries, doi_map, title_map)

    selected_indices = None
    if "selected_indices" in payload and payload["selected_indices"] is not None:
        selected_indices_list, err = _parse_int_list(
            payload["selected_indices"],
            field_name="selected_indices",
            min_value=0,
            max_value=len(entries) - 1,
        )
        if err is not None:
            return err
        selected_indices = set(selected_indices_list)

    formatted_entries = [
        {
            "index": e["index"],
            "title": e["title"],
            "authors": e["authors"],
            "journal_name": e["journal_name"],
            "journal_id": e["journal_id"],
            "journal_matched": e["journal_matched"],
            "publication_year": e["publication_year"],
            "publication_month": e["publication_month"],
            "publication_date": e["publication_date"],
            "volume": e["volume"],
            "issue": e["issue"],
            "pages": e["pages"],
            "doi": e["doi"],
            "url": e["url"],
            "entry_type": e["entry_type"],
            "citation_key": e["citation_key"],
            "warnings": e["warnings"],
            "has_duplicate": e["has_duplicate"],
            "duplicate_matches": e["duplicate_matches"],
        }
        for e in entries
    ]

    needs_public_confirm = requires_public_upload_confirmation(accessible_groups(user, token=token), selected_groups)
    if dry_run:
        return api_json_response(
            {
                "dry_run": True,
                "total_count": len(formatted_entries),
                "duplicate_count": sum(1 for e in formatted_entries if e["has_duplicate"]),
                "failed_count": parsed_batch["failed_count"],
                "public_exposure_confirmation_required": needs_public_confirm,
                "entries": formatted_entries,
            }
        )

    url_validator = forms.URLField(required=False, max_length=500, assume_scheme="https")
    rows_to_create = []
    skipped = []
    for entry in entries:
        if selected_indices is not None and entry["index"] not in selected_indices:
            skipped.append({"index": entry["index"], "reason": "not_selected", "title": entry["title"]})
            continue
        if skip_duplicates and entry["has_duplicate"]:
            skipped.append(
                {
                    "index": entry["index"],
                    "reason": "duplicate",
                    "title": entry["title"],
                    "duplicate_matches": entry["duplicate_matches"],
                }
            )
            continue
        title = (entry.get("title") or "").strip()
        if not title or len(title) > 255:
            return api_error(
                "VALIDATION_ERROR",
                f"Entry {entry['index']} has missing or invalid title (1..255 chars).",
                details={"index": entry["index"], "field": "title"},
            )
        pub_year = entry.get("publication_year")
        if pub_year is not None and not (1500 <= pub_year <= 2200):
            return api_error(
                "VALIDATION_ERROR",
                f"Entry {entry['index']} has publication_year outside 1500..2200.",
                details={"index": entry["index"], "field": "publication_year"},
            )
        cleaned_url = ""
        if entry.get("url"):
            try:
                cleaned_url = url_validator.clean(entry["url"])
            except forms.ValidationError:
                return api_error(
                    "VALIDATION_ERROR",
                    f"Entry {entry['index']} has invalid URL.",
                    details={"index": entry["index"], "field": "url"},
                )
        rows_to_create.append(
            {
                "index": entry["index"],
                "title": title,
                "authors": entry.get("authors", ""),
                "journal_name": (entry.get("journal_name") or "")[:255],
                "publication_year": pub_year,
                "publication_month": entry.get("publication_month"),
                "publication_date": entry.get("publication_date_obj"),
                "volume": (entry.get("volume") or "")[:80],
                "issue": (entry.get("issue") or "")[:80],
                "pages": (entry.get("pages") or "")[:120],
                "doi": (entry.get("doi") or "")[:255],
                "url": cleaned_url,
                "citation_key": (entry.get("citation_key") or "")[:120],
                "bibtex_raw": entry.get("bibtex_raw", ""),
            }
        )

    created_materials = []
    if rows_to_create:
        if needs_public_confirm and not confirm_public:
            return api_error(
                "VALIDATION_ERROR",
                "Importing into a public group exposes materials to all active users; set confirm_public=true.",
                details={
                    "field": "confirm_public",
                    "reason": "public_exposure_confirmation_required",
                    "public_group_ids": [g.pk for g in selected_groups if g.is_public],
                },
            )
        with transaction.atomic():
            locked_groups = list(
                ArchiveGroup.objects.select_for_update()
                .filter(pk__in=selected_group_ids, is_active=True)
                .order_by("pk")
            )
            if len(locked_groups) != len(selected_group_ids):
                return api_error("NOT_FOUND", "One or more target groups are unavailable.", status=404)

            for row in rows_to_create:
                material = Material.objects.create(
                    title=row["title"],
                    record_type=Material.RecordType.PUBLICATION,
                    category=selected_category,
                    uploaded_by=user,
                )
                material.groups.set(locked_groups)
                if selected_collections:
                    material.collections.set(selected_collections)
                _compat("_save_publication", _save_publication, _ORIG_SAVE_PUBLICATION, "library.views")(material, row)
                audit_agent_api(
                    request,
                    "publication.import_bib",
                    material,
                    details={"citation_key": row["citation_key"], "doi": row["doi"]},
                )
                created_materials.append(material)

    _, allowed_group_id_set, allowed_collection_id_set = _user_access_sets(user, token=token)
    refreshed = {
        m.pk: m
        for m in Material.objects.filter(pk__in=[m.pk for m in created_materials])
        .select_related(
            "folder",
            "folder__group",
            "category",
            "uploaded_by",
            "current_version",
            "publication",
            "publication__journal",
        )
        .prefetch_related("groups", "collections")
    }
    return api_json_response(
        {
            "dry_run": False,
            "imported_count": len(created_materials),
            "skipped_count": len(skipped),
            "failed_count": parsed_batch["failed_count"],
            "created_material_ids": [m.pk for m in created_materials],
            "items": [
                serialize_material_summary(
                    refreshed[m.pk],
                    allowed_group_id_set=allowed_group_id_set,
                    allowed_collection_id_set=allowed_collection_id_set,
                )
                for m in created_materials
            ],
            "skipped": skipped,
        },
        status=201 if created_materials else 200,
    )


# ---------------------------------------------------------------------------
# Material Soft-Delete & Restore (ZERO Hard Purge)
# ---------------------------------------------------------------------------


def _material_delete_view(request, material_id: int):
    user = request.agent_user
    token = request.agent_token
    preview = accessible_materials(user, token=token).select_related("folder").filter(pk=material_id).first()
    if preview is None:
        return api_error("NOT_FOUND", "Material not found.", status=404)
    if not can_manage_material(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to delete this material.", status=403)

    payload, err = parse_json_body(request, required=False)
    if err is not None:
        return err

    _, allowed_group_id_set, allowed_collection_id_set = _user_access_sets(user, token=token)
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
            or not accessible_materials(user, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Material not found.", status=404)
        if not can_manage_material(user, locked, token=token):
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
        locked.deleted_at = timezone.now()
        locked.deleted_by = user
        locked.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
        audit_agent_api(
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
        if locked.current_version_id:
            transaction.on_commit(lambda vid=locked.current_version_id: _call_enqueue_index_versions([vid]))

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
    preview = (
        accessible_materials(user, include_deleted=True, token=token)
        .select_related("folder")
        .filter(pk=material_id, deleted_at__isnull=False)
        .first()
    )
    if preview is None:
        return api_error("NOT_FOUND", "Deleted material not found.", status=404)
    if not can_manage_material(user, preview, token=token):
        return api_error("PERMISSION_DENIED", "You do not have permission to restore this material.", status=403)

    _, allowed_group_id_set, allowed_collection_id_set = _user_access_sets(user, token=token)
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
            or not accessible_materials(user, include_deleted=True, token=token).filter(pk=locked.pk).exists()
        ):
            return api_error("NOT_FOUND", "Deleted material not found.", status=404)
        if not can_manage_material(user, locked, token=token):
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

        before_deleted_at = iso_dt(locked.deleted_at)
        group_ids = sorted(g.pk for g in locked.groups.all())
        locked.deleted_at = None
        locked.deleted_by = None
        locked.folder_deletion_batch = None
        locked.save(update_fields=["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"])
        audit_agent_api(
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
        if locked.current_version_id:
            transaction.on_commit(lambda vid=locked.current_version_id: _call_enqueue_index_versions([vid]))

    return api_json_response(
        serialize_material_detail_for_user(
            locked,
            user=user,
            allowed_group_id_set=allowed_group_id_set,
            allowed_collection_id_set=allowed_collection_id_set,
            token=token,
        )
    )


materials_check_hash = agent_method_dispatch({"POST": ("write", _materials_check_hash_view)})
materials_upload = agent_method_dispatch({"POST": ("write", _materials_upload_view)})
material_replace = agent_method_dispatch({"POST": ("write", _material_replace_view)})
material_restore = agent_method_dispatch({"POST": ("delete", _material_restore_view)})
materials_batch_organize = agent_method_dispatch({"POST": ("write", _materials_batch_organize_view)})
project_folders = agent_method_dispatch({"POST": ("write", _project_folders_create_view)})
folder_detail = agent_method_dispatch(
    {
        "PATCH": ("write", _folder_update_view),
        "DELETE": ("delete", _folder_delete_view),
    }
)
folder_restore = agent_method_dispatch({"POST": ("delete", _folder_restore_view)})
material_star = agent_method_dispatch(
    {
        "POST": ("write", _material_star_view),
        "DELETE": ("write", _material_unstar_view),
    }
)
saved_filter_detail = agent_method_dispatch(
    {
        "PATCH": ("write", _saved_filter_update_view),
        "DELETE": ("write", _saved_filter_delete_view),
    }
)
material_annotations = agent_method_dispatch(
    {
        "GET": ("read", _material_annotations_list_view),
        "POST": ("write", _material_annotation_create_view),
    }
)
annotation_detail = agent_method_dispatch(
    {
        "PATCH": ("write", _annotation_update_view),
        "DELETE": ("write", _annotation_delete_view),
    }
)
material_relations = agent_method_dispatch(
    {
        "GET": ("read", _material_relations_list_view),
        "POST": ("write", _material_relation_create_view),
    }
)
material_relation_detail = agent_method_dispatch({"DELETE": ("write", _material_relation_delete_view)})
publications_import_bib = agent_method_dispatch({"POST": ("write", _publications_import_bib_view)})
