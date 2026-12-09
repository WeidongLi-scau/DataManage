from datetime import date, timedelta
import logging
import re
import uuid

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..models import (
    ArchiveGroup,
    AuditLog,
    CollectionItem,
    Folder,
    GroupMembership,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    Notification,
    StarredMaterial,
    Tag,
    build_unique_tag_slug,
    normalize_tag_name,
    sync_material_tag_items,
)
from ..permissions import (
    _UNSET,
    ROLE_CONTRIBUTOR,
    ROLE_EDITOR,
    ROLE_MANAGER,
    _material_is_locked,
    _user_role_map_for_groups,
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_cross_group_move,
    can_edit_material,
    can_lock_object,
    can_manage_group_membership,
    can_manage_material,
    can_publish_to_group,
    can_transfer_group_ownership,
    can_write_folder,
    find_accessible_hash_matches,
    is_restricted_security_role,
    managed_group_id_set,
    requires_public_exposure_confirmation,
    sync_group_membership_m2ms,
    user_group_role,
)
from ..templatetags.library_extras import split_tags
from . import uploads as uploads_service
from .audit import build_audit_diff
from .diff import diff_material_versions
from .folders import (
    MAX_FOLDER_DEPTH,
    MAX_FOLDER_PATH_LENGTH,
    annotate_folder_material_counts,
    apply_folder_template,
    folder_depth_and_path,
    folder_material_counts,
    subtree_max_depth_and_path,
    validate_folder_depth_and_path,
    validate_subtree_depth_and_path,
    visible_folders,
)
from .search import enqueue_index_materials, sync_version_text_chunks
from .validation import COLLECTION_CURATOR_NOTE_MAX_LENGTH, parse_safe_date, strip_nul

logger = logging.getLogger(__name__)

MAX_VERSION_CHANGE_NOTE_LENGTH = 300
MAX_VERSION_LABEL_LENGTH = 64
MAX_BULK_ORGANIZE_ITEMS = 200
MAX_TAGS_LENGTH = 500
MAX_DUE_NOTE_LENGTH = 255
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@.-])@([A-Za-z0-9_.+-]{1,150})")


def _safe_reverse_path(viewname: str, *args) -> str:
    try:
        return reverse(viewname, args=args)
    except NoReverseMatch:
        return ""


def _primary_material_group(material: Material) -> ArchiveGroup | None:
    if material.folder_id and material.folder is not None and material.folder.group_id:
        return material.folder.group
    for grp in material.groups.all():
        if grp.is_active:
            return grp
    return None


def _dispatch_notification_safe(
    *,
    recipient,
    actor=None,
    group=None,
    material=None,
    kind: str,
    title: str,
    body: str = "",
    link_url: str = "",
    metadata: dict | None = None,
) -> None:
    if recipient is None or not getattr(recipient, "pk", None) or not getattr(recipient, "is_active", False):
        return
    if actor is not None and getattr(actor, "pk", None) == recipient.pk:
        return
    try:
        if material is not None:
            if not accessible_materials(recipient).filter(pk=material.pk).exists():
                return
        elif group is not None:
            if not accessible_groups(recipient).filter(pk=group.pk).exists():
                return

        notifications_service = None
        try:
            from . import notifications as notifications_service
        except Exception:
            notifications_service = None

        if notifications_service is not None:
            for fn_name in ("create_notification", "emit_notification", "notify_user"):
                fn = getattr(notifications_service, fn_name, None)
                if callable(fn):
                    try:
                        fn(
                            recipient=recipient,
                            actor=actor if getattr(actor, "pk", None) else None,
                            group=group,
                            material=material,
                            kind=kind,
                            title=title[:200],
                            body=body,
                            link_url=link_url[:500],
                            metadata=metadata or {},
                        )
                        return
                    except TypeError:
                        continue

        Notification.objects.create(
            recipient=recipient,
            actor=actor if getattr(actor, "pk", None) else None,
            group=group,
            material=material,
            kind=kind,
            title=title[:200],
            body=body,
            link_url=link_url[:500],
            metadata=metadata or {},
        )
    except Exception:
        logger.warning("Failed to dispatch notification kind=%s recipient=%s", kind, getattr(recipient, "pk", None))


def notify_annotation_activity(annotation, *, actor=None) -> list[int]:
    """Emit ACL-verified @mention and parent-reply notifications for a MaterialAnnotation."""
    if annotation is None or not getattr(annotation, "pk", None) or not getattr(annotation, "material_id", None):
        return []
    material = annotation.material
    actor_user = actor or annotation.author
    primary_group = _primary_material_group(material)
    link_url = _safe_reverse_path("material_detail", material.pk)
    if link_url:
        link_url = f"{link_url}#annotations-section"
    notified_ids: list[int] = []
    seen_recipients: set[int] = set()

    raw_usernames = list(dict.fromkeys(_MENTION_RE.findall(annotation.body or "")))
    if raw_usernames:
        user_model = get_user_model()
        mentioned_users = list(user_model.objects.filter(username__in=raw_usernames[:50], is_active=True))
        for target_user in mentioned_users:
            if actor_user is not None and target_user.pk == getattr(actor_user, "pk", None):
                continue
            if target_user.pk in seen_recipients:
                continue
            if not accessible_materials(target_user).filter(pk=material.pk).exists():
                continue
            seen_recipients.add(target_user.pk)
            _dispatch_notification_safe(
                recipient=target_user,
                actor=actor_user,
                group=primary_group,
                material=material,
                kind=Notification.Kind.MENTION,
                title=f"在「{material.title[:120]}」的批注中提及了你",
                body=(annotation.body or "")[:300],
                link_url=link_url,
                metadata={"annotation_id": annotation.pk, "version_number": annotation.version_number},
            )
            notified_ids.append(target_user.pk)

    if annotation.parent_id and annotation.parent is not None and annotation.parent.author_id:
        parent_author = annotation.parent.author
        if (
            parent_author is not None
            and parent_author.is_active
            and parent_author.pk not in seen_recipients
            and (actor_user is None or parent_author.pk != getattr(actor_user, "pk", None))
            and accessible_materials(parent_author).filter(pk=material.pk).exists()
        ):
            seen_recipients.add(parent_author.pk)
            _dispatch_notification_safe(
                recipient=parent_author,
                actor=actor_user,
                group=primary_group,
                material=material,
                kind=Notification.Kind.ANNOTATION_REPLY,
                title=f"回复了你在「{material.title[:120]}」的批注",
                body=(annotation.body or "")[:300],
                link_url=link_url,
                metadata={
                    "annotation_id": annotation.pk,
                    "parent_id": annotation.parent_id,
                    "version_number": annotation.version_number,
                },
            )
            notified_ids.append(parent_author.pk)

    return notified_ids


def user_access_sets(user, *, token=None):
    is_unrestricted = bool(
        (user.is_staff or user.is_superuser)
        and not is_restricted_security_role(user)
        and not (token is not None and token.is_group_scoped)
    )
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
        if (user.is_staff or user.is_superuser) and not is_restricted_security_role(user):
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
        if not is_admin and not can_write_folder(user, target_folder, token=token):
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
    allowed_collections_qs = accessible_collections(user, token=token).distinct()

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
            if not is_admin and not can_write_folder(user, locked_target, token=token):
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
                if not ((user.is_staff or user.is_superuser) and not is_restricted_security_role(user)):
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
                col_groups = col_group_map.get(col.pk, set())
                if col_groups and not (col_groups & final_group_id_set):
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


def _schedule_material_reindex(material_ids: list[int], version_ids: list[int] | None = None, enqueue_index_fn=None):
    if not material_ids:
        return
    if enqueue_index_fn is not None:
        transaction.on_commit(
            lambda mids=list(material_ids), vids=list(version_ids or []), fn=enqueue_index_fn: fn(
                mids, version_ids=vids
            )
        )
    else:
        transaction.on_commit(lambda mids=list(material_ids): enqueue_index_materials(mids))


def cross_group_move_material(
    user,
    material: Material,
    target_group: ArchiveGroup,
    *,
    target_folder: Folder | None = None,
    shared_group_mode: str = "replace",
    expected_updated_at: str | None = None,
    confirm_public: bool = False,
    token=None,
    enqueue_index_fn=None,
) -> dict:
    """Move a material across groups with dual-manager ACL and explicit shared_group_mode."""
    mode = (shared_group_mode or "replace").strip().lower()
    if mode not in {"replace", "preserve", "append_source"}:
        raise BulkOrganizeValidationError(
            f"Unsupported shared_group_mode: {shared_group_mode}.",
            details={"field": "shared_group_mode", "allowed": ["replace", "preserve", "append_source"]},
        )
    if target_group is None or not target_group.is_active:
        raise BulkOrganizeNotFoundError("Target group not found.", details={"field": "target_group_id"})
    if target_folder is not None and (
        target_folder.group_id != target_group.pk or target_folder.deleted_at is not None
    ):
        raise BulkOrganizeValidationError(
            "Target folder does not belong to target group or is deleted.",
            details={"field": "target_folder_id"},
        )

    is_admin = bool(
        (user.is_staff or user.is_superuser)
        and not is_restricted_security_role(user)
        and not (token is not None and token.is_group_scoped)
    )

    with transaction.atomic():
        group_ids_to_lock = sorted(
            {target_group.pk}
            | ({material.folder.group_id} if material.folder_id and material.folder else set())
            | set(ArchiveGroup.objects.filter(materials=material.pk).values_list("pk", flat=True))
        )
        locked_groups = {
            g.pk: g for g in ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk")
        }
        locked_target_group = locked_groups.get(target_group.pk)
        if locked_target_group is None or not locked_target_group.is_active:
            raise BulkOrganizeNotFoundError("Target group not found.", details={"field": "target_group_id"})

        folder_ids_to_lock = sorted(
            ({material.folder_id} if material.folder_id else set())
            | ({target_folder.pk} if target_folder is not None else set())
        )
        locked_folders = (
            {f.pk: f for f in Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk")}
            if folder_ids_to_lock
            else {}
        )
        locked_target_folder = None
        if target_folder is not None:
            locked_target_folder = locked_folders.get(target_folder.pk)
            if (
                locked_target_folder is None
                or locked_target_folder.deleted_at is not None
                or locked_target_folder.group_id != locked_target_group.pk
            ):
                raise BulkOrganizeNotFoundError("Target folder not found.", details={"field": "target_folder_id"})

        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "current_version")
            .prefetch_related("groups", "collections")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(user, token=token).filter(pk=locked.pk).exists()
        ):
            raise BulkOrganizeNotFoundError("Material not found.", details={"material_id": material.pk})

        if expected_updated_at is not None:
            matched, reason = matches_version_token(expected_updated_at, locked.updated_at)
            if not matched:
                raise BulkOrganizeConflictError(
                    [
                        {
                            "material_id": locked.pk,
                            "reason": reason,
                            "expected_updated_at": expected_updated_at,
                            "current_updated_at": locked.updated_at.isoformat() if locked.updated_at else None,
                            "current_version_token": version_token_for_datetime(locked.updated_at),
                        }
                    ]
                )

        active_groups = [g for g in locked.groups.all() if g.is_active]
        source_group = locked.folder.group if locked.folder_id else (active_groups[0] if active_groups else None)
        if source_group is None:
            raise BulkOrganizeValidationError(
                "Material has no active source group.", details={"material_id": locked.pk}
            )

        if not is_admin:
            if not can_cross_group_move(user, source_group, locked_target_group, token=token):
                raise BulkOrganizePermissionError(
                    "Cross-group move requires manager permissions in both source and target groups.",
                    details={"source_group_id": source_group.pk, "target_group_id": locked_target_group.pk},
                )
            if mode == "replace":
                managed_ids = managed_group_id_set(user, token=token) or set()
                if any(g.pk not in managed_ids for g in active_groups):
                    raise BulkOrganizePermissionError(
                        "Replace mode cannot remove groups you do not manage.",
                        details={"material_id": locked.pk},
                    )
            if locked_target_folder is not None and not can_write_folder(user, locked_target_folder, token=token):
                raise BulkOrganizePermissionError(
                    "You do not have permission to move materials into the target folder.",
                    details={"field": "target_folder_id"},
                )

        before_groups = list(locked.groups.all())
        if mode == "replace":
            after_groups_map = {locked_target_group.pk: locked_target_group}
        elif mode == "preserve":
            after_groups_map = {g.pk: g for g in before_groups if g.pk != source_group.pk}
            after_groups_map[locked_target_group.pk] = locked_target_group
        else:  # append_source
            after_groups_map = {g.pk: g for g in before_groups}
            after_groups_map[locked_target_group.pk] = locked_target_group

        after_groups = list(after_groups_map.values())
        if requires_public_exposure_confirmation(before_groups, after_groups) and not confirm_public:
            raise BulkOrganizePublicConfirmationError(
                [locked.pk],
                [g for g in after_groups if g.is_public],
            )

        after_group_ids = set(after_groups_map.keys())
        current_cols = list(locked.collections.all())
        col_group_map: dict[int, set[int]] = {}
        if current_cols:
            for cid, gid in MaterialCollection.groups.through.objects.filter(
                materialcollection_id__in=[c.pk for c in current_cols]
            ).values_list("materialcollection_id", "archivegroup_id"):
                col_group_map.setdefault(cid, set()).add(gid)
        compatible_cols = [
            col for col in current_cols if not col_group_map.get(col.pk) or (col_group_map[col.pk] & after_group_ids)
        ]

        before_snapshot = {
            "folder_id": locked.folder_id,
            "group_ids": sorted(g.pk for g in before_groups),
            "collection_ids": sorted(c.pk for c in current_cols),
        }
        locked.folder = locked_target_folder
        locked.save(update_fields=["folder", "updated_at"])
        locked.groups.set(after_groups)
        locked.collections.set(compatible_cols)

        after_snapshot = {
            "folder_id": locked.folder_id,
            "group_ids": sorted(g.pk for g in after_groups),
            "collection_ids": sorted(c.pk for c in compatible_cols),
        }
        AuditLog.objects.create(
            actor=user,
            action="material.cross_group_move",
            object_type="Material",
            object_id=str(locked.pk),
            details={
                "source_group_id": source_group.pk,
                "target_group_id": locked_target_group.pk,
                "shared_group_mode": mode,
                **build_audit_diff(before_snapshot, after_snapshot),
            },
        )
        vids = [locked.current_version_id] if locked.current_version_id else []
        _schedule_material_reindex([locked.pk], vids, enqueue_index_fn=enqueue_index_fn)

    return {
        "material": locked,
        "source_group_id": source_group.pk,
        "target_group_id": locked_target_group.pk,
        "shared_group_mode": mode,
        "group_ids": after_snapshot["group_ids"],
        "folder_id": locked.folder_id,
    }


def manage_group_membership(
    actor,
    group: ArchiveGroup,
    target_user,
    role: str | None,
    *,
    token=None,
) -> dict:
    """Create, update, or remove a GroupMembership with last-manager protection and M2M sync."""
    if group is None or not group.is_active:
        raise BulkOrganizeNotFoundError("Group not found.")
    if target_user is None or not getattr(target_user, "pk", None):
        raise BulkOrganizeNotFoundError("Target user not found.")
    if not can_manage_group_membership(actor, group, token=token):
        raise BulkOrganizePermissionError("Only group managers or staff can manage memberships.")

    raw_role = (role or "").strip().lower()
    if raw_role in {"", "none", "remove"}:
        target_role = None
    elif raw_role in GroupMembership.Role.values:
        target_role = raw_role
    else:
        raise BulkOrganizeValidationError(
            f"Invalid role: {role}.",
            details={"field": "role", "allowed": list(GroupMembership.Role.values)},
        )

    if target_role is not None and not getattr(target_user, "is_active", False):
        raise BulkOrganizeValidationError("Cannot assign a group role to an inactive user.", details={"field": "user"})

    with transaction.atomic():
        locked_group = ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        if not locked_group.is_active:
            raise BulkOrganizeNotFoundError("Group not found.")

        existing = GroupMembership.objects.filter(group=locked_group, user=target_user).first()
        if existing is not None:
            before_role = existing.role
        elif locked_group.managers.filter(pk=target_user.pk).exists():
            before_role = ROLE_MANAGER
        elif locked_group.members.filter(pk=target_user.pk).exists():
            before_role = ROLE_CONTRIBUTOR
        else:
            before_role = None

        if before_role == ROLE_MANAGER and target_role != ROLE_MANAGER:
            # Ensure we count active managers from both GroupMembership and legacy M2M without membership override
            gm_manager_ids = set(
                GroupMembership.objects.filter(
                    group=locked_group,
                    role=ROLE_MANAGER,
                    user__is_active=True,
                )
                .exclude(user=target_user)
                .values_list("user_id", flat=True)
            )
            non_mgr_gm_ids = set(
                GroupMembership.objects.filter(group=locked_group)
                .exclude(role=ROLE_MANAGER)
                .values_list("user_id", flat=True)
            )
            legacy_mgr_ids = (
                set(
                    locked_group.managers.filter(is_active=True).exclude(pk=target_user.pk).values_list("pk", flat=True)
                )
                - non_mgr_gm_ids
            )
            if not (gm_manager_ids | legacy_mgr_ids):
                raise BulkOrganizeValidationError(
                    "项目组至少需要保留一名有效负责人，无法降级或移除最后一位负责人。",
                    details={"field": "role", "reason": "last_manager"},
                )

        if target_role is None:
            GroupMembership.objects.filter(group=locked_group, user=target_user).delete()
        else:
            GroupMembership.objects.update_or_create(
                group=locked_group,
                user=target_user,
                defaults={"role": target_role},
            )

        sync_group_membership_m2ms(locked_group)
        AuditLog.objects.create(
            actor=actor,
            action="group.membership.update",
            object_type="ArchiveGroup",
            object_id=str(locked_group.pk),
            details={
                "group_id": locked_group.pk,
                "target_user_id": target_user.pk,
                "target_username": target_user.username,
                **build_audit_diff({"role": before_role}, {"role": target_role}),
            },
        )

    return {
        "group_id": group.pk,
        "user_id": target_user.pk,
        "before_role": before_role,
        "after_role": target_role,
    }


def batch_transfer_material_ownership(
    actor,
    group: ArchiveGroup,
    from_user,
    to_user,
    *,
    material_ids: list[int] | tuple[int, ...] | None = None,
    token=None,
    enqueue_index_fn=None,
) -> dict:
    """Batch-transfer material uploaded_by ownership inside a managed group."""
    if group is None or not group.is_active:
        raise BulkOrganizeNotFoundError("Group not found.")
    if from_user is None or to_user is None:
        raise BulkOrganizeValidationError("Source and target users are required.")
    if not getattr(to_user, "is_active", False):
        raise BulkOrganizeValidationError("Target owner must be an active user.", details={"field": "to_user"})
    if not can_transfer_group_ownership(actor, group, token=token):
        raise BulkOrganizePermissionError("Only group managers or staff can transfer material ownership.")

    to_role = user_group_role(to_user, group)
    if not (
        ((to_user.is_staff or to_user.is_superuser) and not is_restricted_security_role(to_user))
        or to_role in {ROLE_CONTRIBUTOR, ROLE_EDITOR, ROLE_MANAGER}
    ):
        raise BulkOrganizeValidationError(
            "目标接收人须为当前项目组的协作成员、编辑者或负责人。",
            details={"field": "to_user", "group_id": group.pk},
        )

    is_admin = bool(
        (actor.is_staff or actor.is_superuser)
        and not is_restricted_security_role(actor)
        and not (token is not None and token.is_group_scoped)
    )
    managed_ids = None if is_admin else (managed_group_id_set(actor, token=token) or set())

    with transaction.atomic():
        ArchiveGroup.objects.select_for_update().get(pk=group.pk)
        qs = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder")
            .prefetch_related("groups")
            .filter(
                deleted_at__isnull=True,
                groups=group,
                uploaded_by=from_user,
            )
            .order_by("pk")
        )
        if material_ids is not None:
            parsed_ids = _dedupe_positive_ints(list(material_ids), field_name="material_ids")
            qs = qs.filter(pk__in=parsed_ids)

        candidates = list(qs)
        if not is_admin:
            eligible: list[Material] = []
            for mat in candidates:
                active_gids = {g.pk for g in mat.groups.all() if g.is_active}
                if not active_gids or not active_gids.issubset(managed_ids):
                    continue
                if mat.folder_id and mat.folder and mat.folder.group_id not in managed_ids:
                    continue
                eligible.append(mat)
            candidates = eligible

        if material_ids is not None and len(candidates) != len(set(material_ids)):
            raise BulkOrganizeNotFoundError("One or more specified materials are missing or out of managed scope.")

        now = timezone.now()
        updated_ids: list[int] = []
        version_ids: list[int] = []
        for mat in candidates:
            before_owner = mat.uploaded_by_id
            mat.uploaded_by = to_user
            mat.updated_at = now
            updated_ids.append(mat.pk)
            if mat.current_version_id:
                version_ids.append(mat.current_version_id)
            AuditLog.objects.create(
                actor=actor,
                action="material.ownership.transfer",
                object_type="Material",
                object_id=str(mat.pk),
                details={
                    "group_id": group.pk,
                    "from_user_id": before_owner,
                    "to_user_id": to_user.pk,
                    **build_audit_diff({"uploaded_by_id": before_owner}, {"uploaded_by_id": to_user.pk}),
                },
            )
        if candidates:
            Material.objects.bulk_update(candidates, ["uploaded_by", "updated_at"])
            _schedule_material_reindex(updated_ids, version_ids, enqueue_index_fn=enqueue_index_fn)
            _dispatch_notification_safe(
                recipient=to_user,
                actor=actor,
                group=group,
                kind=Notification.Kind.OWNERSHIP_TRANSFERRED,
                title=f"已向你移交「{group.name}」的 {len(updated_ids)} 份资料所有权",
                body=f"原上传者 {from_user.username} 名下的 {len(updated_ids)} 份资料已移交给你。",
                link_url=_safe_reverse_path("folder_root", group.pk),
                metadata={
                    "group_id": group.pk,
                    "from_user_id": from_user.pk,
                    "to_user_id": to_user.pk,
                    "material_ids": updated_ids[:50],
                    "transferred_count": len(updated_ids),
                },
            )
            if from_user.pk != to_user.pk:
                _dispatch_notification_safe(
                    recipient=from_user,
                    actor=actor,
                    group=group,
                    kind=Notification.Kind.OWNERSHIP_TRANSFERRED,
                    title=f"你在「{group.name}」的 {len(updated_ids)} 份资料所有权已移交",
                    body=f"已移交给 {to_user.username}。",
                    link_url=_safe_reverse_path("folder_root", group.pk),
                    metadata={
                        "group_id": group.pk,
                        "from_user_id": from_user.pk,
                        "to_user_id": to_user.pk,
                        "material_ids": updated_ids[:50],
                        "transferred_count": len(updated_ids),
                    },
                )

    return {
        "group_id": group.pk,
        "from_user_id": from_user.pk,
        "to_user_id": to_user.pk,
        "transferred_count": len(updated_ids),
        "material_ids": updated_ids,
    }


def _check_lifecycle_transition_permission(
    actor,
    locked_material: Material,
    before_status: str,
    target_status: str,
    *,
    is_admin: bool,
    managed_ids: set[int] | None,
    token=None,
) -> tuple[bool, str | None]:
    if is_admin:
        return True, None

    is_locked = _material_is_locked(locked_material)
    if is_locked and not can_manage_material(actor, locked_material, managed_group_ids=managed_ids, token=token):
        return False, "Material or folder is locked."

    active_gids = {g.pk for g in locked_material.groups.all() if g.is_active}
    is_manager = bool(active_gids) and managed_ids is not None and active_gids.issubset(managed_ids)
    involves_archive = (
        target_status == Material.LifecycleStatus.ARCHIVED or before_status == Material.LifecycleStatus.ARCHIVED
    )
    if involves_archive and not is_manager:
        return False, "Only group managers or staff can archive or unarchive materials."

    role_map = _user_role_map_for_groups(actor, active_gids)
    is_editor_or_manager = bool(active_gids) and all(
        role_map.get(gid) in {ROLE_EDITOR, ROLE_MANAGER} for gid in active_gids
    )
    is_assigned_reviewer = bool(not is_locked and locked_material.assigned_reviewer_id == actor.pk)
    can_edit = can_edit_material(actor, locked_material, managed_group_ids=managed_ids, token=token)

    if not (can_edit or is_assigned_reviewer):
        return False, "You do not have permission to update this material's lifecycle."

    if before_status == target_status:
        return True, None

    if is_assigned_reviewer and not can_edit:
        if before_status != Material.LifecycleStatus.IN_REVIEW or target_status not in {
            Material.LifecycleStatus.APPROVED,
            Material.LifecycleStatus.FINAL,
            Material.LifecycleStatus.DRAFT,
        }:
            return False, "Assigned reviewer can only approve, finalize, or return items currently in review."

    if target_status in {Material.LifecycleStatus.APPROVED, Material.LifecycleStatus.FINAL}:
        can_approve = is_editor_or_manager or (
            is_assigned_reviewer and before_status == Material.LifecycleStatus.IN_REVIEW
        )
        if not can_approve:
            return (
                False,
                "Only the assigned reviewer, group editors, or group managers can approve or finalize materials.",
            )

    return True, None


def _emit_lifecycle_notifications(
    actor,
    material: Material,
    *,
    before_status: str,
    target_status: str,
) -> None:
    if before_status == target_status:
        return
    status_labels = dict(Material.LifecycleStatus.choices)
    before_label = status_labels.get(before_status, before_status)
    after_label = status_labels.get(target_status, target_status)
    primary_group = _primary_material_group(material)
    link_url = _safe_reverse_path("material_detail", material.pk)
    recipients = []
    seen_pks: set[int] = set()
    for candidate in (material.uploaded_by, material.assigned_reviewer):
        if candidate is not None and candidate.pk not in seen_pks:
            seen_pks.add(candidate.pk)
            recipients.append(candidate)
    for recipient in recipients:
        _dispatch_notification_safe(
            recipient=recipient,
            actor=actor,
            group=primary_group,
            material=material,
            kind=Notification.Kind.LIFECYCLE_CHANGED,
            title=f"「{material.title[:120]}」状态已变更为{after_label}",
            body=f"生命周期状态由「{before_label}」变更为「{after_label}」。",
            link_url=link_url,
            metadata={"before": before_status, "after": target_status},
        )


def _resolve_reviewer_user(raw_reviewer, locked_material: Material):
    if raw_reviewer is None or raw_reviewer == "":
        return None
    user_model = get_user_model()
    if isinstance(raw_reviewer, user_model):
        reviewer = raw_reviewer
    elif isinstance(raw_reviewer, bool):
        raise BulkOrganizeValidationError("Invalid assigned_reviewer.", details={"field": "assigned_reviewer"})
    elif isinstance(raw_reviewer, int):
        reviewer = user_model.objects.filter(pk=raw_reviewer).first()
    elif isinstance(raw_reviewer, str) and raw_reviewer.strip().isdigit():
        reviewer = user_model.objects.filter(pk=int(raw_reviewer.strip())).first()
    else:
        raise BulkOrganizeValidationError("Invalid assigned_reviewer.", details={"field": "assigned_reviewer"})

    if reviewer is None or not getattr(reviewer, "is_active", False):
        raise BulkOrganizeValidationError(
            "指派审阅人不存在或已停用。",
            details={"field": "assigned_reviewer"},
        )

    active_groups = [g for g in locked_material.groups.all() if g.is_active]
    active_gids = {g.pk for g in active_groups}
    if locked_material.folder_id and locked_material.folder is not None and locked_material.folder.group.is_active:
        active_gids.add(locked_material.folder.group_id)
        if locked_material.folder.group_id not in {g.pk for g in active_groups}:
            active_groups.append(locked_material.folder.group)
    if not active_gids:
        raise BulkOrganizeValidationError("Material has no active groups.", details={"field": "assigned_reviewer"})

    reviewer_group_ids = set(accessible_groups(reviewer).values_list("pk", flat=True))
    if not active_gids.issubset(reviewer_group_ids):
        raise BulkOrganizeValidationError(
            "指派审阅人必须是该资料所属项目组的有效成员。",
            details={"field": "assigned_reviewer"},
        )
    if not ((reviewer.is_staff or reviewer.is_superuser) and not is_restricted_security_role(reviewer)):
        for grp in active_groups:
            if not grp.is_public and user_group_role(reviewer, grp) is None:
                raise BulkOrganizeValidationError(
                    "指派审阅人必须是该资料所属项目组的有效成员。",
                    details={"field": "assigned_reviewer"},
                )
    return reviewer


def _normalize_due_date_value(raw_due_date) -> date | None:
    if raw_due_date is None or raw_due_date == "":
        return None
    if isinstance(raw_due_date, date):
        return raw_due_date
    if isinstance(raw_due_date, str):
        parsed = parse_safe_date(raw_due_date)
        if parsed is None:
            raise BulkOrganizeValidationError(
                "due_date must be YYYY-MM-DD.",
                details={"field": "due_date"},
            )
        return parsed
    raise BulkOrganizeValidationError("due_date must be YYYY-MM-DD.", details={"field": "due_date"})


def _normalize_due_note_value(raw_due_note) -> str:
    if raw_due_note is None:
        return ""
    if not isinstance(raw_due_note, str):
        raise BulkOrganizeValidationError("due_note must be a string.", details={"field": "due_note"})
    cleaned = strip_nul(raw_due_note).strip()
    if len(cleaned) > MAX_DUE_NOTE_LENGTH:
        raise BulkOrganizeValidationError(
            f"due_note exceeds maximum length of {MAX_DUE_NOTE_LENGTH} characters.",
            details={"field": "due_note", "max_length": MAX_DUE_NOTE_LENGTH},
        )
    return cleaned


def update_material_review_metadata(
    actor,
    material: Material,
    *,
    due_date=_UNSET,
    due_note=_UNSET,
    assigned_reviewer=_UNSET,
    expected_updated_at: str | None = None,
    token=None,
    enqueue_index_fn=None,
) -> Material:
    """Update Material due_date, due_note, and/or assigned_reviewer with ACL, lock, 409, audit & notification."""
    if due_date is _UNSET and due_note is _UNSET and assigned_reviewer is _UNSET:
        raise BulkOrganizeValidationError("No review metadata fields specified.")

    parsed_due_date = _normalize_due_date_value(due_date) if due_date is not _UNSET else _UNSET
    parsed_due_note = _normalize_due_note_value(due_note) if due_note is not _UNSET else _UNSET

    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "uploaded_by", "assigned_reviewer")
            .prefetch_related("groups")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(actor, token=token).filter(pk=locked.pk).exists()
        ):
            raise BulkOrganizeNotFoundError("Material not found.", details={"material_id": material.pk})

        if expected_updated_at is not None:
            matched, reason = matches_version_token(expected_updated_at, locked.updated_at)
            if not matched:
                raise BulkOrganizeConflictError(
                    [
                        {
                            "material_id": locked.pk,
                            "reason": reason,
                            "expected_updated_at": expected_updated_at,
                            "current_updated_at": locked.updated_at.isoformat() if locked.updated_at else None,
                            "current_version_token": version_token_for_datetime(locked.updated_at),
                        }
                    ]
                )

        if not can_edit_material(actor, locked, token=token):
            raise BulkOrganizePermissionError("You do not have permission to update this material's review settings.")

        before_snapshot = {
            "due_date": locked.due_date.isoformat() if locked.due_date else None,
            "due_note": locked.due_note,
            "assigned_reviewer_id": locked.assigned_reviewer_id,
        }
        update_fields: list[str] = []
        reviewer_changed_to = None

        if parsed_due_date is not _UNSET and locked.due_date != parsed_due_date:
            locked.due_date = parsed_due_date
            update_fields.append("due_date")
        if parsed_due_note is not _UNSET and locked.due_note != parsed_due_note:
            locked.due_note = parsed_due_note
            update_fields.append("due_note")
        if assigned_reviewer is not _UNSET:
            resolved_reviewer = _resolve_reviewer_user(assigned_reviewer, locked)
            new_rev_id = resolved_reviewer.pk if resolved_reviewer is not None else None
            if locked.assigned_reviewer_id != new_rev_id:
                locked.assigned_reviewer = resolved_reviewer
                update_fields.append("assigned_reviewer")
                if resolved_reviewer is not None:
                    reviewer_changed_to = resolved_reviewer

        if update_fields:
            locked.save(update_fields=[*update_fields, "updated_at"])
            after_snapshot = {
                "due_date": locked.due_date.isoformat() if locked.due_date else None,
                "due_note": locked.due_note,
                "assigned_reviewer_id": locked.assigned_reviewer_id,
            }
            if "assigned_reviewer" in update_fields:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.reviewer.assign",
                    object_type="Material",
                    object_id=str(locked.pk),
                    details=build_audit_diff(
                        {"assigned_reviewer_id": before_snapshot["assigned_reviewer_id"]},
                        {"assigned_reviewer_id": after_snapshot["assigned_reviewer_id"]},
                    ),
                )
            if "due_date" in update_fields or "due_note" in update_fields:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.update",
                    object_type="Material",
                    object_id=str(locked.pk),
                    details=build_audit_diff(
                        {"due_date": before_snapshot["due_date"], "due_note": before_snapshot["due_note"]},
                        {"due_date": after_snapshot["due_date"], "due_note": after_snapshot["due_note"]},
                    ),
                )
            if reviewer_changed_to is not None:
                primary_group = _primary_material_group(locked)
                due_hint = f"（截止日期：{locked.due_date.isoformat()}）" if locked.due_date else ""
                _dispatch_notification_safe(
                    recipient=reviewer_changed_to,
                    actor=actor,
                    group=primary_group,
                    material=locked,
                    kind=Notification.Kind.REVIEW_ASSIGNED,
                    title=f"指派审阅：{locked.title[:120]}",
                    body=f"{actor.username} 指派你审阅资料「{locked.title}」{due_hint}。",
                    link_url=_safe_reverse_path("material_detail", locked.pk),
                    metadata={
                        "due_date": locked.due_date.isoformat() if locked.due_date else None,
                        "due_note": locked.due_note,
                    },
                )
            vids = [locked.current_version_id] if locked.current_version_id else []
            _schedule_material_reindex([locked.pk], vids, enqueue_index_fn=enqueue_index_fn)

    return locked


def transition_material_lifecycle(
    actor,
    material: Material,
    new_status: str,
    *,
    due_date=_UNSET,
    due_note=_UNSET,
    assigned_reviewer=_UNSET,
    expected_updated_at: str | None = None,
    token=None,
    enqueue_index_fn=None,
) -> Material:
    """Transition Material.lifecycle_status with role/reviewer checks, lock checks, HTTP 409 guard, AuditLog & notifications."""
    target_status = strip_nul(str(new_status or "")).strip().lower()
    if target_status not in Material.LifecycleStatus.values:
        raise BulkOrganizeValidationError(
            f"Unsupported lifecycle_status: {new_status}.",
            details={"field": "lifecycle_status", "allowed": list(Material.LifecycleStatus.values)},
        )

    parsed_due_date = _normalize_due_date_value(due_date) if due_date is not _UNSET else _UNSET
    parsed_due_note = _normalize_due_note_value(due_note) if due_note is not _UNSET else _UNSET

    is_admin = bool(
        (actor.is_staff or actor.is_superuser)
        and not is_restricted_security_role(actor)
        and not (token is not None and token.is_group_scoped)
    )
    managed_ids = None if is_admin else managed_group_id_set(actor, token=token)
    with transaction.atomic():
        if material.folder_id:
            Folder.objects.select_for_update().filter(pk=material.folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "uploaded_by", "assigned_reviewer")
            .prefetch_related("groups")
            .filter(pk=material.pk, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(actor, token=token).filter(pk=locked.pk).exists()
        ):
            raise BulkOrganizeNotFoundError("Material not found.", details={"material_id": material.pk})

        if expected_updated_at is not None:
            matched, reason = matches_version_token(expected_updated_at, locked.updated_at)
            if not matched:
                raise BulkOrganizeConflictError(
                    [
                        {
                            "material_id": locked.pk,
                            "reason": reason,
                            "expected_updated_at": expected_updated_at,
                            "current_updated_at": locked.updated_at.isoformat() if locked.updated_at else None,
                            "current_version_token": version_token_for_datetime(locked.updated_at),
                        }
                    ]
                )

        before_status = locked.lifecycle_status
        allowed, deny_reason = _check_lifecycle_transition_permission(
            actor,
            locked,
            before_status,
            target_status,
            is_admin=is_admin,
            managed_ids=managed_ids,
            token=token,
        )
        if not allowed:
            raise BulkOrganizePermissionError(
                deny_reason or "You do not have permission to update this material's lifecycle.",
                details={"field": "lifecycle_status"},
            )

        update_fields: list[str] = []
        reviewer_changed_to = None
        before_rev_id = locked.assigned_reviewer_id
        before_due_date = locked.due_date.isoformat() if locked.due_date else None
        before_due_note = locked.due_note

        if before_status != target_status:
            locked.lifecycle_status = target_status
            update_fields.append("lifecycle_status")

        if parsed_due_date is not _UNSET or parsed_due_note is not _UNSET or assigned_reviewer is not _UNSET:
            if not can_edit_material(actor, locked, managed_group_ids=managed_ids, token=token):
                raise BulkOrganizePermissionError(
                    "You do not have permission to update this material's review settings."
                )
            if parsed_due_date is not _UNSET and locked.due_date != parsed_due_date:
                locked.due_date = parsed_due_date
                update_fields.append("due_date")
            if parsed_due_note is not _UNSET and locked.due_note != parsed_due_note:
                locked.due_note = parsed_due_note
                update_fields.append("due_note")
            if assigned_reviewer is not _UNSET:
                resolved_reviewer = _resolve_reviewer_user(assigned_reviewer, locked)
                new_rev_id = resolved_reviewer.pk if resolved_reviewer is not None else None
                if locked.assigned_reviewer_id != new_rev_id:
                    locked.assigned_reviewer = resolved_reviewer
                    update_fields.append("assigned_reviewer")
                    if resolved_reviewer is not None:
                        reviewer_changed_to = resolved_reviewer

        if update_fields:
            locked.save(update_fields=[*update_fields, "updated_at"])
            if "lifecycle_status" in update_fields:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.lifecycle.update",
                    object_type="Material",
                    object_id=str(locked.pk),
                    details=build_audit_diff(
                        {"lifecycle_status": before_status},
                        {"lifecycle_status": target_status},
                    ),
                )
                _emit_lifecycle_notifications(
                    actor,
                    locked,
                    before_status=before_status,
                    target_status=target_status,
                )
            if "assigned_reviewer" in update_fields:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.reviewer.assign",
                    object_type="Material",
                    object_id=str(locked.pk),
                    details=build_audit_diff(
                        {"assigned_reviewer_id": before_rev_id},
                        {"assigned_reviewer_id": locked.assigned_reviewer_id},
                    ),
                )
                if reviewer_changed_to is not None:
                    primary_group = _primary_material_group(locked)
                    _dispatch_notification_safe(
                        recipient=reviewer_changed_to,
                        actor=actor,
                        group=primary_group,
                        material=locked,
                        kind=Notification.Kind.REVIEW_ASSIGNED,
                        title=f"指派审阅：{locked.title[:120]}",
                        body=f"{actor.username} 指派你审阅资料「{locked.title}」。",
                        link_url=_safe_reverse_path("material_detail", locked.pk),
                    )
            if "due_date" in update_fields or "due_note" in update_fields:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.update",
                    object_type="Material",
                    object_id=str(locked.pk),
                    details=build_audit_diff(
                        {"due_date": before_due_date, "due_note": before_due_note},
                        {
                            "due_date": locked.due_date.isoformat() if locked.due_date else None,
                            "due_note": locked.due_note,
                        },
                    ),
                )
            vids = [locked.current_version_id] if locked.current_version_id else []
            _schedule_material_reindex([locked.pk], vids, enqueue_index_fn=enqueue_index_fn)

    return locked


def bulk_update_lifecycle(
    materials,
    target_status: str,
    actor,
    *,
    expected_updated_at_map: dict[int, str | None] | None = None,
    require_expected_updated_at: bool = False,
    token=None,
    audit_fn=None,
    enqueue_index_fn=None,
) -> dict:
    """Bulk update Material.lifecycle_status with per-item ACL, lock, 409 guard, AuditLog & notifications."""
    cleaned_status = strip_nul(str(target_status or "")).strip().lower()
    if cleaned_status not in Material.LifecycleStatus.values:
        raise BulkOrganizeValidationError(
            f"Unsupported lifecycle_status: {target_status}.",
            details={"field": "lifecycle_status", "allowed": list(Material.LifecycleStatus.values)},
        )

    parsed_items = _normalize_bulk_items(list(materials))
    if expected_updated_at_map:
        parsed_items = [
            (mat_id, tok if tok is not None else expected_updated_at_map.get(mat_id)) for mat_id, tok in parsed_items
        ]
    item_pks = sorted(mat_id for mat_id, _ in parsed_items)
    is_admin = bool(
        (actor.is_staff or actor.is_superuser)
        and not is_restricted_security_role(actor)
        and not (token is not None and token.is_group_scoped)
    )
    managed_ids = None if is_admin else managed_group_id_set(actor, token=token)

    with transaction.atomic():
        group_ids_to_lock = sorted(
            set(
                Folder.objects.filter(materials__in=item_pks, deleted_at__isnull=True).values_list(
                    "group_id", flat=True
                )
            )
            | set(ArchiveGroup.objects.filter(materials__in=item_pks).values_list("pk", flat=True))
        )
        if group_ids_to_lock:
            list(ArchiveGroup.objects.select_for_update().filter(pk__in=group_ids_to_lock).order_by("pk"))

        folder_ids_to_lock = sorted(
            set(Material.objects.filter(pk__in=item_pks, folder__isnull=False).values_list("folder_id", flat=True))
        )
        if folder_ids_to_lock:
            list(Folder.objects.select_for_update().filter(pk__in=folder_ids_to_lock).order_by("pk"))

        locked_items = list(
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "uploaded_by", "assigned_reviewer", "current_version")
            .defer("current_version__extracted_text")
            .prefetch_related("groups")
            .filter(pk__in=item_pks, deleted_at__isnull=True)
            .order_by("pk")
        )
        visible_ids = set(accessible_materials(actor, token=token).filter(pk__in=item_pks).values_list("pk", flat=True))
        if (
            len(locked_items) != len(item_pks)
            or len(visible_ids) != len(item_pks)
            or any(item.folder_id and item.folder.deleted_at is not None for item in locked_items)
        ):
            raise BulkOrganizeNotFoundError("One or more materials not found.")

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

        for item in locked_items:
            allowed, deny_reason = _check_lifecycle_transition_permission(
                actor,
                item,
                item.lifecycle_status,
                cleaned_status,
                is_admin=is_admin,
                managed_ids=managed_ids,
                token=token,
            )
            if not allowed:
                raise BulkOrganizePermissionError(
                    deny_reason or f"You do not have permission to update lifecycle for material {item.pk}.",
                    details={"material_id": item.pk, "field": "lifecycle_status"},
                )

        now = timezone.now()
        updated_items: list[Material] = []
        updated_ids: list[int] = []
        version_ids: list[int] = []
        unchanged_count = 0
        for mat_id, _ in parsed_items:
            item = locked_by_pk[mat_id]
            before_status = item.lifecycle_status
            if before_status == cleaned_status:
                unchanged_count += 1
                continue
            item.lifecycle_status = cleaned_status
            item.updated_at = now
            updated_items.append(item)
            updated_ids.append(item.pk)
            if item.current_version_id:
                version_ids.append(item.current_version_id)

            diff_details = build_audit_diff(
                {"lifecycle_status": before_status},
                {"lifecycle_status": cleaned_status},
            )
            if audit_fn is not None:
                audit_fn(item, diff_details)
            else:
                AuditLog.objects.create(
                    actor=actor,
                    action="material.bulk.lifecycle",
                    object_type="Material",
                    object_id=str(item.pk),
                    details=diff_details,
                )
            _emit_lifecycle_notifications(
                actor,
                item,
                before_status=before_status,
                target_status=cleaned_status,
            )

        if updated_items:
            Material.objects.bulk_update(updated_items, ["lifecycle_status", "updated_at"])
            _schedule_material_reindex(updated_ids, version_ids, enqueue_index_fn=enqueue_index_fn)

    return {
        "target_status": cleaned_status,
        "updated_count": len(updated_items),
        "unchanged_count": unchanged_count,
        "material_ids": updated_ids,
        "version_ids": version_ids,
        "items": updated_items,
    }


def set_object_lock(
    actor,
    obj,
    *,
    is_locked: bool,
    token=None,
):
    """Lock or unlock a Folder or Material (only group managers or staff/superuser)."""
    if not can_lock_object(actor, obj, token=token):
        raise BulkOrganizePermissionError("Only group managers or staff can lock or unlock this object.")

    target_locked = bool(is_locked)
    with transaction.atomic():
        if isinstance(obj, Folder):
            locked_obj = Folder.objects.select_for_update().filter(pk=obj.pk, deleted_at__isnull=True).first()
            if locked_obj is None:
                raise BulkOrganizeNotFoundError("Folder not found.")
            before_val = locked_obj.is_locked
            if before_val != target_locked:
                locked_obj.is_locked = target_locked
                locked_obj.save(update_fields=["is_locked", "updated_at"])
                AuditLog.objects.create(
                    actor=actor,
                    action="folder.lock.update",
                    object_type="Folder",
                    object_id=str(locked_obj.pk),
                    details=build_audit_diff({"is_locked": before_val}, {"is_locked": target_locked}),
                )
            return locked_obj
        if isinstance(obj, Material):
            locked_obj = Material.objects.select_for_update().filter(pk=obj.pk, deleted_at__isnull=True).first()
            if locked_obj is None:
                raise BulkOrganizeNotFoundError("Material not found.")
            before_val = locked_obj.is_locked
            if before_val != target_locked:
                locked_obj.is_locked = target_locked
                locked_obj.save(update_fields=["is_locked", "updated_at"])
                AuditLog.objects.create(
                    actor=actor,
                    action="material.lock.update",
                    object_type="Material",
                    object_id=str(locked_obj.pk),
                    details=build_audit_diff({"is_locked": before_val}, {"is_locked": target_locked}),
                )
            return locked_obj
    raise BulkOrganizeValidationError("Unsupported lockable object.")


def rename_or_merge_tag(
    actor,
    source_tag: Tag | str | int,
    target_name: str,
    *,
    token=None,
    enqueue_index_fn=None,
) -> dict:
    """Atomically rename or merge a Tag across manageable materials without exceeding Material.tags max_length."""
    is_admin = bool(
        (actor.is_staff or actor.is_superuser)
        and not is_restricted_security_role(actor)
        and not (token is not None and token.is_group_scoped)
    )
    managed_ids = None if is_admin else (managed_group_id_set(actor, token=token) or set())
    if not is_admin and not managed_ids:
        raise BulkOrganizePermissionError("Only group managers or staff can rename or merge tags.")

    cleaned_target = normalize_tag_name(strip_nul(str(target_name or "")))
    if not cleaned_target:
        raise BulkOrganizeValidationError("目标标签名称不能为空。", details={"field": "target_name"})
    if len(cleaned_target) > 80:
        raise BulkOrganizeValidationError("标签名称不能超过 80 个字符。", details={"field": "target_name"})

    if isinstance(source_tag, Tag):
        src_obj = source_tag
    elif isinstance(source_tag, int):
        src_obj = Tag.objects.filter(pk=source_tag).first()
    else:
        src_name = normalize_tag_name(strip_nul(str(source_tag or "")))
        src_obj = Tag.objects.filter(name__iexact=src_name).order_by("pk").first()
    if src_obj is None:
        raise BulkOrganizeNotFoundError("Source tag not found.")

    with transaction.atomic():
        src_obj = Tag.objects.select_for_update().filter(pk=src_obj.pk).first()
        if src_obj is None:
            raise BulkOrganizeNotFoundError("Source tag not found.")

        candidate_qs = (
            Material.objects.select_for_update(of=("self",))
            .prefetch_related("groups", "tag_items")
            .filter(tag_items=src_obj)
            .order_by("pk")
        )
        if not is_admin:
            accessible_pks = accessible_materials(actor, include_deleted=True, token=token).values("pk")
            candidate_qs = candidate_qs.filter(pk__in=accessible_pks)

        all_linked = list(candidate_qs)
        if is_admin:
            affected = all_linked
            has_unmanaged_links = False
        else:
            affected = []
            for mat in all_linked:
                if can_manage_material(actor, mat, managed_group_ids=managed_ids, token=token):
                    affected.append(mat)
            has_unmanaged_links = (
                Material.tag_items.through.objects.filter(tag_id=src_obj.pk)
                .exclude(material_id__in=[m.pk for m in affected])
                .exists()
            )

        if not affected and not is_admin:
            raise BulkOrganizeNotFoundError("No manageable materials use this tag.")

        existing_target = Tag.objects.filter(name__iexact=cleaned_target).exclude(pk=src_obj.pk).order_by("pk").first()
        src_cf = src_obj.name.casefold()
        target_cf = cleaned_target.casefold()

        # Pre-validate Material.tags max_length=500 across ALL affected materials before mutating anything
        planned_updates: list[tuple[Material, str, str]] = []
        for mat in affected:
            before_tags = mat.tags or ""
            parts = split_tags(before_tags)
            rebuilt: list[str] = []
            seen_cf: set[str] = set()
            replaced = False
            for part in parts:
                part_clean = normalize_tag_name(part)
                if not part_clean:
                    continue
                if part_clean.casefold() == src_cf:
                    candidate_val = cleaned_target
                    replaced = True
                else:
                    candidate_val = part_clean
                cand_cf = candidate_val.casefold()
                if cand_cf not in seen_cf:
                    seen_cf.add(cand_cf)
                    rebuilt.append(candidate_val)
            if not replaced and target_cf not in seen_cf:
                rebuilt.append(cleaned_target)
            joined = ", ".join(rebuilt)
            if len(joined) > MAX_TAGS_LENGTH:
                raise BulkOrganizeValidationError(
                    f"资料 #{mat.pk} 合并后的标签总长度超过 {MAX_TAGS_LENGTH} 字符限制，已中止操作。",
                    details={"material_id": mat.pk, "max_length": MAX_TAGS_LENGTH},
                )
            planned_updates.append((mat, before_tags, joined))

        if existing_target is not None:
            target_obj = existing_target
        elif is_admin and not has_unmanaged_links:
            src_obj.name = cleaned_target
            src_obj.slug = build_unique_tag_slug(cleaned_target, exclude_pk=src_obj.pk)
            src_obj.save(update_fields=["name", "slug"])
            target_obj = src_obj
        else:
            target_obj = Tag.get_or_create_normalized(cleaned_target)

        now = timezone.now()
        updated_material_ids: list[int] = []
        version_ids: list[int] = []
        for mat, before_tags, after_tags in planned_updates:
            if mat.tags != after_tags:
                mat.tags = after_tags
                mat.updated_at = now
                mat._skip_tag_sync = True
                try:
                    mat.save(update_fields=["tags", "updated_at"])
                finally:
                    mat._skip_tag_sync = False
            if target_obj.pk != src_obj.pk:
                mat.tag_items.add(target_obj)
                mat.tag_items.remove(src_obj)
            updated_material_ids.append(mat.pk)
            if mat.current_version_id:
                version_ids.append(mat.current_version_id)
            AuditLog.objects.create(
                actor=actor,
                action="material.tag.merge" if target_obj.pk != src_obj.pk else "material.tag.rename",
                object_type="Material",
                object_id=str(mat.pk),
                details=build_audit_diff({"tags": before_tags}, {"tags": after_tags}),
            )

        deleted_source_tag = False
        if target_obj.pk != src_obj.pk and not Material.tag_items.through.objects.filter(tag_id=src_obj.pk).exists():
            src_obj.delete()
            deleted_source_tag = True

        AuditLog.objects.create(
            actor=actor,
            action="tag.merge" if existing_target is not None else "tag.rename",
            object_type="Tag",
            object_id=str(target_obj.pk),
            details={
                "source_tag": src_obj.name,
                "target_tag": target_obj.name,
                "updated_count": len(updated_material_ids),
                "deleted_source_tag": deleted_source_tag,
            },
        )
        _schedule_material_reindex(updated_material_ids, version_ids, enqueue_index_fn=enqueue_index_fn)

    return {
        "source_tag": src_obj.name,
        "target_tag": target_obj.name,
        "target_tag_id": target_obj.pk,
        "updated_count": len(updated_material_ids),
        "material_ids": updated_material_ids,
        "deleted_source_tag": deleted_source_tag,
    }


def upsert_collection_item(
    collection: MaterialCollection,
    material: Material,
    *,
    added_by=None,
    position: int | None = None,
    curator_note: str | None = None,
) -> CollectionItem:
    """Add or update a Material inside a MaterialCollection with position and curator_note."""
    if curator_note is not None:
        cleaned_note = strip_nul(str(curator_note)).strip()
        if len(cleaned_note) > COLLECTION_CURATOR_NOTE_MAX_LENGTH:
            raise BulkOrganizeValidationError(
                f"导读备注不能超过 {COLLECTION_CURATOR_NOTE_MAX_LENGTH} 个字符。",
                details={"field": "curator_note", "max_length": COLLECTION_CURATOR_NOTE_MAX_LENGTH},
            )
    else:
        cleaned_note = None

    with transaction.atomic():
        existing = CollectionItem.objects.filter(collection=collection, material=material).first()
        if existing is not None:
            update_fields: list[str] = []
            if position is not None:
                existing.position = max(0, int(position))
                update_fields.append("position")
            if cleaned_note is not None:
                existing.curator_note = cleaned_note
                update_fields.append("curator_note")
            if update_fields:
                existing.save(update_fields=update_fields)
            return existing
        if position is None:
            max_pos = (
                CollectionItem.objects.filter(collection=collection)
                .order_by("-position")
                .values_list("position", flat=True)
                .first()
            )
            next_pos = 0 if max_pos is None else int(max_pos) + 1
        else:
            next_pos = max(0, int(position))
        return CollectionItem.objects.create(
            collection=collection,
            material=material,
            position=next_pos,
            curator_note=cleaned_note or "",
            added_by=added_by,
        )


__all__ = [
    "MAX_BULK_ORGANIZE_ITEMS",
    "MAX_DUE_NOTE_LENGTH",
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
    "apply_folder_template",
    "apply_material_star",
    "batch_transfer_material_ownership",
    "bulk_update_lifecycle",
    "can_retry_material_version",
    "create_material_version_with_notes",
    "cross_group_move_material",
    "diff_material_versions",
    "execute_bulk_organize",
    "find_accessible_hash_matches",
    "folder_depth_and_path",
    "folder_material_counts",
    "manage_group_membership",
    "matches_version_token",
    "merge_tags_value",
    "normalize_tags_value",
    "normalize_version_notes",
    "notify_annotation_activity",
    "rename_or_merge_tag",
    "replace_material_version",
    "resolve_bulk_tag_operations",
    "restore_folder_batch",
    "restore_material_version",
    "restore_single_material",
    "set_object_lock",
    "soft_delete_folder_subtree",
    "soft_delete_material",
    "subtree_max_depth_and_path",
    "sync_material_tag_items",
    "transition_material_lifecycle",
    "update_material_review_metadata",
    "upsert_collection_item",
    "user_access_sets",
    "validate_folder_depth_and_path",
    "validate_subtree_depth_and_path",
    "version_token_for_datetime",
]
