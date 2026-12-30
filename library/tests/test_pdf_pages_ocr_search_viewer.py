from __future__ import annotations

import hashlib
from html import unescape
import io
from pathlib import Path
import re
import tempfile
from unittest import mock
from urllib.parse import parse_qs, urljoin, urlsplit
import zipfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook
from PIL import Image, ImageDraw
from pypdf import PdfWriter
from pypdf.errors import LimitReachedError
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from library.management.commands.ocr_backfill import Command as OcrBackfillCommand
from library.models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Material,
    MaterialCategory,
    MaterialTextChunk,
    MaterialVersion,
    PublicationMetadata,
    RecentMaterialAccess,
    SavedFilter,
    UserAccountState,
)
from library.services import exports as exports_service
from library.services import ocr as ocr_service
from library.services import tasks as tasks_service
from library.services import uploads as uploads_service
from library.services.search import (
    iter_text_chunk_spans,
    iter_text_chunks,
    sync_version_text_chunks,
)
from library.services.search.passages import (
    get_material_matched_pages_map,
    get_version_matched_pages,
)

User = get_user_model()


def _make_blank_pdf_bytes(num_pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=400, height=560)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_text_pdf_bytes(page_texts: list[str]) -> bytes:
    writer = PdfWriter()
    for text in page_texts:
        page = writer.add_blank_page(width=595, height=842)
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font_dict)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 14 Tf 72 720 Td ({safe}) Tj ET".encode("latin1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_docx_bytes(body_text: str = "DocxBodyParagraph") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{body_text}</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
    return buf.getvalue()


def _make_pptx_bytes(slide_text: str = "PptxSlideText") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "ppt/presentation.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>',
        )
        zf.writestr(
            "ppt/slides/slide1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            f"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{slide_text}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>"
            "</p:sld>",
        )
    return buf.getvalue()


def _make_xlsx_bytes(sheets: dict[str, list[list[object]]]) -> bytes:
    wb = Workbook()
    first = True
    for name, rows in sheets.items():
        if first:
            ws = wb.active
            ws.title = name
            first = False
        else:
            ws = wb.create_sheet(title=name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_exif_jpeg_bytes(*, orientation: int = 6) -> bytes:
    img = Image.new("RGB", (60, 40), color=(240, 240, 240))
    draw = ImageDraw.Draw(img)
    draw.rectangle([5, 5, 50, 30], outline=(10, 10, 10), width=2)
    exif = Image.Exif()
    exif[274] = orientation
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _make_shaded_png_bytes(size: tuple[int, int] = (200, 120)) -> bytes:
    img = Image.new("RGB", size, color=(205, 200, 195))
    draw = ImageDraw.Draw(img)
    for x in range(0, size[0], 20):
        draw.line([(x, 0), (x, size[1])], fill=(175, 175, 175), width=2)
    draw.text((20, 40), "CERT 12345", fill=(30, 30, 30))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _WorkspaceMixin:
    def _setup_workspace(self) -> None:
        cache.clear()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._override = override_settings(
            MEDIA_ROOT=Path(self._tmpdir.name),
            MEILI_ENABLED=False,
            DEV_SYNC_FILE_PROCESSING=True,
        )
        self._override.enable()
        self.addCleanup(self._override.disable)

        self.staff = User.objects.create_user(
            username="r_staff",
            password="StrongPass!2026",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = User.objects.create_user(username="r_member", password="StrongPass!2026")
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.outsider = User.objects.create_user(username="r_outsider", password="StrongPass!2026")
        UserAccountState.objects.create(user=self.outsider, must_change_password=False)

        self.group_a = ArchiveGroup.objects.create(name="VisibleAlphaLab", is_public=False, is_active=True)
        self.group_b = ArchiveGroup.objects.create(name="SecretBetaLab", is_public=False, is_active=True)
        GroupMembership.objects.create(user=self.staff, group=self.group_a, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.member, group=self.group_a, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.outsider, group=self.group_b, role=GroupMembership.Role.MANAGER)

        self.folder_a = Folder.objects.create(group=self.group_a, name="FolderA", created_by=self.staff)
        self.folder_a_sub = Folder.objects.create(
            group=self.group_a, parent=self.folder_a, name="SubFolderA", created_by=self.staff
        )
        self.folder_b = Folder.objects.create(group=self.group_b, name="FolderB", created_by=self.outsider)

        self.cat_paper = MaterialCategory.objects.create(name="PapersCat", sort_order=1, is_active=True)
        self.cat_note = MaterialCategory.objects.create(name="NotesCat", sort_order=2, is_active=True)

    def _create_material(
        self,
        *,
        title: str,
        filename: str,
        content: bytes,
        user=None,
        groups: list[ArchiveGroup] | None = None,
        folder: Folder | None = None,
        category: MaterialCategory | None = None,
        record_type: str = Material.RecordType.MATERIAL,
        extracted_text: str = "",
        extraction_meta: dict | None = None,
        status: str = MaterialVersion.Status.READY,
        sync_chunks: bool = True,
        preview_pdf_bytes: bytes | None = None,
        tags: str = "",
    ) -> tuple[Material, MaterialVersion]:
        owner = user or self.staff
        target_groups = groups or [self.group_a]
        mat = Material.objects.create(
            title=title,
            folder=folder,
            category=category or self.cat_paper,
            record_type=record_type,
            tags=tags,
            uploaded_by=owner,
        )
        mat.groups.set(target_groups)
        uploaded = SimpleUploadedFile(filename, content, content_type="application/octet-stream")
        ver = uploads_service.create_version(material=mat, uploaded_file=uploaded, user=owner, version_number=1)
        ver.extracted_text = extracted_text
        ver.extraction_meta = dict(extraction_meta or {})
        ver.status = status
        if preview_pdf_bytes is not None:
            ver.preview_file.save(f"preview_{ver.pk}.pdf", ContentFile(preview_pdf_bytes), save=False)
        ver._skip_text_chunk_sync = True
        try:
            ver.save(update_fields=["extracted_text", "extraction_meta", "status", "preview_file"])
        finally:
            ver._skip_text_chunk_sync = False
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        if sync_chunks and extracted_text.strip():
            sync_version_text_chunks(ver)
        return mat, ver


class R1PaginationOcrAndBackfillTests(_WorkspaceMixin, TestCase):
    def setUp(self) -> None:
        self._setup_workspace()

    def test_iter_text_chunk_spans_and_sync_version_page_number_rules(self):
        # 5-tuple invariant & default_page_number contract
        spans_none = list(iter_text_chunk_spans("Plain paragraph without form feed"))
        self.assertEqual(len(spans_none), 1)
        self.assertEqual(len(spans_none[0]), 5)
        seq, piece, page_num, c_start, c_end = spans_none[0]
        self.assertEqual((seq, page_num, c_start), (0, None, 0))
        self.assertEqual(c_end, len(piece))
        self.assertEqual(list(iter_text_chunks("Plain paragraph without form feed")), [(0, piece)])

        spans_default = list(iter_text_chunk_spans("A" * 2000, chunk_size=1200, step=1000, default_page_number=1))
        self.assertEqual(len(spans_default), 2)
        self.assertTrue(all(len(row) == 5 and row[2] == 1 for row in spans_default))

        # Multi-page with an empty page in the middle preserves page numbers 1 and 3
        spans_ff = list(iter_text_chunk_spans("Page one\f   \fPage three\f"))
        self.assertEqual([(s[0], s[2], s[1]) for s in spans_ff], [(0, 1, "Page one"), (1, 3, "Page three")])

        # Single-page PDF -> page_number=1
        _, ver_pdf = self._create_material(
            title="SinglePagePDF",
            filename="single.pdf",
            content=_make_text_pdf_bytes(["Single page body"]),
            extracted_text="Single page body",
            extraction_meta={"page_count": 1, "ocr_applied": False},
        )
        self.assertEqual(list(ver_pdf.text_chunks.values_list("page_number", flat=True)), [1])

        # Every OCR_IMAGE_EXTENSIONS -> page_number=1 even without page_count in meta
        for idx, ext in enumerate(sorted(ocr_service.OCR_IMAGE_EXTENSIONS)):
            _, ver_img = self._create_material(
                title=f"Img_{idx}",
                filename=f"img_{idx}{ext}",
                content=b"fake-image-payload",
                extracted_text="Image OCR recovered content",
                extraction_meta={"ocr_applied": True},
            )
            self.assertEqual(
                list(ver_img.text_chunks.values_list("page_number", flat=True)),
                [1],
                f"Expected page_number=1 for {ext}",
            )

        # Plain text / Markdown / .xlsx without \f -> page_number=None (even if .xlsx has preview_file & page_count=1)
        for filename, text, meta, preview in (
            ("notes.txt", "Plain text body", {"page_count": 1}, None),
            ("readme.md", "# Heading\n\nBody", {"page_count": 1}, None),
            ("sheet.xlsx", "Sheet1\nCellValue", {"page_count": 1}, _make_blank_pdf_bytes(1)),
        ):
            _, ver_non_pag = self._create_material(
                title=filename,
                filename=filename,
                content=text.encode("utf-8"),
                extracted_text=text,
                extraction_meta=meta,
                preview_pdf_bytes=preview,
            )
            self.assertEqual(
                list(ver_non_pag.text_chunks.values_list("page_number", flat=True)),
                [None],
                f"Expected page_number=None for {filename}",
            )

    def test_pdf_limit_reached_and_outer_reader_failure_fallbacks(self):
        # 1) Single-page LimitReachedError inside _extract_pdf_pages_bounded falls back to pdftotext
        pdf_bytes = _make_text_pdf_bytes(["Page one alpha", "Page two beta", "Page three gamma"])
        with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp_pdf:
            tmp_pdf.write(pdf_bytes)
            tmp_pdf.flush()
            pdf_path = Path(tmp_pdf.name)

            fake_pages = []
            for p_idx in range(3):
                p = mock.MagicMock()
                if p_idx == 1:
                    p.extract_text.side_effect = LimitReachedError("Reached maximum number of tokens")
                else:
                    p.extract_text.return_value = f"Page {p_idx + 1}"
                fake_pages.append(p)
            fake_reader = mock.MagicMock(pages=fake_pages)

            mock_pt = ("P1\n\f\nP2 rescued\n\f\nP3", 3, "P1\nP2 rescued")
            with mock.patch("library.services.tasks._run_pdftotext_bounded", return_value=mock_pt) as m_pt:
                combined, page_count, first_two = tasks_service._extract_pdf_pages_bounded(
                    fake_reader, pdf_path=pdf_path
                )
            m_pt.assert_called_once()
            self.assertEqual(page_count, 3)
            self.assertEqual(combined.count("\f"), 2)
            self.assertIn("P2 rescued", combined)
            self.assertIn("P2 rescued", first_two)

        # 2) Outer PdfReader() exception in process_version -> pdftotext fallback
        _, ver_pt = self._create_material(
            title="OuterFailPdftotext",
            filename="outer_pt.pdf",
            content=pdf_bytes,
            sync_chunks=False,
        )
        with (
            mock.patch("library.services.tasks.PdfReader", side_effect=RuntimeError("corrupt xref")),
            mock.patch(
                "library.services.tasks._run_pdftotext_bounded",
                return_value=("Page1 enough text here\n\f\nPage2 enough text here too", 2, "Page1"),
            ),
            mock.patch("library.services.tasks.index_version"),
        ):
            status = tasks_service.process_version(ver_pt.pk, force=True)
        self.assertEqual(status, MaterialVersion.Status.READY)
        ver_pt.refresh_from_db()
        self.assertEqual(ver_pt.extraction_meta.get("page_count"), 2)
        self.assertIn("Page2 enough text here", ver_pt.extracted_text)
        self.assertEqual(list(ver_pt.text_chunks.order_by("seq").values_list("page_number", flat=True)), [1, 2])

        # 3) Outer PdfReader() exception + empty pdftotext -> triggers run_ocr fallback
        _, ver_ocr = self._create_material(
            title="OuterFailOcr",
            filename="outer_ocr.pdf",
            content=pdf_bytes,
            sync_chunks=False,
        )
        fake_ocr = ocr_service.OCRResult(
            pages=[(1, "OCR page 1"), (2, "OCR page 2")],
            combined_text="OCR page 1\n\f\nOCR page 2",
            backend_used="tesseract",
            ocr_applied=True,
            page_count=2,
            avg_chars_per_page=10.0,
            status="ok",
        )
        with (
            override_settings(OCR_ENABLED=True),
            mock.patch("library.services.tasks.PdfReader", side_effect=RuntimeError("bad trailer")),
            mock.patch("library.services.tasks._run_pdftotext_bounded", return_value=("", 2, "")),
            mock.patch("library.services.tasks.run_ocr", return_value=fake_ocr) as m_ocr,
            mock.patch("library.services.tasks.index_version"),
        ):
            status_ocr = tasks_service.process_version(ver_ocr.pk, force=True)
        self.assertEqual(status_ocr, MaterialVersion.Status.READY)
        m_ocr.assert_called_once()
        ver_ocr.refresh_from_db()
        self.assertTrue(ver_ocr.extraction_meta.get("ocr_applied"))
        self.assertEqual(list(ver_ocr.text_chunks.order_by("seq").values_list("page_number", flat=True)), [1, 2])

    def test_office_pdf_preview_pagination_vs_xlsx_and_invalid_mock_pdf(self):
        # .docx with real multi-page preview PDF -> per-page \f chunks
        _, ver_docx = self._create_material(
            title="DocxPaged",
            filename="report.docx",
            content=_make_docx_bytes("Initial XML text"),
            sync_chunks=False,
        )
        preview_2p = _make_text_pdf_bytes(["Docx Page 1 Content Long Enough", "Docx Page 2 Content Long Enough"])

        def fake_docx_preview(version, source_path):
            version.preview_file.save(f"docx_{version.pk}.pdf", ContentFile(preview_2p), save=False)

        with (
            mock.patch("library.services.tasks._create_docx_preview", side_effect=fake_docx_preview),
            mock.patch("library.services.tasks.index_version"),
        ):
            self.assertEqual(tasks_service.process_version(ver_docx.pk, force=True), MaterialVersion.Status.READY)
        ver_docx.refresh_from_db()
        self.assertEqual(ver_docx.extraction_meta.get("page_count"), 2)
        self.assertIn("\f", ver_docx.extracted_text)
        self.assertEqual(list(ver_docx.text_chunks.order_by("seq").values_list("page_number", flat=True)), [1, 2])

        # .pptx with preview PDF -> per-page \f chunks
        _, ver_pptx = self._create_material(
            title="PptxPaged",
            filename="slides.pptx",
            content=_make_pptx_bytes("Slide XML"),
            sync_chunks=False,
        )
        preview_3p = _make_text_pdf_bytes(
            ["Slide 1 Title Body Text", "Slide 2 Architecture Body Text", "Slide 3 Conclusion Body Text"]
        )

        def fake_office_preview(version, source_path, ext=None):
            version.preview_file.save(f"pptx_{version.pk}.pdf", ContentFile(preview_3p), save=False)

        with (
            mock.patch("library.services.tasks._create_office_preview", side_effect=fake_office_preview),
            mock.patch("library.services.tasks.index_version"),
        ):
            self.assertEqual(tasks_service.process_version(ver_pptx.pk, force=True), MaterialVersion.Status.READY)
        ver_pptx.refresh_from_db()
        self.assertEqual(ver_pptx.extraction_meta.get("page_count"), 3)
        self.assertEqual(list(ver_pptx.text_chunks.order_by("seq").values_list("page_number", flat=True)), [1, 2, 3])

        # .xlsx keeps sheet extraction and page_number=None even when preview PDF exists
        _, ver_xlsx = self._create_material(
            title="XlsxSheet",
            filename="budget.xlsx",
            content=_make_xlsx_bytes({"Budget": [["Item", "Cost"], ["Laser", 5000]]}),
            sync_chunks=False,
        )
        with (
            mock.patch("library.services.tasks._create_office_preview", side_effect=fake_office_preview),
            mock.patch("library.services.tasks.index_version"),
        ):
            self.assertEqual(tasks_service.process_version(ver_xlsx.pk, force=True), MaterialVersion.Status.READY)
        ver_xlsx.refresh_from_db()
        self.assertIn("Budget", ver_xlsx.extracted_text)
        self.assertNotIn("\f", ver_xlsx.extracted_text)
        self.assertEqual(list(ver_xlsx.text_chunks.values_list("page_number", flat=True)), [None])

        # Invalid/mock "OLE2" preview PDF preserves XML text cleanly
        _, ver_bad_prev = self._create_material(
            title="DocxMockOle2Preview",
            filename="mock_ole2.docx",
            content=_make_docx_bytes("PreservedXmlBodyText"),
            sync_chunks=False,
        )

        def fake_invalid_pdf_preview(version, source_path):
            version.preview_file.save(f"bad_{version.pk}.pdf", ContentFile(b"OLE2-NOT-A-PDF"), save=False)

        with (
            mock.patch("library.services.tasks._create_docx_preview", side_effect=fake_invalid_pdf_preview),
            mock.patch("library.services.tasks.index_version"),
        ):
            self.assertEqual(tasks_service.process_version(ver_bad_prev.pk, force=True), MaterialVersion.Status.READY)
        ver_bad_prev.refresh_from_db()
        self.assertIn("PreservedXmlBodyText", ver_bad_prev.extracted_text)

    def test_ocr_exif_jpeg_normalization_shaded_pdf_high_dpi_and_pdftoppm_resilience(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1) EXIF-rotated JPEG normalizes to PNG via Pillow before tesseract
            jpg_path = tmp_dir / "rotated_exif.jpg"
            jpg_path.write_bytes(_make_exif_jpeg_bytes(orientation=6))

            seen_paths: list[Path] = []
            seen_sizes: list[tuple[int, int]] = []

            def fake_tess_run(cmd, **kwargs):
                img_arg = Path(cmd[1])
                seen_paths.append(img_arg)
                with Image.open(img_arg) as normalized_img:
                    seen_sizes.append(normalized_img.size)
                return mock.MagicMock(returncode=0, stdout="Normalized EXIF JPEG text")

            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="tesseract"),
                mock.patch("library.services.ocr.shutil.which", return_value="/usr/bin/tesseract"),
                mock.patch("library.services.ocr.subprocess.run", side_effect=fake_tess_run),
            ):
                res_jpg = ocr_service.run_ocr(jpg_path, ".jpg")
            self.assertNotEqual(res_jpg.status, "unavailable")
            self.assertEqual(res_jpg.status, "ok")
            self.assertEqual(res_jpg.page_count, 1)
            self.assertEqual(len(seen_paths), 1)
            self.assertEqual(seen_paths[0].suffix.lower(), ".png")
            # Original 60x40 with EXIF orientation=6 becomes 40x60 after exif_transpose
            self.assertEqual(seen_sizes, [(40, 60)])

            # 2) Shaded/watermarked PDF triggers high-DPI (>=220) re-render + BoxBlur flattening (--psm 6)
            shaded_pdf = tmp_dir / "shaded_scan.pdf"
            shaded_pdf.write_bytes(_make_blank_pdf_bytes(1))
            shaded_png = tmp_dir / "shaded_sample.png"
            shaded_png.write_bytes(_make_shaded_png_bytes())

            render_calls: list[dict] = []

            def fake_render(pdf_path, out_dir, *, max_pages, timeout, dpi=150, first_page=None, last_page=None):
                render_calls.append({"dpi": dpi, "first_page": first_page, "last_page": last_page})
                out_dir.mkdir(parents=True, exist_ok=True)
                target = out_dir / f"page-{first_page or 1}.png"
                target.write_bytes(shaded_png.read_bytes())
                return [(first_page or 1, target)]

            tess_invocations: list[list[str]] = []

            def fake_tess_shaded(cmd, **kwargs):
                tess_invocations.append(list(cmd))
                # Pass-1 at 150 DPI returns empty; BoxBlur flattened --psm 6 on 220 DPI recovers text
                if any(call["dpi"] >= 220 for call in render_calls) and "--psm" in cmd and "6" in cmd:
                    return mock.MagicMock(returncode=0, stdout="Recovered watermarked text 850 chars")
                return mock.MagicMock(returncode=0, stdout="")

            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="tesseract"),
                mock.patch("library.services.ocr._render_pdf_pages", side_effect=fake_render),
                mock.patch("library.services.ocr.shutil.which", return_value="/usr/bin/tesseract"),
                mock.patch("library.services.ocr.subprocess.run", side_effect=fake_tess_shaded),
                mock.patch(
                    "library.services.ocr._flatten_shaded_background",
                    wraps=ocr_service._flatten_shaded_background,
                ) as m_flat,
            ):
                res_shaded = ocr_service.run_ocr(shaded_pdf, ".pdf")
            self.assertEqual(res_shaded.status, "ok")
            self.assertIn("Recovered watermarked text", res_shaded.combined_text)
            self.assertTrue(any(call["dpi"] >= 220 and call["first_page"] == 1 for call in render_calls))
            self.assertGreaterEqual(m_flat.call_count, 1)
            self.assertTrue(any("--psm" in cmd and "6" in cmd for cmd in tess_invocations))

            # 3) Batch pdftoppm failure falls back to per-page pdftoppm without dropping valid pages
            multi_pdf = tmp_dir / "multi_resilient.pdf"
            multi_pdf.write_bytes(_make_blank_pdf_bytes(3))
            pdftoppm_out = tmp_dir / "ppm_out"

            def fake_pdftoppm_run(cmd, **kwargs):
                # Batch run has no "-f" flag -> simulate failure
                if "-f" not in cmd:
                    return mock.MagicMock(returncode=1, stdout=b"", stderr=b"batch error")
                f_idx = cmd.index("-f")
                page_num = int(cmd[f_idx + 1])
                prefix = Path(cmd[-1])
                if page_num == 2:
                    return mock.MagicMock(returncode=1, stdout=b"", stderr=b"page 2 corrupt")
                (prefix.parent / f"page-{page_num}.png").write_bytes(shaded_png.read_bytes())
                return mock.MagicMock(returncode=0, stdout=b"", stderr=b"")

            with (
                mock.patch(
                    "library.services.ocr.shutil.which",
                    side_effect=lambda name: f"/usr/bin/{name}" if name == "pdftoppm" else None,
                ),
                mock.patch("library.services.ocr.subprocess.run", side_effect=fake_pdftoppm_run),
            ):
                rendered = ocr_service._render_pdf_pages(multi_pdf, pdftoppm_out, max_pages=10, timeout=30)
            self.assertEqual([p for p, _ in rendered], [1, 3])

    def test_ocr_rejects_oversized_decompression_bomb_image_without_invoking_backends(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            big_png = tmp_dir / "oversized.png"
            Image.new("RGB", (50, 50), color=(255, 255, 255)).save(big_png, format="PNG")
            out_dir = tmp_dir / "prep_out"

            with override_settings(MAX_IMAGE_PIXELS=1000):
                self.assertEqual(
                    ocr_service._prepare_image_pages(big_png, ".png", out_dir, max_pages=5),
                    [],
                )

            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="auto", OCR_HTTP_URL="", MAX_IMAGE_PIXELS=1000),
                mock.patch("library.services.ocr._run_rapidocr_images") as m_rapid,
                mock.patch("library.services.ocr._run_tesseract_images") as m_tess,
            ):
                res = ocr_service.run_ocr(big_png, ".png")
            self.assertEqual(res.status, "unavailable")
            self.assertEqual(res.backend_used, "unavailable")
            self.assertFalse(res.ocr_applied)
            self.assertEqual(res.combined_text, "")
            m_rapid.assert_not_called()
            m_tess.assert_not_called()

    def test_reindex_pdf_pages_modes_protections_idempotency_and_ocr_backfill_needs_ocr(self):
        # 1) Single-page PDF missing chunk page_number
        _, ver_single = self._create_material(
            title="ReindexSinglePDF",
            filename="single_r.pdf",
            content=_make_text_pdf_bytes(["Single PDF text layer sufficiently long for skip OCR check"]),
            extracted_text="Single PDF text layer sufficiently long for skip OCR check",
            extraction_meta={"page_count": 1, "ocr_applied": False, "custom_key": "keep-me"},
            sync_chunks=False,
        )
        MaterialTextChunk.objects.create(
            version=ver_single,
            seq=0,
            page_number=None,
            char_start=0,
            char_end=len(ver_single.extracted_text),
            content=ver_single.extracted_text,
            search_tokens="single pdf",
        )

        # 2) Golden superior OCR PDF (id=153 pattern): must NEVER overwrite OCR text with empty pypdf/pdftotext
        golden_ocr_text = "Page 1 OCR golden text\n\f\nPage 2 OCR golden text"
        _, ver_golden = self._create_material(
            title="GoldenOCR153",
            filename="golden_153.pdf",
            content=_make_blank_pdf_bytes(2),
            extracted_text=golden_ocr_text,
            extraction_meta={
                "ocr_applied": True,
                "ocr_backend": "tesseract",
                "ocr_status": "ok",
                "page_count": 2,
                "avg_chars_per_page": 20.0,
            },
            sync_chunks=False,
        )
        # Seed with missing page_number on chunk to ensure sync fixes page_number WITHOUT touching text
        MaterialTextChunk.objects.create(
            version=ver_golden,
            seq=0,
            page_number=None,
            char_start=0,
            char_end=20,
            content="Page 1 OCR golden text",
            search_tokens="golden",
        )

        # 3) Empty text with ocr_applied=True (id=186 pattern) -> must be rescued
        _, ver_186 = self._create_material(
            title="EmptyOcr186",
            filename="empty_186.pdf",
            content=_make_blank_pdf_bytes(1),
            extracted_text="",
            extraction_meta={"ocr_applied": True, "ocr_status": "ok", "page_count": 1},
            sync_chunks=False,
        )

        # 4) Unavailable JPEG (id=75 pattern) -> must be rescued
        _, ver_75 = self._create_material(
            title="UnavailableJpg75",
            filename="photo_75.jpg",
            content=_make_exif_jpeg_bytes(),
            extracted_text="",
            extraction_meta={"ocr_applied": False, "ocr_status": "unavailable"},
            sync_chunks=False,
        )

        # 5) .xlsx must be ignored by reindex_pdf_pages
        _, ver_xlsx = self._create_material(
            title="ReindexIgnoreXlsx",
            filename="ignore.xlsx",
            content=_make_xlsx_bytes({"S1": [["A", 1]]}),
            extracted_text="S1\nA 1",
            extraction_meta={"page_count": 1},
            preview_pdf_bytes=_make_blank_pdf_bytes(1),
            sync_chunks=True,
        )

        # Verify ocr_backfill._needs_ocr()
        backfill_cmd = OcrBackfillCommand()
        self.assertFalse(backfill_cmd._needs_ocr(ver_golden, min_chars_per_page=30))
        self.assertTrue(backfill_cmd._needs_ocr(ver_186, min_chars_per_page=30))
        self.assertTrue(backfill_cmd._needs_ocr(ver_75, min_chars_per_page=30))

        # Dry-run mutates 0 rows
        dry_out = io.StringIO()
        call_command("reindex_pdf_pages", dry_run=True, stdout=dry_out)
        self.assertIn("DRY-RUN", dry_out.getvalue())
        self.assertIn("candidates_total: 4", dry_out.getvalue())
        self.assertEqual(ver_single.text_chunks.get().page_number, None)

        # --enqueue with --limit=2: candidate 1 enqueued, candidate 2 (golden OCR) synced directly without re-OCR
        enq_out = io.StringIO()
        with mock.patch("django_rq.enqueue") as m_enq:
            call_command("reindex_pdf_pages", enqueue=True, limit=2, stdout=enq_out)
        self.assertEqual(m_enq.call_count, 1)
        self.assertIn("ENQUEUE", enq_out.getvalue())
        self.assertIn("chunks_synced: 1", enq_out.getvalue())
        self.assertEqual(list(ver_golden.text_chunks.order_by("seq").values_list("page_number", flat=True)), [1, 2])

        # Live sync run
        def fake_run_ocr(path, ext, **kwargs):
            if ext == ".pdf":
                return ocr_service.OCRResult(
                    pages=[(1, "Rescued scanned PDF 186 text")],
                    combined_text="Rescued scanned PDF 186 text",
                    backend_used="tesseract",
                    ocr_applied=True,
                    page_count=1,
                    avg_chars_per_page=23.0,
                    status="ok",
                )
            return ocr_service.OCRResult(
                pages=[(1, "")],
                combined_text="",
                backend_used="tesseract",
                ocr_applied=True,
                page_count=1,
                avg_chars_per_page=0.0,
                status="ok",
            )

        live_out = io.StringIO()
        with (
            override_settings(OCR_ENABLED=True),
            mock.patch("library.management.commands.reindex_pdf_pages.run_ocr", side_effect=fake_run_ocr),
            mock.patch("library.management.commands.reindex_pdf_pages.index_versions", return_value=4),
        ):
            call_command("reindex_pdf_pages", batch_size=2, stdout=live_out)
        self.assertIn("SYNC", live_out.getvalue())

        ver_single.refresh_from_db()
        self.assertEqual(ver_single.extraction_meta.get("custom_key"), "keep-me")
        self.assertEqual(list(ver_single.text_chunks.values_list("page_number", flat=True)), [1])

        ver_golden.refresh_from_db()
        self.assertEqual(ver_golden.extracted_text, golden_ocr_text)
        self.assertEqual(ver_golden.extraction_meta.get("ocr_backend"), "tesseract")
        self.assertEqual(list(ver_golden.text_chunks.order_by("seq").values_list("page_number", flat=True)), [1, 2])

        ver_186.refresh_from_db()
        self.assertIn("Rescued scanned PDF 186 text", ver_186.extracted_text)
        self.assertEqual(list(ver_186.text_chunks.values_list("page_number", flat=True)), [1])

        ver_75.refresh_from_db()
        self.assertEqual(ver_75.extraction_meta.get("ocr_status"), "ok")
        self.assertEqual(ver_75.extraction_meta.get("page_count"), 1)

        self.assertEqual(list(ver_xlsx.text_chunks.values_list("page_number", flat=True)), [None])

        # Idempotent on second run under the same OCR environment (0 updates, 0 chunk resyncs)
        idem_out = io.StringIO()
        with (
            override_settings(OCR_ENABLED=True),
            mock.patch("library.management.commands.reindex_pdf_pages.run_ocr", side_effect=fake_run_ocr),
        ):
            call_command("reindex_pdf_pages", no_meili=True, stdout=idem_out)
        self.assertIn("updated: 0", idem_out.getvalue())
        self.assertIn("chunks_synced: 0", idem_out.getvalue())


class R2HomeMatchedPageAndPassagesViewTests(_WorkspaceMixin, TestCase):
    def setUp(self) -> None:
        self._setup_workspace()
        self.pdf_materials = []
        for idx in range(5):
            text = f"Intro page {idx}\n\f\nPhotonics lattice experiment {idx}\n\f\nPhotonics lattice conclusion {idx}"
            mat, ver = self._create_material(
                title=f"Lattice Paper {idx}",
                filename=f"lattice_{idx}.pdf",
                content=_make_text_pdf_bytes([f"Intro {idx}", f"Photonics {idx}", f"Photonics end {idx}"]),
                folder=self.folder_a if idx % 2 == 0 else self.folder_a_sub,
                category=self.cat_paper if idx < 3 else self.cat_note,
                record_type=Material.RecordType.PUBLICATION if idx < 3 else Material.RecordType.MATERIAL,
                extracted_text=text,
                extraction_meta={"page_count": 3},
            )
            if idx < 3:
                PublicationMetadata.objects.create(material=mat, authors="Lin, M.", publication_year=2025)
            self.pdf_materials.append((mat, ver))

        # Shared material belonging to both group_a (visible) and group_b (unauthorized to member)
        self.shared_mat, _ = self._create_material(
            title="Shared Lattice Study",
            filename="shared_lattice.pdf",
            content=_make_text_pdf_bytes(["Shared page 1", "Shared photonics hit"]),
            groups=[self.group_a, self.group_b],
            folder=self.folder_a,
            extracted_text="Shared intro\n\f\nShared photonics hit",
            extraction_meta={"page_count": 2},
        )

        # Restricted material in group_b ONLY (invisible to member)
        self.secret_mat, _ = self._create_material(
            title="Secret GroupB Photonics",
            filename="secret_b.pdf",
            content=_make_text_pdf_bytes(["Secret photonics payload"]),
            groups=[self.group_b],
            folder=self.folder_b,
            extracted_text="Secret photonics payload",
            extraction_meta={"page_count": 1},
        )

        # Non-paginated txt material should NOT show matched_page
        self.txt_mat, _ = self._create_material(
            title="Plain Text Photonics Note",
            filename="note.txt",
            content=b"Plain photonics note",
            folder=self.folder_a,
            extracted_text="Plain photonics note",
        )

    def test_home_list_card_table_matched_page_db_and_meili_zero_n_plus_one(self):
        self.client.force_login(self.member)

        # 1) DB fallback path across list, card, table within <= 20 queries and <= 1 chunk query
        for view_name in ("list", "card", "table"):
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(reverse("home"), {"q": "photonics", "view": view_name})
            self.assertEqual(resp.status_code, 200)
            self.assertLessEqual(len(ctx), 20, f"home view={view_name} exceeded 20 SQL queries: {len(ctx)}")
            chunk_queries = [q for q in ctx if "library_materialtextchunk" in q["sql"].lower()]
            self.assertLessEqual(len(chunk_queries), 2)
            html = resp.content.decode()
            self.assertIn("命中第 2 页", html)
            self.assertIn("· 共 2 页", html)
            self.assertRegex(
                html, rf"/materials/{self.pdf_materials[0][0].pk}/\?origin=[^&\"]+&amp;q=photonics&amp;page=2#page=2"
            )
            self.assertNotIn("Secret GroupB Photonics", html)

        # Helper unit check: returns <= 1 query for batch
        vids = [ver.pk for _, ver in self.pdf_materials]
        with CaptureQueriesContext(connection) as helper_ctx:
            page_map = get_material_matched_pages_map(vids, "photonics")
        self.assertEqual(len(helper_ctx), 1)
        self.assertEqual(page_map[vids[0]]["matched_page"], 2)
        self.assertEqual(page_map[vids[0]]["matched_page_count"], 2)
        self.assertEqual(page_map[vids[0]]["matched_pages"], [2, 3])

        # 2) Meilisearch paged path displays matched_page with <= 1 chunk query & <= 20 total queries
        meili_resp = mock.MagicMock()
        meili_resp.json.return_value = {
            "hits": [
                {
                    "id": mat.pk,
                    "_formatted": {
                        "title": mat.title,
                        "extracted_text": "… __TI_HL_OPEN__Photonics__TI_HL_CLOSE__ lattice …",
                    },
                }
                for mat, _ in self.pdf_materials[:3]
            ]
            + [{"id": self.txt_mat.pk, "_formatted": {"title": self.txt_mat.title}}],
            "totalHits": 4,
        }
        meili_resp.raise_for_status.return_value = None

        with (
            override_settings(MEILI_ENABLED=True),
            mock.patch("library.search.requests.post", return_value=meili_resp),
            CaptureQueriesContext(connection) as meili_ctx,
        ):
            resp_meili = self.client.get(reverse("home"), {"q": "photonics"})
        self.assertEqual(resp_meili.status_code, 200)
        self.assertLessEqual(len(meili_ctx), 20)
        chunk_queries = [q for q in meili_ctx if "library_materialtextchunk" in q["sql"].lower()]
        self.assertEqual(len(chunk_queries), 1)
        html_meili = resp_meili.content.decode()
        self.assertIn("命中第 2 页", html_meili)
        self.assertNotRegex(html_meili, rf"/materials/{self.txt_mat.pk}/\?[^\"]*#page=")

    def test_home_view_passages_acl_filters_empty_pagination_saved_filter_and_export(self):
        self.client.force_login(self.member)

        # 1) Highlighted passage cards + strict group tag ACL (SecretBetaLab must NEVER appear)
        resp = self.client.get(reverse("home"), {"q": "photonics", "view": "passages"})
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('class="passage-card"', html)
        self.assertIn('<mark class="search-hl">Photonics</mark>', html)
        self.assertIn("第 2 页", html)
        self.assertIn("定位到第 2 页", html)
        self.assertIn("VisibleAlphaLab", html)
        self.assertNotIn("Secret GroupB Photonics", html)
        self.assertNotIn("SecretBetaLab", html)

        # 2) Empty query in view=passages returns 200 cleanly & keeps .view-toggle visible
        resp_empty_q = self.client.get(reverse("home"), {"view": "passages"})
        self.assertEqual(resp_empty_q.status_code, 200)
        self.assertContains(resp_empty_q, "请输入关键词以按段落检索")
        self.assertContains(resp_empty_q, 'data-view-mode="passages"')

        # Empty search results keep .view-toggle visible
        resp_no_hits = self.client.get(reverse("home"), {"q": "no_such_token_xyz_999", "view": "passages"})
        self.assertEqual(resp_no_hits.status_code, 200)
        self.assertContains(resp_no_hits, "没有匹配的段落")
        self.assertContains(resp_no_hits, 'data-view-mode="passages"')

        resp_no_hits_list = self.client.get(reverse("home"), {"q": "no_such_token_xyz_999"})
        self.assertEqual(resp_no_hits_list.status_code, 200)
        self.assertContains(resp_no_hits_list, 'data-view-mode="passages"')

        # 3) Extra filters (folder, category, record_type) in view=passages
        resp_filtered = self.client.get(
            reverse("home"),
            {
                "q": "photonics",
                "view": "passages",
                "folder": str(self.folder_a_sub.pk),
                "category": str(self.cat_note.pk),
                "record_type": Material.RecordType.MATERIAL,
            },
        )
        self.assertEqual(resp_filtered.status_code, 200)
        filtered_hits = resp_filtered.context["passage_hits"]
        self.assertTrue(filtered_hits)
        self.assertTrue(all(h["material_id"] == self.pdf_materials[3][0].pk for h in filtered_hits))

        # 4) Pagination preserves view=passages (> 20 chunks)
        many_pages = "\n\f\n".join(f"Page {p} multipage_pag_token content" for p in range(1, 25))
        self._create_material(
            title="ManyPagePaginated",
            filename="many_24.pdf",
            content=_make_blank_pdf_bytes(24),
            folder=self.folder_a,
            extracted_text=many_pages,
            extraction_meta={"page_count": 24},
        )
        resp_p1 = self.client.get(reverse("home"), {"q": "multipage_pag_token", "view": "passages"})
        self.assertEqual(resp_p1.status_code, 200)
        self.assertContains(resp_p1, "view=passages")
        self.assertContains(resp_p1, "page=2")
        resp_p2 = self.client.get(reverse("home"), {"q": "multipage_pag_token", "view": "passages", "page": "2"})
        self.assertEqual(resp_p2.status_code, 200)
        self.assertEqual(resp_p2.context["page_obj"].number, 2)
        self.assertEqual(len(resp_p2.context["passage_hits"]), 4)

        # 5) SavedFilter preserves view=passages
        sf_resp = self.client.post(
            reverse("saved_filters"),
            {"name": "Passages Preset", "query_string": "q=photonics&view=passages"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(sf_resp.status_code, 201)
        sf_obj = SavedFilter.objects.get(user=self.member, name="Passages Preset")
        self.assertEqual(sf_obj.query_params.get("view"), "passages")
        self.assertIn("view=passages", sf_obj.query_string)

        # 6) 15-column publication export contract & search export remain intact
        self.assertEqual(len(exports_service.HEADERS), 15)
        pub_exp_resp = self.client.get(reverse("publications"), {"format": "csv", "q": "photonics"})
        self.assertEqual(pub_exp_resp.status_code, 200)
        pub_header_line = pub_exp_resp.content.decode("utf-8-sig").splitlines()[0]
        self.assertEqual(len(pub_header_line.split(",")), 15)
        search_exp_resp = self.client.get(
            reverse("export_search"),
            {"q": "photonics", "record_type": Material.RecordType.PUBLICATION, "format": "csv"},
        )
        self.assertEqual(search_exp_resp.status_code, 200)
        search_header_line = search_exp_resp.content.decode("utf-8-sig").splitlines()[0]
        self.assertEqual(len(search_header_line.split(",")), len(exports_service.SEARCH_EXPORT_HEADERS))


class R3PreviewPageMatchesNoJsAndCspTests(_WorkspaceMixin, TestCase):
    def setUp(self) -> None:
        self._setup_workspace()
        self.pdf_pages = [
            "Page 1 abstract introduction",
            "Page 2 transformer attention mechanism",
            "Page 3 unrelated baseline",
            "Page 4 transformer ablation study",
        ]
        self.pdf_mat, self.pdf_ver = self._create_material(
            title="Transformer Survey",
            filename="transformer.pdf",
            content=_make_text_pdf_bytes(self.pdf_pages),
            folder=self.folder_a,
            extracted_text="\n\f\n".join(self.pdf_pages),
            extraction_meta={"page_count": 4},
        )
        # Second older version on the same material for version_id query test
        self.old_ver = MaterialVersion.objects.create(
            material=self.pdf_mat,
            version_number=0,
            original_file=self.pdf_ver.original_file,
            stored_file=self.pdf_ver.stored_file,
            original_name="transformer_v0.pdf",
            extension=".pdf",
            content_type="application/pdf",
            file_size=100,
            sha256=hashlib.sha256(b"v0").hexdigest(),
            extracted_text="v0 page 1\n\f\nv0 page 2 transformer legacy",
            extraction_meta={"page_count": 2},
            status=MaterialVersion.Status.READY,
            created_by=self.staff,
        )
        sync_version_text_chunks(self.old_ver)

        self.private_mat, _ = self._create_material(
            title="Private Transformer",
            filename="private.pdf",
            content=_make_text_pdf_bytes(["Private transformer page 1"]),
            groups=[self.group_b],
            folder=self.folder_b,
            extracted_text="Private transformer page 1",
            extraction_meta={"page_count": 1},
        )

    def test_preview_page_matches_endpoint_acl_404_hiding_and_query_budget(self):
        url = reverse("material_preview_page_matches", args=[self.pdf_mat.pk])

        # Anonymous redirects to login
        anon_resp = self.client.get(url, {"q": "transformer"})
        self.assertEqual(anon_resp.status_code, 302)

        # Authorized user gets 200 with deduplicated ascending page_number matches (view queries <= 3)
        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as ctx:
            ok_resp = self.client.get(url, {"q": "transformer"})
        self.assertEqual(ok_resp.status_code, 200)
        view_queries = [
            q
            for q in ctx
            if "django_session" not in q["sql"].lower()
            and "auth_user" not in q["sql"].lower()
            and "library_searchsynonym" not in q["sql"].lower()
        ]
        self.assertLessEqual(len(view_queries), 3, f"page-matches view used {len(view_queries)} queries")
        chunk_queries = [q for q in ctx if "library_materialtextchunk" in q["sql"].lower()]
        self.assertEqual(len(chunk_queries), 1)
        self.assertIn("private", ok_resp["Cache-Control"])
        self.assertIn("no-store", ok_resp["Cache-Control"])
        self.assertEqual(ok_resp["X-Content-Type-Options"], "nosniff")
        data = ok_resp.json()
        self.assertEqual(data["material_id"], self.pdf_mat.pk)
        self.assertEqual(data["version_id"], self.pdf_ver.pk)
        self.assertEqual(data["total_matched_pages"], 2)
        self.assertEqual([m["page_number"] for m in data["matches"]], [2, 4])
        self.assertIn("transformer", data["matches"][0]["snippet"].lower())

        # Empty q returns 200 with 0 matches
        empty_resp = self.client.get(url, {"q": "   "})
        self.assertEqual(empty_resp.status_code, 200)
        self.assertEqual(empty_resp.json()["total_matched_pages"], 0)
        self.assertEqual(empty_resp.json()["matches"], [])

        # Specific version_id belonging to material works; mismatched version_id returns 404
        ver_resp = self.client.get(url, {"q": "legacy", "version_id": str(self.old_ver.pk)})
        self.assertEqual(ver_resp.status_code, 200)
        self.assertEqual([m["page_number"] for m in ver_resp.json()["matches"]], [2])
        self.assertEqual(
            self.client.get(
                url, {"q": "transformer", "version_id": str(self.private_mat.current_version_id)}
            ).status_code,
            404,
        )

        # Unauthorized material, nonexistent ID, and soft-deleted material all return 404 (never 403)
        self.assertEqual(
            self.client.get(
                reverse("material_preview_page_matches", args=[self.private_mat.pk]), {"q": "transformer"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse("material_preview_page_matches", args=[999999]), {"q": "transformer"}).status_code,
            404,
        )
        from django.utils import timezone

        self.pdf_mat.deleted_at = timezone.now()
        self.pdf_mat.save(update_fields=["deleted_at"])
        self.assertEqual(self.client.get(url, {"q": "transformer"}).status_code, 404)

    def test_nojs_search_hits_override_resume_and_keep_the_return_target(self):
        self.client.force_login(self.member)
        RecentMaterialAccess.objects.create(
            user=self.member,
            material=self.pdf_mat,
            last_page=3,
            last_version_id=self.pdf_ver.pk,
            progress_updated_at=timezone.now(),
        )
        listing = self.client.get("/", {"q": "transformer", "view": "card"})
        matched = listing.context["page_obj"][0].matched_detail_url
        passages = self.client.get("/", {"q": "transformer", "view": "passages"})
        hit = next(row for row in passages.context["passage_hits"] if row["page_number"] == 2)
        for url in (matched, hit["jump_url"]):
            with self.subTest(url=url):
                detail = self.client.get(url)
                self.assertEqual(detail.context["initial_pdf_page"], 2)
                self.assertContains(
                    detail, f'data-pdf-fallback src="{reverse("preview_content", args=[self.pdf_mat.pk])}#page=2"'
                )

    def test_nojs_preview_links_keep_only_reading_and_return_parameters(self):
        self.client.force_login(self.member)
        listing = self.client.get("/", {"q": "transformer"})
        origin = parse_qs(urlsplit(listing.context["page_obj"][0].detail_url).query)["origin"][0]
        path = reverse("material_detail", args=[self.pdf_mat.pk])
        for source in (
            {"origin": origin, "layout": "card"},
            {"results": "q=transformer&view=passages&page=2", "hit": "7"},
        ):
            response = self.client.get(path, dict(source, q="transformer", page=2, shares_open=1))
            links = re.findall(
                r'href="(\?[^"]+)"[^>]*>(原始预览|已提取全文|在已提取全文中查看|第 4 页)</a>', response.content.decode()
            )
            self.assertEqual(len(links), 4)
            for link, label in links:
                with self.subTest(source=list(source), link=label):
                    url = urljoin(path, unescape(link))
                    params = parse_qs(urlsplit(url).query)
                    self.assertNotIn("shares_open", params)
                    for key, value in source.items():
                        self.assertEqual(params.get(key), [value])
                    detail = self.client.get(url)
                    self.assertEqual(detail.context["initial_pdf_page"], 4 if label == "第 4 页" else 2)
                    if "origin" in source:
                        self.assertIn("view=card", detail.context["result_back"]["url"])
                    else:
                        self.assertContains(detail, "q=transformer&amp;view=passages&amp;page=2#hit-7")

    def test_detail_ssr_nojs_fallback_preview_html_fragment_and_strict_csp(self):
        self.client.force_login(self.staff)
        self.client.cookies["teaminfo_has_js"] = "1"
        detail_url = reverse("material_detail", args=[self.pdf_mat.pk])

        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(detail_url, {"q": "transformer", "page": "3"})
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(ctx), 22, f"material_detail exceeded 22 SQL queries: {len(ctx)}")

        self.client.force_login(self.member)
        resp = self.client.get(detail_url, {"q": "transformer", "page": "3"})
        self.assertEqual(resp.status_code, 200)

        html = resp.content.decode()
        preview_content_url = reverse("preview_content", args=[self.pdf_mat.pk])
        self.assertIn(f'data-pdf-fallback src="{preview_content_url}#page=3"', html)
        self.assertIn('data-initial-query="transformer"', html)
        self.assertIn('data-initial-page="3"', html)
        self.assertIn('href="?view=text&amp;q=transformer&amp;page=3"', html)
        self.assertIn('class="pdf-nojs-matches"', html)
        self.assertIn('href="?q=transformer&amp;page=2#sec-preview"', html)
        self.assertIn('href="?q=transformer&amp;page=4#sec-preview"', html)

        # Verify Strict CSP headers on detail and home?view=passages
        for test_resp in (resp, self.client.get(reverse("home"), {"q": "transformer", "view": "passages"})):
            csp = test_resp["Content-Security-Policy"]
            self.assertIn("default-src 'self'", csp)
            self.assertIn("style-src 'self';", csp)
            self.assertNotIn("'unsafe-inline'", csp)

        # Standalone preview.html and ?fragment=1 render safely without detail_query/pdf_page_matches
        standalone = self.client.get(reverse("preview_material", args=[self.pdf_mat.pk]))
        self.assertEqual(standalone.status_code, 200)
        self.assertContains(standalone, "data-pdf-viewer")

        frag = self.client.get(reverse("preview_material", args=[self.pdf_mat.pk]), {"fragment": "1"})
        self.assertEqual(frag.status_code, 200)
        frag_data = frag.json()
        self.assertTrue(frag_data["ok"])
        self.assertIn("data-pdf-viewer", frag_data["html"])

        # get_version_matched_pages direct check
        direct_matches = get_version_matched_pages(self.pdf_ver.pk, "transformer")
        self.assertEqual([m["page_number"] for m in direct_matches], [2, 4])
