from django.conf import settings
from django.core.cache import cache
from django.db import transaction

from ...models import Folder, Material, MaterialVersion, UploadBatchItem
from ...permissions import (
    _material_is_locked,
    accessible_materials,
    can_modify_material_content,
    is_restricted_security_role,
)
from ..ocr import OCR_IMAGE_EXTENSIONS
from ._common import (
    BulkOrganizeError,
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizeValidationError,
    _pkg_attr,
    matches_version_token,
)

REEXTRACT_COOLDOWN_SECONDS = 60
_REEXTRACT_OFFICE_EXTENSIONS_FALLBACK = frozenset({".docx", ".docm", ".doc", ".pptx", ".ppt", ".xls"})


class ReextractError(BulkOrganizeError):
    """Base error for single-file re-extraction operations."""


class ReextractNotFoundError(ReextractError, BulkOrganizeNotFoundError):
    """Raised when the target material or version is not accessible."""


class ReextractPermissionError(ReextractError, BulkOrganizePermissionError):
    """Raised when the actor lacks permission to re-extract the material."""

    def __init__(self, message: str, *, is_locked: bool = False, is_archived: bool = False, details=None):
        super().__init__(message, details=details)
        self.is_locked = bool(is_locked)
        self.is_archived = bool(is_archived)


class ReextractValidationError(ReextractError, BulkOrganizeValidationError):
    """Raised when the material version is not eligible for single-file re-extraction."""


class ReextractBackpressureError(ReextractError):
    """Raised when the background RQ queue depth exceeds the configured threshold."""

    def __init__(self, message: str, *, queue_depth: int, max_depth: int):
        super().__init__(message, details={"queue_depth": queue_depth, "max_depth": max_depth})
        self.queue_depth = queue_depth
        self.max_depth = max_depth


class ReextractConflictError(ReextractError):
    """Raised when optimistic locking detects concurrent updates."""

    def __init__(self, latest_material: Material):
        super().__init__("Material was modified concurrently.")
        self.latest_material = latest_material


class ReextractCooldownError(ReextractError):
    """Raised when the same version was already queued for re-extraction within the cooldown window."""

    def __init__(self, *, version_id: int, cooldown_seconds: int = REEXTRACT_COOLDOWN_SECONDS):
        super().__init__(
            f"Version {version_id} was recently queued for re-extraction; retry after {cooldown_seconds}s.",
            details={"version_id": version_id, "cooldown_seconds": cooldown_seconds},
        )
        self.version_id = version_id
        self.cooldown_seconds = cooldown_seconds


def _office_preview_extensions() -> frozenset[str]:
    try:
        from ..tasks import _PDF_PREVIEWED_OFFICE_EXTENSIONS

        return _PDF_PREVIEWED_OFFICE_EXTENSIONS
    except ImportError:  # pragma: no cover
        return _REEXTRACT_OFFICE_EXTENSIONS_FALLBACK


def is_reextractable_version(version) -> bool:
    """Return True if a version supports single-file re-extraction / forced OCR."""
    if version is None:
        return False
    ext = (getattr(version, "extension", "") or "").lower()
    if ext == ".pdf":
        return True
    if ext in OCR_IMAGE_EXTENSIONS:
        return True
    if ext in _office_preview_extensions() and bool(getattr(version, "preview_file", None)):
        return True
    return False


def _reextract_cooldown_key(version_id: int) -> str:
    return f"reextract_cooldown:{version_id}"


def request_material_reextract(
    actor,
    material_id: int,
    *,
    expected_updated_at: str = "",
    token=None,
    accessible_materials_fn=None,
    can_modify_fn=None,
    queue_depth_fn=None,
    enqueue_processing_fn=None,
    audit_callback=None,
) -> dict:
    """Validate permissions, backpressure, optimistic lock, and 60s version cooldown, then enqueue re-extraction."""
    acc_fn = accessible_materials_fn or _pkg_attr("accessible_materials", accessible_materials)
    mod_fn = can_modify_fn or _pkg_attr("can_modify_material_content", can_modify_material_content)

    preview = (
        acc_fn(actor, token=token)
        .select_related("folder", "folder__group", "current_version")
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
        .filter(pk=material_id)
        .first()
    )
    if preview is None:
        raise ReextractNotFoundError("Material not found.")

    if is_restricted_security_role(actor) or not mod_fn(actor, preview, token=token):
        raise ReextractPermissionError(
            "You do not have permission to re-extract text or trigger OCR for this material.",
            is_locked=_material_is_locked(preview),
            is_archived=(preview.lifecycle_status == Material.LifecycleStatus.ARCHIVED),
        )

    if not is_reextractable_version(preview.current_version):
        raise ReextractValidationError(
            "Only PDF, OCR-capable image, or previewed Office materials support single-file re-extraction.",
            details={"material_id": preview.pk},
        )

    if not settings.DEV_SYNC_FILE_PROCESSING and queue_depth_fn is not None:
        max_depth = getattr(settings, "RQ_MAX_QUEUE_DEPTH", 500)
        depth = queue_depth_fn()
        if max_depth > 0 and depth is not None and depth >= max_depth:
            raise ReextractBackpressureError(
                "Background processing queue is busy; please retry later.",
                queue_depth=depth,
                max_depth=max_depth,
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
            or not acc_fn(actor, token=token).filter(pk=locked.pk).exists()
        ):
            raise ReextractNotFoundError("Material not found.")
        if is_restricted_security_role(actor) or not mod_fn(actor, locked, token=token):
            raise ReextractPermissionError(
                "You do not have permission to re-extract text or trigger OCR for this material.",
                is_locked=_material_is_locked(locked),
                is_archived=(locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED),
            )
        if expected_updated_at:
            token_matched, _ = matches_version_token(expected_updated_at, locked.updated_at)
            if not token_matched:
                raise ReextractConflictError(locked)
        if not locked.current_version_id:
            raise ReextractValidationError(
                "Only PDF, OCR-capable image, or previewed Office materials support single-file re-extraction.",
                details={"material_id": locked.pk},
            )
        cur_ver = (
            MaterialVersion.objects.select_for_update()
            .defer("extracted_text")
            .filter(pk=locked.current_version_id, material=locked)
            .first()
        )
        if not is_reextractable_version(cur_ver):
            raise ReextractValidationError(
                "Only PDF, OCR-capable image, or previewed Office materials support single-file re-extraction.",
                details={"material_id": locked.pk},
            )
        if not cache.add(_reextract_cooldown_key(cur_ver.pk), 1, timeout=REEXTRACT_COOLDOWN_SECONDS):
            raise ReextractCooldownError(version_id=cur_ver.pk, cooldown_seconds=REEXTRACT_COOLDOWN_SECONDS)

        cur_ver.status = MaterialVersion.Status.PENDING
        cur_ver.error_message = ""
        cur_ver.save(update_fields=["status", "error_message", "updated_at"])
        UploadBatchItem.objects.filter(
            material=locked,
            material__current_version_id=cur_ver.pk,
        ).update(status=MaterialVersion.Status.PENDING, error_message="")
        if audit_callback is not None:
            audit_callback(locked, cur_ver)
        if enqueue_processing_fn is not None:
            transaction.on_commit(lambda vid=cur_ver.pk, fn=enqueue_processing_fn: fn(vid, force=True, force_ocr=True))

    cur_ver.refresh_from_db(fields=["status", "extraction_meta", "updated_at"])
    extraction_meta = dict(cur_ver.extraction_meta) if isinstance(cur_ver.extraction_meta, dict) else {}
    return {
        "material": locked,
        "version": cur_ver,
        "extraction_meta": extraction_meta,
    }


__all__ = [
    "REEXTRACT_COOLDOWN_SECONDS",
    "ReextractBackpressureError",
    "ReextractConflictError",
    "ReextractCooldownError",
    "ReextractError",
    "ReextractNotFoundError",
    "ReextractPermissionError",
    "ReextractValidationError",
    "is_reextractable_version",
    "request_material_reextract",
]
