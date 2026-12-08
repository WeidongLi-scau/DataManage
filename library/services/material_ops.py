from datetime import date, timedelta
import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    StarredMaterial,
)
from ..permissions import (
    _UNSET,
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
    can_publish_to_group,
    find_accessible_hash_matches,
    managed_group_id_set,
    requires_public_exposure_confirmation,
)
from ..templatetags.library_extras import split_tags
from . import uploads as uploads_service
from .audit import build_audit_diff
from .folders import (
    MAX_FOLDER_DEPTH,
    MAX_FOLDER_PATH_LENGTH,
    annotate_folder_material_counts,
    folder_depth_and_path,
    folder_material_counts,
    subtree_max_depth_and_path,
    validate_folder_depth_and_path,
    validate_subtree_depth_and_path,
    visible_folders,
)
from .search import sync_version_text_chunks
from .validation import parse_safe_date, strip_nul

MAX_VERSION_CHANGE_NOTE_LENGTH = 300
MAX_VERSION_LABEL_LENGTH = 64
MAX_BULK_ORGANIZE_ITEMS = 200
MAX_TAGS_LENGTH = 500


def user_access_sets(user, *, token=None):
    is_unrestricted = bool((user.is_staff or user.is_superuser) and not (token is not None and token.is_group_scoped))
    if is_unrestricted:
        return True, None, None
    allowed_group_ids = list(accessible_groups(user, token=token).values_list("pk", flat=True))
    allowed_group_id_set = set(allowed_group_ids)
    allowed_collection_id_set = set(
        accessible_collections(user, allowed_group_ids=allowed_group_ids, token=token).values_list("pk", flat=True)
    )
    return False, allowed_group_id_set, allowed_collection_id_set


def soft_delete_material(material: Material, *, actor, now=None) -> tuple[str | None, list[int], list[int]]:
    now = now or timezone.now()
    before_deleted_at = material.deleted_at.isoformat() if material.deleted_at else None
    material.deleted_at = now
    material.deleted_by = actor
    material.save(update_fields=["deleted_at", "deleted_by", "updated_at"])
    vids = [material.current_version_id] if material.current_version_id else []
    return before_deleted_at, [material.pk], vids


def restore_single_material(
    material: Material, *, clear_folder_batch: bool = True
) -> tuple[str | None, list[int], list[int]]:
    before_deleted_at = material.deleted_at.isoformat() if material.deleted_at else None
    material.deleted_at = None
    material.deleted_by = None
    update_fields = ["deleted_at", "deleted_by", "updated_at"]
    if clear_folder_batch:
        material.folder_deletion_batch = None
        update_fields.append("folder_deletion_batch")
    material.save(update_fields=update_fields)
    vids = [material.current_version_id] if material.current_version_id else []
    return before_deleted_at, [material.pk], vids


def _bump_facet_catalog_on_commit() -> None:
    from ..views.search import bump_facet_catalog_version

    bump_facet_catalog_version()


def soft_delete_folder_subtree(
    affected_ids: set[int], locked_records: list[Material], *, actor, now=None
) -> tuple[uuid.UUID, list[int], list[int]]:
    token = uuid.uuid4()
    now = now or timezone.now()
    Folder.objects.filter(pk__in=affected_ids).update(deleted_at=now, deletion_batch=token)
    material_ids = []
    version_ids = []
    for item in locked_records:
        item.deleted_at = now
        item.deleted_by = actor
        item.folder_deletion_batch = token
        item.updated_at = now
        material_ids.append(item.pk)
        if item.current_version_id:
            version_ids.append(item.current_version_id)
    if locked_records:
        Material.objects.bulk_update(
            locked_records,
            ["deleted_at", "deleted_by", "folder_deletion_batch", "updated_at"],
        )
    transaction.on_commit(_bump_facet_catalog_on_commit)
    return token, material_ids, version_ids


def restore_folder_batch(
    folder: Folder,
    *,
    final_name: str,
    target_parent: Folder | None,
    batch_folder_ids: set[int],
    locked_materials: list[Material],
    now=None,
) -> tuple[list[int], list[int]]:
    now = now or timezone.now()
    folder.name = final_name
    folder.parent = target_parent
    folder.save()
    Folder.objects.filter(pk__in=batch_folder_ids).update(deleted_at=None, deletion_batch=None)
    material_ids = [item.pk for item in locked_materials]
    version_ids = [item.current_version_id for item in locked_materials if item.current_version_id]
    if material_ids:
        Material.objects.filter(pk__in=material_ids).update(
            deleted_at=None,
            deleted_by=None,
            folder_deletion_batch=None,
            updated_at=now,
        )
    return material_ids, version_ids


def apply_material_star(user, material: Material, *, starred: bool) -> tuple[bool, int]:
    with transaction.atomic():
        if starred:
            _, changed = StarredMaterial.objects.get_or_create(user=user, material=material)
        else:
            deleted, _ = StarredMaterial.objects.filter(user=user, material=material).delete()
            changed = bool(deleted)
        star_count = StarredMaterial.objects.filter(material=material).count()
    return bool(changed), star_count


def can_retry_material_version(
    user,
    material: Material,
    version: MaterialVersion | None,
    *,
    now=None,
    managed_group_ids=_UNSET,
    token=None,
) -> bool:
    if version is None or not can_manage_material(user, material, managed_group_ids=managed_group_ids, token=token):
        return False
    if version.status == MaterialVersion.Status.FAILED:
        return True
    if version.status in {MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING}:
        if user.is_staff or user.is_superuser:
            return True
        now = now or timezone.now()
        return version.created_at <= now - timedelta(minutes=10)
    return False


def normalize_version_notes(change_note="", version_label="") -> tuple[str, str]:
    errors: dict[str, str] = {}
    if change_note is None:
        cleaned_note = ""
    elif not isinstance(change_note, str):
        errors["change_note"] = "版本说明必须是文本。"
        cleaned_note = ""
    else:
        cleaned_note = strip_nul(change_note).strip()
        if len(cleaned_note) > MAX_VERSION_CHANGE_NOTE_LENGTH:
            errors["change_note"] = f"版本说明不能超过 {MAX_VERSION_CHANGE_NOTE_LENGTH} 个字符。"

    if version_label is None:
        cleaned_label = ""
    elif not isinstance(version_label, str):
        errors["version_label"] = "版本标签必须是文本。"
        cleaned_label = ""
    else:
        cleaned_label = strip_nul(version_label).strip()
        if len(cleaned_label) > MAX_VERSION_LABEL_LENGTH:
            errors["version_label"] = f"版本标签不能超过 {MAX_VERSION_LABEL_LENGTH} 个字符。"

    if errors:
        raise ValidationError(errors)
    return cleaned_note, cleaned_label


def create_material_version_with_notes(
    *,
    material: Material,
    uploaded_file,
    user,
    version_number: int | None = None,
    change_note: str = "",
    version_label: str = "",
    set_as_current: bool = True,
) -> MaterialVersion:
    cleaned_note, cleaned_label = normalize_version_notes(change_note, version_label)
    if version_number is None:
        latest_num = material.versions.order_by("-version_number").values_list("version_number", flat=True).first() or 0
        version_number = latest_num + 1
    version = uploads_service.create_version(
        material=material,
        uploaded_file=uploaded_file,
        user=user,
        version_number=version_number,
    )
    if cleaned_note or cleaned_label:
        version.change_note = cleaned_note
        version.version_label = cleaned_label
        version.save(update_fields=["change_note", "version_label"])
    if set_as_current:
        material.current_version = version
        material.save(update_fields=["current_version", "updated_at"])
    return version


def replace_material_version(
    material: Material,
    *,
    uploaded_file,
    user,
    change_note: str = "",
    version_label: str = "",
) -> MaterialVersion:
    return create_material_version_with_notes(
        material=material,
        uploaded_file=uploaded_file,
        user=user,
        version_number=None,
        change_note=change_note,
        version_label=version_label,
        set_as_current=True,
    )


def restore_material_version(
    material: Material,
    source: MaterialVersion,
    *,
    user,
    change_note: str = "",
    version_label: str = "",
) -> MaterialVersion:
    if source.material_id != material.pk:
        raise ValidationError("目标历史版本不属于当前资料。")
    cleaned_note, cleaned_label = normalize_version_notes(change_note, version_label)
    number = (material.versions.order_by("-version_number").values_list("version_number", flat=True).first() or 0) + 1
    version = MaterialVersion(
        material=material,
        version_number=number,
        original_file=source.original_file.name,
        stored_file=source.stored_file,
        preview_file=source.preview_file.name,
        original_name=source.original_name,
        extension=source.extension,
        content_type=source.content_type,
        file_size=source.file_size,
        sha256=source.sha256,
        extracted_text=source.extracted_text,
        status=source.status,
        error_message=source.error_message,
        change_note=cleaned_note,
        version_label=cleaned_label,
        created_by=user,
    )
    version._skip_text_chunk_sync = True
    try:
        version.save()
    finally:
        version._skip_text_chunk_sync = False
    sync_version_text_chunks(version)
    material.current_version = version
    material.save(update_fields=["current_version", "updated_at"])
    return version


class BulkOrganizeError(Exception):
    def __init__(self, message: str, *, code: str = "VALIDATION_ERROR", details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details or {}


class BulkOrganizeValidationError(BulkOrganizeError):
    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message, code="VALIDATION_ERROR", details=details)


class BulkOrganizeNotFoundError(BulkOrganizeError):
    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message, code="NOT_FOUND", details=details)


class BulkOrganizePermissionError(BulkOrganizeError):
    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message, code="PERMISSION_DENIED", details=details)


class BulkOrganizeConflictError(BulkOrganizeError):
    def __init__(self, conflicts: list[dict], message: str = "Optimistic lock conflict."):
        super().__init__(message, code="CONFLICT", details={"conflicts": conflicts})
        self.conflicts = conflicts


class BulkOrganizePublicConfirmationError(BulkOrganizeError):
    def __init__(self, exposed_material_ids: list[int], public_groups: list[ArchiveGroup]):
        super().__init__(
            "Adding private materials to a public group exposes them to all active users; confirmation required.",
            code="VALIDATION_ERROR",
            details={
                "field": "confirm_public",
                "reason": "public_exposure_confirmation_required",
                "exposed_material_ids": exposed_material_ids,
            },
        )
        self.exposed_material_ids = exposed_material_ids
        self.public_groups = public_groups


def version_token_for_datetime(dt) -> str:
    return str(int(dt.timestamp() * 1_000_000)) if dt else ""


def matches_version_token(raw_expected, current_dt) -> tuple[bool, str | None]:
    if raw_expected is None:
        return False, "missing_expected_updated_at"
    if not isinstance(raw_expected, str):
        return False, "invalid_expected_updated_at"
    token = raw_expected.strip()
    if not token:
        return False, "missing_expected_updated_at"
    if current_dt is None:
        return False, "stale_expected_updated_at"
    if token == version_token_for_datetime(current_dt):
        return True, None
    parsed = parse_datetime(token)
    if parsed is not None and timezone.is_aware(parsed):
        if parsed == current_dt or version_token_for_datetime(parsed) == version_token_for_datetime(current_dt):
            return True, None
    return False, "stale_expected_updated_at"


def normalize_tags_value(raw_val, *, field_name: str = "tags", max_length: int = MAX_TAGS_LENGTH) -> str:
    if raw_val is None:
        return ""
    if isinstance(raw_val, (list, tuple)):
        if any(not isinstance(item, str) for item in raw_val):
            raise BulkOrganizeValidationError(
                f"{field_name} items must be strings.",
                details={"field": field_name},
            )
        items = split_tags(",".join(strip_nul(item) for item in raw_val))
    elif isinstance(raw_val, str):
        items = split_tags(strip_nul(raw_val))
    else:
        raise BulkOrganizeValidationError(
            f"{field_name} must be a string or list of strings.",
            details={"field": field_name},
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for tag in items:
        key = tag.casefold()
        if key not in seen:
            seen.add(key)
            deduped.append(tag)
    joined = ", ".join(deduped)
    if len(joined) > max_length:
        raise BulkOrganizeValidationError(
            f"{field_name} exceeds maximum length of {max_length} characters.",
            details={"field": field_name, "max_length": max_length},
        )
    return joined


def merge_tags_value(
    existing_raw: str,
    *,
    add_raw=None,
    remove_raw=None,
    set_raw=None,
    max_length: int = MAX_TAGS_LENGTH,
) -> str:
    if set_raw is not None:
        return normalize_tags_value(set_raw, field_name="set_tags", max_length=max_length)
    current = split_tags(existing_raw or "")
    current_map: dict[str, str] = {}
    order: list[str] = []
    for tag in current:
        key = tag.casefold()
        if key not in current_map:
            current_map[key] = tag
            order.append(key)
    if remove_raw is not None:
        rem_norm = normalize_tags_value(remove_raw, field_name="remove_tags", max_length=max_length)
        rem_keys = {tag.casefold() for tag in split_tags(rem_norm)}
        order = [k for k in order if k not in rem_keys]
        for k in rem_keys:
            current_map.pop(k, None)
    if add_raw is not None:
        add_norm = normalize_tags_value(add_raw, field_name="add_tags", max_length=max_length)
        for tag in split_tags(add_norm):
            key = tag.casefold()
            if key not in current_map:
                current_map[key] = tag
                order.append(key)
    joined = ", ".join(current_map[k] for k in order)
    if len(joined) > max_length:
        raise BulkOrganizeValidationError(
            f"Resulting tags exceed maximum length of {max_length} characters.",
            details={"field": "tags", "max_length": max_length},
        )
    return joined


def resolve_bulk_tag_operations(
    *,
    tags_mode: str | None = None,
    tags_value=None,
    add_tags=None,
    remove_tags=None,
    set_tags=_UNSET,
):
    if tags_mode is None or tags_mode == "":
        return add_tags, remove_tags, set_tags
    mode = str(tags_mode).strip().lower()
    if mode not in {"add", "remove", "overwrite", "set"}:
        raise BulkOrganizeValidationError(
            f"Unsupported tags_mode: {tags_mode}.",
            details={"field": "tags_mode", "allowed": ["add", "remove", "overwrite", "set"]},
        )
    if add_tags is not None or remove_tags is not None or set_tags is not _UNSET:
        raise BulkOrganizeValidationError(
            "Cannot combine tags_mode with add_tags, remove_tags, or set_tags.",
            details={"field": "tags_mode"},
        )
    if mode == "add":
        return tags_value, None, _UNSET
    if mode == "remove":
        return None, tags_value, _UNSET
    return None, None, ("" if tags_value is None else tags_value)


def _normalize_bulk_items(items) -> list[tuple[int, str | None]]:
    if not isinstance(items, (list, tuple)) or not items:
        raise BulkOrganizeValidationError("items must be a non-empty list.", details={"field": "items"})
    if len(items) > MAX_BULK_ORGANIZE_ITEMS:
        raise BulkOrganizeValidationError(
            f"Maximum {MAX_BULK_ORGANIZE_ITEMS} items per batch-organize request.",
            details={"field": "items", "max_items": MAX_BULK_ORGANIZE_ITEMS},
        )
    parsed: list[tuple[int, str | None]] = []
    seen: set[int] = set()
    for idx, entry in enumerate(items):
        if isinstance(entry, tuple) and len(entry) == 2:
            raw_id, expected = entry
        elif isinstance(entry, dict):
            raw_id = entry.get("material_id", entry.get("id"))
            expected = entry.get("expected_updated_at")
        elif isinstance(entry, Material):
            raw_id = entry.pk
            expected = None
        else:
            raw_id = entry
            expected = None
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id < 1:
            raise BulkOrganizeValidationError(
                f"Invalid material_id at index {idx}.",
                details={"field": "items", "index": idx},
            )
        if raw_id in seen:
            raise BulkOrganizeValidationError(
                f"Duplicate material_id {raw_id} in items.",
                details={"field": "items", "material_id": raw_id},
            )
        seen.add(raw_id)
        parsed.append((raw_id, expected))
    return parsed


def _dedupe_positive_ints(raw_ids, *, field_name: str) -> list[int]:
    if raw_ids is None:
        return []
    if not isinstance(raw_ids, (list, tuple, set)):
        raise BulkOrganizeValidationError(
            f"{field_name} must be a list of integers.",
            details={"field": field_name},
        )
    deduped: list[int] = []
    seen: set[int] = set()
    for val in raw_ids:
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise BulkOrganizeValidationError(
                f"Invalid integer in {field_name}.",
                details={"field": field_name},
            )
        if val not in seen:
            seen.add(val)
            deduped.append(val)
    return deduped


def execute_bulk_organize(
    user,
    items,
    *,
    folder_id=_UNSET,
    category_id=_UNSET,
    record_type=_UNSET,
    document_date=_UNSET,
    add_tags=None,
    remove_tags=None,
    set_tags=_UNSET,
    tags_mode: str | None = None,
    tags_value=None,
    add_group_ids=None,
    remove_group_ids=None,
    set_group_ids=_UNSET,
    add_collection_ids=None,
    remove_collection_ids=None,
    authorization_confirmed: bool = False,
    confirm_public: bool = False,
    dry_run: bool = False,
    require_expected_updated_at: bool = True,
    token=None,
    audit_fn=None,
    enqueue_index_fn=None,
    access_sets=None,
) -> dict:
    parsed_items = _normalize_bulk_items(items)
    add_tags, remove_tags, set_tags = resolve_bulk_tag_operations(
        tags_mode=tags_mode,
        tags_value=tags_value,
        add_tags=add_tags,
        remove_tags=remove_tags,
        set_tags=set_tags,
    )

    if set_tags is not _UNSET and (add_tags is not None or remove_tags is not None):
        raise BulkOrganizeValidationError(
            "Cannot combine set_tags with add_tags or remove_tags.",
            details={"field": "operations"},
        )
    if set_group_ids is not _UNSET and (add_group_ids or remove_group_ids):
        raise BulkOrganizeValidationError(
            "Cannot combine set_group_ids with add_group_ids or remove_group_ids.",
            details={"field": "operations"},
        )

    resolved_access_sets = access_sets if access_sets is not None else user_access_sets(user, token=token)
    is_admin, allowed_group_id_set, allowed_collection_id_set = resolved_access_sets

    target_folder = None
    if folder_id is not _UNSET and folder_id is not None:
        if isinstance(folder_id, bool) or not isinstance(folder_id, int) or folder_id < 1:
            raise BulkOrganizeValidationError("Invalid folder_id.", details={"field": "folder_id"})
        target_folder = visible_folders(user, token=token).filter(pk=folder_id).first()
        if target_folder is None:
            raise BulkOrganizeNotFoundError("Target folder not found.", details={"field": "folder_id"})
        if not is_admin and not can_publish_to_group(user, target_folder.group, token=token):
            raise BulkOrganizePermissionError(
                "You do not have permission to move materials into this folder.",
                details={"field": "folder_id", "group_id": target_folder.group_id},
            )

    new_category = _UNSET
    if category_id is not _UNSET:
        if category_id is None or category_id == "":
            new_category = None
        else:
            if isinstance(category_id, bool) or not isinstance(category_id, int) or category_id < 1:
                raise BulkOrganizeValidationError("Invalid category_id.", details={"field": "category_id"})
            cat_obj = MaterialCategory.objects.filter(pk=category_id, is_active=True).first()
            if cat_obj is None:
                raise BulkOrganizeValidationError(
                    "Category does not exist or is inactive.",
                    details={"field": "category_id"},
                )
            new_category = cat_obj

    new_record_type = _UNSET
    if record_type is not _UNSET:
        if not isinstance(record_type, str) or record_type.strip() not in Material.RecordType.values:
            raise BulkOrganizeValidationError(
                "Invalid record_type.",
                details={"field": "record_type", "allowed": list(Material.RecordType.values)},
            )
        new_record_type = record_type.strip()

    new_doc_date = _UNSET
    if document_date is not _UNSET:
        if document_date is None or document_date == "":
            new_doc_date = None
        elif isinstance(document_date, date):
            new_doc_date = document_date
        elif isinstance(document_date, str):
            parsed_dd = parse_safe_date(document_date)
            if parsed_dd is None:
                raise BulkOrganizeValidationError(
                    "document_date must be YYYY-MM-DD.",
                    details={"field": "document_date"},
                )
            new_doc_date = parsed_dd
        else:
            raise BulkOrganizeValidationError(
                "document_date must be YYYY-MM-DD.",
                details={"field": "document_date"},
            )

    add_gids = _dedupe_positive_ints(add_group_ids, field_name="add_group_ids")
    remove_gids = _dedupe_positive_ints(remove_group_ids, field_name="remove_group_ids")
    set_gids: list[int] | None = None
    if set_group_ids is not _UNSET:
        if set_group_ids is None:
            raise BulkOrganizeValidationError("set_group_ids cannot be empty.", details={"field": "set_group_ids"})
        set_gids = _dedupe_positive_ints(set_group_ids, field_name="set_group_ids")
        if not set_gids:
            raise BulkOrganizeValidationError("set_group_ids cannot be empty.", details={"field": "set_group_ids"})

    allowed_groups_qs = (
        ArchiveGroup.objects.filter(is_active=True) if is_admin else accessible_groups(user, token=token)
    )
    allowed_collections_qs = accessible_collections(user, token=token).filter(groups__in=allowed_groups_qs).distinct()

    all_op_group_ids = list(dict.fromkeys(add_gids + remove_gids + (set_gids or [])))
    op_groups_by_id: dict[int, ArchiveGroup] = {}
    if all_op_group_ids:
        op_groups_by_id = {g.pk: g for g in allowed_groups_qs.filter(pk__in=all_op_group_ids)}
        if len(op_groups_by_id) != len(all_op_group_ids):
            raise BulkOrganizeNotFoundError("One or more groups not found.")

    add_cids = _dedupe_positive_ints(add_collection_ids, field_name="add_collection_ids")
    remove_cids = _dedupe_positive_ints(remove_collection_ids, field_name="remove_collection_ids")
    all_op_col_ids = list(dict.fromkeys(add_cids + remove_cids))
    op_cols_by_id: dict[int, MaterialCollection] = {}
    if all_op_col_ids:
        if allowed_collection_id_set is not None:
            allowed_op_col_ids = [pk for pk in all_op_col_ids if pk in allowed_collection_id_set]
            op_cols_by_id = (
                {c.pk: c for c in MaterialCollection.objects.filter(is_active=True, pk__in=allowed_op_col_ids)}
                if allowed_op_col_ids
                else {}
            )
        else:
            op_cols_by_id = {c.pk: c for c in allowed_collections_qs.filter(pk__in=all_op_col_ids)}
        if len(op_cols_by_id) != len(all_op_col_ids):
            raise BulkOrganizeNotFoundError("One or more collections not found.")

    has_tag_op = set_tags is not _UNSET or add_tags is not None or remove_tags is not None
    has_mutation_op = bool(
        target_folder is not None
        or new_category is not _UNSET
        or new_record_type is not _UNSET
        or new_doc_date is not _UNSET
        or all_op_group_ids
        or all_op_col_ids
        or has_tag_op
    )
    if not has_mutation_op:
        raise BulkOrganizeValidationError("No organize operations specified.", details={"field": "operations"})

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
                raise BulkOrganizeNotFoundError("Target folder not found.", details={"field": "folder_id"})
            if locked_target.group_id != target_folder.group_id:
                raise BulkOrganizeConflictError(
                    [
                        {
                            "folder_id": locked_target.pk,
                            "reason": "target_folder_group_changed",
                            "current_updated_at": locked_target.updated_at.isoformat()
                            if locked_target.updated_at
                            else None,
                            "current_version_token": version_token_for_datetime(locked_target.updated_at),
                        }
                    ],
                    message="Target folder group changed concurrently.",
                )
            if not is_admin and not can_publish_to_group(user, locked_target.group, token=token):
                raise BulkOrganizePermissionError(
                    "You do not have permission to move materials into this folder.",
                    details={"field": "folder_id", "group_id": locked_target.group_id},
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
        visible_ids = set(accessible_materials(user, token=token).filter(pk__in=item_pks).values_list("pk", flat=True))
        if (
            len(locked_items) != len(item_pks)
            or len(visible_ids) != len(item_pks)
            or any(item.folder_id and item.folder.deleted_at is not None for item in locked_items)
        ):
            raise BulkOrganizeNotFoundError("One or more materials not found.")

        managed_ids = managed_group_id_set(user, token=token)
        for item in locked_items:
            if not can_manage_material(user, item, managed_group_ids=managed_ids, token=token):
                raise BulkOrganizePermissionError(
                    f"You do not have permission to manage material {item.pk}.",
                    details={"material_id": item.pk},
                )

        locked_by_pk = {item.pk: item for item in locked_items}
        conflicts: list[dict] = []
        for mat_id, raw_expected in parsed_items:
            if not require_expected_updated_at and (raw_expected is None or raw_expected == ""):
                continue
            item = locked_by_pk[mat_id]
            matched, reason = matches_version_token(raw_expected, item.updated_at)
            if not matched:
                conflicts.append(
                    {
                        "material_id": item.pk,
                        "reason": reason,
                        "expected_updated_at": raw_expected if raw_expected not in (None, "") else None,
                        "current_updated_at": item.updated_at.isoformat() if item.updated_at else None,
                        "current_version_token": version_token_for_datetime(item.updated_at),
                        "material": item,
                    }
                )
        if conflicts:
            raise BulkOrganizeConflictError(conflicts)

        if target_folder is not None:
            cross_items = [
                item
                for item in locked_items
                if (item.folder_id is not None and item.folder.group_id != target_folder.group_id)
                or (item.folder_id is None and target_folder.group_id not in {g.pk for g in item.groups.all()})
            ]
            if cross_items:
                if not (user.is_staff or user.is_superuser):
                    raise BulkOrganizePermissionError(
                        "Cross-project folder moves require staff or superuser privileges."
                    )
                if not authorization_confirmed:
                    raise BulkOrganizeValidationError(
                        "Cross-project folder move changes group authorization; set authorization_confirmed=true.",
                        details={"reason": "authorization_confirmation_required"},
                    )

        all_candidate_col_ids = set(add_cids) | {c.pk for item in locked_items for c in item.collections.all()}
        col_group_map: dict[int, set[int]] = {}
        if all_candidate_col_ids:
            for col_id, grp_id in MaterialCollection.groups.through.objects.filter(
                materialcollection_id__in=all_candidate_col_ids
            ).values_list("materialcollection_id", "archivegroup_id"):
                col_group_map.setdefault(col_id, set()).add(grp_id)

        planned: list[dict] = []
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

            if set_gids is not None:
                if not is_admin:
                    for pk in set_gids:
                        if pk not in existing_group_ids and not can_publish_to_group(
                            user, op_groups_by_id[pk], token=token
                        ):
                            raise BulkOrganizePermissionError(
                                f"You do not have permission to publish or add materials to group {pk}.",
                                details={"material_id": item.pk, "field": "set_group_ids", "group_id": pk},
                            )
                preserved = {
                    pk: g for pk, g in current_groups.items() if not is_admin and pk not in allowed_group_id_set
                }
                final_groups = {**preserved, **{pk: op_groups_by_id[pk] for pk in set_gids}}
            else:
                if not is_admin:
                    for pk in add_gids:
                        if pk not in existing_group_ids and not can_publish_to_group(
                            user, op_groups_by_id[pk], token=token
                        ):
                            raise BulkOrganizePermissionError(
                                f"You do not have permission to publish or add materials to group {pk}.",
                                details={"material_id": item.pk, "field": "add_group_ids", "group_id": pk},
                            )
                final_groups = dict(current_groups)
                for pk in add_gids:
                    final_groups[pk] = op_groups_by_id[pk]
                for pk in remove_gids:
                    final_groups.pop(pk, None)

            if not final_groups:
                raise BulkOrganizeValidationError(
                    f"Material {item.pk} would have no remaining groups.",
                    details={"material_id": item.pk, "field": "groups"},
                )
            if final_folder is not None and final_folder.group_id not in final_groups:
                raise BulkOrganizeValidationError(
                    f"Material {item.pk} cannot remove folder group {final_folder.group_id}.",
                    details={"material_id": item.pk, "folder_group_id": final_folder.group_id},
                )

            final_cols = dict(current_cols)
            for pk in add_cids:
                final_cols[pk] = op_cols_by_id[pk]
            for pk in remove_cids:
                final_cols.pop(pk, None)

            final_group_id_set = set(final_groups.keys())
            for col in final_cols.values():
                if not (col_group_map.get(col.pk, set()) & final_group_id_set):
                    raise BulkOrganizeValidationError(
                        f"Collection {col.pk} is incompatible with final groups for material {item.pk}.",
                        details={"material_id": item.pk, "collection_id": col.pk},
                    )

            final_tags = item.tags
            if has_tag_op:
                final_tags = merge_tags_value(
                    item.tags,
                    add_raw=add_tags,
                    remove_raw=remove_tags,
                    set_raw=None if set_tags is _UNSET else set_tags,
                )

            final_category = new_category if new_category is not _UNSET else item.category
            final_record_type = new_record_type if new_record_type is not _UNSET else item.record_type
            if final_record_type == Material.RecordType.PUBLICATION:
                final_document_date = None
            elif new_doc_date is not _UNSET:
                final_document_date = new_doc_date
            else:
                final_document_date = item.document_date

            final_group_list = list(final_groups.values())
            final_col_list = list(final_cols.values())
            before_plan = {
                "folder_id": item.folder_id,
                "category_id": item.category_id,
                "record_type": item.record_type,
                "document_date": item.document_date.isoformat() if item.document_date else None,
                "group_ids": sorted(existing_group_ids),
                "collection_ids": sorted(c.pk for c in item.collections.all()),
                "tags": item.tags,
            }
            after_plan = {
                "folder_id": final_folder.pk if final_folder else None,
                "category_id": final_category.pk if final_category else None,
                "record_type": final_record_type,
                "document_date": final_document_date.isoformat() if final_document_date else None,
                "group_ids": sorted(g.pk for g in final_group_list),
                "collection_ids": sorted(c.pk for c in final_col_list),
                "tags": final_tags,
            }
            planned.append(
                {
                    "item": item,
                    "final_folder": final_folder,
                    "final_category": final_category,
                    "final_record_type": final_record_type,
                    "final_document_date": final_document_date,
                    "final_tags": final_tags,
                    "final_groups": final_group_list,
                    "final_cols": final_col_list,
                    "exposes_public": requires_public_exposure_confirmation(list(item.groups.all()), final_group_list),
                    "before": before_plan,
                    "after": after_plan,
                    "diff": build_audit_diff(before_plan, after_plan),
                }
            )

        exposed_material_ids = [plan["item"].pk for plan in planned if plan["exposes_public"]]
        if dry_run:
            return {
                "dry_run": True,
                "item_count": len(planned),
                "public_exposure_confirmation_required": bool(exposed_material_ids),
                "exposed_material_ids": exposed_material_ids,
                "planned_items": planned,
                "access_sets": resolved_access_sets,
            }

        if exposed_material_ids and not confirm_public:
            public_groups: dict[int, ArchiveGroup] = {}
            for plan in planned:
                if plan["exposes_public"]:
                    for grp in plan["final_groups"]:
                        if grp.is_public:
                            public_groups[grp.pk] = grp
            raise BulkOrganizePublicConfirmationError(exposed_material_ids, list(public_groups.values()))

        material_ids: list[int] = []
        version_ids: list[int] = []
        updated_items: list[Material] = []
        for plan in planned:
            item = plan["item"]
            item.folder = plan["final_folder"]
            item.category = plan["final_category"]
            item.record_type = plan["final_record_type"]
            item.document_date = plan["final_document_date"]
            item.tags = plan["final_tags"]
            item.save(update_fields=["folder", "category", "record_type", "document_date", "tags", "updated_at"])
            item.groups.set(plan["final_groups"])
            item.collections.set(plan["final_cols"])
            audit_details = {
                "folder_id": item.folder_id,
                "category_id": item.category_id,
                "record_type": item.record_type,
                "document_date": item.document_date.isoformat() if item.document_date else None,
                "group_ids": sorted(g.pk for g in plan["final_groups"]),
                "collection_ids": sorted(c.pk for c in plan["final_cols"]),
                **plan["diff"],
            }
            if audit_fn is not None:
                audit_fn(item, audit_details)
            else:
                AuditLog.objects.create(
                    actor=user,
                    action="material.batch_organize",
                    object_type="Material",
                    object_id=str(item.pk),
                    details=audit_details,
                )
            material_ids.append(item.pk)
            if item.current_version_id:
                version_ids.append(item.current_version_id)
            updated_items.append(item)

        if material_ids and enqueue_index_fn is not None:
            transaction.on_commit(
                lambda mids=material_ids, vids=version_ids, fn=enqueue_index_fn: fn(mids, version_ids=vids)
            )

    return {
        "dry_run": False,
        "updated_count": len(updated_items),
        "material_ids": material_ids,
        "version_ids": version_ids,
        "items": updated_items,
        "diffs": [plan["diff"] for plan in planned],
        "access_sets": resolved_access_sets,
    }


__all__ = [
    "MAX_BULK_ORGANIZE_ITEMS",
    "MAX_FOLDER_DEPTH",
    "MAX_FOLDER_PATH_LENGTH",
    "MAX_TAGS_LENGTH",
    "MAX_VERSION_CHANGE_NOTE_LENGTH",
    "MAX_VERSION_LABEL_LENGTH",
    "BulkOrganizeConflictError",
    "BulkOrganizeError",
    "BulkOrganizeNotFoundError",
    "BulkOrganizePermissionError",
    "BulkOrganizePublicConfirmationError",
    "BulkOrganizeValidationError",
    "annotate_folder_material_counts",
    "apply_material_star",
    "can_retry_material_version",
    "create_material_version_with_notes",
    "execute_bulk_organize",
    "find_accessible_hash_matches",
    "folder_depth_and_path",
    "folder_material_counts",
    "matches_version_token",
    "merge_tags_value",
    "normalize_tags_value",
    "normalize_version_notes",
    "replace_material_version",
    "resolve_bulk_tag_operations",
    "restore_folder_batch",
    "restore_material_version",
    "restore_single_material",
    "soft_delete_folder_subtree",
    "soft_delete_material",
    "subtree_max_depth_and_path",
    "user_access_sets",
    "validate_folder_depth_and_path",
    "validate_subtree_depth_and_path",
    "version_token_for_datetime",
]
