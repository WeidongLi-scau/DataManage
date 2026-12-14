import json
from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from library.models import AuditLog, MaterialVersion
from library.services.uploads import (
    ContentSecurityBlockedError,
    record_security_flag_audit,
    scan_upload_content_security,
)


def _resolve_under(root: Path, rel_name: str) -> Path | None:
    if not rel_name or rel_name.startswith(("/", "\\")) or "\\" in rel_name:
        return None
    try:
        candidate = (root / rel_name).resolve()
    except (OSError, ValueError):
        return None
    if not candidate.is_relative_to(root):
        return None
    return candidate


def _resolve_version_source(version: MaterialVersion, media_root: Path) -> tuple[str, Path | str | None]:
    orig_rel = version.original_file.name if version.original_file else ""
    sf_rel = version.stored_file.file.name if (version.stored_file_id and version.stored_file.file) else ""

    for rel_name in (orig_rel, sf_rel):
        if not rel_name:
            continue
        candidate = _resolve_under(media_root, rel_name)
        if candidate is not None and candidate.is_file():
            return "path", candidate

    if not isinstance(default_storage, FileSystemStorage):
        for rel_name in (orig_rel, sf_rel):
            if rel_name:
                try:
                    if default_storage.exists(rel_name):
                        return "storage", rel_name
                except Exception:
                    continue

    return "missing", None


class Command(BaseCommand):
    help = "Backfill empty security_flags ({}) on MaterialVersion records using content security scanning."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Scan candidate versions and report statistics without writing to the database.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=100,
            help="Chunk size used when iterating MaterialVersion rows (default: 100).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Maximum number of unscanned MaterialVersion rows to inspect.",
        )
        parser.add_argument(
            "--active-only",
            action="store_true",
            help="Only scan versions belonging to non-deleted materials and non-deleted folders.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON summary to stdout.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        batch_size = int(options["batch_size"])
        limit = options["limit"]
        active_only = bool(options["active_only"])
        as_json = bool(options["json"])

        if batch_size < 1:
            raise CommandError("--batch-size must be >= 1.")
        if limit is not None and limit < 1:
            raise CommandError("--limit must be >= 1.")

        media_root = Path(settings.MEDIA_ROOT).resolve()
        qs = (
            MaterialVersion.objects.filter(security_flags={})
            .select_related("stored_file")
            .only(
                "id",
                "material_id",
                "version_number",
                "original_file",
                "original_name",
                "extension",
                "content_type",
                "security_flags",
                "stored_file__id",
                "stored_file__file",
            )
            .order_by("pk")
        )
        if active_only:
            qs = qs.filter(material__deleted_at__isnull=True).filter(
                Q(material__folder__isnull=True) | Q(material__folder__deleted_at__isnull=True)
            )

        total_unscanned = qs.count()
        if limit is not None:
            qs = qs[:limit]

        scanned = 0
        updated = 0
        clean_count = 0
        warning_count = 0
        blocked_count = 0
        missing_count = 0
        error_count = 0

        for version in qs.iterator(chunk_size=batch_size):
            scanned += 1
            kind, source = _resolve_version_source(version, media_root)
            if kind == "missing" or source is None:
                missing_count += 1
                if not as_json:
                    self.stderr.write(
                        self.style.WARNING(
                            f"Missing blob for version_id={version.pk} (material_id={version.material_id}); skipped."
                        )
                    )
                continue

            try:
                if kind == "path":
                    flags = scan_upload_content_security(
                        source,
                        filename=version.original_name or "",
                        extension=version.extension or "",
                        content_type=version.content_type or "",
                    )
                else:
                    with default_storage.open(str(source), "rb") as fh:
                        flags = scan_upload_content_security(
                            fh,
                            filename=version.original_name or "",
                            extension=version.extension or "",
                            content_type=version.content_type or "",
                        )
            except ContentSecurityBlockedError as exc:
                flags = dict(exc.flags)
            except Exception as exc:
                error_count += 1
                if not as_json:
                    self.stderr.write(
                        self.style.WARNING(f"Scan failed for version_id={version.pk}: {type(exc).__name__}")
                    )
                continue

            risk = flags.get("risk_level", "clean")
            if risk == "blocked":
                blocked_count += 1
            elif risk == "warning":
                warning_count += 1
            else:
                clean_count += 1

            if dry_run:
                continue

            rows_updated = MaterialVersion.objects.filter(pk=version.pk, security_flags={}).update(security_flags=flags)
            if rows_updated:
                updated += rows_updated
                if risk in {"warning", "blocked"}:
                    record_security_flag_audit(
                        actor=None,
                        obj=version,
                        flags=flags,
                        filename=version.original_name or "",
                        material_id=version.material_id,
                        version_number=version.version_number,
                    )

        if not dry_run and updated > 0:
            AuditLog.objects.create(
                actor=None,
                action="system.security.backfill",
                object_type="MaterialVersion",
                object_id="",
                source="cli",
                details={
                    "active_only": active_only,
                    "total_unscanned": total_unscanned,
                    "scanned": scanned,
                    "updated": updated,
                    "clean": clean_count,
                    "warning": warning_count,
                    "blocked": blocked_count,
                    "missing": missing_count,
                    "errors": error_count,
                },
            )

        summary = {
            "dry_run": dry_run,
            "active_only": active_only,
            "total_unscanned": total_unscanned,
            "scanned": scanned,
            "updated": updated,
            "clean": clean_count,
            "warning": warning_count,
            "blocked": blocked_count,
            "missing": missing_count,
            "errors": error_count,
        }
        if as_json:
            self.stdout.write(json.dumps(summary, ensure_ascii=False))
            return

        prefix = "[DRY-RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}backfill_security_flags complete: "
                f"unscanned={total_unscanned}, scanned={scanned}, updated={updated}, "
                f"clean={clean_count}, warning={warning_count}, blocked={blocked_count}, "
                f"missing={missing_count}, errors={error_count}"
            )
        )
