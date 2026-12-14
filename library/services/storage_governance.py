from datetime import UTC, datetime, timedelta
import errno
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import re

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from library.models import ChunkedUploadSession, MaterialVersion, StoredFile, UploadBatchItem

logger = logging.getLogger(__name__)
_THUMBNAIL_NAME_RE = re.compile(r"^([0-9a-f]{64})_\d+x\d+\.(?:webp|png|jpg)$", re.IGNORECASE)
_TIFF_PAGE_NAME_RE = re.compile(r"^([0-9a-f]{64})_p\d+\.png$", re.IGNORECASE)
ORPHAN_STORAGE_CACHE_TTL = 3600
EXCLUDED_WATERMARK_CACHE_DIR = "_watermark_cache"


class StorageGCLockError(RuntimeError):
    """Raised when another gc_storage process already holds the lock."""


def orphan_storage_cache_key() -> str:
    db_name = str(settings.DATABASES["default"].get("NAME", ""))
    media_sig = hashlib.sha256(f"{db_name}:{settings.MEDIA_ROOT}".encode()).hexdigest()[:16]
    return f"teaminfo:system_orphan_storage:{media_sig}"


def _active_chunk_upload_ids(now: datetime) -> set[str]:
    try:
        return {
            str(uid)
            for uid in ChunkedUploadSession.objects.filter(
                status__in=[
                    ChunkedUploadSession.Status.ACTIVE,
                    ChunkedUploadSession.Status.COMPLETING,
                ],
                expires_at__gt=now,
            ).values_list("upload_id", flat=True)
        }
    except Exception:
        return set()


def _is_active_chunk_staging_path(staging_root: Path, path: Path, active_ids: set[str]) -> bool:
    if not active_ids:
        return False
    try:
        rel_parts = path.relative_to(staging_root).parts
    except ValueError:
        return False
    if not rel_parts:
        return False
    head = rel_parts[0]
    for uid in active_ids:
        if head == uid or head.startswith(f"{uid}."):
            return True
    return False


def _safe_media_path(media_root: Path, rel_name: str) -> Path | None:
    if not rel_name or rel_name.startswith(("/", "\\")) or "\\" in rel_name:
        return None
    try:
        candidate = (media_root / rel_name).resolve()
    except (OSError, ValueError):
        return None
    if not candidate.is_relative_to(media_root):
        return None
    return candidate


def _prune_empty_dirs(start_dir: Path, stop_root: Path) -> None:
    current = start_dir
    stop_resolved = stop_root.resolve()
    while current != stop_resolved and current.is_relative_to(stop_resolved):
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _iter_files_under(directory: Path):
    if not directory.is_dir():
        return
    if directory.name == EXCLUDED_WATERMARK_CACHE_DIR:
        return
    for root, dirnames, filenames in os.walk(directory, followlinks=False):
        root_path = Path(root)
        dirnames[:] = sorted(
            d for d in dirnames if d != EXCLUDED_WATERMARK_CACHE_DIR and not (root_path / d).is_symlink()
        )
        for name in sorted(filenames):
            path = root_path / name
            if not path.is_symlink() and path.is_file():
                yield path


def _prune_stale_empty_dirs(root_dir: Path, cutoff: datetime) -> None:
    if not root_dir.is_dir():
        return
    root_resolved = root_dir.resolve()
    for current, dirnames, filenames in os.walk(root_resolved, topdown=False, followlinks=False):
        current_path = Path(current)
        if current_path == root_resolved or current_path.is_symlink():
            continue
        if dirnames or filenames:
            continue
        try:
            st = current_path.stat()
            if datetime.fromtimestamp(st.st_mtime, tz=UTC) > cutoff:
                continue
            current_path.rmdir()
        except OSError:
            continue


def estimate_orphan_storage(*, grace_hours: float | None = None) -> dict:
    """Estimate reclaimable orphan storage across unreferenced StoredFiles, untracked objects, originals, previews, thumbnails, TIFF pages, and expired pending uploads."""
    if grace_hours is not None and grace_hours < 0:
        raise ValueError("grace_hours must be >= 0")

    media_root = Path(settings.MEDIA_ROOT).resolve()
    now = timezone.now()
    cutoff = now - timedelta(hours=grace_hours) if grace_hours is not None else None
    has_version_ref = Exists(MaterialVersion.objects.filter(stored_file_id=OuterRef("pk")))

    orphan_sf_count = 0
    orphan_sf_bytes = 0
    orphan_sfs = StoredFile.objects.filter(~has_version_ref).order_by("pk")
    for sf in orphan_sfs.iterator(chunk_size=200):
        if cutoff is not None and sf.created_at > cutoff:
            continue
        blob_name = sf.file.name if sf.file else ""
        blob_path = _safe_media_path(media_root, blob_name) if blob_name else None
        disk_size = 0
        if blob_path is not None and blob_path.is_file():
            try:
                stat = blob_path.stat()
            except OSError:
                stat = None
            if stat is not None:
                if cutoff is not None and datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
                    continue
                disk_size = stat.st_size
        orphan_sf_count += 1
        orphan_sf_bytes += disk_size

    known_sf_files = set(StoredFile.objects.exclude(file="").values_list("file", flat=True))
    known_mv_files = set(MaterialVersion.objects.exclude(original_file="").values_list("original_file", flat=True))
    referenced_object_names = known_sf_files | known_mv_files

    untracked_object_count = 0
    untracked_object_bytes = 0
    for path in _iter_files_under(media_root / "objects"):
        rel_name = path.relative_to(media_root).as_posix()
        if rel_name in referenced_object_names:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if cutoff is not None and datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
            continue
        untracked_object_count += 1
        untracked_object_bytes += stat.st_size

    orphan_original_count = 0
    orphan_original_bytes = 0
    for path in _iter_files_under(media_root / "originals"):
        rel_name = path.relative_to(media_root).as_posix()
        if rel_name in referenced_object_names:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if cutoff is not None and datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
            continue
        orphan_original_count += 1
        orphan_original_bytes += stat.st_size

    known_previews = set(MaterialVersion.objects.exclude(preview_file="").values_list("preview_file", flat=True))
    orphan_preview_count = 0
    orphan_preview_bytes = 0
    for path in _iter_files_under(media_root / "previews"):
        rel_name = path.relative_to(media_root).as_posix()
        if rel_name in known_previews:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if cutoff is not None and datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
            continue
        orphan_preview_count += 1
        orphan_preview_bytes += stat.st_size

    referenced_artifact_shas = {
        s.lower()
        for s in (
            set(MaterialVersion.objects.exclude(sha256="").values_list("sha256", flat=True))
            | set(StoredFile.objects.exclude(sha256="").values_list("sha256", flat=True))
        )
        if s
    }
    orphan_thumbnail_count = 0
    orphan_thumbnail_bytes = 0
    for path in _iter_files_under(media_root / "thumbnails"):
        match = _THUMBNAIL_NAME_RE.match(path.name)
        if match and match.group(1).lower() in referenced_artifact_shas:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if cutoff is not None and datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
            continue
        orphan_thumbnail_count += 1
        orphan_thumbnail_bytes += stat.st_size

    orphan_tiff_page_count = 0
    orphan_tiff_page_bytes = 0
    for path in _iter_files_under(media_root / "tiff_pages"):
        match = _TIFF_PAGE_NAME_RE.match(path.name)
        if match and match.group(1).lower() in referenced_artifact_shas:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if cutoff is not None and datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
            continue
        orphan_tiff_page_count += 1
        orphan_tiff_page_bytes += stat.st_size

    orphan_pending_count = 0
    orphan_pending_bytes = 0
    pending_ttl_seconds = max(0.0, float(getattr(settings, "PENDING_UPLOAD_TTL_SECONDS", 86400)))
    if grace_hours is not None:
        pending_ttl_seconds = max(float(grace_hours) * 3600.0, pending_ttl_seconds)
    pending_cutoff = now - timedelta(seconds=pending_ttl_seconds)
    active_chunk_ids = _active_chunk_upload_ids(now)
    for staging_name in ("_pending_uploads", "_chunk_uploads"):
        staging_root = media_root / staging_name
        for path in _iter_files_under(staging_root):
            if staging_name == "_chunk_uploads" and _is_active_chunk_staging_path(staging_root, path, active_chunk_ids):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if datetime.fromtimestamp(stat.st_mtime, tz=UTC) > pending_cutoff:
                continue
            orphan_pending_count += 1
            orphan_pending_bytes += stat.st_size

    return {
        "orphan_stored_file_count": orphan_sf_count,
        "orphan_stored_file_bytes": orphan_sf_bytes,
        "untracked_object_count": untracked_object_count,
        "untracked_object_bytes": untracked_object_bytes,
        "orphan_original_count": orphan_original_count,
        "orphan_original_bytes": orphan_original_bytes,
        "orphan_preview_count": orphan_preview_count,
        "orphan_preview_bytes": orphan_preview_bytes,
        "orphan_thumbnail_count": orphan_thumbnail_count,
        "orphan_thumbnail_bytes": orphan_thumbnail_bytes,
        "orphan_tiff_page_count": orphan_tiff_page_count,
        "orphan_tiff_page_bytes": orphan_tiff_page_bytes,
        "orphan_pending_upload_count": orphan_pending_count,
        "orphan_pending_upload_bytes": orphan_pending_bytes,
        "orphan_file_count": (
            orphan_sf_count
            + untracked_object_count
            + orphan_original_count
            + orphan_preview_count
            + orphan_thumbnail_count
            + orphan_tiff_page_count
            + orphan_pending_count
        ),
        "orphan_reclaimable_bytes": (
            orphan_sf_bytes
            + untracked_object_bytes
            + orphan_original_bytes
            + orphan_preview_bytes
            + orphan_thumbnail_bytes
            + orphan_tiff_page_bytes
            + orphan_pending_bytes
        ),
    }


def run_storage_gc(*, dry_run: bool = False, grace_hours: float = 24.0) -> dict:
    """Safely reclaim unreferenced StoredFiles, untracked objects, and orphan previews past grace period."""
    if grace_hours < 0:
        raise ValueError("grace_hours must be >= 0")

    media_root = Path(settings.MEDIA_ROOT).resolve()
    media_root.mkdir(parents=True, exist_ok=True)
    lock_path = media_root / ".gc_storage.lock"
    lock_handle = lock_path.open("a+b")
    try:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise StorageGCLockError("Another gc_storage process is already running.") from exc
            raise

        now = timezone.now()
        cutoff = now - timedelta(hours=grace_hours)
        stale_minutes = max(1, int(getattr(settings, "STALE_PROCESSING_MINUTES", 15)))
        active_item_window_start = now - timedelta(minutes=stale_minutes)

        active_statuses = [MaterialVersion.Status.PENDING, MaterialVersion.Status.PROCESSING]
        has_unattached_active_batch_item = UploadBatchItem.objects.filter(
            status__in=active_statuses,
            material__isnull=True,
            created_at__gte=active_item_window_start,
        ).exists()
        active_batch_stored_file_ids = set(
            MaterialVersion.objects.filter(
                material__batch_item__status__in=active_statuses,
                stored_file__isnull=False,
            ).values_list("stored_file_id", flat=True)
        )

        has_version_ref = Exists(MaterialVersion.objects.filter(stored_file_id=OuterRef("pk")))
        referenced_kept = StoredFile.objects.filter(has_version_ref).count()
        stats = {
            "dry_run": bool(dry_run),
            "grace_hours": float(grace_hours),
            "referenced_kept": referenced_kept,
            "skipped_referenced": 0,
            "skipped_grace": 0,
            "skipped_active_batch": 0,
            "orphan_stored_files_deleted": 0,
            "orphan_objects_deleted": 0,
            "orphan_originals_deleted": 0,
            "orphan_previews_deleted": 0,
            "orphan_thumbnails_deleted": 0,
            "orphan_tiff_pages_deleted": 0,
            "orphan_pending_uploads_deleted": 0,
            "reclaimed_bytes": 0,
        }

        # Preload reference sets upfront before Phase 1 so dry_run=True preserves Phase 1 vs Phase 2 deduplication
        known_sf_files = set(StoredFile.objects.exclude(file="").values_list("file", flat=True))
        known_mv_files = set(MaterialVersion.objects.exclude(original_file="").values_list("original_file", flat=True))
        referenced_object_names = known_sf_files | known_mv_files
        known_previews = set(MaterialVersion.objects.exclude(preview_file="").values_list("preview_file", flat=True))

        # Phase 1: Orphan StoredFile records
        orphan_sfs = StoredFile.objects.filter(~has_version_ref).order_by("pk")
        for sf in orphan_sfs.iterator(chunk_size=200):
            if sf.pk in active_batch_stored_file_ids or has_unattached_active_batch_item:
                stats["skipped_active_batch"] += 1
                continue
            if sf.created_at > cutoff:
                stats["skipped_grace"] += 1
                continue

            blob_name = sf.file.name if sf.file else ""
            blob_path = _safe_media_path(media_root, blob_name) if blob_name else None
            disk_size = 0
            if blob_path is not None and blob_path.is_file():
                try:
                    stat = blob_path.stat()
                except OSError:
                    stat = None
                if stat is not None:
                    if datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
                        stats["skipped_grace"] += 1
                        continue
                    disk_size = stat.st_size

            ref_q = Q(stored_file_id=sf.pk)
            if blob_name:
                ref_q |= Q(original_file=blob_name)
            if MaterialVersion.objects.filter(ref_q).exists():
                stats["skipped_referenced"] += 1
                continue

            other_sf_shares_blob = (
                bool(blob_name) and StoredFile.objects.filter(file=blob_name).exclude(pk=sf.pk).exists()
            )
            if dry_run:
                stats["orphan_stored_files_deleted"] += 1
                if blob_path is not None and blob_path.is_file() and not other_sf_shares_blob:
                    stats["orphan_objects_deleted"] += 1
                    stats["reclaimed_bytes"] += disk_size
                continue

            deleted_ok = False
            should_unlink = False
            with transaction.atomic():
                locked_sf = StoredFile.objects.select_for_update().filter(pk=sf.pk).first()
                if locked_sf is None:
                    continue
                if locked_sf.created_at > cutoff:
                    stats["skipped_grace"] += 1
                    continue
                if UploadBatchItem.objects.filter(
                    status__in=active_statuses,
                    material__isnull=True,
                    created_at__gte=active_item_window_start,
                ).exists():
                    stats["skipped_active_batch"] += 1
                    continue
                locked_ref_q = Q(stored_file_id=locked_sf.pk)
                if blob_name:
                    locked_ref_q |= Q(original_file=blob_name)
                if MaterialVersion.objects.filter(locked_ref_q).exists():
                    stats["skipped_referenced"] += 1
                    continue
                locked_sf.delete()
                deleted_ok = True
                should_unlink = bool(blob_name) and not StoredFile.objects.filter(file=blob_name).exists()

            if deleted_ok:
                stats["orphan_stored_files_deleted"] += 1
                if should_unlink and blob_path is not None and blob_path.is_file():
                    if (
                        not StoredFile.objects.filter(file=blob_name).exists()
                        and not MaterialVersion.objects.filter(original_file=blob_name).exists()
                    ):
                        try:
                            st = blob_path.stat()
                            if datetime.fromtimestamp(st.st_mtime, tz=UTC) > cutoff:
                                stats["skipped_grace"] += 1
                            else:
                                size = st.st_size
                                blob_path.unlink()
                                stats["orphan_objects_deleted"] += 1
                                stats["reclaimed_bytes"] += size
                                _prune_empty_dirs(blob_path.parent, media_root / "objects")
                        except FileNotFoundError:
                            pass
                        except OSError:
                            logger.warning("Failed to unlink orphan blob %s", blob_name, exc_info=True)

        # Phase 2: Untracked files under MEDIA_ROOT/objects/ & Phase 2b: orphan files under MEDIA_ROOT/originals/
        for sub_root, stat_key in (
            (media_root / "objects", "orphan_objects_deleted"),
            (media_root / "originals", "orphan_originals_deleted"),
        ):
            for path in _iter_files_under(sub_root):
                rel_name = path.relative_to(media_root).as_posix()
                if rel_name in referenced_object_names:
                    continue
                if has_unattached_active_batch_item:
                    stats["skipped_active_batch"] += 1
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
                    stats["skipped_grace"] += 1
                    continue
                if dry_run:
                    stats[stat_key] += 1
                    stats["reclaimed_bytes"] += stat.st_size
                    continue
                if UploadBatchItem.objects.filter(
                    status__in=active_statuses,
                    material__isnull=True,
                    created_at__gte=active_item_window_start,
                ).exists():
                    stats["skipped_active_batch"] += 1
                    continue
                if (
                    StoredFile.objects.filter(file=rel_name).exists()
                    or MaterialVersion.objects.filter(original_file=rel_name).exists()
                ):
                    stats["skipped_referenced"] += 1
                    continue
                try:
                    st = path.stat()
                    if datetime.fromtimestamp(st.st_mtime, tz=UTC) > cutoff:
                        stats["skipped_grace"] += 1
                        continue
                    size = st.st_size
                    path.unlink()
                    stats[stat_key] += 1
                    stats["reclaimed_bytes"] += size
                    _prune_empty_dirs(path.parent, sub_root)
                except FileNotFoundError:
                    continue
                except OSError:
                    logger.warning("Failed to unlink untracked %s file %s", stat_key, rel_name, exc_info=True)

        # Phase 3: Orphan files under MEDIA_ROOT/previews/
        previews_root = media_root / "previews"
        for path in _iter_files_under(previews_root):
            rel_name = path.relative_to(media_root).as_posix()
            if rel_name in known_previews:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
                stats["skipped_grace"] += 1
                continue
            if dry_run:
                stats["orphan_previews_deleted"] += 1
                stats["reclaimed_bytes"] += stat.st_size
                continue
            if MaterialVersion.objects.filter(preview_file=rel_name).exists():
                stats["skipped_referenced"] += 1
                continue
            try:
                st = path.stat()
                if datetime.fromtimestamp(st.st_mtime, tz=UTC) > cutoff:
                    stats["skipped_grace"] += 1
                    continue
                size = st.st_size
                path.unlink()
                stats["orphan_previews_deleted"] += 1
                stats["reclaimed_bytes"] += size
                _prune_empty_dirs(path.parent, previews_root)
            except FileNotFoundError:
                continue
            except OSError:
                logger.warning("Failed to unlink orphan preview %s", rel_name, exc_info=True)

        # Phase 4: Orphan thumbnails under MEDIA_ROOT/thumbnails/
        thumbs_root = media_root / "thumbnails"
        referenced_artifact_shas = {
            s.lower()
            for s in (
                set(MaterialVersion.objects.exclude(sha256="").values_list("sha256", flat=True))
                | set(StoredFile.objects.exclude(sha256="").values_list("sha256", flat=True))
            )
            if s
        }
        for path in _iter_files_under(thumbs_root):
            match = _THUMBNAIL_NAME_RE.match(path.name)
            thumb_sha = match.group(1).lower() if match else ""
            if thumb_sha and thumb_sha in referenced_artifact_shas:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
                stats["skipped_grace"] += 1
                continue
            if dry_run:
                stats["orphan_thumbnails_deleted"] += 1
                stats["reclaimed_bytes"] += stat.st_size
                continue
            still_referenced = bool(thumb_sha) and (
                MaterialVersion.objects.filter(sha256=thumb_sha).exists()
                or StoredFile.objects.filter(sha256=thumb_sha).exists()
            )
            if still_referenced:
                stats["skipped_referenced"] += 1
            else:
                try:
                    st = path.stat()
                    if datetime.fromtimestamp(st.st_mtime, tz=UTC) > cutoff:
                        stats["skipped_grace"] += 1
                        continue
                    size = st.st_size
                    path.unlink()
                    stats["orphan_thumbnails_deleted"] += 1
                    stats["reclaimed_bytes"] += size
                    _prune_empty_dirs(path.parent, thumbs_root)
                except FileNotFoundError:
                    continue
                except OSError:
                    logger.warning("Failed to unlink orphan thumbnail %s", path.name, exc_info=True)

        # Phase 4b: Orphan TIFF page PNGs under MEDIA_ROOT/tiff_pages/
        tiff_pages_root = media_root / "tiff_pages"
        for path in _iter_files_under(tiff_pages_root):
            match = _TIFF_PAGE_NAME_RE.match(path.name)
            tiff_sha = match.group(1).lower() if match else ""
            if tiff_sha and tiff_sha in referenced_artifact_shas:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if datetime.fromtimestamp(stat.st_mtime, tz=UTC) > cutoff:
                stats["skipped_grace"] += 1
                continue
            if dry_run:
                stats["orphan_tiff_pages_deleted"] += 1
                stats["reclaimed_bytes"] += stat.st_size
                continue
            still_referenced = bool(tiff_sha) and (
                MaterialVersion.objects.filter(sha256=tiff_sha).exists()
                or StoredFile.objects.filter(sha256=tiff_sha).exists()
            )
            if still_referenced:
                stats["skipped_referenced"] += 1
            else:
                try:
                    st = path.stat()
                    if datetime.fromtimestamp(st.st_mtime, tz=UTC) > cutoff:
                        stats["skipped_grace"] += 1
                        continue
                    size = st.st_size
                    path.unlink()
                    stats["orphan_tiff_pages_deleted"] += 1
                    stats["reclaimed_bytes"] += size
                    _prune_empty_dirs(path.parent, tiff_pages_root)
                except FileNotFoundError:
                    continue
                except OSError:
                    logger.warning("Failed to unlink orphan TIFF page %s", path.name, exc_info=True)

        # Phase 5: Expired staging files under MEDIA_ROOT/_pending_uploads/ (and _chunk_uploads/ if present)
        pending_ttl_seconds = max(
            float(grace_hours) * 3600.0,
            max(0.0, float(getattr(settings, "PENDING_UPLOAD_TTL_SECONDS", 86400))),
        )
        pending_cutoff = now - timedelta(seconds=pending_ttl_seconds)
        active_chunk_ids = _active_chunk_upload_ids(now)
        for staging_name in ("_pending_uploads", "_chunk_uploads"):
            staging_root = media_root / staging_name
            for path in _iter_files_under(staging_root):
                if staging_name == "_chunk_uploads" and _is_active_chunk_staging_path(
                    staging_root, path, active_chunk_ids
                ):
                    stats["skipped_grace"] += 1
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if datetime.fromtimestamp(stat.st_mtime, tz=UTC) > pending_cutoff:
                    stats["skipped_grace"] += 1
                    continue
                if dry_run:
                    stats["orphan_pending_uploads_deleted"] += 1
                    stats["reclaimed_bytes"] += stat.st_size
                    continue
                try:
                    st = path.stat()
                    if datetime.fromtimestamp(st.st_mtime, tz=UTC) > pending_cutoff:
                        stats["skipped_grace"] += 1
                        continue
                    size = st.st_size
                    path.unlink()
                    stats["orphan_pending_uploads_deleted"] += 1
                    stats["reclaimed_bytes"] += size
                    _prune_empty_dirs(path.parent, staging_root)
                except FileNotFoundError:
                    continue
                except OSError:
                    logger.warning("Failed to unlink expired staging file %s", path.name, exc_info=True)
            if not dry_run:
                _prune_stale_empty_dirs(staging_root, pending_cutoff)

        if not dry_run:
            try:
                cache.delete(orphan_storage_cache_key())
            except Exception:
                logger.warning("Failed to invalidate orphan storage cache", exc_info=True)

        return stats
    finally:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_handle.close()


def refresh_orphan_storage_cache(
    *,
    grace_hours: float | None = None,
    ttl_seconds: int = ORPHAN_STORAGE_CACHE_TTL,
    use_cache: bool = True,
    estimator=None,
) -> dict:
    """Compute orphan storage estimate and store it in Django cache."""
    fn = estimator or estimate_orphan_storage
    raw_stats = fn(grace_hours=grace_hours)
    stats = dict(raw_stats) if isinstance(raw_stats, dict) else {}
    stats.setdefault("cached_at", timezone.now().isoformat())
    if use_cache:
        try:
            cache.set(orphan_storage_cache_key(), stats, timeout=max(1, int(ttl_seconds)))
        except Exception:
            logger.warning("Failed to write orphan storage cache", exc_info=True)
    return stats


def get_cached_orphan_storage_readonly(
    *,
    grace_hours: float | None = None,
    use_cache: bool = True,
) -> dict | None:
    """Read cached orphan storage estimate without ever triggering a synchronous os.walk."""
    _ = grace_hours
    if not use_cache:
        return None
    try:
        cached = cache.get(orphan_storage_cache_key())
        if isinstance(cached, dict):
            return cached
    except Exception:
        logger.debug("Readonly orphan storage cache lookup failed", exc_info=True)
    return None


def get_cached_orphan_storage(
    *,
    grace_hours: float | None = None,
    ttl_seconds: int = ORPHAN_STORAGE_CACHE_TTL,
    use_cache: bool = True,
    estimator=None,
) -> dict:
    """Return cached orphan storage estimate, refreshing it on cache miss."""
    if use_cache:
        try:
            cached = cache.get(orphan_storage_cache_key())
            if isinstance(cached, dict):
                return cached
        except Exception:
            pass
    return refresh_orphan_storage_cache(
        grace_hours=grace_hours,
        ttl_seconds=ttl_seconds,
        use_cache=use_cache,
        estimator=estimator,
    )
