import logging
import sys

from django.db import transaction
from django.urls import NoReverseMatch, reverse
from django.utils.dateparse import parse_datetime

from ...models import ArchiveGroup, Material
from ...permissions import (
    _UNSET,
    accessible_collections,
    accessible_groups,
    is_unrestricted_staff,
)
from ...templatetags.library_extras import split_tags
from ..folders import MAX_FOLDER_DEPTH, MAX_FOLDER_PATH_LENGTH
from ..notifications import create_notification, notify_annotation_mentions_and_reply
from ..search import enqueue_index_materials
from ..validation import strip_nul

logger = logging.getLogger(__name__)

MAX_VERSION_CHANGE_NOTE_LENGTH = 300
MAX_VERSION_LABEL_LENGTH = 64
MAX_BULK_ORGANIZE_ITEMS = 200
MAX_TAGS_LENGTH = 500
MAX_DUE_NOTE_LENGTH = 255


def _pkg_attr(name: str, default=None):
    pkg = sys.modules.get("library.services.material_ops")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    return default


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


def _notify_non_actor(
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
    if recipient is None or not getattr(recipient, "pk", None):
        return
    if actor is not None and getattr(actor, "pk", None) == recipient.pk:
        return
    try:
        _pkg_attr("create_notification", create_notification)(
            recipient=recipient,
            actor=actor if getattr(actor, "pk", None) else None,
            group=group,
            material=material,
            kind=kind,
            title=title,
            body=body,
            link_url=link_url,
            metadata=metadata,
        )
    except Exception:
        logger.warning("Failed to dispatch notification kind=%s recipient=%s", kind, getattr(recipient, "pk", None))


def notify_annotation_activity(annotation, *, actor=None) -> list[int]:
    """Emit ACL-verified @mention and parent-reply notifications for a MaterialAnnotation."""
    created = _pkg_attr("notify_annotation_mentions_and_reply", notify_annotation_mentions_and_reply)(
        annotation, actor=actor
    )
    return [n.recipient_id for n in created]


def user_access_sets(user, *, token=None):
    if _pkg_attr("is_unrestricted_staff", is_unrestricted_staff)(user, token=token):
        return True, None, None
    allowed_group_ids = list(
        _pkg_attr("accessible_groups", accessible_groups)(user, token=token).values_list("pk", flat=True)
    )
    allowed_group_id_set = set(allowed_group_ids)
    allowed_collection_id_set = set(
        _pkg_attr("accessible_collections", accessible_collections)(
            user, allowed_group_ids=allowed_group_ids, token=token
        ).values_list("pk", flat=True)
    )
    return False, allowed_group_id_set, allowed_collection_id_set


def _bump_facet_catalog_on_commit() -> None:
    from ...views.search import bump_facet_catalog_version

    bump_facet_catalog_version()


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
        enq_fn = _pkg_attr("enqueue_index_materials", enqueue_index_materials)
        transaction.on_commit(lambda mids=list(material_ids), fn=enq_fn: fn(mids))


def version_token_for_datetime(dt) -> str:
    return str(int(dt.timestamp() * 1_000_000)) if dt else ""


def matches_version_token(raw_expected, current_dt) -> tuple[bool, str | None]:
    from django.utils import timezone

    if raw_expected is None:
        return False, "missing_expected_updated_at"
    if not isinstance(raw_expected, str):
        return False, "invalid_expected_updated_at"
    token = raw_expected.strip()
    if not token:
        return False, "missing_expected_updated_at"
    if current_dt is None:
        return False, "stale_expected_updated_at"
    tok_fn = _pkg_attr("version_token_for_datetime", version_token_for_datetime)
    if token == tok_fn(current_dt):
        return True, None
    parsed = parse_datetime(token)
    if parsed is not None and timezone.is_aware(parsed):
        if parsed == current_dt or tok_fn(parsed) == tok_fn(current_dt):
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
    norm_fn = _pkg_attr("normalize_tags_value", normalize_tags_value)
    if set_raw is not None:
        return norm_fn(set_raw, field_name="set_tags", max_length=max_length)
    current = split_tags(existing_raw or "")
    current_map: dict[str, str] = {}
    order: list[str] = []
    for tag in current:
        key = tag.casefold()
        if key not in current_map:
            current_map[key] = tag
            order.append(key)
    if remove_raw is not None:
        rem_norm = norm_fn(remove_raw, field_name="remove_tags", max_length=max_length)
        rem_keys = {tag.casefold() for tag in split_tags(rem_norm)}
        order = [k for k in order if k not in rem_keys]
        for k in rem_keys:
            current_map.pop(k, None)
    if add_raw is not None:
        add_norm = norm_fn(add_raw, field_name="add_tags", max_length=max_length)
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
    "_bump_facet_catalog_on_commit",
    "_dedupe_positive_ints",
    "_normalize_bulk_items",
    "_notify_non_actor",
    "_pkg_attr",
    "_primary_material_group",
    "_safe_reverse_path",
    "_schedule_material_reindex",
    "logger",
    "matches_version_token",
    "merge_tags_value",
    "normalize_tags_value",
    "notify_annotation_activity",
    "resolve_bulk_tag_operations",
    "user_access_sets",
    "version_token_for_datetime",
]
