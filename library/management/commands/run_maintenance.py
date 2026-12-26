from datetime import timedelta
import json
import logging
from pathlib import Path
import shutil
import time

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from library.models import AuditLog, ChunkedUploadSession, MaterialVersion, Notification, UserSession
from library.services.notifications import dispatch_review_deadline_alerts
from library.services.storage_governance import (
    StorageGCLockError,
    refresh_orphan_storage_cache,
    run_storage_gc,
)
from library.services.subscriptions import dispatch_subscriptions
from library.services.tasks import recover_stale_processing_versions
from library.services.watermark import (
    WATERMARK_DISK_CACHE_MAX_BYTES,
    WATERMARK_DISK_CACHE_TTL_SECONDS,
    prune_watermark_disk_cache,
)

logger = logging.getLogger(__name__)


def _cleanup_expired_chunk_dirs(media_root: Path, expired_upload_ids: list[str]) -> int:
    chunk_root = media_root / "_chunk_uploads"
    if not chunk_root.is_dir() or not expired_upload_ids:
        return 0
    removed = 0
    resolved_root = chunk_root.resolve()
    for uid in expired_upload_ids:
        if not uid or "/" in uid or "\\" in uid or uid in {".", ".."}:
            continue
        candidates = [
            chunk_root / uid,
            chunk_root / f"{uid}.part",
            chunk_root / f"{uid}.completing",
            *sorted(chunk_root.glob(f"{uid}.*")),
        ]
        seen_paths: set[Path] = set()
        for candidate in candidates:
            if candidate.is_symlink():
                continue
            try:
                resolved_cand = candidate.resolve()
            except OSError:
                continue
            if resolved_cand in seen_paths:
                continue
            seen_paths.add(resolved_cand)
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


def _estimate_watermark_disk_cache_prune(media_root: Path) -> tuple[int, int]:
    configured = getattr(settings, "WATERMARK_DISK_CACHE_DIR", "")
    cache_dir = Path(configured) if configured else (media_root / "_watermark_cache")
    if not cache_dir.is_dir():
        return 0, 0

    eff_ttl = max(0, int(getattr(settings, "WATERMARK_DISK_CACHE_TTL_SECONDS", WATERMARK_DISK_CACHE_TTL_SECONDS)))
    eff_max_bytes = max(0, int(getattr(settings, "WATERMARK_DISK_CACHE_MAX_BYTES", WATERMARK_DISK_CACHE_MAX_BYTES)))
    now_ts = time.time()
    removed_files = 0
    reclaimed_bytes = 0
    surviving: list[tuple[float, int]] = []

    try:
        entries = list(cache_dir.iterdir())
    except OSError:
        return 0, 0

    for entry in entries:
        if entry.is_symlink():
            continue
        try:
            if not entry.is_file():
                continue
            st = entry.stat()
        except OSError:
            continue
        age = now_ts - st.st_mtime
        if entry.name.endswith(".pdf.tmp"):
            if age > max(300, eff_ttl):
                removed_files += 1
                reclaimed_bytes += st.st_size
            continue
        if age > eff_ttl:
            removed_files += 1
            reclaimed_bytes += st.st_size
        else:
            surviving.append((st.st_mtime, st.st_size))

    total_bytes = sum(size for _, size in surviving)
    if total_bytes > eff_max_bytes:
        surviving.sort(key=lambda item: item[0])
        for _, size in surviving:
            if total_bytes <= eff_max_bytes:
                break
            removed_files += 1
            reclaimed_bytes += size
            total_bytes -= size

    return removed_files, reclaimed_bytes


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
        parser.add_argument(
            "--skip-deadline-alerts",
            action="store_true",
            help="Skip dispatching idempotent review deadline alerts.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        grace_hours = float(options["grace_hours"])
        as_json = bool(options["json"])
        skip_deadline_alerts = bool(options["skip_deadline_alerts"])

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
            status__in=[
                ChunkedUploadSession.Status.ACTIVE,
                ChunkedUploadSession.Status.COMPLETING,
            ],
            expires_at__lte=now,
        )
        expired_chunk_ids = [str(uid) for uid in stale_chunk_qs.values_list("upload_id", flat=True)]
        expired_chunk_sessions = len(expired_chunk_ids)
        removed_chunk_staging = 0
        if not dry_run and expired_chunk_sessions > 0:
            stale_chunk_qs.update(status=ChunkedUploadSession.Status.EXPIRED, updated_at=now)
            removed_chunk_staging += _cleanup_expired_chunk_dirs(media_root, expired_chunk_ids)

        # 2b. Purge finished ChunkedUploadSession rows past retention
        chunk_retention_days = max(0, int(getattr(settings, "CHUNKED_UPLOAD_RETENTION_DAYS", 7)))
        purged_chunk_sessions = 0
        if chunk_retention_days > 0:
            finished_chunk_cutoff = now - timedelta(days=chunk_retention_days)
            old_finished_chunks_qs = ChunkedUploadSession.objects.filter(
                status__in=[
                    ChunkedUploadSession.Status.COMPLETED,
                    ChunkedUploadSession.Status.ABORTED,
                    ChunkedUploadSession.Status.EXPIRED,
                ],
                updated_at__lt=finished_chunk_cutoff,
            )
            if dry_run:
                purged_chunk_sessions = old_finished_chunks_qs.count()
            else:
                old_finished_ids = [str(uid) for uid in old_finished_chunks_qs.values_list("upload_id", flat=True)]
                if old_finished_ids:
                    purged_chunk_sessions, _ = old_finished_chunks_qs.delete()
                    removed_chunk_staging += _cleanup_expired_chunk_dirs(media_root, old_finished_ids)

        # 3. Expire stale UserSession rows and sync Django sessions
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
        expired_user_rows = list(stale_user_sessions_qs.values_list("pk", "session_key"))
        expired_pks = [pk for pk, _ in expired_user_rows]
        expired_keys = [sk for _, sk in expired_user_rows if sk]
        if dry_run:
            expired_user_sessions = len(expired_user_rows)
            expired_django_sessions = Session.objects.filter(expire_date__lt=now).count()
            for i in range(0, len(expired_keys), 500):
                expired_django_sessions += Session.objects.filter(
                    session_key__in=expired_keys[i : i + 500],
                    expire_date__gte=now,
                ).count()
        else:
            expired_user_sessions = 0
            for i in range(0, len(expired_pks), 500):
                expired_user_sessions += UserSession.objects.filter(
                    pk__in=expired_pks[i : i + 500],
                    revoked_at__isnull=True,
                ).update(revoked_at=now)
            deleted_matched_sessions = 0
            for i in range(0, len(expired_keys), 500):
                deleted_count, _ = Session.objects.filter(session_key__in=expired_keys[i : i + 500]).delete()
                deleted_matched_sessions += deleted_count
            expired_by_date = Session.objects.filter(expire_date__lt=now).count()
            call_command("clearsessions")
            expired_django_sessions = deleted_matched_sessions + expired_by_date

        # 3b. Configurable AuditLog & Notification retention cleanup
        audit_retention_days = max(0, int(getattr(settings, "AUDIT_LOG_RETENTION_DAYS", 0)))
        purged_audit_logs = 0
        if audit_retention_days > 0:
            audit_cutoff = now - timedelta(days=audit_retention_days)
            old_audits_qs = AuditLog.objects.filter(created_at__lt=audit_cutoff)
            if dry_run:
                purged_audit_logs = old_audits_qs.count()
            else:
                purged_audit_logs, _ = old_audits_qs.delete()

        notif_retention_days = max(0, int(getattr(settings, "NOTIFICATION_RETENTION_DAYS", 0)))
        purged_notifications = 0
        if notif_retention_days > 0:
            notif_cutoff = now - timedelta(days=notif_retention_days)
            old_notifs_qs = Notification.objects.filter(created_at__lt=notif_cutoff)
            if dry_run:
                purged_notifications = old_notifs_qs.count()
            else:
                purged_notifications, _ = old_notifs_qs.delete()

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

        # 5. Prune expired watermark disk cache
        watermark_cache_removed_files = 0
        watermark_cache_reclaimed_bytes = 0
        if dry_run:
            try:
                watermark_cache_removed_files, watermark_cache_reclaimed_bytes = _estimate_watermark_disk_cache_prune(
                    media_root
                )
            except Exception:
                logger.warning("Failed to estimate watermark disk cache pruning", exc_info=True)
        else:
            try:
                wm_res = prune_watermark_disk_cache()
                if isinstance(wm_res, dict):
                    watermark_cache_removed_files = int(wm_res.get("removed_files", 0) or 0)
                    watermark_cache_reclaimed_bytes = int(wm_res.get("reclaimed_bytes", 0) or 0)
                elif isinstance(wm_res, (tuple, list)) and len(wm_res) >= 2:
                    watermark_cache_removed_files = int(wm_res[0] or 0)
                    watermark_cache_reclaimed_bytes = int(wm_res[1] or 0)
            except Exception:
                logger.warning("Failed to prune watermark disk cache during maintenance", exc_info=True)

        # 6. Refresh orphan storage cache
        orphan_cache_refreshed = False
        if not dry_run:
            try:
                refresh_orphan_storage_cache(grace_hours=None, use_cache=True)
                orphan_cache_refreshed = True
            except Exception:
                logger.warning("Failed to refresh orphan storage cache during maintenance", exc_info=True)

        # 7. Idempotent review deadline alerts
        review_deadline_alerts_created = 0
        review_deadline_alerts_skipped = 0
        if not skip_deadline_alerts:
            try:
                deadline_res = dispatch_review_deadline_alerts(now=now, dry_run=dry_run)
                review_deadline_alerts_created = int(deadline_res.get("created", 0) or 0)
                review_deadline_alerts_skipped = int(deadline_res.get("skipped", 0) or 0)
            except Exception:
                logger.warning("Failed to dispatch review deadline alerts during maintenance", exc_info=True)

        summary = {
            "subscription_alerts_created": dispatch_subscriptions(now=now, dry_run=dry_run),
            "dry_run": dry_run,
            "grace_hours": grace_hours,
            "gc_locked": gc_locked,
            "orphan_pending_uploads_deleted": gc_stats.get("orphan_pending_uploads_deleted", 0),
            "orphan_tiff_pages_deleted": gc_stats.get("orphan_tiff_pages_deleted", 0),
            "reclaimed_bytes": gc_stats.get("reclaimed_bytes", 0),
            "watermark_cache_removed_files": watermark_cache_removed_files,
            "watermark_cache_reclaimed_bytes": watermark_cache_reclaimed_bytes,
            "expired_chunk_sessions": expired_chunk_sessions,
            "removed_chunk_staging": removed_chunk_staging,
            "purged_chunk_sessions": purged_chunk_sessions,
            "expired_user_sessions": expired_user_sessions,
            "expired_django_sessions": expired_django_sessions,
            "purged_audit_logs": purged_audit_logs,
            "purged_notifications": purged_notifications,
            "recovered_stale_tasks": recovered_stale_tasks,
            "orphan_cache_refreshed": orphan_cache_refreshed,
            "review_deadline_alerts_created": review_deadline_alerts_created,
            "review_deadline_alerts_skipped": review_deadline_alerts_skipped,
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
            f"  orphan_tiff_pages_deleted: {summary['orphan_tiff_pages_deleted']}",
            f"  reclaimed_bytes: {summary['reclaimed_bytes']}",
            f"  watermark_cache_removed_files: {summary['watermark_cache_removed_files']}",
            f"  watermark_cache_reclaimed_bytes: {summary['watermark_cache_reclaimed_bytes']}",
            f"  expired_chunk_sessions: {summary['expired_chunk_sessions']}",
            f"  purged_chunk_sessions: {summary['purged_chunk_sessions']}",
            f"  expired_user_sessions: {summary['expired_user_sessions']}",
            f"  expired_django_sessions: {summary['expired_django_sessions']}",
            f"  purged_audit_logs: {summary['purged_audit_logs']}",
            f"  purged_notifications: {summary['purged_notifications']}",
            f"  recovered_stale_tasks: {summary['recovered_stale_tasks']}",
            f"  orphan_cache_refreshed: {summary['orphan_cache_refreshed']}",
            f"  subscription_alerts_created: {summary['subscription_alerts_created']}",
            f"  review_deadline_alerts_created: {summary['review_deadline_alerts_created']}",
            f"  review_deadline_alerts_skipped: {summary['review_deadline_alerts_skipped']}",
        ]
        self.stdout.write(self.style.SUCCESS("\n".join(lines)))
