from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
import errno
import hashlib
import inspect
import logging
import os
from pathlib import Path
import re
import shutil
import time as time_mod
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import File
from django.core.files.storage import FileSystemStorage, default_storage
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum
from django.db.models.functions import Coalesce
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    AuditLog,
    ChunkedUploadSession,
    Folder,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
)
from library.permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_manage_material,
    can_modify_material_content,
    can_publish_to_group,
    can_write_folder,
    find_accessible_hash_matches,
    is_restricted_security_role,
    requires_public_upload_confirmation,
)
from library.services.content_security import scan_file_content_security
from library.services.folders import DEFAULT_INBOX_NAME, get_or_create_folder, resolve_upload_folder, visible_folders
from library.services.metadata_schemas import normalize_extra_metadata
from library.services.validation import MAX_DB_INT32, parse_ascii_int, parse_safe_date, strip_nul

logger = logging.getLogger(__name__)

_active_created_blobs: ContextVar[list[str] | None] = ContextVar("active_created_blobs", default=None)

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
PENDING_UPLOAD_PREFIX = "pending_upload:"
PENDING_UPLOAD_TTL_SECONDS = 1800
CHUNK_UPLOAD_STAGING_DIR = "_chunk_uploads"
DEFAULT_CHUNK_SESSION_TTL_HOURS = 24
MAX_CHUNKED_PARTS = 10000
CHUNK_STREAM_READ_SIZE = 65536
WHOLE_FILE_HASH_CHUNK_SIZE = 1024 * 1024

_ZIP_SIGS = (b"PK\x03\x04", b"PK\x05\x06")
_OLE2_SIG = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_SIG_CHECK_EXTS = frozenset(
    {
        ".pdf",
        ".docx",
        ".pptx",
        ".xlsx",
        ".docm",
        ".zip",
        ".doc",
        ".ppt",
        ".xls",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
    }
)


class ContentSecurityBlockedError(ValidationError):
    def __init__(self, flags: dict, message: str = "文件包含受限的高风险内容，已被安全策略拦截。"):
        super().__init__(message)
        self.flags = dict(flags or {})
        self.detail_message = message


class ChunkUploadError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: str = "VALIDATION_ERROR",
        status: int = 400,
        details: dict | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.details = details or {}


class ChunkUploadNotFoundError(ChunkUploadError):
    def __init__(self, message: str = "Chunked upload session not found.", *, details: dict | None = None):
        super().__init__(message, code="NOT_FOUND", status=404, details=details)


class ChunkUploadPermissionError(ChunkUploadError):
    def __init__(self, message: str = "Permission denied.", *, details: dict | None = None):
        super().__init__(message, code="PERMISSION_DENIED", status=403, details=details)


class ChunkUploadValidationError(ChunkUploadError):
    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message, code="VALIDATION_ERROR", status=400, details=details)


class ChunkUploadConflictError(ChunkUploadError):
    def __init__(self, message: str, *, code: str = "CONFLICT", details: dict | None = None):
        super().__init__(message, code=code, status=409, details=details)


class ChunkUploadTooLargeError(ChunkUploadError):
    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message, code="PAYLOAD_TOO_LARGE", status=413, details=details)


class ChunkUploadQuotaError(ChunkUploadError):
    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message, code="QUOTA_EXCEEDED", status=429, details=details)


class StagedUploadedFile(File):
    def __init__(self, file_obj, *, name: str, size: int, content_type: str):
        super().__init__(file_obj, name=name)
        self._size = size
        self.content_type = content_type or "application/octet-stream"


def format_size_limit(num_bytes: int) -> str:
    size = max(0, int(num_bytes or 0))
    if size >= 1024**3:
        if size % (1024**3) == 0:
            return f"{size // (1024**3)} GB"
        return f"{size / (1024**3):.1f} GB"
    if size >= 1024**2:
        if size % (1024**2) == 0:
            return f"{size // (1024**2)} MB"
        return f"{size / (1024**2):.1f} MB"
    if size >= 1024:
        return f"{max(1, size // 1024)} KB"
    return f"{size} B"


def clean_upload_filename(raw_name):
    return Path((raw_name or "").replace("\\", "/")).name[:255] or "file"


def checksum(uploaded_file):
    digest = hashlib.sha256()
    for chunk in uploaded_file.chunks():
        digest.update(chunk)
    uploaded_file.seek(0)
    return digest.hexdigest()


def stream_file_sha256(path: Path | str, *, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _check_signature_bytes(ext: str, sig: bytes) -> bool:
    if ext == ".pdf":
        return sig.startswith(b"%PDF-")
    if ext in {".docx", ".pptx", ".xlsx", ".docm", ".zip"}:
        return sig[:4] in _ZIP_SIGS
    if ext in {".doc", ".ppt", ".xls"}:
        return sig[:8] == _OLE2_SIG
    if ext == ".png":
        return sig[:8] == b"\x89PNG\r\n\x1a\n"
    if ext in {".jpg", ".jpeg"}:
        return sig[:3] == b"\xff\xd8\xff"
    if ext == ".webp":
        return len(sig) >= 12 and sig[:4] == b"RIFF" and sig[8:12] == b"WEBP"
    return True


def has_valid_upload_signature(uploaded_file) -> bool:
    ext = Path(clean_upload_filename(getattr(uploaded_file, "name", ""))).suffix.lower()
    if ext not in _SIG_CHECK_EXTS:
        return True
    pos = None
    try:
        if hasattr(uploaded_file, "tell"):
            pos = uploaded_file.tell()
        if hasattr(uploaded_file, "seek"):
            uploaded_file.seek(0)
        sig = uploaded_file.read(12) or b""
    except Exception:
        return False
    finally:
        try:
            if hasattr(uploaded_file, "seek"):
                uploaded_file.seek(0 if pos is None else pos)
        except Exception:
            pass
    return _check_signature_bytes(ext, sig)


def has_valid_upload_signature_path(path: Path | str, filename: str) -> bool:
    ext = Path(clean_upload_filename(filename)).suffix.lower()
    if ext not in _SIG_CHECK_EXTS:
        return True
    try:
        with Path(path).open("rb") as fh:
            sig = fh.read(12) or b""
    except OSError:
        return False
    return _check_signature_bytes(ext, sig)


def resolve_upload_lifecycle_status(
    explicit_status: str,
    groups: list[ArchiveGroup],
    target_folder: Folder | None = None,
) -> str:
    cleaned = strip_nul(explicit_status or "").strip().lower()
    if cleaned in Material.LifecycleStatus.values:
        return cleaned
    if target_folder is not None and target_folder.group_id:
        grp_status = (getattr(target_folder.group, "default_lifecycle_status", "") or "").strip()
        if grp_status in Material.LifecycleStatus.values:
            return grp_status
    for grp in sorted(groups, key=lambda g: (g.is_public, g.pk)):
        grp_status = (getattr(grp, "default_lifecycle_status", "") or "").strip()
        if grp_status in Material.LifecycleStatus.values:
            return grp_status
    return Material.LifecycleStatus.DRAFT


def parse_duplicate_resolution(raw_value: str, fallback_target_raw: str = "") -> tuple[str | None, int | None, bool]:
    cleaned = strip_nul(raw_value or "").strip()
    if not cleaned:
        return None, None, True
    if cleaned in {"separate", "create_separate"}:
        return "separate", None, True
    if cleaned == "new_version":
        target_pk = parse_ascii_int(strip_nul(fallback_target_raw or "").strip(), min_value=1)
        if target_pk is None:
            return None, None, False
        return "new_version", target_pk, True
    if cleaned.startswith("new_version:"):
        target_pk = parse_ascii_int(cleaned.split(":", 1)[1].strip(), min_value=1)
        if target_pk is None:
            return None, None, False
        return "new_version", target_pk, True
    return None, None, False


def cleanup_expired_pending_uploads(session) -> None:
    now_ts = time_mod.time()
    expired_keys = []
    for key, val in list(session.items()):
        if not isinstance(key, str) or not key.startswith(PENDING_UPLOAD_PREFIX):
            continue
        if not isinstance(val, dict) or (now_ts - float(val.get("created_at", 0))) > PENDING_UPLOAD_TTL_SECONDS:
            expired_keys.append(key)
    for key in expired_keys:
        entry = session.pop(key, None)
        if isinstance(entry, dict):
            for item in entry.get("items", []):
                staged_path = item.get("staged_path")
                if staged_path:
                    try:
                        default_storage.delete(staged_path)
                    except Exception:
                        pass


def cleanup_unreferenced_blob(blob_name):
    if not blob_name:
        return
    try:
        if (
            not StoredFile.objects.filter(file=blob_name).exists()
            and not MaterialVersion.objects.filter(original_file=blob_name).exists()
        ):
            default_storage.delete(blob_name)
    except Exception:
        logger.warning("Failed to clean up unreferenced blob %s", blob_name, exc_info=True)


@contextmanager
def rollback_blob_cleanup():
    created_blobs = []
    token = _active_created_blobs.set(created_blobs)
    committed = False
    try:
        yield created_blobs
        committed = True
    finally:
        _active_created_blobs.reset(token)
        if not committed:
            for blob_name in dict.fromkeys(created_blobs):
                cleanup_unreferenced_blob(blob_name)


def scan_upload_content_security(
    source,
    *,
    filename: str = "",
    extension: str = "",
    content_type: str = "",
) -> dict:
    clean_name = clean_upload_filename(filename)
    ext = (extension or Path(clean_name).suffix or "").lower()
    flags = scan_file_content_security(
        source,
        filename=clean_name,
        extension=ext,
        content_type=content_type or "",
    )
    if hasattr(source, "seek"):
        try:
            source.seek(0)
        except Exception:
            pass
    if flags.get("risk_level") == "blocked":
        raise ContentSecurityBlockedError(flags)
    return flags


def record_security_flag_audit(
    *,
    actor,
    obj=None,
    flags: dict,
    filename: str = "",
    material_id: int | None = None,
    version_number: int | None = None,
) -> None:
    if not isinstance(flags, dict) or flags.get("risk_level") not in {"warning", "blocked"}:
        return
    details = {
        "filename": clean_upload_filename(filename) if filename else "",
        **flags,
    }
    if material_id is not None:
        details["material_id"] = material_id
    if version_number is not None:
        details["version_number"] = version_number
    AuditLog.objects.create(
        actor=actor if getattr(actor, "pk", None) else None,
        action="material.security.flagged",
        object_type=obj.__class__.__name__ if obj is not None else "",
        object_id=str(obj.pk) if (obj is not None and getattr(obj, "pk", None)) else "",
        details=details,
    )


def _touch_file_mtime(path: Path) -> bool:
    """Refresh mtime to now. Returns False if file disappeared before utime."""
    try:
        os.utime(path, None)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _atomically_write_blob_from_stream(target_path: Path, sha256: str, open_file_cb) -> bool:
    """Atomically write stream contents to exact target_path without collision suffixing.

    Returns True if target_path was newly created, False if a concurrent writer won.
    """
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".tmp.{sha256}.{uuid.uuid4().hex}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as dst_fh, open_file_cb() as src_file:
            if hasattr(src_file, "seek"):
                try:
                    src_file.seek(0)
                except Exception:
                    pass
            if hasattr(src_file, "chunks"):
                for chunk in src_file.chunks():
                    if chunk:
                        dst_fh.write(chunk)
            else:
                while True:
                    block = src_file.read(WHOLE_FILE_HASH_CHUNK_SIZE)
                    if not block:
                        break
                    dst_fh.write(block)
            dst_fh.flush()
        try:
            os.link(tmp_path, target_path)
            newly_created = True
        except FileExistsError:
            newly_created = False
        except OSError:
            if target_path.exists():
                newly_created = False
            else:
                os.replace(tmp_path, target_path)
                newly_created = True
        _touch_file_mtime(target_path)
        return newly_created
    finally:
        _unlink_part_file(tmp_path)


def _atomically_place_blob_from_path(src_path: Path, target_path: Path, sha256: str) -> bool:
    """Atomically place src_path at exact target_path. Returns True if newly created."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.exists() and _touch_file_mtime(target_path):
        return False

    try:
        os.link(src_path, target_path)
        _touch_file_mtime(target_path)
        return True
    except FileExistsError:
        _touch_file_mtime(target_path)
        return False
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EACCES):
            raise

    tmp_cas = target_path.parent / f".tmp.{sha256}.{uuid.uuid4().hex}"
    try:
        fd = os.open(tmp_cas, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as dst_fh, src_path.open("rb") as src_fh:
            while True:
                block = src_fh.read(WHOLE_FILE_HASH_CHUNK_SIZE)
                if not block:
                    break
                dst_fh.write(block)
            dst_fh.flush()
        try:
            os.link(tmp_cas, target_path)
            _touch_file_mtime(target_path)
            return True
        except FileExistsError:
            _touch_file_mtime(target_path)
            return False
        except OSError:
            if target_path.exists() and _touch_file_mtime(target_path):
                return False
            os.replace(tmp_cas, target_path)
            _touch_file_mtime(target_path)
            return True
    finally:
        _unlink_part_file(tmp_cas)


def _ensure_stream_blob_on_disk(stored_file: StoredFile, open_file_cb, created_blobs: list[str] | None) -> None:
    blob_name = stored_file.file.name if stored_file.file else ""
    if not blob_name:
        return
    if not _can_use_local_cas_storage():
        if not default_storage.exists(blob_name):
            with open_file_cb() as file_for_save:
                default_storage.save(blob_name, file_for_save)
        return
    media_root = Path(settings.MEDIA_ROOT).resolve()
    try:
        blob_path = (media_root / blob_name).resolve()
    except (OSError, ValueError):
        return
    if not blob_path.is_relative_to(media_root):
        return
    if blob_path.is_file() and _touch_file_mtime(blob_path):
        return
    newly_rebuilt = _atomically_write_blob_from_stream(blob_path, stored_file.sha256, open_file_cb)
    if newly_rebuilt and created_blobs is not None and blob_name not in created_blobs:
        created_blobs.append(blob_name)


def _get_or_create_stored_file_from_stream(
    *,
    sha256: str,
    file_size: int,
    content_type: str,
    open_file_cb,
) -> tuple[StoredFile, str | None]:
    created_blobs = _active_created_blobs.get()
    with transaction.atomic():
        stored_file = StoredFile.objects.filter(sha256=sha256).select_for_update().first()
        newly_saved_blob = None
        if stored_file is None:
            candidate = StoredFile(
                sha256=sha256,
                file_size=file_size,
                content_type=content_type or "application/octet-stream",
            )
            with open_file_cb() as file_for_save:
                candidate.file.save(sha256, file_for_save, save=False)
            newly_saved_blob = candidate.file.name
            if created_blobs is not None and newly_saved_blob:
                created_blobs.append(newly_saved_blob)
            try:
                with transaction.atomic():
                    candidate.save()
                stored_file = candidate
                _ensure_stream_blob_on_disk(stored_file, open_file_cb, created_blobs)
            except IntegrityError:
                stored_file = StoredFile.objects.filter(sha256=sha256).select_for_update().get()
                if newly_saved_blob and newly_saved_blob != stored_file.file.name:
                    if created_blobs is not None and newly_saved_blob in created_blobs:
                        created_blobs.remove(newly_saved_blob)
                    cleanup_unreferenced_blob(newly_saved_blob)
                newly_saved_blob = None
                _ensure_stream_blob_on_disk(stored_file, open_file_cb, created_blobs)
            except Exception:
                if created_blobs is None and newly_saved_blob:
                    cleanup_unreferenced_blob(newly_saved_blob)
                raise
        else:
            _ensure_stream_blob_on_disk(stored_file, open_file_cb, created_blobs)
        return stored_file, newly_saved_blob


def _can_use_local_cas_storage() -> bool:
    if not isinstance(default_storage, FileSystemStorage):
        return False
    try:
        return Path(default_storage.location).resolve() == Path(settings.MEDIA_ROOT).resolve()
    except OSError:
        return False


def _place_cas_blob(src_path: Path, sha256: str) -> tuple[str, bool]:
    """Atomically place a verified file at objects/{sha[:2]}/{sha} without overwriting existing blobs."""
    rel_name = f"objects/{sha256[:2]}/{sha256}"
    media_root = Path(settings.MEDIA_ROOT).resolve()
    target_path = media_root / rel_name
    newly_placed = _atomically_place_blob_from_path(src_path, target_path, sha256)
    return rel_name, newly_placed


def _get_or_create_stored_file_for_cas(
    *,
    sha256: str,
    file_size: int,
    content_type: str,
    cas_rel_path: str,
    completing_path: Path | None = None,
) -> StoredFile:
    created_blobs = _active_created_blobs.get()
    media_root = Path(settings.MEDIA_ROOT).resolve()
    canonical_cas_rel = f"objects/{sha256[:2]}/{sha256}"

    def _ensure_blob_on_disk(rel_path: str) -> str:
        if not rel_path:
            return rel_path
        try:
            target_path = (media_root / rel_path).resolve()
        except (OSError, ValueError):
            return rel_path
        if not target_path.is_relative_to(media_root):
            return rel_path
        if target_path.is_file() and _touch_file_mtime(target_path):
            return rel_path
        if completing_path is not None and completing_path.is_file():
            if rel_path == canonical_cas_rel:
                placed_rel, newly_placed = _place_cas_blob(completing_path, sha256)
                if newly_placed and created_blobs is not None and placed_rel not in created_blobs:
                    created_blobs.append(placed_rel)
                return placed_rel
            newly_placed = _atomically_place_blob_from_path(completing_path, target_path, sha256)
            if newly_placed and created_blobs is not None and rel_path not in created_blobs:
                created_blobs.append(rel_path)
            return rel_path
        return rel_path

    with transaction.atomic():
        stored_file = StoredFile.objects.filter(sha256=sha256).select_for_update().first()
        if stored_file is not None:
            if stored_file.file:
                _ensure_blob_on_disk(stored_file.file.name)
            if created_blobs is not None and cas_rel_path in created_blobs and cas_rel_path != stored_file.file.name:
                created_blobs.remove(cas_rel_path)
                cleanup_unreferenced_blob(cas_rel_path)
            return stored_file

        resolved_rel_path = _ensure_blob_on_disk(cas_rel_path)
        candidate = StoredFile(
            sha256=sha256,
            file_size=file_size,
            content_type=content_type or "application/octet-stream",
        )
        candidate.file.name = resolved_rel_path
        try:
            with transaction.atomic():
                candidate.save()
        except IntegrityError:
            stored_file = StoredFile.objects.filter(sha256=sha256).select_for_update().get()
            if stored_file.file:
                _ensure_blob_on_disk(stored_file.file.name)
            if (
                created_blobs is not None
                and resolved_rel_path in created_blobs
                and resolved_rel_path != stored_file.file.name
            ):
                created_blobs.remove(resolved_rel_path)
                cleanup_unreferenced_blob(resolved_rel_path)
            return stored_file

        if candidate.file:
            _ensure_blob_on_disk(candidate.file.name)
        return candidate


def _create_version_from_cas(
    *,
    material,
    cas_rel_path: str,
    completing_path: Path | None = None,
    original_name: str,
    user,
    version_number: int,
    content_type: str,
    file_size: int,
    sha256: str,
    security_flags: dict | None = None,
) -> MaterialVersion:
    cleaned_name = clean_upload_filename(original_name)
    extension = Path(cleaned_name).suffix.lower()[:20]
    with transaction.atomic():
        stored_file = _get_or_create_stored_file_for_cas(
            sha256=sha256,
            file_size=file_size,
            content_type=content_type,
            cas_rel_path=cas_rel_path,
            completing_path=completing_path,
        )
        return MaterialVersion.objects.create(
            material=material,
            version_number=version_number,
            original_file=stored_file.file.name,
            stored_file=stored_file,
            original_name=cleaned_name,
            extension=extension,
            content_type=content_type or "application/octet-stream",
            file_size=file_size,
            sha256=sha256,
            security_flags=dict(security_flags) if isinstance(security_flags, dict) else {},
            created_by=user,
        )


@contextmanager
def _open_uploaded_for_save(uploaded_file):
    uploaded_file.seek(0)
    yield uploaded_file


@contextmanager
def _open_path_for_save(file_path: Path, sha256: str):
    with file_path.open("rb") as fh:
        yield File(fh, name=sha256)


def create_version(
    *,
    material,
    uploaded_file,
    user,
    version_number,
    security_flags: dict | None = None,
    sha256_override: str = "",
):
    created_blobs = _active_created_blobs.get()
    sha256 = sha256_override or checksum(uploaded_file)
    content_type = getattr(uploaded_file, "content_type", "") or "application/octet-stream"
    original_name = clean_upload_filename(uploaded_file.name)
    extension = Path(original_name).suffix.lower()[:20]
    newly_saved_blob = None
    try:
        with transaction.atomic():
            stored_file, newly_saved_blob = _get_or_create_stored_file_from_stream(
                sha256=sha256,
                file_size=uploaded_file.size,
                content_type=content_type,
                open_file_cb=lambda: _open_uploaded_for_save(uploaded_file),
            )
            return MaterialVersion.objects.create(
                material=material,
                version_number=version_number,
                original_file=stored_file.file.name,
                stored_file=stored_file,
                original_name=original_name,
                extension=extension,
                content_type=content_type,
                file_size=uploaded_file.size,
                sha256=sha256,
                security_flags=dict(security_flags) if isinstance(security_flags, dict) else {},
                created_by=user,
            )
    except Exception:
        if created_blobs is None and newly_saved_blob:
            cleanup_unreferenced_blob(newly_saved_blob)
        raise


def create_version_from_path(
    *,
    material,
    file_path: Path | str,
    original_name: str,
    user,
    version_number: int,
    content_type: str = "",
    file_size: int | None = None,
    sha256: str = "",
    security_flags: dict | None = None,
) -> MaterialVersion:
    created_blobs = _active_created_blobs.get()
    path_obj = Path(file_path)
    resolved_size = int(file_size if file_size is not None else path_obj.stat().st_size)
    resolved_sha = sha256 or stream_file_sha256(path_obj)
    resolved_ct = content_type or "application/octet-stream"
    cleaned_name = clean_upload_filename(original_name)
    extension = Path(cleaned_name).suffix.lower()[:20]
    newly_saved_blob = None
    try:
        with transaction.atomic():
            stored_file, newly_saved_blob = _get_or_create_stored_file_from_stream(
                sha256=resolved_sha,
                file_size=resolved_size,
                content_type=resolved_ct,
                open_file_cb=lambda: _open_path_for_save(path_obj, resolved_sha),
            )
            return MaterialVersion.objects.create(
                material=material,
                version_number=version_number,
                original_file=stored_file.file.name,
                stored_file=stored_file,
                original_name=cleaned_name,
                extension=extension,
                content_type=resolved_ct,
                file_size=resolved_size,
                sha256=resolved_sha,
                security_flags=dict(security_flags) if isinstance(security_flags, dict) else {},
                created_by=user,
            )
    except Exception:
        if created_blobs is None and newly_saved_blob:
            cleanup_unreferenced_blob(newly_saved_blob)
        raise


def attach_version_notes_and_set_current(
    *,
    material: Material,
    version: MaterialVersion,
    change_note: str = "",
    version_label: str = "",
    set_as_current: bool = True,
) -> MaterialVersion:
    if change_note or version_label:
        version.change_note = change_note
        version.version_label = version_label
        version.save(update_fields=["change_note", "version_label"])
    if set_as_current:
        material.current_version = version
        material.save(update_fields=["current_version", "updated_at"])
    return version


def create_material_with_initial_version(
    *,
    user,
    locked_groups: list[ArchiveGroup],
    target_folder: Folder | None,
    collections: list[MaterialCollection] | tuple = (),
    batch: UploadBatch | None = None,
    title: str,
    description: str = "",
    category: MaterialCategory | None = None,
    tags: str = "",
    record_type: str = Material.RecordType.MATERIAL,
    lifecycle_status: str = "",
    document_date=None,
    extra_metadata: dict | None = None,
    uploaded_file=None,
    file_path: Path | str | None = None,
    original_name: str = "",
    content_type: str = "",
    file_size: int | None = None,
    sha256: str = "",
    security_flags: dict | None = None,
    change_note: str = "",
    version_label: str = "",
    publication_values: dict | None = None,
    save_publication_fn=None,
    create_version_fn=None,
    cas_rel_path: str = "",
) -> tuple[Material, MaterialVersion]:
    resolved_lifecycle = resolve_upload_lifecycle_status(lifecycle_status, locked_groups, target_folder)
    material = Material.objects.create(
        title=title[:255],
        description=description,
        category=category,
        tags=tags[:500],
        record_type=record_type,
        lifecycle_status=resolved_lifecycle,
        document_date=document_date if record_type != Material.RecordType.PUBLICATION else None,
        extra_metadata=dict(extra_metadata or {}),
        uploaded_by=user,
        upload_batch=batch,
        folder=target_folder,
    )
    material.groups.set(locked_groups)
    if collections:
        material.collections.set(collections)

    if cas_rel_path:
        version = _create_version_from_cas(
            material=material,
            cas_rel_path=cas_rel_path,
            completing_path=Path(file_path) if file_path is not None else None,
            original_name=original_name,
            user=user,
            version_number=1,
            content_type=content_type,
            file_size=int(file_size or 0),
            sha256=sha256,
            security_flags=security_flags,
        )
    elif file_path is not None:
        version = create_version_from_path(
            material=material,
            file_path=file_path,
            original_name=original_name,
            user=user,
            version_number=1,
            content_type=content_type,
            file_size=file_size,
            sha256=sha256,
            security_flags=security_flags,
        )
    else:
        ver_fn = create_version_fn or create_version
        ver_kwargs = {
            "material": material,
            "uploaded_file": uploaded_file,
            "user": user,
            "version_number": 1,
        }
        sig_target = ver_fn.side_effect if callable(getattr(ver_fn, "side_effect", None)) else ver_fn
        try:
            sig = inspect.signature(sig_target)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            supports_security_flags = accepts_var_kw or "security_flags" in params
            supports_sha256_override = accepts_var_kw or "sha256_override" in params
        except (TypeError, ValueError):
            supports_security_flags = False
            supports_sha256_override = False
        if supports_security_flags:
            ver_kwargs["security_flags"] = security_flags
        if sha256 and supports_sha256_override:
            ver_kwargs["sha256_override"] = sha256
        version = ver_fn(**ver_kwargs)
        if isinstance(security_flags, dict) and security_flags:
            current_flags = getattr(version, "security_flags", None)
            if not isinstance(current_flags, dict) or current_flags != security_flags:
                version.security_flags = dict(security_flags)
                version.save(update_fields=["security_flags", "updated_at"])

    attach_version_notes_and_set_current(
        material=material,
        version=version,
        change_note=change_note,
        version_label=version_label,
        set_as_current=True,
    )
    if record_type == Material.RecordType.PUBLICATION and publication_values is not None and save_publication_fn:
        save_publication_fn(material, publication_values)
    if batch is not None:
        UploadBatchItem.objects.create(batch=batch, material=material, original_name=version.original_name)
    if isinstance(security_flags, dict) and security_flags.get("risk_level") == "warning":
        record_security_flag_audit(
            actor=user,
            obj=version,
            flags=security_flags,
            filename=version.original_name,
            material_id=material.pk,
            version_number=version.version_number,
        )
    return material, version


# ---------------------------------------------------------------------------
# Byte-level resumable chunked upload domain service
# ---------------------------------------------------------------------------


def chunk_staging_dir() -> Path:
    return Path(settings.MEDIA_ROOT).resolve() / CHUNK_UPLOAD_STAGING_DIR


def chunk_part_path(upload_id) -> Path:
    return chunk_staging_dir() / f"{upload_id}.part"


def chunk_completing_path(upload_id) -> Path:
    return chunk_staging_dir() / f"{upload_id}.completing"


def _unlink_part_file(part_path: Path) -> None:
    try:
        part_path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Failed to remove chunk staging file %s", part_path, exc_info=True)


def _safe_url_for_chunk(viewname: str, *args, fallback: str) -> str:
    try:
        return reverse(viewname, args=args)
    except NoReverseMatch:
        return fallback


def _chunked_session_urls(upload_id, *, is_api: bool = False) -> dict[str, str]:
    uid = str(upload_id)
    if is_api:
        return {
            "status_url": _safe_url_for_chunk(
                "agent_api:chunked_upload_status", uid, fallback=f"/api/v1/uploads/chunked/{uid}/status/"
            ),
            "part_url_template": f"/api/v1/uploads/chunked/{uid}/chunk/{{chunk_index}}/",
            "complete_url": _safe_url_for_chunk(
                "agent_api:chunked_upload_complete", uid, fallback=f"/api/v1/uploads/chunked/{uid}/complete/"
            ),
            "abort_url": _safe_url_for_chunk(
                "agent_api:chunked_upload_abort", uid, fallback=f"/api/v1/uploads/chunked/{uid}/abort/"
            ),
        }
    return {
        "status_url": _safe_url_for_chunk("chunked_upload_status", uid, fallback=f"/upload/chunked/{uid}/status/"),
        "part_url_template": f"/upload/chunked/{uid}/chunk/{{chunk_index}}/",
        "complete_url": _safe_url_for_chunk(
            "chunked_upload_complete", uid, fallback=f"/upload/chunked/{uid}/complete/"
        ),
        "abort_url": _safe_url_for_chunk("chunked_upload_abort", uid, fallback=f"/upload/chunked/{uid}/abort/"),
    }


def serialize_chunked_session_status(session: ChunkedUploadSession, *, is_api: bool = False) -> dict:
    received = sorted(
        {
            int(idx)
            for idx in (session.received_chunks or [])
            if isinstance(idx, int) and 0 <= idx < session.total_chunks
        }
    )
    received_set = set(received)
    missing = [idx for idx in range(session.total_chunks) if idx not in received_set]
    received_bytes = 0
    for idx in received:
        if session.total_size == 0:
            continue
        if idx == session.total_chunks - 1:
            received_bytes += max(0, session.total_size - idx * session.chunk_size)
        else:
            received_bytes += session.chunk_size
    return {
        "upload_id": str(session.upload_id),
        "status": session.status,
        "filename": session.filename,
        "total_size": int(session.total_size),
        "chunk_size": int(session.chunk_size),
        "total_chunks": int(session.total_chunks),
        "received_chunks": received,
        "missing_chunks": missing,
        "received_bytes": min(int(session.total_size), received_bytes),
        "expected_sha256": session.expected_sha256 or "",
        "group_id": session.group_id,
        "folder_id": session.folder_id,
        "material_id": session.material_id,
        "expires_at": session.expires_at.isoformat() if session.expires_at else None,
        "urls": _chunked_session_urls(session.upload_id, is_api=is_api),
    }


def _load_accessible_chunk_session(user, upload_id, *, token=None, for_update: bool = False) -> ChunkedUploadSession:
    uid_str = str(upload_id or "").strip()
    qs = ChunkedUploadSession.objects.select_related("group", "folder", "material")
    if for_update:
        qs = qs.select_for_update(of=("self",))
    try:
        session = qs.filter(upload_id=uid_str, user=user).first()
    except (ValueError, ValidationError) as exc:
        raise ChunkUploadNotFoundError() from exc
    if session is None:
        raise ChunkUploadNotFoundError()
    if not accessible_groups(user, token=token).filter(pk=session.group_id).exists():
        raise ChunkUploadNotFoundError()
    if session.material_id is not None:
        if not accessible_materials(user, token=token).filter(pk=session.material_id).exists():
            raise ChunkUploadNotFoundError()
    return session


def _normalize_chunked_metadata(
    user,
    *,
    raw_metadata: dict | None,
    selected_groups: list[ArchiveGroup],
    selected_folder: Folder | None,
    material: Material | None,
    token=None,
) -> dict:
    meta = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
    out: dict = {}

    if "title" in meta and meta["title"] is not None:
        if not isinstance(meta["title"], str):
            raise ChunkUploadValidationError("title must be a string.", details={"field": "title"})
        cleaned_title = strip_nul(meta["title"]).strip()
        if len(cleaned_title) > 255:
            raise ChunkUploadValidationError("title exceeds 255 characters.", details={"field": "title"})
        out["title"] = cleaned_title

    if "description" in meta and meta["description"] is not None:
        if not isinstance(meta["description"], str):
            raise ChunkUploadValidationError("description must be a string.", details={"field": "description"})
        out["description"] = strip_nul(meta["description"]).strip()

    if "tags" in meta and meta["tags"] is not None:
        raw_tags = meta["tags"]
        if isinstance(raw_tags, list):
            if any(not isinstance(t, str) for t in raw_tags):
                raise ChunkUploadValidationError("tags items must be strings.", details={"field": "tags"})
            raw_tags = ", ".join(strip_nul(t).strip() for t in raw_tags if strip_nul(t).strip())
        elif not isinstance(raw_tags, str):
            raise ChunkUploadValidationError("tags must be a string.", details={"field": "tags"})
        cleaned_tags = strip_nul(raw_tags).strip()
        if len(cleaned_tags) > 500:
            raise ChunkUploadValidationError("tags exceeds 500 characters.", details={"field": "tags"})
        out["tags"] = cleaned_tags

    raw_rt = strip_nul(str(meta.get("record_type") or Material.RecordType.MATERIAL)).strip()
    if raw_rt not in Material.RecordType.values:
        raise ChunkUploadValidationError("Invalid record_type.", details={"field": "record_type"})
    out["record_type"] = raw_rt

    raw_lifecycle = strip_nul(str(meta.get("lifecycle_status") or "")).strip().lower()
    if raw_lifecycle and raw_lifecycle not in Material.LifecycleStatus.values:
        raise ChunkUploadValidationError("Invalid lifecycle_status.", details={"field": "lifecycle_status"})
    out["lifecycle_status"] = raw_lifecycle

    raw_cat = meta.get("category_id")
    if raw_cat not in (None, ""):
        cat_pk = parse_ascii_int(raw_cat, min_value=1, max_value=MAX_DB_INT32)
        if cat_pk is None or not MaterialCategory.objects.filter(pk=cat_pk, is_active=True).exists():
            raise ChunkUploadValidationError(
                "Category does not exist or is inactive.", details={"field": "category_id"}
            )
        out["category_id"] = cat_pk

    raw_doc_date = meta.get("document_date")
    if raw_doc_date not in (None, ""):
        if not isinstance(raw_doc_date, str) or parse_safe_date(raw_doc_date) is None:
            raise ChunkUploadValidationError("document_date must be YYYY-MM-DD.", details={"field": "document_date"})
        out["document_date"] = parse_safe_date(raw_doc_date).isoformat()

    raw_extra = meta.get("extra_metadata")
    if raw_extra not in (None, ""):
        if not isinstance(raw_extra, dict):
            raise ChunkUploadValidationError("extra_metadata must be an object.", details={"field": "extra_metadata"})
        cleaned_extra, extra_errs = normalize_extra_metadata(raw_extra, strict=True)
        if extra_errs:
            raise ChunkUploadValidationError(
                "Invalid extra_metadata.", details={"field": "extra_metadata", "errors": extra_errs}
            )
        out["extra_metadata"] = cleaned_extra

    from library.services.material_ops import normalize_version_notes

    change_note, version_label = normalize_version_notes(
        meta.get("change_note", ""),
        meta.get("version_label", ""),
    )
    out["change_note"] = change_note
    out["version_label"] = version_label

    if meta.get("content_type"):
        out["content_type"] = strip_nul(str(meta["content_type"])).strip()[:160]

    if meta.get("relative_path"):
        rel = strip_nul(str(meta["relative_path"])).strip()
        if rel:
            out["relative_path"] = rel[:1024]

    if meta.get("expected_updated_at") is not None:
        out["expected_updated_at"] = strip_nul(str(meta["expected_updated_at"])).strip()

    if meta.get("batch_id") not in (None, ""):
        b_pk = parse_ascii_int(meta["batch_id"], min_value=1, max_value=MAX_DB_INT32)
        if b_pk is None or not UploadBatch.objects.filter(pk=b_pk, created_by=user).exists():
            raise ChunkUploadValidationError("Invalid batch_id.", details={"field": "batch_id"})
        out["batch_id"] = b_pk

    selected_group_ids = [g.pk for g in selected_groups]
    out["group_ids"] = selected_group_ids
    selected_group_set = set(selected_group_ids)

    raw_col_ids = meta.get("collection_ids") or []
    if raw_col_ids:
        if not isinstance(raw_col_ids, list):
            raise ChunkUploadValidationError("collection_ids must be a list.", details={"field": "collection_ids"})
        col_pks = []
        for raw_cid in raw_col_ids:
            cid = parse_ascii_int(raw_cid, min_value=1, max_value=MAX_DB_INT32)
            if cid is None:
                raise ChunkUploadValidationError("Invalid collection_id.", details={"field": "collection_ids"})
            if cid not in col_pks:
                col_pks.append(cid)
        cols_by_id = {
            c.pk: c for c in accessible_collections(user, token=token).filter(pk__in=col_pks).prefetch_related("groups")
        }
        if len(cols_by_id) != len(col_pks):
            raise ChunkUploadNotFoundError("One or more collections not found.")
        for col in cols_by_id.values():
            col_groups = list(col.groups.all())
            if col_groups and not any(g.pk in selected_group_set for g in col_groups):
                raise ChunkUploadValidationError(
                    f"Collection {col.pk} does not belong to any selected group.",
                    details={"field": "collection_ids"},
                )
        out["collection_ids"] = col_pks

    if isinstance(meta.get("publication"), dict):
        out["publication"] = dict(meta["publication"])

    if "confirm_public" in meta:
        out["confirm_public"] = bool(meta["confirm_public"])

    return out


def init_chunked_upload(
    user,
    *,
    filename: str,
    total_size: int,
    group: ArchiveGroup | None = None,
    group_ids: list[int] | None = None,
    folder: Folder | None = None,
    material: Material | None = None,
    chunk_size: int | None = None,
    expected_sha256: str = "",
    metadata: dict | None = None,
    token=None,
    ttl_hours: int = DEFAULT_CHUNK_SESSION_TTL_HOURS,
    confirm_public: bool = False,
) -> ChunkedUploadSession:
    raw_name = strip_nul(filename or "").strip()
    leaf = Path(raw_name.replace("\\", "/")).name.strip()
    if not leaf or leaf in {".", ".."}:
        raise ChunkUploadValidationError("Invalid filename.", details={"field": "filename"})
    cleaned_name = clean_upload_filename(raw_name)

    if isinstance(total_size, bool) or not isinstance(total_size, int) or total_size < 0:
        raise ChunkUploadValidationError("total_size must be a non-negative integer.", details={"field": "total_size"})

    max_chunked_size = max(1, int(getattr(settings, "MAX_CHUNKED_FILE_SIZE", 2 * 1024 * 1024 * 1024)))
    if total_size > max_chunked_size:
        raise ChunkUploadTooLargeError(
            f"File exceeds maximum chunked upload size ({format_size_limit(max_chunked_size)}).",
            details={"max_chunked_file_size": max_chunked_size, "total_size": total_size},
        )

    default_part_size = max(1, int(getattr(settings, "UPLOAD_CHUNKED_PART_SIZE", 20 * 1024 * 1024)))
    max_part_size = max(default_part_size, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    if chunk_size is None:
        resolved_chunk_size = default_part_size
    else:
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size < 1:
            raise ChunkUploadValidationError("chunk_size must be a positive integer.", details={"field": "chunk_size"})
        if chunk_size > max_part_size:
            raise ChunkUploadValidationError(
                f"chunk_size must not exceed {max_part_size} bytes.",
                details={"field": "chunk_size", "max_chunk_size": max_part_size},
            )
        resolved_chunk_size = chunk_size

    total_chunks = 1 if total_size == 0 else (total_size + resolved_chunk_size - 1) // resolved_chunk_size
    if total_chunks > MAX_CHUNKED_PARTS:
        raise ChunkUploadValidationError(
            f"Total chunks ({total_chunks}) exceeds maximum allowed ({MAX_CHUNKED_PARTS}); increase chunk_size.",
            details={"field": "chunk_size", "total_chunks": total_chunks, "max_chunks": MAX_CHUNKED_PARTS},
        )

    cleaned_sha = strip_nul(expected_sha256 or "").strip().lower()
    if cleaned_sha and not SHA256_HEX_RE.fullmatch(cleaned_sha):
        raise ChunkUploadValidationError("Invalid expected_sha256 digest.", details={"field": "expected_sha256"})

    # Authorize group / folder / material cleanly (404 on unauthorized group/material)
    selected_groups: list[ArchiveGroup] = []
    selected_folder: Folder | None = None
    target_material: Material | None = None

    if material is not None:
        target_material = (
            accessible_materials(user, token=token)
            .select_related("folder", "folder__group")
            .prefetch_related("groups")
            .filter(pk=material.pk)
            .first()
        )
        if target_material is None:
            raise ChunkUploadNotFoundError("Material not found.")
        if not can_modify_material_content(user, target_material, token=token):
            raise ChunkUploadPermissionError("You do not have permission to replace this material.")
        active_groups = [
            g
            for g in accessible_groups(user, token=token).filter(
                pk__in=target_material.groups.values_list("pk", flat=True)
            )
        ]
        if target_material.folder_id and target_material.folder and target_material.folder.group.is_active:
            primary_group = target_material.folder.group
        elif active_groups:
            primary_group = sorted(active_groups, key=lambda g: (g.is_public, g.pk))[0]
        else:
            raise ChunkUploadNotFoundError("Material has no accessible active group.")
        selected_groups = active_groups or [primary_group]
        selected_folder = target_material.folder
    elif folder is not None:
        selected_folder = visible_folders(user, token=token).select_related("group").filter(pk=folder.pk).first()
        if selected_folder is None:
            raise ChunkUploadNotFoundError("Target folder not found.")
        if not can_publish_to_group(user, selected_folder.group, token=token) or not can_write_folder(
            user, selected_folder, token=token
        ):
            raise ChunkUploadPermissionError("You do not have permission to upload into this folder.")
        if group is not None and group.pk != selected_folder.group_id:
            raise ChunkUploadValidationError("group_id must match folder's group.", details={"field": "group_ids"})
        if group_ids and set(group_ids) != {selected_folder.group_id}:
            raise ChunkUploadValidationError("group_ids must match folder's group.", details={"field": "group_ids"})
        selected_groups = [selected_folder.group]
        primary_group = selected_folder.group
    else:
        req_gids = list(dict.fromkeys(int(gid) for gid in (group_ids or ([group.pk] if group is not None else []))))
        if req_gids:
            groups_by_id = {g.pk: g for g in accessible_groups(user, token=token).filter(pk__in=req_gids)}
            if len(groups_by_id) != len(req_gids):
                raise ChunkUploadNotFoundError("One or more target groups not found.")
            selected_groups = [groups_by_id[gid] for gid in req_gids]
            for grp in selected_groups:
                if not can_publish_to_group(user, grp, token=token):
                    raise ChunkUploadPermissionError(f"You do not have permission to upload to group {grp.pk}.")
        else:
            private_creatable = [
                g
                for g in accessible_groups(user, token=token).filter(is_public=False).order_by("pk")
                if can_publish_to_group(user, g, token=token)
            ]
            if len(private_creatable) == 1:
                selected_groups = [private_creatable[0]]
            else:
                raise ChunkUploadValidationError(
                    "group_ids is required when folder_id is omitted.", details={"field": "group_ids"}
                )
        primary_group = sorted(selected_groups, key=lambda g: (g.is_public, g.pk))[0]

    if target_material is None:
        if (
            requires_public_upload_confirmation(accessible_groups(user, token=token), selected_groups)
            and not confirm_public
        ):
            raise ChunkUploadValidationError(
                "Uploading into a public group exposes materials to all active users; set confirm_public=true.",
                details={
                    "field": "confirm_public",
                    "reason": "public_exposure_confirmation_required",
                    "public_group_ids": [g.pk for g in selected_groups if g.is_public],
                },
            )

    try:
        normalized_meta = _normalize_chunked_metadata(
            user,
            raw_metadata=metadata,
            selected_groups=selected_groups,
            selected_folder=selected_folder,
            material=target_material,
            token=token,
        )
    except ValidationError as exc:
        raise ChunkUploadValidationError("; ".join(exc.messages)) from exc
    if confirm_public:
        normalized_meta["confirm_public"] = True

    media_root = Path(settings.MEDIA_ROOT).resolve()
    media_root.mkdir(parents=True, exist_ok=True)
    staging_dir = chunk_staging_dir()
    staging_dir.mkdir(parents=True, exist_ok=True)
    min_free = max(0, int(getattr(settings, "MEDIA_MIN_FREE_BYTES", 100 * 1024 * 1024)))
    max_active_per_user = max(1, int(getattr(settings, "MAX_ACTIVE_CHUNKED_UPLOADS_PER_USER", 5)))
    max_bytes_per_user = max(1, int(getattr(settings, "MAX_CHUNKED_STAGED_BYTES_PER_USER", 4 * 1024 * 1024 * 1024)))
    max_bytes_total = max(1, int(getattr(settings, "MAX_CHUNKED_STAGED_BYTES_TOTAL", 16 * 1024 * 1024 * 1024)))
    in_flight_statuses = [ChunkedUploadSession.Status.ACTIVE, ChunkedUploadSession.Status.COMPLETING]

    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=user.pk)
        now = timezone.now()
        stale_qs = ChunkedUploadSession.objects.filter(
            user=user,
            status=ChunkedUploadSession.Status.ACTIVE,
            expires_at__lte=now,
        )
        stale_ids = [str(uid) for uid in stale_qs.values_list("upload_id", flat=True)]
        if stale_ids:
            stale_qs.update(status=ChunkedUploadSession.Status.EXPIRED, updated_at=now)
            for uid in stale_ids:
                stale_part = chunk_part_path(uid)
                transaction.on_commit(lambda p=stale_part: _unlink_part_file(p))

        user_agg = ChunkedUploadSession.objects.filter(
            user=user,
            status__in=in_flight_statuses,
            expires_at__gt=now,
        ).aggregate(
            cnt=Count("pk"),
            total=Coalesce(Sum("total_size"), 0),
        )
        active_user_count = int(user_agg["cnt"] or 0)
        user_staged_bytes = int(user_agg["total"] or 0)
        if active_user_count >= max_active_per_user:
            raise ChunkUploadQuotaError(
                f"Active chunked upload limit exceeded (max {max_active_per_user} per user).",
                details={
                    "limit": max_active_per_user,
                    "active_sessions": active_user_count,
                    "quota_type": "max_active_sessions_per_user",
                },
            )
        if user_staged_bytes + total_size > max_bytes_per_user:
            raise ChunkUploadQuotaError(
                f"Per-user staged chunked upload byte quota exceeded (max {max_bytes_per_user} bytes).",
                details={
                    "limit_bytes": max_bytes_per_user,
                    "staged_bytes": user_staged_bytes,
                    "requested_bytes": total_size,
                    "quota_type": "max_staged_bytes_per_user",
                },
            )

        global_agg = ChunkedUploadSession.objects.filter(
            status__in=in_flight_statuses,
            expires_at__gt=now,
        ).aggregate(total=Coalesce(Sum("total_size"), 0))
        global_staged_bytes = int(global_agg["total"] or 0)
        if global_staged_bytes + total_size > max_bytes_total:
            raise ChunkUploadQuotaError(
                f"Global staged chunked upload byte quota exceeded (max {max_bytes_total} bytes).",
                details={
                    "limit_bytes": max_bytes_total,
                    "staged_bytes": global_staged_bytes,
                    "requested_bytes": total_size,
                    "quota_type": "max_staged_bytes_total",
                },
            )

        try:
            disk_free = shutil.disk_usage(media_root).free
        except OSError:
            disk_free = None
        if disk_free is not None and (disk_free - total_size) < min_free:
            raise ChunkUploadError(
                "Insufficient server disk space for chunked upload.",
                code="INSUFFICIENT_STORAGE",
                status=507,
                details={
                    "free_bytes": int(disk_free),
                    "required_headroom_bytes": int(total_size + min_free),
                },
            )

        expires_at = now + timedelta(hours=max(1, int(ttl_hours or DEFAULT_CHUNK_SESSION_TTL_HOURS)))
        session = ChunkedUploadSession.objects.create(
            user=user,
            group=primary_group,
            folder=selected_folder,
            material=target_material,
            filename=cleaned_name,
            total_size=total_size,
            chunk_size=resolved_chunk_size,
            total_chunks=total_chunks,
            expected_sha256=cleaned_sha,
            received_chunks=[],
            metadata=normalized_meta,
            status=ChunkedUploadSession.Status.ACTIVE,
            expires_at=expires_at,
        )

        part_path = chunk_part_path(session.upload_id)
        try:
            fd = os.open(part_path, os.O_RDWR | os.O_CREAT, 0o644)
            os.close(fd)
            AuditLog.objects.create(
                actor=user,
                action="upload.chunked.init",
                object_type="ChunkedUploadSession",
                object_id=str(session.pk),
                details={
                    "upload_id": str(session.upload_id),
                    "filename": cleaned_name,
                    "total_size": total_size,
                    "chunk_size": resolved_chunk_size,
                    "total_chunks": total_chunks,
                    "group_id": primary_group.pk,
                    "folder_id": selected_folder.pk if selected_folder else None,
                    "material_id": target_material.pk if target_material else None,
                },
            )
        except Exception:
            _unlink_part_file(part_path)
            raise
    return session


def get_chunked_upload_status(user, upload_id, *, token=None, is_api: bool = False) -> dict:
    session = _load_accessible_chunk_session(user, upload_id, token=token)
    if session.status == ChunkedUploadSession.Status.ACTIVE and session.expires_at <= timezone.now():
        with transaction.atomic():
            locked = _load_accessible_chunk_session(user, upload_id, token=token, for_update=True)
            if locked.status == ChunkedUploadSession.Status.ACTIVE and locked.expires_at <= timezone.now():
                locked.status = ChunkedUploadSession.Status.EXPIRED
                locked.save(update_fields=["status", "updated_at"])
            session = locked
    payload = serialize_chunked_session_status(session, is_api=is_api)
    if not is_api:
        # Folder uploads resolve the final directory from the path saved at initialization.
        payload["relative_path"] = (session.metadata or {}).get("relative_path") or session.filename
    return payload


def store_chunk(
    user,
    upload_id,
    chunk_index: int,
    chunk_data,
    *,
    chunk_sha256: str = "",
    token=None,
    is_api: bool = False,
) -> dict:
    session = _load_accessible_chunk_session(user, upload_id, token=token)
    now = timezone.now()
    if session.status == ChunkedUploadSession.Status.ACTIVE and session.expires_at <= now:
        with transaction.atomic():
            locked = _load_accessible_chunk_session(user, upload_id, token=token, for_update=True)
            if locked.status == ChunkedUploadSession.Status.ACTIVE and locked.expires_at <= timezone.now():
                locked.status = ChunkedUploadSession.Status.EXPIRED
                locked.save(update_fields=["status", "updated_at"])
            session = locked
    if session.status != ChunkedUploadSession.Status.ACTIVE:
        raise ChunkUploadConflictError(
            f"Upload session is {session.status} and cannot accept chunks.",
            details={"status": session.status},
        )
    if (
        isinstance(chunk_index, bool)
        or not isinstance(chunk_index, int)
        or chunk_index < 0
        or chunk_index >= session.total_chunks
    ):
        raise ChunkUploadValidationError(
            f"chunk_index must be between 0 and {session.total_chunks - 1}.",
            details={"field": "chunk_index", "total_chunks": session.total_chunks},
        )

    cleaned_chunk_sha = strip_nul(chunk_sha256 or "").strip().lower()
    if cleaned_chunk_sha and not SHA256_HEX_RE.fullmatch(cleaned_chunk_sha):
        raise ChunkUploadValidationError("Invalid chunk_sha256 digest.", details={"field": "chunk_sha256"})

    if session.total_size == 0:
        expected_len = 0
    elif chunk_index == session.total_chunks - 1:
        expected_len = session.total_size - chunk_index * session.chunk_size
    else:
        expected_len = session.chunk_size

    media_root = Path(settings.MEDIA_ROOT).resolve()
    media_root.mkdir(parents=True, exist_ok=True)
    min_free = max(0, int(getattr(settings, "MEDIA_MIN_FREE_BYTES", 100 * 1024 * 1024)))
    try:
        disk_free = shutil.disk_usage(media_root).free
    except OSError:
        disk_free = None
    if disk_free is not None and (disk_free - expected_len) < min_free:
        raise ChunkUploadError(
            "Insufficient server disk space for chunk upload.",
            code="INSUFFICIENT_STORAGE",
            status=507,
            details={"free_bytes": int(disk_free), "required_headroom_bytes": int(expected_len + min_free)},
        )

    staging_dir = chunk_staging_dir()
    staging_dir.mkdir(parents=True, exist_ok=True)
    tmp_chunk_path = staging_dir / f"{session.upload_id}.chunk_{chunk_index}.{uuid.uuid4().hex}.tmp"

    try:
        actual_len = 0
        digest = hashlib.sha256() if cleaned_chunk_sha else None
        read_limit = expected_len + 1

        tmp_fd = os.open(tmp_chunk_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(tmp_fd, "wb") as tmp_fh:
                if isinstance(chunk_data, (bytes, bytearray, memoryview)):
                    mv = memoryview(chunk_data)
                    if len(mv) > read_limit:
                        raise ChunkUploadValidationError(
                            f"Chunk {chunk_index} size exceeds expected {expected_len} bytes.",
                            details={"expected_bytes": expected_len},
                        )
                    for pos in range(0, len(mv), CHUNK_STREAM_READ_SIZE):
                        block = mv[pos : pos + CHUNK_STREAM_READ_SIZE]
                        tmp_fh.write(block)
                        actual_len += len(block)
                        if digest is not None:
                            digest.update(block)
                elif hasattr(chunk_data, "chunks"):
                    if hasattr(chunk_data, "seek"):
                        try:
                            chunk_data.seek(0)
                        except Exception:
                            pass
                    for block in chunk_data.chunks(chunk_size=CHUNK_STREAM_READ_SIZE):
                        if not block:
                            continue
                        if actual_len + len(block) > read_limit:
                            raise ChunkUploadValidationError(
                                f"Chunk {chunk_index} size exceeds expected {expected_len} bytes.",
                                details={"expected_bytes": expected_len},
                            )
                        tmp_fh.write(block)
                        actual_len += len(block)
                        if digest is not None:
                            digest.update(block)
                else:
                    if hasattr(chunk_data, "seek"):
                        try:
                            chunk_data.seek(0)
                        except Exception:
                            pass
                    while True:
                        to_read = min(CHUNK_STREAM_READ_SIZE, max(1, read_limit - actual_len))
                        block = chunk_data.read(to_read)
                        if not block:
                            break
                        if actual_len + len(block) > read_limit:
                            raise ChunkUploadValidationError(
                                f"Chunk {chunk_index} size exceeds expected {expected_len} bytes.",
                                details={"expected_bytes": expected_len},
                            )
                        tmp_fh.write(block)
                        actual_len += len(block)
                        if digest is not None:
                            digest.update(block)
                        if actual_len >= read_limit:
                            break
                tmp_fh.flush()
        except OSError as exc:
            raise ChunkUploadError(f"Failed to stage chunk {chunk_index}: {exc}", status=500) from exc

        actual_sha = digest.hexdigest() if digest is not None else ""
        if actual_len != expected_len:
            raise ChunkUploadValidationError(
                f"Chunk {chunk_index} size mismatch: expected {expected_len} bytes, got {actual_len}.",
                details={"chunk_index": chunk_index, "expected_bytes": expected_len, "received_bytes": actual_len},
            )
        if cleaned_chunk_sha and actual_sha != cleaned_chunk_sha:
            raise ChunkUploadValidationError(
                f"Chunk {chunk_index} SHA-256 checksum mismatch.",
                details={"chunk_index": chunk_index},
            )

        with transaction.atomic():
            locked = _load_accessible_chunk_session(user, upload_id, token=token, for_update=True)
            if locked.status == ChunkedUploadSession.Status.ACTIVE and locked.expires_at <= timezone.now():
                locked.status = ChunkedUploadSession.Status.EXPIRED
                locked.save(update_fields=["status", "updated_at"])
            if locked.status != ChunkedUploadSession.Status.ACTIVE:
                raise ChunkUploadConflictError(
                    f"Upload session is {locked.status} and cannot accept chunks.",
                    details={"status": locked.status},
                )

            try:
                disk_free_now = shutil.disk_usage(media_root).free
            except OSError:
                disk_free_now = None
            if disk_free_now is not None and disk_free_now < min_free:
                raise ChunkUploadError(
                    "Insufficient server disk space for chunk upload.",
                    code="INSUFFICIENT_STORAGE",
                    status=507,
                    details={"free_bytes": int(disk_free_now), "min_free_bytes": int(min_free)},
                )

            part_path = chunk_part_path(locked.upload_id)
            offset = chunk_index * locked.chunk_size
            try:
                part_fd = os.open(part_path, os.O_RDWR | os.O_CREAT, 0o644)
                with os.fdopen(part_fd, "r+b") as part_fh, tmp_chunk_path.open("rb") as src_fh:
                    part_fh.seek(offset)
                    while True:
                        block = src_fh.read(CHUNK_STREAM_READ_SIZE)
                        if not block:
                            break
                        part_fh.write(block)
                    part_fh.flush()
            except OSError as exc:
                raise ChunkUploadError(f"Failed to write chunk {chunk_index}: {exc}", status=500) from exc

            received = sorted(
                {
                    int(idx)
                    for idx in (locked.received_chunks or [])
                    if isinstance(idx, int) and 0 <= idx < locked.total_chunks
                }
                | {chunk_index}
            )
            locked.received_chunks = received
            locked.save(update_fields=["received_chunks", "updated_at"])
    finally:
        _unlink_part_file(tmp_chunk_path)

    return serialize_chunked_session_status(locked, is_api=is_api)


class _ChunkSessionExpiredDuringComplete(Exception):
    pass


def _revert_completing_session(session_pk: int, completing_path: Path, part_path: Path) -> None:
    try:
        with transaction.atomic():
            locked = ChunkedUploadSession.objects.select_for_update().filter(pk=session_pk).first()
            if locked is None or locked.status != ChunkedUploadSession.Status.COMPLETING:
                return
            now = timezone.now()
            if locked.expires_at <= now:
                locked.status = ChunkedUploadSession.Status.EXPIRED
                locked.save(update_fields=["status", "updated_at"])
                _unlink_part_file(completing_path)
                return
            if completing_path.is_file():
                os.replace(completing_path, part_path)
            locked.status = ChunkedUploadSession.Status.ACTIVE
            locked.save(update_fields=["status", "updated_at"])
    except Exception:
        logger.warning("Failed to revert COMPLETING chunked session %s to ACTIVE", session_pk, exc_info=True)


def complete_chunked_upload(
    user,
    upload_id,
    *,
    expected_sha256: str = "",
    allow_duplicate: bool = False,
    duplicate_resolution: str = "",
    duplicate_target_material_id: int | None = None,
    confirm_public: bool = False,
    token=None,
    enqueue_processing_fn=None,
    save_publication_fn=None,
    is_api: bool = False,
) -> dict:
    cleaned_complete_sha = strip_nul(expected_sha256 or "").strip().lower()
    if cleaned_complete_sha and not SHA256_HEX_RE.fullmatch(cleaned_complete_sha):
        raise ChunkUploadValidationError("Invalid expected_sha256 digest.", details={"field": "expected_sha256"})

    dup_mode, dup_target_pk, ok_dup_parse = parse_duplicate_resolution(
        duplicate_resolution,
        str(duplicate_target_material_id or ""),
    )
    if not ok_dup_parse:
        raise ChunkUploadValidationError("Invalid duplicate_resolution parameter.")

    # Phase 1: Atomic claim ACTIVE -> COMPLETING and freeze staging file (.part -> .completing)
    renamed_to_completing = False
    part_path = None
    completing_path = None
    try:
        with transaction.atomic():
            session = _load_accessible_chunk_session(user, upload_id, token=token, for_update=True)
            now = timezone.now()
            if session.status == ChunkedUploadSession.Status.ACTIVE and session.expires_at <= now:
                session.status = ChunkedUploadSession.Status.EXPIRED
                session.save(update_fields=["status", "updated_at"])
            if session.status != ChunkedUploadSession.Status.ACTIVE:
                raise ChunkUploadConflictError(
                    f"Upload session is {session.status} and cannot be completed.",
                    details={"status": session.status},
                )

            if session.expected_sha256 and cleaned_complete_sha and session.expected_sha256 != cleaned_complete_sha:
                raise ChunkUploadValidationError("expected_sha256 does not match session initialization digest.")

            meta = dict(session.metadata or {})
            rel_parts: list[str] = []
            if meta.get("relative_path"):
                from library.services.folders import upload_parts

                try:
                    rel_parts = upload_parts(str(meta["relative_path"]))
                except ValidationError as exc:
                    raise ChunkUploadValidationError("; ".join(exc.messages)) from exc

            received_set = {
                int(idx)
                for idx in (session.received_chunks or [])
                if isinstance(idx, int) and 0 <= idx < session.total_chunks
            }
            missing = [idx for idx in range(session.total_chunks) if idx not in received_set]
            if missing:
                raise ChunkUploadValidationError(
                    f"Upload is incomplete; missing {len(missing)} chunk(s).",
                    details={"missing_chunks": missing[:50], "missing_count": len(missing)},
                )

            part_path = chunk_part_path(session.upload_id)
            if not part_path.is_file():
                raise ChunkUploadValidationError("Staged upload file is missing; please re-upload.")
            actual_file_size = part_path.stat().st_size
            if actual_file_size != session.total_size:
                raise ChunkUploadValidationError(
                    f"Assembled file size mismatch: expected {session.total_size} bytes, got {actual_file_size}.",
                    details={"expected_bytes": session.total_size, "actual_bytes": actual_file_size},
                )

            completing_path = chunk_completing_path(session.upload_id)
            session.status = ChunkedUploadSession.Status.COMPLETING
            session.save(update_fields=["status", "updated_at"])
            try:
                os.replace(part_path, completing_path)
                renamed_to_completing = True
            except OSError as exc:
                raise ChunkUploadError(f"Failed to freeze staged upload file: {exc}", status=500) from exc

            session_pk = session.pk
            session_uid = session.upload_id
            session_filename = session.filename
            session_total_size = session.total_size
            session_material_id = session.material_id
            session_expires_at = session.expires_at
            target_sha = cleaned_complete_sha or session.expected_sha256
    except BaseException:
        if (
            renamed_to_completing
            and completing_path is not None
            and part_path is not None
            and completing_path.is_file()
            and not part_path.exists()
        ):
            try:
                os.replace(completing_path, part_path)
            except OSError:
                logger.warning(
                    "Failed to restore %s back to %s after Phase 1 failure",
                    completing_path,
                    part_path,
                    exc_info=True,
                )
        raise

    ext = Path(session_filename).suffix.lower()[:20]
    content_type = str(meta.get("content_type") or "application/octet-stream")
    effective_confirm_public = bool(confirm_public or meta.get("confirm_public"))
    change_note = str(meta.get("change_note") or "")
    version_label = str(meta.get("version_label") or "")

    cas_rel_path = ""
    created_new_blob = False
    phase3_entered = False

    try:
        # Phase 2: Pre-TX heavy I/O on frozen .completing file (no DB locks held)
        computed_sha = stream_file_sha256(completing_path, chunk_size=WHOLE_FILE_HASH_CHUNK_SIZE)
        if target_sha and computed_sha != target_sha:
            raise ChunkUploadValidationError(
                "Assembled file SHA-256 verification failed.",
                details={"expected_sha256": target_sha, "actual_sha256": computed_sha},
            )

        with completing_path.open("rb") as fh:
            sec_flags = scan_upload_content_security(
                fh,
                filename=session_filename,
                extension=ext,
                content_type=content_type,
            )

        if session_material_id is None and dup_mode is None and not allow_duplicate:
            if has_valid_upload_signature_path(completing_path, session_filename):
                matches = find_accessible_hash_matches(user, [computed_sha], include_can_manage=True, token=token).get(
                    computed_sha, []
                )
                non_failed_vids = set(
                    MaterialVersion.objects.filter(pk__in=[m["version_id"] for m in matches if m.get("version_id")])
                    .exclude(status=MaterialVersion.Status.FAILED)
                    .values_list("pk", flat=True)
                )
                hits = [m for m in matches if m.get("version_id") in non_failed_vids]
                if hits:
                    for entry in hits:
                        entry["detail_url"] = _safe_url_for_chunk(
                            "material_detail", entry["material_id"], fallback=f"/materials/{entry['material_id']}/"
                        )
                    raise ChunkUploadConflictError(
                        "Uploaded file duplicates existing accessible material(s).",
                        code="HASH_DUPLICATE",
                        details={
                            "duplicate_confirmation_required": True,
                            "sha256": computed_sha,
                            "duplicates": [
                                {
                                    "index": 0,
                                    "filename": session_filename,
                                    "sha256": computed_sha,
                                    "matches": hits,
                                }
                            ],
                        },
                    )

        if session_expires_at <= timezone.now():
            raise _ChunkSessionExpiredDuringComplete()

        use_local_cas = _can_use_local_cas_storage()
        if use_local_cas:
            cas_rel_path, created_new_blob = _place_cas_blob(completing_path, computed_sha)

        # Phase 3: Short atomic DB commit (COMPLETING -> COMPLETED)
        created_batch: UploadBatch | None = None
        phase3_entered = True
        with rollback_blob_cleanup() as created_blobs, transaction.atomic():
            if created_new_blob and cas_rel_path:
                created_blobs.append(cas_rel_path)

            locked_session = _load_accessible_chunk_session(user, upload_id, token=token, for_update=True)
            if locked_session.expires_at <= timezone.now():
                raise _ChunkSessionExpiredDuringComplete()
            if locked_session.status != ChunkedUploadSession.Status.COMPLETING:
                raise ChunkUploadConflictError(
                    f"Upload session is {locked_session.status}.",
                    details={"status": locked_session.status},
                )
            if not getattr(user, "is_active", False) or is_restricted_security_role(user):
                raise ChunkUploadPermissionError("You do not have permission to complete this upload.")

            replace_target_id = locked_session.material_id or (dup_target_pk if dup_mode == "new_version" else None)
            if replace_target_id is not None:
                if locked_session.folder_id:
                    Folder.objects.select_for_update(of=("self",)).filter(
                        pk=locked_session.folder_id, deleted_at__isnull=True
                    ).first()
                locked_mat = (
                    Material.objects.select_for_update(of=("self",))
                    .select_related("folder", "folder__group")
                    .prefetch_related("groups")
                    .filter(pk=replace_target_id, deleted_at__isnull=True)
                    .first()
                )
                if (
                    locked_mat is None
                    or (locked_mat.folder_id and locked_mat.folder.deleted_at is not None)
                    or not accessible_materials(user, token=token).filter(pk=locked_mat.pk).exists()
                ):
                    raise ChunkUploadNotFoundError("Target material not found.")
                if locked_session.material_id is not None:
                    if not can_modify_material_content(user, locked_mat, token=token):
                        raise ChunkUploadPermissionError("You do not have permission to replace this material.")
                    if "expected_updated_at" in meta:
                        from library.api.auth import matches_expected_updated_at

                        matched, _reason = matches_expected_updated_at(
                            meta.get("expected_updated_at"),
                            locked_mat.updated_at,
                        )
                        if not matched:
                            raise ChunkUploadConflictError(
                                "Material was modified concurrently.",
                                code="CONFLICT_OPTIMISTIC_LOCK",
                            )
                else:
                    if not (
                        can_manage_material(user, locked_mat, token=token)
                        and can_modify_material_content(user, locked_mat, token=token)
                    ):
                        raise ChunkUploadNotFoundError("Target material not found.")

                next_ver = (
                    locked_mat.versions.order_by("-version_number").values_list("version_number", flat=True).first()
                    or 0
                ) + 1
                if cas_rel_path:
                    version = _create_version_from_cas(
                        material=locked_mat,
                        cas_rel_path=cas_rel_path,
                        completing_path=completing_path,
                        original_name=locked_session.filename,
                        user=user,
                        version_number=next_ver,
                        content_type=content_type,
                        file_size=locked_session.total_size,
                        sha256=computed_sha,
                        security_flags=sec_flags,
                    )
                else:
                    version = create_version_from_path(
                        material=locked_mat,
                        file_path=completing_path,
                        original_name=locked_session.filename,
                        user=user,
                        version_number=next_ver,
                        content_type=content_type,
                        file_size=locked_session.total_size,
                        sha256=computed_sha,
                        security_flags=sec_flags,
                    )
                attach_version_notes_and_set_current(
                    material=locked_mat,
                    version=version,
                    change_note=change_note,
                    version_label=version_label,
                    set_as_current=True,
                )
                if sec_flags.get("risk_level") == "warning":
                    record_security_flag_audit(
                        actor=user,
                        obj=version,
                        flags=sec_flags,
                        filename=version.original_name,
                        material_id=locked_mat.pk,
                        version_number=version.version_number,
                    )
                AuditLog.objects.create(
                    actor=user,
                    action="material.replace",
                    object_type="Material",
                    object_id=str(locked_mat.pk),
                    details={
                        "version": version.version_number,
                        "version_id": version.pk,
                        "sha256": computed_sha,
                        "chunked_upload_id": str(locked_session.upload_id),
                    },
                )
                material_obj = locked_mat
            else:
                req_group_ids = sorted({int(gid) for gid in (meta.get("group_ids") or [locked_session.group_id])})
                locked_groups = list(
                    ArchiveGroup.objects.select_for_update().filter(pk__in=req_group_ids, is_active=True).order_by("pk")
                )
                if len(locked_groups) != len(req_group_ids) or not all(
                    accessible_groups(user, token=token).filter(pk=g.pk).exists() for g in locked_groups
                ):
                    raise ChunkUploadNotFoundError("One or more target groups are unavailable.")
                for grp in locked_groups:
                    if not can_publish_to_group(user, grp, token=token):
                        raise ChunkUploadPermissionError(f"You do not have permission to upload to group {grp.pk}.")
                if (
                    requires_public_upload_confirmation(accessible_groups(user, token=token), locked_groups)
                    and not effective_confirm_public
                ):
                    raise ChunkUploadValidationError(
                        "Uploading into a public group exposes materials to all active users; set confirm_public=true.",
                        details={
                            "field": "confirm_public",
                            "reason": "public_exposure_confirmation_required",
                            "public_group_ids": [g.pk for g in locked_groups if g.is_public],
                        },
                    )

                if locked_session.folder_id:
                    locked_folder = (
                        Folder.objects.select_for_update(of=("self",))
                        .select_related("group")
                        .filter(pk=locked_session.folder_id, deleted_at__isnull=True)
                        .first()
                    )
                    if locked_folder is None or not locked_folder.group.is_active:
                        raise ChunkUploadNotFoundError("Target folder was deleted or is unavailable.")
                    if not can_publish_to_group(user, locked_folder.group, token=token) or not can_write_folder(
                        user, locked_folder, token=token
                    ):
                        raise ChunkUploadPermissionError("Target folder is locked or read-only.")
                    try:
                        target_folder = resolve_upload_folder(locked_folder, rel_parts, user)
                    except PermissionDenied as exc:
                        raise ChunkUploadPermissionError(str(exc) or "Permission denied.") from exc
                    except ValidationError as exc:
                        raise ChunkUploadValidationError("; ".join(exc.messages)) from exc
                else:
                    primary_grp = sorted(locked_groups, key=lambda g: (g.is_public, g.pk))[0]
                    if len(rel_parts) > 1:
                        curr_parent = None
                        try:
                            for part in rel_parts[:-1]:
                                curr_parent, _ = get_or_create_folder(primary_grp, curr_parent, part, user)
                        except PermissionDenied as exc:
                            raise ChunkUploadPermissionError(str(exc) or "Permission denied.") from exc
                        except ValidationError as exc:
                            raise ChunkUploadValidationError("; ".join(exc.messages)) from exc
                        target_folder = curr_parent
                    else:
                        try:
                            target_folder, _ = get_or_create_folder(
                                primary_grp,
                                None,
                                DEFAULT_INBOX_NAME,
                                user,
                                allow_public_root_inbox=True,
                            )
                        except PermissionDenied as exc:
                            raise ChunkUploadPermissionError(str(exc) or "Permission denied.") from exc
                        except ValidationError as exc:
                            raise ChunkUploadValidationError("; ".join(exc.messages)) from exc

                if target_folder is not None and not can_write_folder(user, target_folder, token=token):
                    raise ChunkUploadPermissionError("Target folder is locked or read-only.")

                batch_id = meta.get("batch_id")
                if batch_id:
                    created_batch = UploadBatch.objects.filter(pk=batch_id, created_by=user).first()
                if created_batch is None:
                    created_batch = UploadBatch.objects.create(
                        created_by=user,
                        title=f"分片上传 {timezone.localtime():%Y-%m-%d %H:%M}",
                    )

                selected_category = (
                    MaterialCategory.objects.filter(pk=meta["category_id"], is_active=True).first()
                    if meta.get("category_id")
                    else None
                )
                col_ids = meta.get("collection_ids") or []
                selected_collections = (
                    list(accessible_collections(user, token=token).filter(pk__in=col_ids)) if col_ids else []
                )
                item_title = (
                    str(meta.get("title") or "").strip()
                    or Path(locked_session.filename).stem
                    or locked_session.filename
                )[:255]
                doc_date = parse_safe_date(str(meta.get("document_date") or "")) if meta.get("document_date") else None

                material_obj, version = create_material_with_initial_version(
                    user=user,
                    locked_groups=locked_groups,
                    target_folder=target_folder,
                    collections=selected_collections,
                    batch=created_batch,
                    title=item_title,
                    description=str(meta.get("description") or ""),
                    category=selected_category,
                    tags=str(meta.get("tags") or ""),
                    record_type=str(meta.get("record_type") or Material.RecordType.MATERIAL),
                    lifecycle_status=str(meta.get("lifecycle_status") or ""),
                    document_date=doc_date,
                    extra_metadata=meta.get("extra_metadata") or {},
                    file_path=completing_path,
                    cas_rel_path=cas_rel_path,
                    original_name=locked_session.filename,
                    content_type=content_type,
                    file_size=session_total_size,
                    sha256=computed_sha,
                    security_flags=sec_flags,
                    change_note=change_note,
                    version_label=version_label,
                    publication_values=meta.get("publication"),
                    save_publication_fn=save_publication_fn,
                )
                AuditLog.objects.create(
                    actor=user,
                    action="material.upload",
                    object_type="Material",
                    object_id=str(material_obj.pk),
                    details={
                        "file_name": locked_session.filename,
                        "size": locked_session.total_size,
                        "sha256": computed_sha,
                        "batch": created_batch.pk,
                        "chunked_upload_id": str(locked_session.upload_id),
                    },
                )

            locked_session.status = ChunkedUploadSession.Status.COMPLETED
            locked_session.material = material_obj
            locked_session.save(update_fields=["status", "material", "updated_at"])

            AuditLog.objects.create(
                actor=user,
                action="upload.chunked.complete",
                object_type="ChunkedUploadSession",
                object_id=str(locked_session.pk),
                details={
                    "upload_id": str(locked_session.upload_id),
                    "material_id": material_obj.pk,
                    "version_id": version.pk,
                    "version_number": version.version_number,
                    "sha256": computed_sha,
                    "total_size": locked_session.total_size,
                },
            )

            transaction.on_commit(lambda p=completing_path: _unlink_part_file(p))
            if enqueue_processing_fn is not None:
                transaction.on_commit(lambda vid=version.pk, fn=enqueue_processing_fn: fn(vid))
    except ContentSecurityBlockedError as exc:
        record_security_flag_audit(
            actor=user,
            obj=ChunkedUploadSession(pk=session_pk, upload_id=session_uid),
            flags=exc.flags,
            filename=session_filename,
        )
        with transaction.atomic():
            locked = ChunkedUploadSession.objects.select_for_update().filter(pk=session_pk).first()
            if locked is not None and locked.status == ChunkedUploadSession.Status.COMPLETING:
                locked.status = ChunkedUploadSession.Status.ABORTED
                locked.save(update_fields=["status", "updated_at"])
        _unlink_part_file(completing_path)
        raise ChunkUploadValidationError(
            exc.detail_message,
            details={"reason": "content_security_blocked", "security_flags": exc.flags},
        ) from exc
    except _ChunkSessionExpiredDuringComplete as exc:
        if not phase3_entered and created_new_blob and cas_rel_path:
            cleanup_unreferenced_blob(cas_rel_path)
        with transaction.atomic():
            locked = ChunkedUploadSession.objects.select_for_update().filter(pk=session_pk).first()
            if locked is not None and locked.status == ChunkedUploadSession.Status.COMPLETING:
                locked.status = ChunkedUploadSession.Status.EXPIRED
                locked.save(update_fields=["status", "updated_at"])
        _unlink_part_file(completing_path)
        raise ChunkUploadConflictError(
            "Upload session has expired and cannot be completed.",
            details={"status": ChunkedUploadSession.Status.EXPIRED},
        ) from exc
    except Exception:
        if not phase3_entered and created_new_blob and cas_rel_path:
            cleanup_unreferenced_blob(cas_rel_path)
        _revert_completing_session(session_pk, completing_path, part_path)
        raise

    material_url = _safe_url_for_chunk("material_detail", material_obj.pk, fallback=f"/materials/{material_obj.pk}/")
    batch_url = (
        _safe_url_for_chunk("upload_batch_detail", created_batch.pk, fallback=f"/batches/{created_batch.pk}/")
        if created_batch is not None
        else material_url
    )
    return {
        "upload_id": str(locked_session.upload_id),
        "status": locked_session.status,
        "material_id": material_obj.pk,
        "version_id": version.pk,
        "version_number": version.version_number,
        "sha256": computed_sha,
        "file_size": version.file_size,
        "security_flags": dict(version.security_flags or {}),
        "batch_id": created_batch.pk if created_batch is not None else None,
        "batch_url": batch_url,
        "material_url": material_url,
        "redirect_url": batch_url if created_batch is not None else material_url,
        "material": material_obj,
        "version": version,
        "session": locked_session,
    }


def abort_chunked_upload(user, upload_id, *, token=None, is_api: bool = False) -> dict:
    with transaction.atomic():
        session = _load_accessible_chunk_session(user, upload_id, token=token, for_update=True)
        if session.status in {
            ChunkedUploadSession.Status.COMPLETED,
            ChunkedUploadSession.Status.COMPLETING,
        }:
            raise ChunkUploadConflictError(
                f"Upload session is {session.status} and cannot be aborted.",
                details={"status": session.status},
            )
        part_path = chunk_part_path(session.upload_id)
        completing_path = chunk_completing_path(session.upload_id)
        if session.status != ChunkedUploadSession.Status.ABORTED:
            session.status = ChunkedUploadSession.Status.ABORTED
            session.save(update_fields=["status", "updated_at"])
            AuditLog.objects.create(
                actor=user,
                action="upload.chunked.abort",
                object_type="ChunkedUploadSession",
                object_id=str(session.pk),
                details={
                    "upload_id": str(session.upload_id),
                    "filename": session.filename,
                    "total_size": session.total_size,
                },
            )
        transaction.on_commit(lambda p=part_path, cp=completing_path: (_unlink_part_file(p), _unlink_part_file(cp)))
    return serialize_chunked_session_status(session, is_api=is_api)
