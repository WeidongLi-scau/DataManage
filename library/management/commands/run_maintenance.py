from datetime import timedelta
import json
import logging
from pathlib import Path
import shutil

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from library.models import AuditLog, ChunkedUploadSession, MaterialVersion, UserSession
from library.services.storage_governance import (
    StorageGCLockError,
    refresh_orphan_storage_cache,
    run_storage_gc,
)
from library.services.tasks import recover_stale_processing_versions

logger = logging.getLogger(__name__)


def _cleanup_expired_chunk_dirs(media_root: Path, expired_upload_ids: list[str]) -> int:
    chunk_root = media_root / "_chunk_uploads"
    if not chunk_root.is_dir() or not expired_upload_ids:
        return 0
    removed = 0
    resolved_root = chunk_root.resolve()
    for uid in expired_upload_ids:
        if not uid:
            continue
        for candidate in (chunk_root / uid, chunk_root / f"{uid}.part"):
            try:
                resolved_cand = candidate.resolve()
            except OSError:
                continue
            if not resolved_cand.is_relative_to(resolved_root) or resolved_cand == resolved_root:
                continue
            if resolved_cand.is_dir() and not resolved_cand.is_symlink():
                shutil.rmtree(resolved_cand, ignore_errors=True)
                removed += 1
            elif resolved_cand.is_file() and not resolved_cand.is_symlink():
                try:
                    resolved_cand.unlink()
                    removed += 1
                except OSError:
                    pass
    return removed


class Command(BaseCommand):
    help = (
        "Run periodic maintenance: expire stale upload/user sessions, clean expired staging files, "
        "recover stale processing tasks, refresh orphan storage cache, and log system.maintenance."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report maintenance candidates without mutating database rows, files, cache, or AuditLog.",
        )
        parser.add_argument(
            "--grace-hours",
            type=float,
            default=24.0,
            help="Minimum age in hours before orphan blobs or staging files are reclaimed (default: 24).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON summary.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        grace_hours = float(options["grace_hours"])
        as_json = bool(options["json"])

        if grace_hours < 0:
            raise CommandError("--grace-hours must be >= 0.")

        now = timezone.now()
        media_root = Path(settings.MEDIA_ROOT).resolve()

        # 1. Storage GC (includes expired _pending_uploads & _chunk_uploads)
        gc_locked = False
        try:
            gc_stats = run_storage_gc(dry_run=dry_run, grace_hours=grace_hours)
        except StorageGCLockError:
            gc_locked = True
            gc_stats = {"skipped_due_to_lock": True}

        # 2. Expire stale ChunkedUploadSession rows and clean their staging artifacts
        stale_chunk_qs = ChunkedUploadSession.objects.filter(
            status=ChunkedUploadSession.Status.ACTIVE,
            expires_at__lte=now,
        )
        expired_chunk_ids = [str(uid) for uid in stale_chunk_qs.values_list("upload_id", flat=True)]
        expired_chunk_sessions = len(expired_chunk_ids)
        removed_chunk_staging = 0
        if not dry_run and expired_chunk_sessions > 0:
            stale_chunk_qs.update(status=ChunkedUploadSession.Status.EXPIRED, updated_at=now)
            removed_chunk_staging = _cleanup_expired_chunk_dirs(media_root, expired_chunk_ids)

        # 3. Expire stale UserSession rows
        session_ttl = max(
            60,
            int(
                getattr(
                    settings,
                    "USER_SESSION_STALE_SECONDS",
                    max(int(getattr(settings, "SESSION_COOKIE_AGE", 28800)), 86400),
                )
            ),
        )
        session_cutoff = now - timedelta(seconds=session_ttl)
        stale_user_sessions_qs = UserSession.objects.filter(
            revoked_at__isnull=True,
            last_seen_at__lte=session_cutoff,
        )
        if dry_run:
            expired_user_sessions = stale_user_sessions_qs.count()
        else:
            expired_user_sessions = stale_user_sessions_qs.update(revoked_at=now)

        # 4. Check / recover stale processing MaterialVersion tasks
        stale_minutes = max(1, int(getattr(settings, "STALE_PROCESSING_MINUTES", 15)))
        stale_task_cutoff = now - timedelta(minutes=stale_minutes)
        if dry_run:
            recovered_stale_tasks = MaterialVersion.objects.filter(
                status=MaterialVersion.Status.PROCESSING,
                updated_at__lte=stale_task_cutoff,
            ).count()
        else:
            recovered_stale_tasks = recover_stale_processing_versions(stale_minutes=stale_minutes, now=now)

        # 5. Refresh orphan storage cache
        orphan_cache_refreshed = False
        if not dry_run:
            try:
                refresh_orphan_storage_cache(grace_hours=None, use_cache=not getattr(settings, "TESTING", False))
                orphan_cache_refreshed = True
            except Exception:
                logger.warning("Failed to refresh orphan storage cache during maintenance", exc_info=True)

        summary = {
            "dry_run": dry_run,
            "grace_hours": grace_hours,
            "gc_locked": gc_locked,
            "orphan_pending_uploads_deleted": gc_stats.get("orphan_pending_uploads_deleted", 0),
            "reclaimed_bytes": gc_stats.get("reclaimed_bytes", 0),
            "expired_chunk_sessions": expired_chunk_sessions,
            "removed_chunk_staging": removed_chunk_staging,
            "expired_user_sessions": expired_user_sessions,
            "recovered_stale_tasks": recovered_stale_tasks,
            "orphan_cache_refreshed": orphan_cache_refreshed,
        }

        if not dry_run:
            AuditLog.objects.create(
                actor=None,
                action="system.maintenance",
                object_type="System",
                object_id="maintenance",
                details=summary,
            )

        if as_json:
            self.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2))
            return

        mode_label = "DRY-RUN" if dry_run else "APPLIED"
        lines = [
            f"run_maintenance [{mode_label}]",
            f"  orphan_pending_uploads_deleted: {summary['orphan_pending_uploads_deleted']}",
            f"  reclaimed_bytes: {summary['reclaimed_bytes']}",
            f"  expired_chunk_sessions: {summary['expired_chunk_sessions']}",
            f"  expired_user_sessions: {summary['expired_user_sessions']}",
            f"  recovered_stale_tasks: {summary['recovered_stale_tasks']}",
            f"  orphan_cache_refreshed: {summary['orphan_cache_refreshed']}",
        ]
        self.stdout.write(self.style.SUCCESS("\n".join(lines)))
