import json

from django.core.management.base import BaseCommand, CommandError

from library.services.storage_governance import StorageGCLockError, run_storage_gc


class Command(BaseCommand):
    help = "Safely garbage-collect unreferenced StoredFile records, untracked objects, and orphan previews."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report reclaimable candidates and bytes without deleting DB rows or disk files.",
        )
        parser.add_argument(
            "--grace-hours",
            type=float,
            default=24.0,
            help="Minimum age in hours before unreferenced blobs or previews can be reclaimed (default: 24).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON statistics.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        grace_hours = float(options["grace_hours"])
        as_json = bool(options["json"])

        if grace_hours < 0:
            raise CommandError("--grace-hours must be >= 0.")

        try:
            stats = run_storage_gc(dry_run=dry_run, grace_hours=grace_hours)
        except StorageGCLockError as exc:
            raise CommandError("存储垃圾回收正在运行中（无法获取文件锁），请稍后重试。") from exc
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        if as_json:
            self.stdout.write(json.dumps(stats, ensure_ascii=False, indent=2))
            return

        mode_label = "DRY-RUN" if dry_run else "APPLIED"
        lines = [
            f"gc_storage [{mode_label}] (grace_hours={stats['grace_hours']:.1f})",
            f"  referenced_kept: {stats['referenced_kept']}",
            f"  skipped_referenced: {stats['skipped_referenced']}",
            f"  skipped_grace: {stats['skipped_grace']}",
            f"  skipped_active_batch: {stats['skipped_active_batch']}",
            f"  orphan_stored_files_deleted: {stats['orphan_stored_files_deleted']}",
            f"  orphan_objects_deleted: {stats['orphan_objects_deleted']}",
            f"  orphan_originals_deleted: {stats['orphan_originals_deleted']}",
            f"  orphan_previews_deleted: {stats['orphan_previews_deleted']}",
            f"  orphan_thumbnails_deleted: {stats['orphan_thumbnails_deleted']}",
            f"  orphan_tiff_pages_deleted: {stats['orphan_tiff_pages_deleted']}",
            f"  orphan_pending_uploads_deleted: {stats['orphan_pending_uploads_deleted']}",
            f"  reclaimed_bytes: {stats['reclaimed_bytes']}",
        ]
        self.stdout.write(self.style.SUCCESS("\n".join(lines)))
