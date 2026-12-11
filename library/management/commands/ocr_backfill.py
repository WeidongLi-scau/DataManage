from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from pypdf import PdfReader

from library.models import MaterialVersion
from library.services.ocr import OCR_IMAGE_EXTENSIONS, effective_char_count
from library.services.tasks import build_rq_retry, process_version


class Command(BaseCommand):
    help = "Scan active low-text PDFs and images and backfill OCR text extraction."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report candidate low-text PDFs and images without modifying or enqueuing tasks.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Maximum number of candidate versions to process or enqueue.",
        )
        parser.add_argument(
            "--enqueue",
            action="store_true",
            help="Enqueue process_version(version_id, force=True) via RQ instead of running synchronously.",
        )
        parser.add_argument(
            "--min-chars-per-page",
            type=int,
            default=None,
            help="Minimum effective characters per page threshold for PDFs (defaults to settings.OCR_MIN_CHARS_PER_PAGE).",
        )

    def _pdf_page_count(self, version: MaterialVersion) -> int:
        meta = version.extraction_meta if isinstance(version.extraction_meta, dict) else {}
        cached_pages = meta.get("page_count")
        if isinstance(cached_pages, int) and cached_pages > 0:
            return cached_pages
        try:
            file_path = version.original_file.path if version.original_file else ""
            if file_path and Path(file_path).is_file():
                return max(1, len(PdfReader(file_path, strict=False).pages))
        except Exception:
            pass
        return 1

    def _needs_ocr(self, version: MaterialVersion, *, min_chars_per_page: int) -> bool:
        meta = version.extraction_meta if isinstance(version.extraction_meta, dict) else {}
        ext = (version.extension or "").lower()
        eff_chars = effective_char_count(version.extracted_text)
        if meta.get("ocr_status") == "unavailable":
            return True
        if meta.get("ocr_applied"):
            if eff_chars == 0 and (ext == ".pdf" or ext in OCR_IMAGE_EXTENSIONS):
                return True
            return False
        if ext in OCR_IMAGE_EXTENSIONS:
            return eff_chars < min_chars_per_page
        if ext == ".pdf":
            if eff_chars == 0:
                return True
            if eff_chars >= min_chars_per_page * 1000:
                return False
            page_count = self._pdf_page_count(version)
            return (eff_chars / max(1, page_count)) < min_chars_per_page
        return False

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        enqueue = bool(options["enqueue"])
        limit = options["limit"]
        raw_min_chars = options["min_chars_per_page"]

        if limit is not None and limit < 1:
            raise CommandError("--limit must be >= 1.")
        min_chars_per_page = (
            int(raw_min_chars)
            if raw_min_chars is not None
            else max(1, int(getattr(settings, "OCR_MIN_CHARS_PER_PAGE", 30)))
        )
        if min_chars_per_page < 1:
            raise CommandError("--min-chars-per-page must be >= 1.")

        if not dry_run and not getattr(settings, "OCR_ENABLED", True):
            self.stdout.write(self.style.WARNING("OCR_ENABLED is False; skipping live backfill."))
            return

        target_extensions = [".pdf", *sorted(OCR_IMAGE_EXTENSIONS)]
        queryset = (
            MaterialVersion.objects.filter(
                current_for__isnull=False,
                current_for__deleted_at__isnull=True,
                extension__in=target_extensions,
                status__in=[MaterialVersion.Status.READY, MaterialVersion.Status.FAILED],
            )
            .filter(Q(current_for__folder__isnull=True) | Q(current_for__folder__deleted_at__isnull=True))
            .only("id", "material_id", "extension", "extracted_text", "extraction_meta", "original_file", "status")
            .order_by("id")
        )

        scanned_total = 0
        pdf_candidates = 0
        image_candidates = 0
        selected: list[MaterialVersion] = []

        for version in queryset.iterator(chunk_size=200):
            scanned_total += 1
            if not self._needs_ocr(version, min_chars_per_page=min_chars_per_page):
                continue
            ext = (version.extension or "").lower()
            if ext == ".pdf":
                pdf_candidates += 1
            else:
                image_candidates += 1
            if limit is None or len(selected) < limit:
                selected.append(version)

        total_candidates = pdf_candidates + image_candidates
        mode = "DRY-RUN" if dry_run else ("ENQUEUE" if enqueue else "SYNC")

        if dry_run:
            lines = [
                f"ocr_backfill [{mode}] (min_chars_per_page={min_chars_per_page})",
                f"  scanned_active_versions: {scanned_total}",
                f"  candidates_total: {total_candidates} (pdf={pdf_candidates}, image={image_candidates})",
                f"  selected_count: {len(selected)}",
            ]
            self.stdout.write(self.style.SUCCESS("\n".join(lines)))
            return

        processed = 0
        enqueued = 0
        failed = 0
        if enqueue:
            from django_rq import enqueue as rq_enqueue

            job_timeout = getattr(settings, "RQ_PROCESS_TIMEOUT", 600)
            for version in selected:
                try:
                    rq_enqueue(
                        "library.tasks.process_version",
                        version.pk,
                        force=True,
                        job_timeout=job_timeout,
                        retry=build_rq_retry(),
                    )
                    enqueued += 1
                except Exception as exc:
                    failed += 1
                    self.stderr.write(
                        self.style.WARNING(f"Failed to enqueue version_id={version.pk}: {type(exc).__name__}")
                    )
        else:
            for version in selected:
                try:
                    status = process_version(version.pk, force=True)
                    if status == MaterialVersion.Status.READY:
                        processed += 1
                    else:
                        failed += 1
                except Exception as exc:
                    failed += 1
                    self.stderr.write(
                        self.style.WARNING(f"Failed to process version_id={version.pk}: {type(exc).__name__}")
                    )

        lines = [
            f"ocr_backfill [{mode}] (min_chars_per_page={min_chars_per_page})",
            f"  scanned_active_versions: {scanned_total}",
            f"  candidates_total: {total_candidates} (pdf={pdf_candidates}, image={image_candidates})",
            f"  selected_count: {len(selected)}",
            f"  enqueued: {enqueued}",
            f"  processed: {processed}",
            f"  failed: {failed}",
        ]
        self.stdout.write(self.style.SUCCESS("\n".join(lines)))
