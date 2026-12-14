from pathlib import Path
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Q
from pypdf import PdfReader

from library.models import MaterialTextChunk, MaterialVersion
from library.services.metadata_extract import extract_pdf_metadata
from library.services.ocr import (
    OCR_IMAGE_EXTENSIONS,
    PAGE_BREAK_SEPARATOR,
    effective_char_count,
    merge_pdf_page_texts,
    run_ocr,
    select_pdf_pages_for_ocr,
    should_run_ocr,
)
from library.services.search import index_versions, sync_version_text_chunks
from library.services.tasks import (
    _PDF_PREVIEWED_OFFICE_EXTENSIONS,
    _call_with_supported_kwargs,
    _extract_pdf_pages_bounded,
    _run_pdftotext_bounded,
    _sanitize_extracted_text,
    build_rq_retry,
)

_ELIGIBLE_EXTENSIONS = tuple(sorted({".pdf", *OCR_IMAGE_EXTENSIONS, *_PDF_PREVIEWED_OFFICE_EXTENSIONS}))
_MIN_EFFECTIVE_TEXT = 15


class Command(BaseCommand):
    help = (
        "Idempotently re-extract page-delimited text and rebuild MaterialTextChunk page_number "
        "for active PDFs, OCR images, and PDF-previewed Office documents (excluding .xlsx)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report candidate versions without modifying database, chunks, or Meilisearch.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=50,
            help="Number of versions processed per batch (1..500, default: 50).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Maximum number of candidate versions to process or enqueue.",
        )
        parser.add_argument(
            "--sleep",
            type=float,
            default=0.0,
            help="Seconds to sleep between batches to throttle load (default: 0.0).",
        )
        parser.add_argument(
            "--enqueue",
            action="store_true",
            help="Enqueue process_version(version_id, force=True) via RQ instead of synchronous execution.",
        )
        parser.add_argument(
            "--material-id",
            type=int,
            default=None,
            help="Restrict reindex to a specific Material ID.",
        )
        parser.add_argument(
            "--all",
            action="store_true",
            dest="process_all",
            help="Evaluate all active eligible versions even if chunks already have page_number.",
        )
        parser.add_argument(
            "--no-meili",
            action="store_true",
            help="Skip updating Meilisearch for modified versions.",
        )

    def _fetch_chunk_stats(self, version_ids: list[int]) -> dict[int, tuple[int, int]]:
        if not version_ids:
            return {}
        stats: dict[int, tuple[int, int]] = {}
        rows = (
            MaterialTextChunk.objects.filter(version_id__in=version_ids)
            .values("version_id")
            .annotate(
                total_chunks=Count("id"),
                null_page_chunks=Count("id", filter=Q(page_number__isnull=True)),
            )
        )
        for row in rows:
            stats[row["version_id"]] = (int(row["total_chunks"] or 0), int(row["null_page_chunks"] or 0))
        return stats

    def _is_superior_existing_ocr(self, version: MaterialVersion) -> bool:
        meta = version.extraction_meta if isinstance(version.extraction_meta, dict) else {}
        text = version.extracted_text or ""
        if effective_char_count(text) < _MIN_EFFECTIVE_TEXT:
            return False
        if meta.get("ocr_status") == "unavailable":
            return False
        if not meta.get("ocr_applied"):
            return False
        page_count = meta.get("page_count")
        return "\f" in text or page_count == 1

    def _needs_reindex(
        self,
        version: MaterialVersion,
        *,
        total_chunks: int,
        null_page_chunks: int,
        process_all: bool,
    ) -> bool:
        ext = (version.extension or "").lower()
        if ext in _PDF_PREVIEWED_OFFICE_EXTENSIONS and not version.preview_file:
            return False
        if process_all:
            return True
        text = version.extracted_text or ""
        eff_chars = effective_char_count(text)
        meta = version.extraction_meta if isinstance(version.extraction_meta, dict) else {}
        ocr_status = meta.get("ocr_status", "")
        page_count = meta.get("page_count")

        if null_page_chunks > 0:
            return True
        if text.strip() and total_chunks == 0:
            return True
        if eff_chars < _MIN_EFFECTIVE_TEXT:
            return True
        if ocr_status == "unavailable":
            return True
        if not page_count:
            return True
        if (
            ext != ""
            and ext not in OCR_IMAGE_EXTENSIONS
            and "\f" not in text
            and isinstance(page_count, int)
            and page_count > 1
        ):
            return True
        return False

    def _should_replace_text(self, old_text: str, new_text: str, *, old_status: str) -> bool:
        old_clean = old_text or ""
        new_clean = new_text or ""
        if new_clean == old_clean:
            return False
        old_eff = effective_char_count(old_clean)
        new_eff = effective_char_count(new_clean)
        if old_eff < _MIN_EFFECTIVE_TEXT or old_status == "unavailable":
            return new_eff > old_eff or (not old_clean.strip() and bool(new_clean.strip()))
        # Preserve superior existing text (e.g. OCR text on scanned PDFs) unless new extraction
        # adds page breaks while retaining >= 85% of effective chars, or strictly increases chars
        # without stripping existing pagination.
        if "\f" not in old_clean and "\f" in new_clean and new_eff >= int(old_eff * 0.85):
            return True
        if new_eff > old_eff and ("\f" in new_clean or "\f" not in old_clean):
            return True
        return False

    def _process_candidate(
        self,
        version: MaterialVersion,
        *,
        total_chunks: int,
        null_page_chunks: int,
    ) -> tuple[bool, bool]:
        """Returns (version_updated, chunks_synced)."""
        ext = (version.extension or "").lower()
        orig_text = version.extracted_text or ""
        orig_meta = dict(version.extraction_meta) if isinstance(version.extraction_meta, dict) else {}
        new_meta = dict(orig_meta)
        old_status = str(orig_meta.get("ocr_status") or "")
        candidate_text = orig_text
        meta_updates: dict = {}
        suggested_metadata_updated = False

        if ext == ".pdf":
            file_path_str = version.original_file.path if version.original_file else ""
            path = Path(file_path_str) if file_path_str else None
            if path is None or not path.is_file():
                if null_page_chunks > 0 or (orig_text.strip() and total_chunks == 0):
                    sync_version_text_chunks(version)
                    return False, True
                return False, False

            if self._is_superior_existing_ocr(version):
                if null_page_chunks > 0 or (orig_text.strip() and total_chunks == 0):
                    sync_version_text_chunks(version)
                    return False, True
                return False, False

            reader = None
            extracted_text = ""
            page_count = 0
            first_pages_text = ""
            pdf_stats: dict = {}
            try:
                reader = PdfReader(str(path), strict=False)
                extracted_text, page_count, first_pages_text = _extract_pdf_pages_bounded(
                    reader, pdf_path=path, stats=pdf_stats
                )
            except Exception:
                reader = None
                pt_res = _run_pdftotext_bounded(path)
                if pt_res is not None:
                    extracted_text, page_count, first_pages_text = pt_res
                    pt_truncated = bool(extracted_text) and len(extracted_text) >= (
                        1_000_000 - len(PAGE_BREAK_SEPARATOR)
                    )
                    pdf_stats["evaluated_pages"] = len(extracted_text.split("\f")) if pt_truncated else page_count

            eff_pages = max(1, page_count) if page_count else max(1, int(orig_meta.get("page_count") or 1))
            eligible_for_ocr = (
                effective_char_count(orig_text) < _MIN_EFFECTIVE_TEXT
                or old_status == "unavailable"
                or not orig_meta.get("ocr_applied")
            )
            ocr_enabled = bool(getattr(settings, "OCR_ENABLED", True)) and (
                (getattr(settings, "OCR_BACKEND", "auto") or "auto").strip().lower() != "none"
            )
            eff_max_pages = max(1, int(getattr(settings, "OCR_MAX_PAGES", 100)))
            if page_count > 0:
                existing_pages = [p.strip() for p in extracted_text.split("\f")] if extracted_text else []
                while len(existing_pages) < page_count:
                    existing_pages.append("")
                target_pages, skipped_over_limit = select_pdf_pages_for_ocr(
                    existing_pages,
                    max_pages=eff_max_pages,
                    evaluated_pages=pdf_stats.get("evaluated_pages"),
                )
                if eligible_for_ocr and ocr_enabled and target_pages:
                    ocr_res = _call_with_supported_kwargs(run_ocr, path, ext, page_numbers=target_pages)
                    if ocr_res.ocr_applied:
                        if ocr_res.pages:
                            extracted_text = merge_pdf_page_texts(existing_pages, ocr_res.pages)
                        elif ocr_res.combined_text.strip():
                            extracted_text = merge_pdf_page_texts(existing_pages, [(1, ocr_res.combined_text)])
                        if not first_pages_text.strip() and extracted_text.strip():
                            first_pages_text = extracted_text[:16_000]
                    ocr_meta = ocr_res.to_extraction_meta()
                    if ocr_res.status != "unavailable" or effective_char_count(orig_text) < _MIN_EFFECTIVE_TEXT:
                        for key, val in ocr_meta.items():
                            meta_updates[key] = val
                    meta_updates["page_count"] = page_count
                    meta_updates["avg_chars_per_page"] = round(
                        effective_char_count(extracted_text) / max(1, page_count), 2
                    )
                    if skipped_over_limit > 0:
                        meta_updates["ocr_skipped_pages_over_limit"] = skipped_over_limit
                else:
                    meta_updates["page_count"] = page_count
            elif eligible_for_ocr and should_run_ocr(ext, extracted_text, eff_pages):
                ocr_res = _call_with_supported_kwargs(run_ocr, path, ext)
                if ocr_res.ocr_applied and effective_char_count(ocr_res.combined_text) > effective_char_count(
                    extracted_text
                ):
                    extracted_text = ocr_res.combined_text
                    if not first_pages_text.strip():
                        first_pages_text = ocr_res.combined_text[:16_000]
                ocr_meta = ocr_res.to_extraction_meta()
                if ocr_res.status != "unavailable" or effective_char_count(orig_text) < _MIN_EFFECTIVE_TEXT:
                    for key, val in ocr_meta.items():
                        meta_updates[key] = val
                resolved_pages = page_count or ocr_res.page_count
                if resolved_pages:
                    meta_updates["page_count"] = resolved_pages
            else:
                if page_count > 0:
                    meta_updates["page_count"] = page_count
                elif "page_count" not in new_meta:
                    meta_updates["page_count"] = eff_pages

            candidate_text = extracted_text
            if not version.suggested_metadata and (first_pages_text or reader is not None):
                try:
                    suggested = extract_pdf_metadata(reader, text=first_pages_text)
                    if suggested:
                        version.suggested_metadata = suggested
                        suggested_metadata_updated = True
                except Exception:
                    pass

        elif ext in OCR_IMAGE_EXTENSIONS:
            file_path_str = version.original_file.path if version.original_file else ""
            path = Path(file_path_str) if file_path_str else None
            if path is None or not path.is_file():
                if null_page_chunks > 0 or (orig_text.strip() and total_chunks == 0):
                    sync_version_text_chunks(version)
                    return False, True
                return False, False

            if self._is_superior_existing_ocr(version):
                if "page_count" not in new_meta:
                    meta_updates["page_count"] = 1
                candidate_text = orig_text
            elif should_run_ocr(ext, orig_text, 1):
                ocr_res = run_ocr(path, ext)
                if ocr_res.ocr_applied and ocr_res.combined_text.strip():
                    candidate_text = ocr_res.combined_text
                else:
                    candidate_text = ""
                ocr_meta = ocr_res.to_extraction_meta()
                if ocr_res.status != "unavailable" or effective_char_count(orig_text) < _MIN_EFFECTIVE_TEXT:
                    for key, val in ocr_meta.items():
                        meta_updates[key] = val
                if not meta_updates.get("page_count"):
                    meta_updates["page_count"] = ocr_res.page_count or 1
            else:
                if "page_count" not in new_meta:
                    meta_updates["page_count"] = 1

        elif ext in _PDF_PREVIEWED_OFFICE_EXTENSIONS:
            if not version.preview_file:
                return False, False
            try:
                preview_path = Path(version.preview_file.path)
            except Exception:
                return False, False
            if not preview_path.is_file():
                return False, False
            try:
                with preview_path.open("rb") as preview_stream:
                    if preview_stream.read(5) != b"%PDF-":
                        return False, False
                preview_reader = PdfReader(str(preview_path), strict=False)
                pdf_text, preview_page_count, _ = _extract_pdf_pages_bounded(
                    preview_reader,
                    pdf_path=None if orig_text.strip() else preview_path,
                )
            except Exception:
                pdf_text, preview_page_count = "", 0
            if preview_page_count > 0:
                meta_updates["page_count"] = preview_page_count
            candidate_text = pdf_text

        new_meta.update(meta_updates)
        final_text = (
            _sanitize_extracted_text(candidate_text)
            if self._should_replace_text(orig_text, candidate_text, old_status=old_status)
            else orig_text
        )

        text_changed = final_text != orig_text
        meta_changed = new_meta != orig_meta
        status_recovered = (
            version.status == MaterialVersion.Status.FAILED and effective_char_count(final_text) >= _MIN_EFFECTIVE_TEXT
        )

        if text_changed or meta_changed or status_recovered:
            update_fields = ["extraction_meta", "updated_at"]
            version.extraction_meta = new_meta
            if text_changed:
                version.extracted_text = final_text
                update_fields.append("extracted_text")
            if status_recovered:
                version.status = MaterialVersion.Status.READY
                version.error_message = ""
                update_fields.extend(["status", "error_message"])
            if suggested_metadata_updated:
                update_fields.append("suggested_metadata")
            version._skip_text_chunk_sync = True
            try:
                version.save(update_fields=list(dict.fromkeys(update_fields)))
            finally:
                version._skip_text_chunk_sync = False
            sync_version_text_chunks(version)
            return True, True

        if null_page_chunks > 0 or (final_text.strip() and total_chunks == 0):
            sync_version_text_chunks(version)
            return False, True

        return False, False

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        enqueue = bool(options["enqueue"])
        process_all = bool(options["process_all"])
        no_meili = bool(options["no_meili"])
        batch_size = int(options["batch_size"])
        limit = options["limit"]
        sleep_seconds = float(options["sleep"])
        material_id = options["material_id"]

        if batch_size < 1 or batch_size > 500:
            raise CommandError("--batch-size must be between 1 and 500.")
        if limit is not None and limit < 1:
            raise CommandError("--limit must be >= 1.")
        if sleep_seconds < 0:
            raise CommandError("--sleep must be >= 0.")
        if material_id is not None and material_id < 1:
            raise CommandError("--material-id must be >= 1.")

        queryset = (
            MaterialVersion.objects.filter(
                current_for__isnull=False,
                current_for__deleted_at__isnull=True,
                extension__in=_ELIGIBLE_EXTENSIONS,
                status__in=[MaterialVersion.Status.READY, MaterialVersion.Status.FAILED],
            )
            .filter(Q(current_for__folder__isnull=True) | Q(current_for__folder__deleted_at__isnull=True))
            .order_by("id")
        )
        if material_id is not None:
            queryset = queryset.filter(material_id=material_id)

        scanned_total = 0
        candidates: list[tuple[MaterialVersion, int, int]] = []

        all_ids = list(queryset.values_list("id", flat=True))
        for start in range(0, len(all_ids), 200):
            slice_ids = all_ids[start : start + 200]
            chunk_stats = self._fetch_chunk_stats(slice_ids)
            versions_by_id = {
                v.pk: v
                for v in MaterialVersion.objects.filter(pk__in=slice_ids).only(
                    "id",
                    "material_id",
                    "extension",
                    "extracted_text",
                    "extraction_meta",
                    "suggested_metadata",
                    "original_file",
                    "preview_file",
                    "status",
                    "error_message",
                )
            }
            for vid in slice_ids:
                version = versions_by_id.get(vid)
                if version is None:
                    continue
                scanned_total += 1
                total_chunks, null_page_chunks = chunk_stats.get(vid, (0, 0))
                if not self._needs_reindex(
                    version,
                    total_chunks=total_chunks,
                    null_page_chunks=null_page_chunks,
                    process_all=process_all,
                ):
                    continue
                candidates.append((version, total_chunks, null_page_chunks))
                if limit is not None and len(candidates) >= limit:
                    break
            if limit is not None and len(candidates) >= limit:
                break

        mode = "DRY-RUN" if dry_run else ("ENQUEUE" if enqueue else "SYNC")
        if dry_run:
            lines = [
                f"reindex_pdf_pages [{mode}] (batch_size={batch_size})",
                f"  scanned_active_versions: {scanned_total}",
                f"  candidates_total: {len(candidates)}",
            ]
            self.stdout.write(self.style.SUCCESS("\n".join(lines)))
            return

        updated = 0
        chunks_synced = 0
        skipped = 0
        enqueued = 0
        failed = 0
        meili_indexed = 0

        if enqueue:
            from django_rq import enqueue as rq_enqueue

            job_timeout = getattr(settings, "RQ_PROCESS_TIMEOUT", 600)
            for idx, (version, total_chunks, null_page_chunks) in enumerate(candidates):
                try:
                    if self._is_superior_existing_ocr(version):
                        if null_page_chunks > 0 or (version.extracted_text.strip() and total_chunks == 0):
                            sync_version_text_chunks(version)
                            chunks_synced += 1
                        else:
                            skipped += 1
                        continue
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
                if sleep_seconds > 0 and (idx + 1) % batch_size == 0 and idx + 1 < len(candidates):
                    time.sleep(sleep_seconds)
        else:
            for start in range(0, len(candidates), batch_size):
                batch = candidates[start : start + batch_size]
                batch_modified_ids: list[int] = []
                for version, total_chunks, null_page_chunks in batch:
                    try:
                        ver_updated, synced = self._process_candidate(
                            version,
                            total_chunks=total_chunks,
                            null_page_chunks=null_page_chunks,
                        )
                        if ver_updated:
                            updated += 1
                            batch_modified_ids.append(version.pk)
                        if synced:
                            chunks_synced += 1
                            if not ver_updated:
                                batch_modified_ids.append(version.pk)
                        if not ver_updated and not synced:
                            skipped += 1
                    except Exception as exc:
                        failed += 1
                        self.stderr.write(
                            self.style.WARNING(f"Failed to reindex version_id={version.pk}: {type(exc).__name__}")
                        )
                if not no_meili and batch_modified_ids:
                    try:
                        meili_indexed += int(index_versions(batch_modified_ids) or 0)
                    except Exception as exc:
                        self.stderr.write(
                            self.style.WARNING(f"Meilisearch sync skipped for batch: {type(exc).__name__}")
                        )
                if sleep_seconds > 0 and start + batch_size < len(candidates):
                    time.sleep(sleep_seconds)

        lines = [
            f"reindex_pdf_pages [{mode}] (batch_size={batch_size})",
            f"  scanned_active_versions: {scanned_total}",
            f"  candidates_total: {len(candidates)}",
            f"  updated: {updated}",
            f"  chunks_synced: {chunks_synced}",
            f"  skipped: {skipped}",
            f"  enqueued: {enqueued}",
            f"  meili_indexed: {meili_indexed}",
            f"  failed: {failed}",
        ]
        self.stdout.write(self.style.SUCCESS("\n".join(lines)))
