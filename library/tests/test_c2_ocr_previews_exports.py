import csv
import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
from unittest import mock
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook
from PIL import Image
from pypdf import PdfWriter

from library.api.openapi import build_openapi_schema
from library.models import (
    ArchiveGroup,
    AuditLog,
    CollectionItem,
    Folder,
    GroupMembership,
    Journal,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
)
from library.services import archives as archive_service
from library.services import bib_import as bib_import_service
from library.services import exports as exports_service
from library.services import metadata_extract as meta_service
from library.services import ocr as ocr_service
from library.services import tasks as tasks_service
from library.services import uploads as uploads_service

_INSTALLER_SPEC = importlib.util.spec_from_file_location(
    "teaminfo_skill_installer",
    Path(__file__).resolve().parents[2] / "skills" / "teaminfo-library" / "scripts" / "install.py",
)
skill_installer = importlib.util.module_from_spec(_INSTALLER_SPEC)
assert _INSTALLER_SPEC is not None and _INSTALLER_SPEC.loader is not None
_INSTALLER_SPEC.loader.exec_module(skill_installer)

User = get_user_model()


def _make_blank_pdf_bytes(num_pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_docx_bytes(
    *,
    body_text: str = "Main document paragraph.",
    header_text: str = "Header Notice",
    footer_text: str = "Footer Notice",
    footnote_text: str = "Footnote Explanation",
    comment_text: str = "Reviewer Comment",
    core_title: str = "Extracted DOCX Title",
    core_creator: str = "Alice Researcher",
    core_keywords: str = "ocr, docx, metadata",
) -> bytes:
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
        zf.writestr(
            "word/header1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:p><w:r><w:t>{header_text}</w:t></w:r></w:p></w:hdr>",
        )
        zf.writestr(
            "word/footer1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:p><w:r><w:t>{footer_text}</w:t></w:r></w:p></w:ftr>",
        )
        zf.writestr(
            "word/footnotes.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:footnote><w:p><w:r><w:t>{footnote_text}</w:t></w:r></w:p></w:footnote>"
            "</w:footnotes>",
        )
        zf.writestr(
            "word/comments.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:comment><w:p><w:r><w:t>{comment_text}</w:t></w:r></w:p></w:comment>"
            "</w:comments>",
        )
        zf.writestr(
            "docProps/core.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:dcterms="http://purl.org/dc/terms/">'
            f"<dc:title>{core_title}</dc:title>"
            f"<dc:creator>{core_creator}</dc:creator>"
            f"<cp:keywords>{core_keywords}</cp:keywords>"
            "<dc:subject>OOXML Subject</dc:subject>"
            "<dc:description>OOXML Description Abstract</dc:description>"
            "<dcterms:created>2025-05-12T10:00:00Z</dcterms:created>"
            "</cp:coreProperties>",
        )
    return buf.getvalue()


def _make_xlsx_bytes(sheets: dict[str, list[list[object]]], *, title: str = "Workbook Meta Title") -> bytes:
    wb = Workbook()
    first = True
    for sheet_name, rows in sheets.items():
        if first:
            ws = wb.active
            ws.title = sheet_name
            first = False
        else:
            ws = wb.create_sheet(title=sheet_name)
        for row in rows:
            ws.append(row)
    wb.properties.title = title
    wb.properties.creator = "Bob Analyst"
    wb.properties.keywords = "spreadsheet, benchmark"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_png_bytes(size=(32, 32), color=(40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_gif_bytes() -> bytes:
    buf = io.BytesIO()
    frames = [Image.new("RGB", (24, 24), color=c) for c in ((255, 0, 0), (0, 255, 0))]
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], loop=0)
    return buf.getvalue()


def _make_webp_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color=(10, 180, 90)).save(buf, format="WEBP")
    return buf.getvalue()


def _make_multipage_tiff_bytes(pages: int = 3) -> bytes:
    buf = io.BytesIO()
    colors = [(220, 40, 40), (40, 220, 40), (40, 40, 220), (220, 220, 40)]
    imgs = [Image.new("RGB", (32, 24), color=colors[i % len(colors)]) for i in range(pages)]
    imgs[0].save(buf, format="TIFF", save_all=True, append_images=imgs[1:])
    return buf.getvalue()


def _make_minimal_wav_bytes() -> bytes:
    # Minimal valid RIFF/WAVE PCM header + silence payload (>128 bytes for range slicing tests)
    payload = b"\x00\x00" * 100
    data_size = len(payload)
    riff_size = 36 + data_size
    header = (
        b"RIFF"
        + riff_size.to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")
        + (1).to_bytes(2, "little")
        + (1).to_bytes(2, "little")
        + (8000).to_bytes(4, "little")
        + (16000).to_bytes(4, "little")
        + (2).to_bytes(2, "little")
        + (16).to_bytes(2, "little")
        + b"data"
        + data_size.to_bytes(4, "little")
    )
    return header + payload


def _make_targz_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class TrackC2TempMediaMixin:
    def _create_user_and_groups(self):
        self.admin = User.objects.create_user(username="c2_admin", password="pass-c2-user", is_staff=True)
        self.manager = User.objects.create_user(username="c2_mgr", password="pass-c2-user")
        self.member = User.objects.create_user(username="c2_mem", password="pass-c2-user")
        self.outsider = User.objects.create_user(username="c2_out", password="pass-c2-user")

        self.group_a = ArchiveGroup.objects.create(name="AlphaLab", is_public=False)
        self.group_b = ArchiveGroup.objects.create(name="BetaLab", is_public=False)
        GroupMembership.objects.create(user=self.manager, group=self.group_a, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.member, group=self.group_a, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.outsider, group=self.group_b, role=GroupMembership.Role.MANAGER)

        self.folder_a = Folder.objects.create(group=self.group_a, name="C2FolderA")
        self.folder_b = Folder.objects.create(group=self.group_b, name="C2FolderB")
        self.category = MaterialCategory.objects.create(name="Research", sort_order=1)

    def _create_material_with_file(
        self,
        *,
        user,
        group,
        folder=None,
        title="Test Material",
        filename="sample.txt",
        content=b"hello",
        record_type=Material.RecordType.MATERIAL,
        tags="",
        description="",
    ) -> tuple[Material, MaterialVersion]:
        mat = Material.objects.create(
            title=title,
            description=description,
            tags=tags,
            record_type=record_type,
            folder=folder,
            category=self.category,
            uploaded_by=user,
        )
        mat.groups.add(group)
        uploaded = SimpleUploadedFile(filename, content, content_type="application/octet-stream")
        ver = uploads_service.create_version(material=mat, uploaded_file=uploaded, user=user, version_number=1)
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver


class TestC2OcrPipelineAndMetadataAdopt(TrackC2TempMediaMixin, TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name)
        self._override.enable()
        self._create_user_and_groups()
        self.mgr_token_obj, self.mgr_raw_token = PersonalAccessToken.create_token(
            user=self.manager,
            name="c2-mgr-token",
            scopes=["read", "write", "delete"],
        )

    def tearDown(self):
        self._override.disable()
        self._tmpdir.cleanup()

    def test_ocr_triggers_fallback_chain_and_backfill_dry_run(self):
        self.assertTrue(ocr_service.should_run_ocr(".pdf", "abc", 1))
        self.assertFalse(ocr_service.should_run_ocr(".pdf", "x" * 60, 1))
        self.assertTrue(ocr_service.should_run_ocr(".png", "", 1))
        self.assertFalse(ocr_service.should_run_ocr(".txt", "", 1))

        # Auto chain resolves http (when configured) -> rapidocr -> tesseract
        self.assertEqual(
            ocr_service._resolve_backend_chain("auto", http_url="https://ocr.local/v1"),
            ["http", "rapidocr", "tesseract"],
        )
        self.assertEqual(ocr_service._resolve_backend_chain("auto", http_url=""), ["rapidocr", "tesseract"])

        with tempfile.TemporaryDirectory() as tmp:
            png_path = Path(tmp) / "scan.png"
            png_path.write_bytes(_make_png_bytes())

            # http fails -> falls back to rapidocr -> falls back to tesseract
            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="auto", OCR_HTTP_URL="https://ocr.local/v1"),
                mock.patch("library.services.ocr._run_http_ocr", return_value=None) as m_http,
                mock.patch("library.services.ocr._run_rapidocr_images", return_value=None) as m_rapid,
                mock.patch(
                    "library.services.ocr._run_tesseract_images", return_value=[(1, "Tesseract Text")]
                ) as m_tess,
            ):
                res = ocr_service.run_ocr(png_path, ".png")
                self.assertEqual(res.status, "ok")
                self.assertEqual(res.backend_used, "tesseract")
                self.assertTrue(res.ocr_applied)
                self.assertIn("Tesseract Text", res.combined_text)
                m_http.assert_called_once()
                m_rapid.assert_called_once()
                m_tess.assert_called_once()

            # All unavailable -> graceful degraded OCRResult
            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="auto", OCR_HTTP_URL=""),
                mock.patch("library.services.ocr._run_rapidocr_images", return_value=None),
                mock.patch("library.services.ocr._run_tesseract_images", return_value=None),
            ):
                degraded = ocr_service.run_ocr(png_path, ".png")
                self.assertEqual(degraded.status, "unavailable")
                self.assertEqual(degraded.backend_used, "unavailable")
                self.assertFalse(degraded.ocr_applied)

        # ocr_backfill --dry-run counts scanned PDF + image candidates accurately without modifying DB
        mat_pdf, ver_pdf = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Scanned PDF",
            filename="scanned.pdf",
            content=_make_blank_pdf_bytes(2),
        )
        ver_pdf.status = MaterialVersion.Status.READY
        ver_pdf.extracted_text = "tiny"
        ver_pdf.extraction_meta = {"ocr_applied": False, "page_count": 2}
        ver_pdf.save(update_fields=["status", "extracted_text", "extraction_meta"])

        _, ver_img = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Scanned Image",
            filename="scan.png",
            content=_make_png_bytes(),
        )
        ver_img.status = MaterialVersion.Status.READY
        ver_img.extracted_text = ""
        ver_img.extraction_meta = {"ocr_applied": False}
        ver_img.save(update_fields=["status", "extracted_text", "extraction_meta"])

        out = io.StringIO()
        call_command("ocr_backfill", dry_run=True, stdout=out)
        text_out = out.getvalue()
        self.assertIn("DRY-RUN", text_out)
        self.assertIn("candidates_total: 2 (pdf=1, image=1)", text_out)

    def test_docx_parts_xlsx_sheets_and_donor_reuse_bypass_for_unocrd_donor(self):
        docx_bytes = _make_docx_bytes(
            body_text="DocxBodyUnique",
            header_text="DocxHeaderUnique",
            footer_text="DocxFooterUnique",
            footnote_text="DocxFootnoteUnique",
            comment_text="DocxCommentUnique",
        )
        xlsx_bytes = _make_xlsx_bytes({"BudgetSheet": [["Item", "Cost"], ["GPU", 12000]], "SummaryTab": [["OK", 1]]})

        with tempfile.TemporaryDirectory() as tmp:
            docx_path = Path(tmp) / "rich.docx"
            docx_path.write_bytes(docx_bytes)
            docx_text = tasks_service._extract_docx_text(docx_path)
            for token in (
                "DocxBodyUnique",
                "DocxHeaderUnique",
                "DocxFooterUnique",
                "DocxFootnoteUnique",
                "DocxCommentUnique",
            ):
                self.assertIn(token, docx_text)

            docx_meta = meta_service.extract_ooxml_metadata(docx_path)
            self.assertEqual(docx_meta.get("title"), "Extracted DOCX Title")
            self.assertEqual(docx_meta.get("authors"), "Alice Researcher")
            self.assertEqual(docx_meta.get("document_date"), "2025-05-12")

            xlsx_path = Path(tmp) / "sheets.xlsx"
            xlsx_path.write_bytes(xlsx_bytes)
            xlsx_text = tasks_service._extract_xlsx_text(xlsx_path)
            self.assertIn("BudgetSheet", xlsx_text)
            self.assertIn("SummaryTab", xlsx_text)
            self.assertIn("GPU", xlsx_text)

        # Donor reuse copy vs un-OCR'd donor bypass
        pdf_bytes = _make_blank_pdf_bytes(1)
        _, donor_ver = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Donor PDF",
            filename="donor.pdf",
            content=pdf_bytes,
        )
        # First mark donor READY without OCR applied and blank text -> new version sharing same StoredFile MUST bypass donor!
        donor_ver.status = MaterialVersion.Status.READY
        donor_ver.extracted_text = ""
        donor_ver.extraction_meta = {"ocr_applied": False, "page_count": 1}
        donor_ver.save(update_fields=["status", "extracted_text", "extraction_meta"])

        _, copy_ver = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Copy PDF",
            filename="copy.pdf",
            content=pdf_bytes,
        )
        self.assertEqual(donor_ver.stored_file_id, copy_ver.stored_file_id)

        fake_ocr = ocr_service.OCRResult(
            pages=[(1, "Recovered OCR Text From Bypass")],
            combined_text="Recovered OCR Text From Bypass",
            backend_used="rapidocr",
            ocr_applied=True,
            page_count=1,
            avg_chars_per_page=25.0,
            status="ok",
        )
        with (
            override_settings(OCR_ENABLED=True),
            mock.patch("library.services.tasks.run_ocr", return_value=fake_ocr) as m_ocr,
            mock.patch("library.services.tasks.index_version"),
        ):
            status = tasks_service.process_version(copy_ver.pk)
            self.assertEqual(status, MaterialVersion.Status.READY)
            m_ocr.assert_called_once()
        copy_ver.refresh_from_db()
        self.assertIn("Recovered OCR Text From Bypass", copy_ver.extracted_text)
        self.assertTrue(copy_ver.extraction_meta.get("ocr_applied"))

        # Third identical StoredFile version DOES reuse OCR'd copy_ver as donor (without calling run_ocr)
        _, third_ver = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Third PDF",
            filename="third.pdf",
            content=pdf_bytes,
        )
        with (
            override_settings(OCR_ENABLED=True),
            mock.patch("library.services.tasks.run_ocr") as m_ocr2,
            mock.patch("library.services.tasks.index_version"),
        ):
            status2 = tasks_service.process_version(third_ver.pk)
            self.assertEqual(status2, MaterialVersion.Status.READY)
            m_ocr2.assert_not_called()
        third_ver.refresh_from_db()
        self.assertIn("Recovered OCR Text From Bypass", third_ver.extracted_text)
        self.assertTrue(third_ver.extraction_meta.get("ocr_applied"))

    def test_metadata_auto_extract_and_adopt_web_api_409_404_audit(self):
        # PDF identifier + metadata extraction
        sample_text = (
            "A Novel Benchmark Study\n"
            "Available at https://doi.org/10.1145/1234567.8901234 and arXiv:2401.12345\n"
            "Published in 2024.\n"
        )
        ids = meta_service.extract_text_identifiers(sample_text)
        self.assertEqual(ids["doi"], "10.1145/1234567.8901234")
        self.assertEqual(ids["arxiv_id"], "2401.12345")

        mat, ver = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="raw_filename.docx",
            filename="raw_filename.docx",
            content=_make_docx_bytes(
                core_title="Adopted Smart Title",
                core_creator="Dr. Lin",
                core_keywords="ai, systems",
            ),
            record_type=Material.RecordType.PUBLICATION,
        )
        ver.suggested_metadata = {
            "title": "Adopted Smart Title",
            "author": "Dr. Lin",
            "keywords": "ai, systems",
            "doi": "10.1000/c2.test",
            "year": 2025,
            "description": "Concise extracted summary.",
        }
        ver.status = MaterialVersion.Status.READY
        ver.save(update_fields=["suggested_metadata", "status"])

        # Cross-group outsider receives 404 on both web and API
        self.client.force_login(self.outsider)
        web_404 = self.client.post(reverse("material_adopt_metadata", args=[mat.pk]), {"fields": ["title"]})
        self.assertEqual(web_404.status_code, 404)

        out_tok_obj, out_raw = PersonalAccessToken.create_token(
            user=self.outsider,
            name="out-tok",
            scopes=["write"],
        )
        api_404 = self.client.post(
            reverse("agent_api:material_adopt_metadata", args=[mat.pk]),
            data=json.dumps({"fields": ["title"]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {out_raw}",
        )
        self.assertEqual(api_404.status_code, 404)

        # Stale expected_updated_at triggers 409 conflict on both web and API
        self.client.force_login(self.manager)
        stale_web = self.client.post(
            reverse("material_adopt_metadata", args=[mat.pk]),
            {"fields": ["title"], "expected_updated_at": "1999-01-01T00:00:00Z"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(stale_web.status_code, 409)

        stale_api = self.client.post(
            reverse("agent_api:material_adopt_metadata", args=[mat.pk]),
            data=json.dumps({"fields": ["title"], "expected_updated_at": "1999-01-01T00:00:00Z"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertEqual(stale_api.status_code, 409)

        # Valid 1-click adopt via Web (blank_only) updates title + description + tags + pub fields & emits AuditLog
        ok_web = self.client.post(
            reverse("material_adopt_metadata", args=[mat.pk]),
            {"mode": "blank_only"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(ok_web.status_code, 200)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "Adopted Smart Title")
        self.assertEqual(mat.description, "Concise extracted summary.")
        self.assertIn("ai", mat.tags)
        self.assertEqual(mat.publication.doi, "10.1000/c2.test")
        self.assertTrue(AuditLog.objects.filter(action="material.metadata.adopt", object_id=str(mat.pk)).exists())

        # API adopt with selected overwrite (passes current version_token for optimistic locking)
        ver.suggested_metadata["title"] = "Adopted Via API"
        ver.save(update_fields=["suggested_metadata"])
        detail_json = self.client.get(
            reverse("agent_api:material_detail", args=[mat.pk]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        ).json()
        ok_api = self.client.post(
            reverse("agent_api:material_adopt_metadata", args=[mat.pk]),
            data=json.dumps(
                {
                    "fields": ["title"],
                    "overwrite": True,
                    "expected_updated_at": detail_json["version_token"],
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertEqual(ok_api.status_code, 200)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "Adopted Via API")

    def test_suggested_metadata_without_doi_renders_detail_200(self):
        mat, ver = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="No DOI Suggested Meta",
            filename="nodoi.pdf",
            content=_make_blank_pdf_bytes(1),
        )
        ver.suggested_metadata = {"title": "Extracted Without DOI", "publication_year": 2025, "source": "pdf"}
        ver.status = MaterialVersion.Status.READY
        ver.save(update_fields=["suggested_metadata", "status"])

        self.client.force_login(self.manager)
        resp = self.client.get(reverse("material_detail", args=[mat.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Extracted Without DOI")


class TestC2BibImportArchivesAndPreviews(TrackC2TempMediaMixin, TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name)
        self._override.enable()
        self._create_user_and_groups()
        _, self.mgr_raw_token = PersonalAccessToken.create_token(
            user=self.manager,
            name="c2-mgr-token",
            scopes=["read", "write", "delete"],
        )

    def tearDown(self):
        self._override.disable()
        self._tmpdir.cleanup()

    def test_bib_import_folder_and_pdf_doi_title_matching(self):
        bib_content = (
            "@article{smith2024,\n"
            "  title = {Deep Learning for Archive Retrieval},\n"
            "  author = {John Smith and Jane Doe},\n"
            "  journal = {Journal of Systems},\n"
            "  year = {2024},\n"
            "  doi = {10.1234/archive.2024}\n"
            "}\n"
            "@inproceedings{chen2025,\n"
            "  title = {Fuzzy Title Matching Workshop Paper},\n"
            "  author = {Wei Chen},\n"
            "  booktitle = {ICML Workshop},\n"
            "  year = {2025}\n"
            "}\n"
        )
        pdf_signals = [
            {"original_name": "paper1.pdf", "doi": "10.1234/archive.2024", "norm_title": "", "filename_title": ""},
            {
                "original_name": "Fuzzy Title Matching Workshop Paper.pdf",
                "doi": "",
                "norm_title": "fuzzy title matching workshop paper",
                "filename_title": "fuzzy title matching workshop paper",
            },
        ]
        entries = [
            {"index": 0, "title": "Deep Learning for Archive Retrieval", "doi": "10.1234/archive.2024"},
            {"index": 1, "title": "Fuzzy Title Matching Workshop Paper", "doi": ""},
        ]
        match_res = bib_import_service.match_pdfs_to_bib_entries(entries, pdf_signals)
        self.assertEqual(match_res["matched_count"], 2)
        self.assertEqual(match_res["entry_matches"][0]["method"], "doi")
        self.assertEqual(match_res["entry_matches"][1]["method"], "title")

        # API multipart dry_run + confirm into target folder (and outsider folder ACL rejection)
        bib_file = SimpleUploadedFile("batch.bib", bib_content.encode("utf-8"), content_type="text/plain")
        pdf1 = SimpleUploadedFile(
            "Fuzzy Title Matching Workshop Paper.pdf",
            _make_blank_pdf_bytes(1),
            content_type="application/pdf",
        )
        dry_resp = self.client.post(
            reverse("agent_api:publications_import_bib"),
            data={
                "dry_run": "1",
                "group_ids": str(self.group_a.pk),
                "folder_id": str(self.folder_a.pk),
                "bib_file": bib_file,
                "files": [pdf1],
            },
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertEqual(dry_resp.status_code, 200)
        dry_json = dry_resp.json()
        self.assertTrue(dry_json.get("dry_run"))
        self.assertEqual(dry_json["total_count"], 2)
        self.assertEqual(dry_json["matched_pdf_count"], 1)
        matched = next(row["matched_pdf"] for row in dry_json["entries"] if row["matched_pdf"])
        self.assertEqual(matched["filename"], "Fuzzy Title Matching Workshop Paper.pdf")
        self.assertEqual(matched["match_type"], "title")

        # Cross-group folder rejection
        bad_folder_resp = self.client.post(
            reverse("agent_api:publications_import_bib"),
            data={
                "dry_run": "0",
                "group_ids": str(self.group_a.pk),
                "folder_id": str(self.folder_b.pk),
                "bibtex": bib_content,
            },
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertIn(bad_folder_resp.status_code, (400, 403, 404))

        # Confirm actual import into folder_a with matched PDF attached
        bib_file2 = SimpleUploadedFile("batch2.bib", bib_content.encode("utf-8"), content_type="text/plain")
        pdf2 = SimpleUploadedFile(
            "Fuzzy Title Matching Workshop Paper.pdf",
            _make_blank_pdf_bytes(1),
            content_type="application/pdf",
        )
        ok_resp = self.client.post(
            reverse("agent_api:publications_import_bib"),
            data={
                "dry_run": "0",
                "group_ids": str(self.group_a.pk),
                "folder_id": str(self.folder_a.pk),
                "bib_file": bib_file2,
                "files": [pdf2],
            },
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertEqual(ok_resp.status_code, 201)
        imported = Material.objects.filter(folder=self.folder_a, record_type=Material.RecordType.PUBLICATION)
        self.assertEqual(imported.count(), 2)
        attached = imported.get(title="Fuzzy Title Matching Workshop Paper")
        self.assertIsNotNone(attached.current_version)
        self.assertEqual(attached.current_version.original_name, "Fuzzy Title Matching Workshop Paper.pdf")

    def test_multi_format_archives_preview_extract_convert_and_security(self):
        # Traversal & symlink rejection
        with self.assertRaises(ValueError):
            archive_service.validate_archive_member_path("../secret.txt")
        with self.assertRaises(ValueError):
            archive_service.validate_archive_member_path("/etc/passwd")

        # Symlink inside tar.gz flagged unsafe and rejected on read
        sym_buf = io.BytesIO()
        with tarfile.open(fileobj=sym_buf, mode="w:gz") as tf:
            s_info = tarfile.TarInfo(name="link.txt")
            s_info.type = tarfile.SYMTYPE
            s_info.linkname = "/etc/passwd"
            tf.addfile(s_info)
        sym_mat, sym_ver = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Symlink Tar",
            filename="sym.tar.gz",
            content=sym_buf.getvalue(),
        )
        sym_info = archive_service.inspect_archive(sym_ver.original_file, filename="sym.tar.gz", extension=".gz")
        self.assertFalse(sym_info["entries"][0]["is_safe"])
        with self.assertRaises(ValueError):
            archive_service.read_archive_member_bytes(sym_ver.original_file, "link.txt", filename="sym.tar.gz")

        # Valid .tar.gz / .tgz inspect + extract + convert-to-zip
        tgz_bytes = _make_targz_bytes({"docs/readme.txt": b"Archive hello world"})
        tgz_mat, tgz_ver = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Valid TGZ",
            filename="bundle.tgz",
            content=tgz_bytes,
        )
        tgz_info = archive_service.inspect_archive(tgz_ver.original_file, filename="bundle.tgz", extension=".tgz")
        self.assertEqual(tgz_info["archive_format"], "tar.gz")
        self.assertTrue(tgz_info["can_extract"])
        self.assertTrue(tgz_info["can_convert_to_zip"])
        member_res = archive_service.read_archive_member_bytes(
            tgz_ver.original_file, "docs/readme.txt", filename="bundle.tgz", extension=".tgz"
        )
        self.assertEqual(member_res["data"], b"Archive hello world")

        # Extract .tgz into folder via web endpoint
        self.client.force_login(self.manager)
        ext_resp = self.client.post(
            reverse("extract_material_zip", args=[tgz_mat.pk]),
            {"target_folder": str(self.folder_a.pk), "conflict_strategy": "rename"},
        )
        self.assertEqual(ext_resp.status_code, 302)
        self.assertTrue(
            Material.objects.filter(folder__parent=self.folder_a, folder__name="docs", title="readme").exists()
        )

        # Convert .tgz to standard .zip via API (409 on stale token, 404 for outsider, 200 + AuditLog on valid)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.post(reverse("material_convert_to_zip", args=[tgz_mat.pk])).status_code, 404)

        stale_conv = self.client.post(
            reverse("agent_api:material_convert_to_zip", args=[tgz_mat.pk]),
            data=json.dumps({"expected_updated_at": "1999-01-01T00:00:00Z"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertEqual(stale_conv.status_code, 409)

        conv_detail = self.client.get(
            reverse("agent_api:material_detail", args=[tgz_mat.pk]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        ).json()
        ok_conv = self.client.post(
            reverse("agent_api:material_convert_to_zip", args=[tgz_mat.pk]),
            data=json.dumps({"expected_updated_at": conv_detail["version_token"]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertEqual(ok_conv.status_code, 200)
        tgz_mat.refresh_from_db()
        self.assertEqual(tgz_mat.current_version.extension, ".zip")
        self.assertTrue(
            AuditLog.objects.filter(action="material.archive.convert_zip", object_id=str(tgz_mat.pk)).exists()
        )

        # RAR listing (mocked bsdtar output when real RAR binary isn't created)
        fake_rar = b"Rar!\x1a\x07\x01\x00" + b"\x00" * 32
        _, rar_ver = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="RAR Archive",
            filename="pack.rar",
            content=fake_rar,
        )
        mock_proc = mock.Mock(returncode=0, stdout="-rw-r--r--  0 user group 120 Jan 1 12:00 notes/info.txt\n")
        with (
            mock.patch(
                "library.services.archives.shutil.which",
                side_effect=lambda name: "/usr/bin/bsdtar" if name == "bsdtar" else None,
            ),
            mock.patch("library.services.archives.subprocess.run", return_value=mock_proc),
        ):
            rar_info = archive_service.inspect_archive(rar_ver.original_file, filename="pack.rar", extension=".rar")
            self.assertEqual(rar_info["archive_format"], "rar")
            self.assertFalse(rar_info["can_extract"])
            self.assertTrue(rar_info["can_convert_to_zip"])
            self.assertEqual(rar_info["entries"][0]["path"], "notes/info.txt")

    def test_rich_previews_media_range_diagram_csp_and_pygments(self):
        self.client.force_login(self.manager)

        # 1. .ipynb preview (Markdown + code + image + error + XSS sanitization)
        png_b64 = __import__("base64").b64encode(_make_png_bytes()).decode("ascii")
        nb_json = json.dumps(
            {
                "metadata": {"kernelspec": {"language": "python"}},
                "cells": [
                    {"cell_type": "markdown", "source": ["# Heading\n<script>alert(1)</script>\n$$E=mc^2$$"]},
                    {
                        "cell_type": "code",
                        "execution_count": 3,
                        "source": ["def add(a, b):\n    return a + b"],
                        "outputs": [
                            {"output_type": "display_data", "data": {"image/png": png_b64}},
                            {
                                "output_type": "error",
                                "ename": "ValueError",
                                "evalue": "bad",
                                "traceback": ["\x1b[31mTrace\x1b[0m"],
                            },
                        ],
                    },
                ],
            }
        ).encode("utf-8")
        nb_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Notebook",
            filename="analysis.ipynb",
            content=nb_json,
        )
        nb_resp = self.client.get(reverse("material_detail", args=[nb_mat.pk]))
        self.assertEqual(nb_resp.status_code, 200)
        self.assertContains(nb_resp, "ipynb-preview")
        self.assertNotContains(nb_resp, "<script>alert(1)</script>")
        self.assertContains(nb_resp, "data:image/png;base64,")
        self.assertContains(nb_resp, "ValueError: bad")

        # 2. .tsv preview
        tsv_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="TSV Data",
            filename="data.tsv",
            content=b"colA\tcolB\n1\t2\n",
        )
        tsv_resp = self.client.get(reverse("material_detail", args=[tsv_mat.pk]))
        self.assertContains(tsv_resp, "colA")
        self.assertContains(tsv_resp, "colB")

        # 3. .xlsx ?sheet=1 no-JS sheet switch
        xlsx_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Multi Sheet",
            filename="book.xlsx",
            content=_make_xlsx_bytes({"FirstTab": [["H1"], ["RowOne"]], "SecondTab": [["H2"], ["SecondSheetValue"]]}),
        )
        xlsx_resp = self.client.get(reverse("material_detail", args=[xlsx_mat.pk]) + "?sheet=1")
        self.assertEqual(xlsx_resp.status_code, 200)
        self.assertContains(xlsx_resp, "SecondSheetValue")

        # 4. .gif / .webp / multi-page .tiff ?page=2 PNG rendering
        gif_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Anim GIF",
            filename="a.gif",
            content=_make_gif_bytes(),
        )
        self.assertContains(self.client.get(reverse("material_detail", args=[gif_mat.pk])), "data-preview-img")

        webp_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="WebP Img",
            filename="a.webp",
            content=_make_webp_bytes(),
        )
        self.assertContains(self.client.get(reverse("material_detail", args=[webp_mat.pk])), "data-preview-img")

        tiff_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Multi TIFF",
            filename="scan.tiff",
            content=_make_multipage_tiff_bytes(3),
        )
        tiff_detail = self.client.get(reverse("material_detail", args=[tiff_mat.pk]) + "?tiff_page=2")
        self.assertContains(tiff_detail, "data-tiff-viewer")
        tiff_png_resp = self.client.get(reverse("preview_content", args=[tiff_mat.pk]) + "?page=2")
        self.assertEqual(tiff_png_resp.status_code, 200)
        self.assertEqual(tiff_png_resp["Content-Type"], "image/png")
        self.assertTrue(tiff_png_resp.content.startswith(b"\x89PNG\r\n\x1a\n"))

        # 5. Audio HTTP 206 Partial Content & 416 Range Not Satisfiable
        wav_bytes = _make_minimal_wav_bytes()
        wav_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Audio Clip",
            filename="clip.wav",
            content=wav_bytes,
        )
        r206 = self.client.get(reverse("preview_content", args=[wav_mat.pk]), HTTP_RANGE="bytes=0-63")
        self.assertEqual(r206.status_code, 206)
        self.assertEqual(r206["Content-Range"], f"bytes 0-63/{len(wav_bytes)}")
        self.assertEqual(len(b"".join(r206.streaming_content)), 64)

        r416 = self.client.get(
            reverse("preview_content", args=[wav_mat.pk]), HTTP_RANGE=f"bytes={len(wav_bytes) + 100}-"
        )
        self.assertEqual(r416.status_code, 416)

        # 6. Pygments code highlight without XSS
        py_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Python Script",
            filename="script.py",
            content=b"def greet():\n    return '<script>alert(1)</script>'\n",
        )
        py_resp = self.client.get(reverse("material_detail", args=[py_mat.pk]))
        self.assertContains(py_resp, '<div class="highlight"><ol class="code-preview-lines">')
        self.assertNotContains(py_resp, "<script>alert(1)</script>")

        # 7. Markdown KaTeX math + opaque Mermaid iframe CSP + cross-group 404 concealment
        md_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Math & Mermaid",
            filename="notes.md",
            content=b"Inline $a^2+b^2=c^2$\n\n```mermaid\ngraph TD;\n  A-->B;\n```\n",
        )
        md_resp = self.client.get(reverse("material_detail", args=[md_mat.pk]))
        self.assertContains(md_resp, 'data-katex="inline"')
        self.assertContains(md_resp, 'sandbox="allow-scripts"')
        self.assertContains(md_resp, reverse("material_preview_diagram_frame", args=[md_mat.pk]))

        frame_resp = self.client.get(reverse("material_preview_diagram_frame", args=[md_mat.pk]) + "?idx=0")
        self.assertEqual(frame_resp.status_code, 200)
        self.assertIn("default-src 'none'", frame_resp["Content-Security-Policy"])

        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse("material_preview_diagram_frame", args=[md_mat.pk])).status_code, 404)

        # 8. Static vendor invariants (teaminfo-pdf-viewer.mjs / katex-render.js / mermaid-frame.js)
        pdf_js = Path("library/static/library/vendor/pdfjs/teaminfo-pdf-viewer.mjs").read_text()
        self.assertIn("parsePageNumberFromHint", pdf_js)
        code_lines = [ln for ln in pdf_js.splitlines() if not ln.lstrip().startswith(("*", "/*", "//"))]
        code_body = "\n".join(code_lines)
        self.assertNotIn(".style.", code_body)
        self.assertNotIn(".cssText", code_body)


class TestC2ExportsJournalsAndAgentSurfaces(TrackC2TempMediaMixin, TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name)
        self._override.enable()
        self._create_user_and_groups()
        _, self.mgr_raw_token = PersonalAccessToken.create_token(
            user=self.manager,
            name="c2-mgr-token",
            scopes=["read", "write", "delete"],
        )
        self.journal = Journal.objects.create(
            name="IEEE Transactions on Testing",
            abbreviation="IEEE Trans. Test.",
            cas_partition="1区",
            ccf_rank="A",
            impact_factor="9.85",
            issn="1234-5678",
        )
        self.pub_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="=CMD('calc') Evil Formula Title",
            filename="paper.pdf",
            content=_make_blank_pdf_bytes(1),
            record_type=Material.RecordType.PUBLICATION,
            tags="testing, export",
            description="Publication abstract text.",
        )
        PublicationMetadata.objects.create(
            material=self.pub_mat,
            authors="Zhang San, Li Si",
            publication_year=2025,
            publication_month=6,
            journal=self.journal,
            journal_name=self.journal.name,
            volume="12",
            issue="3",
            pages="101-115",
            doi="10.1109/TEST.2025.001",
            entry_type="article",
            citation_key="zhang2025testing",
        )
        self.other_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="+SUM(1,1) Lab Note",
            filename="note.txt",
            content=b"Lab note content",
            record_type=Material.RecordType.MATERIAL,
        )
        # Private material in group B that manager must NOT see in collection/search/compile exports
        self.secret_mat, _ = self._create_material_with_file(
            user=self.outsider,
            group=self.group_b,
            folder=self.folder_b,
            title="Top Secret Beta Paper",
            filename="secret.pdf",
            content=_make_blank_pdf_bytes(1),
            record_type=Material.RecordType.PUBLICATION,
        )
        PublicationMetadata.objects.create(material=self.secret_mat, authors="Secret Author", publication_year=2025)

    def tearDown(self):
        self._override.disable()
        self._tmpdir.cleanup()

    def test_citation_formats_formula_injection_and_search_exports(self):
        ris_txt = exports_service.format_citation_ris(self.pub_mat)
        self.assertIn("TY  - JOUR", ris_txt)
        self.assertIn("SN  - 1234-5678", ris_txt)
        self.assertIn("SP  - 101", ris_txt)
        self.assertIn("EP  - 115", ris_txt)

        csl = exports_service.format_citation_csljson(self.pub_mat)
        self.assertEqual(csl["ISSN"], "1234-5678")
        self.assertEqual(csl["DOI"], "10.1109/TEST.2025.001")

        ieee_txt = exports_service.format_citation_ieee(self.pub_mat, index=1)
        self.assertTrue(ieee_txt.startswith("[1] "))
        self.assertIn("10.1109/TEST.2025.001", ieee_txt)

        # Publication CSV & XLSX formula-injection sanitization
        csv_resp = exports_service.export_response([self.pub_mat], "csv", user=self.manager)
        self.assertIn("'=CMD('calc')", csv_resp.content.decode("utf-8"))

        # Global search export across record types (CSV + XLSX) with ACL scoping
        self.client.force_login(self.manager)
        sr_csv = self.client.get(reverse("export_search") + "?format=csv")
        self.assertEqual(sr_csv.status_code, 200)
        decoded_csv = sr_csv.content.decode("utf-8-sig")
        self.assertIn("'=CMD('calc')", decoded_csv)
        self.assertIn("'+SUM(1,1)", decoded_csv)
        self.assertNotIn("Top Secret Beta Paper", decoded_csv)

        api_xlsx = self.client.get(
            reverse("agent_api:materials_export") + "?format=xlsx",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertEqual(api_xlsx.status_code, 200)
        wb = load_workbook(io.BytesIO(api_xlsx.content))
        ws = wb.active
        titles = [row[1] for row in ws.iter_rows(min_row=2, values_only=True)]
        self.assertTrue(any(str(t).startswith("'=CMD") for t in titles))
        self.assertNotIn("Top Secret Beta Paper", titles)

    def test_collection_zip_export_acl_and_audit(self):
        col = MaterialCollection.objects.create(name="Mixed Col", created_by=self.manager)
        col.groups.add(self.group_a)
        CollectionItem.objects.create(collection=col, material=self.pub_mat, position=1, curator_note="Key paper")
        # Even if a cross-group material were linked, ACL filtering excludes it
        CollectionItem.objects.create(collection=col, material=self.secret_mat, position=2)

        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse("collection_export", args=[col.pk])).status_code, 404)

        self.client.force_login(self.manager)
        zip_resp = self.client.get(reverse("collection_export", args=[col.pk]))
        self.assertEqual(zip_resp.status_code, 200)
        payload = b"".join(zip_resp.streaming_content)
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            names = set(zf.namelist())
            self.assertTrue({"INDEX.md", "MANIFEST.json", "references.bib"}.issubset(names))
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertEqual(manifest["material_count"], 1)
            self.assertEqual(manifest["materials"][0]["curator_note"], "Key paper")
        self.assertTrue(AuditLog.objects.filter(action="collection.export", object_id=str(col.pk)).exists())

        api_zip = self.client.get(
            reverse("agent_api:collection_export", args=[col.pk]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertEqual(api_zip.status_code, 200)

    def test_bulk_metadata_dry_run_confirm_conflict_and_acl(self):
        # Member (non-manager) gets 404 on web & 403 on API
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse("manage_bulk_metadata")).status_code, 404)
        _, mem_raw = PersonalAccessToken.create_token(
            user=self.member,
            name="mem-tok",
            scopes=["write"],
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:materials_bulk_metadata"),
                data=json.dumps({"dry_run": True, "rows": [{"material_id": self.other_mat.pk, "title": "X"}]}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {mem_raw}",
            ).status_code,
            403,
        )

        # Manager dry_run + confirm via Web CSV upload
        self.client.force_login(self.manager)
        csv_buf = io.StringIO(newline="")
        writer = csv.writer(csv_buf)
        writer.writerow(["material_id", "title", "tags"])
        writer.writerow([self.other_mat.pk, "Bulk Updated Note", "bulk-tag"])
        csv_file = SimpleUploadedFile("bulk.csv", csv_buf.getvalue().encode("utf-8"), content_type="text/csv")

        dry_web = self.client.post(reverse("manage_bulk_metadata"), {"action": "preview", "metadata_file": csv_file})
        self.assertEqual(dry_web.status_code, 200)
        self.other_mat.refresh_from_db()
        self.assertNotEqual(self.other_mat.title, "Bulk Updated Note")

        payload_json = dry_web.context["preview_payload_json"]
        apply_web = self.client.post(
            reverse("manage_bulk_metadata"),
            {"action": "confirm", "payload_json": payload_json},
        )
        self.assertEqual(apply_web.status_code, 200)
        self.other_mat.refresh_from_db()
        self.assertEqual(self.other_mat.title, "Bulk Updated Note")
        self.assertTrue(
            AuditLog.objects.filter(action="material.bulk_metadata.update", object_id=str(self.other_mat.pk)).exists()
        )

        # API conflict handling with stale expected_updated_at
        conflict_api = self.client.post(
            reverse("agent_api:materials_bulk_metadata"),
            data=json.dumps(
                {
                    "dry_run": False,
                    "rows": [
                        {
                            "material_id": self.other_mat.pk,
                            "expected_updated_at": "1999-01-01T00:00:00Z",
                            "title": "Should Conflict",
                        }
                    ],
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
        )
        self.assertEqual(conflict_api.status_code, 409)
        self.assertEqual(conflict_api.json()["error"]["details"]["conflict_count"], 1)

    def test_journal_metrics_compilation_zip_openapi_and_installer_check(self):
        # Seed accessible negative-sample publication in group_a (3区, CCF C, 2022)
        neg_journal = Journal.objects.create(
            name="Negative Control Journal",
            abbreviation="Neg. J.",
            cas_partition="3区",
            ccf_rank="C",
            impact_factor="2.10",
            issn="9999-0000",
        )
        neg_pub_mat, _ = self._create_material_with_file(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Negative Sample Partition Three Paper",
            filename="neg_paper.pdf",
            content=_make_blank_pdf_bytes(1),
            record_type=Material.RecordType.PUBLICATION,
            tags="negative-sample",
        )
        PublicationMetadata.objects.create(
            material=neg_pub_mat,
            authors="Wang Wu",
            publication_year=2022,
            journal=neg_journal,
            journal_name=neg_journal.name,
            doi="10.1109/NEG.2022.999",
            entry_type="article",
            citation_key="wang2022negative",
        )

        def _assert_filtered_bundle(zip_bytes: bytes):
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                names = set(zf.namelist())
                self.assertTrue({"summary.xlsx", "REPORT.md", "references.bib"}.issubset(names))
                report_md = zf.read("REPORT.md").decode("utf-8")
                self.assertIn("Evil Formula Title", report_md)
                self.assertIn("中科院 1区", report_md)
                self.assertIn("CCF A", report_md)
                self.assertNotIn("Negative Sample Partition Three Paper", report_md)
                self.assertNotIn("Top Secret Beta Paper", report_md)

                wb = load_workbook(io.BytesIO(zf.read("summary.xlsx")))
                self.assertEqual(wb.sheetnames, ["成果明细", "统计汇总"])
                detail_titles = [row[0] for row in wb["成果明细"].iter_rows(min_row=2, values_only=True)]
                self.assertTrue(any("Evil Formula Title" in str(t) for t in detail_titles))
                self.assertFalse(any("Negative Sample Partition Three Paper" in str(t) for t in detail_titles))
                self.assertFalse(any("Top Secret Beta Paper" in str(t) for t in detail_titles))

                bib_text = zf.read("references.bib").decode("utf-8")
                self.assertIn("zhang2025testing", bib_text)
                self.assertNotIn("wang2022negative", bib_text)

        # Annual / Grant compilation ZIP via web & API across cas_partition, ccf_rank, year_from..year_to
        self.client.force_login(self.manager)
        for query in ("?cas_partition=1%E5%8C%BA", "?cas_partition=Q1", "?ccf_rank=A", "?year_from=2024&year_to=2025"):
            cfg_resp = self.client.get(reverse("publications_compile") + query)
            self.assertEqual(cfg_resp.status_code, 200, query)
            comp_resp = self.client.get(reverse("publications_compile") + query + "&download=1")
            self.assertEqual(comp_resp.status_code, 200, query)
            _assert_filtered_bundle(b"".join(comp_resp.streaming_content))

        for query in ("?cas_partition=1%E5%8C%BA", "?ccf_rank=A", "?year_from=2024&year_to=2025"):
            api_comp = self.client.get(
                reverse("agent_api:publications_compile") + query,
                HTTP_AUTHORIZATION=f"Bearer {self.mgr_raw_token}",
            )
            self.assertEqual(api_comp.status_code, 200, query)
            _assert_filtered_bundle(b"".join(api_comp.streaming_content))

        # OpenAPI includes C2 endpoints & Journal fields
        schema = build_openapi_schema()
        paths = schema.get("paths", {})
        for expected_path in (
            "/api/v1/materials/export/",
            "/api/v1/materials/bulk-metadata/",
            "/api/v1/materials/{material_id}/adopt-metadata/",
            "/api/v1/materials/{material_id}/convert-to-zip/",
            "/api/v1/collections/{collection_id}/export/",
            "/api/v1/publications/compile/",
        ):
            self.assertIn(expected_path, paths)

        # Skill installer install -> --check passes in isolated temp home
        with tempfile.TemporaryDirectory() as home_tmp:
            prev_home = os.environ.get("HOME")
            try:
                os.environ["HOME"] = home_tmp
                rc_install = skill_installer.main(["--home", home_tmp, "--agents", "claude", "--json"])
                self.assertEqual(rc_install, 0)
                rc_check = skill_installer.main(["--home", home_tmp, "--agents", "claude", "--check", "--json"])
                self.assertEqual(rc_check, 0)
            finally:
                if prev_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = prev_home


class C2CoverageExpansionTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("c2cov_admin", "c2cov@example.com", "StrongPass!234")
        self.group = ArchiveGroup.objects.create(name="C2 Cov Group", is_public=False)
        self.group.managers.add(self.admin)
        GroupMembership.objects.get_or_create(
            user=self.admin, group=self.group, defaults={"role": GroupMembership.Role.MANAGER}
        )
        self.folder = Folder.objects.create(name="C2CovFolder", group=self.group, created_by=self.admin)

    def test_ocr_service_backends_http_rapidocr_tesseract_and_image_prep(self):
        from django.core.management.base import CommandError

        # combine_ocr_pages truncation & multi-page PAGE_BREAK_SEPARATOR
        self.assertEqual(ocr_service.combine_ocr_pages([]), "")
        self.assertEqual(ocr_service.combine_ocr_pages([(1, "   "), (2, "")]), "")
        joined = ocr_service.combine_ocr_pages([(1, "Page 1"), (2, "Page 2")], max_chars=20)
        self.assertIn("Page 1", joined)
        self.assertIn("Page 2", joined)
        truncated = ocr_service.combine_ocr_pages([(1, "A" * 50), (2, "B" * 50)], max_chars=12)
        self.assertEqual(len(truncated), 12)

        # _parse_http_ocr_payload variations
        self.assertIsNone(ocr_service._parse_http_ocr_payload(["not-a-dict"]))
        self.assertEqual(
            ocr_service._parse_http_ocr_payload({"pages": [{"page": "2", "markdown": "p2"}, "plain_p"]}),
            [(2, "p2"), (2, "plain_p")],
        )
        self.assertEqual(ocr_service._parse_http_ocr_payload({"text": "single"}), [(1, "single")])
        self.assertIsNone(ocr_service._parse_http_ocr_payload({}))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            img_png = tmp_path / "sample.png"
            Image.new("RGB", (40, 20), color=(255, 255, 255)).save(img_png, format="PNG")

            # _run_http_ocr invalid scheme, 500, exception, valid
            self.assertIsNone(
                ocr_service._run_http_ocr(img_png, extension=".png", url="ftp://bad", token="", timeout=5)
            )
            bad_resp = mock.MagicMock(status_code=503)
            with mock.patch("library.services.ocr.requests.post", return_value=bad_resp):
                self.assertIsNone(
                    ocr_service._run_http_ocr(
                        img_png, extension=".png", url="http://ocr.local/v1", token="tok", timeout=5
                    )
                )
            with mock.patch("library.services.ocr.requests.post", side_effect=OSError("net")):
                self.assertIsNone(
                    ocr_service._run_http_ocr(img_png, extension=".png", url="http://ocr.local/v1", token="", timeout=5)
                )
            ok_resp = mock.MagicMock(status_code=200)
            ok_resp.json.return_value = {"pages": [{"page": 1, "text": "Scanned Text"}]}
            with mock.patch("library.services.ocr.requests.post", return_value=ok_resp):
                self.assertEqual(
                    ocr_service._run_http_ocr(
                        img_png, extension=".png", url="https://ocr.local/v1", token="", timeout=5
                    ),
                    [(1, "Scanned Text")],
                )

            # _run_rapidocr_images
            fake_engine = mock.MagicMock(return_value=([[[[0, 0]], "Line 1", 0.99]], None))
            with mock.patch("library.services.ocr._get_rapidocr_engine", return_value=fake_engine):
                self.assertEqual(ocr_service._run_rapidocr_images([(1, img_png)]), [(1, "Line 1")])
            with mock.patch(
                "library.services.ocr._get_rapidocr_engine",
                return_value=mock.MagicMock(side_effect=RuntimeError("boom")),
            ):
                self.assertIsNone(ocr_service._run_rapidocr_images([(1, img_png)]))

            # _run_tesseract_images fallback from chi_sim+eng to eng & error
            with (
                mock.patch("library.services.ocr.shutil.which", return_value="/usr/bin/tesseract"),
                mock.patch(
                    "library.services.ocr.subprocess.run",
                    side_effect=[
                        mock.MagicMock(returncode=1, stdout=""),
                        mock.MagicMock(returncode=0, stdout="Eng Text"),
                    ],
                ),
            ):
                self.assertEqual(ocr_service._run_tesseract_images([(1, img_png)], timeout=10), [(1, "Eng Text")])

            # _render_pdf_pages
            rendered_png = tmp_path / "page-01.png"
            rendered_png.write_bytes(img_png.read_bytes())
            with (
                mock.patch("library.services.ocr.shutil.which", return_value="/usr/bin/pdftoppm"),
                mock.patch("library.services.ocr.subprocess.run", return_value=mock.MagicMock(returncode=0)),
            ):
                pages_out = ocr_service._render_pdf_pages(tmp_path / "in.pdf", tmp_path, max_pages=5, timeout=10)
            self.assertEqual(pages_out, [(1, rendered_png)])

            # Multi-page TIFF image prep
            tif_path = tmp_path / "multi.tiff"
            im1 = Image.new("RGB", (20, 20), color=(255, 0, 0))
            im2 = Image.new("RGB", (20, 20), color=(0, 255, 0))
            im1.save(tif_path, format="TIFF", save_all=True, append_images=[im2])
            tif_pages = ocr_service._prepare_image_pages(tif_path, ".tiff", tmp_path / "out_tif", max_pages=5)
            if not (tmp_path / "out_tif").exists():
                (tmp_path / "out_tif").mkdir(exist_ok=True)
            tif_pages = ocr_service._prepare_image_pages(tif_path, ".tiff", tmp_path / "out_tif", max_pages=5)
            self.assertEqual(len(tif_pages), 2)

        # ocr_backfill command options & sync/enqueue modes
        with self.assertRaises(CommandError):
            call_command("ocr_backfill", "--limit", "0")
        with self.assertRaises(CommandError):
            call_command("ocr_backfill", "--min-chars-per-page", "0")

        mat = Material.objects.create(title="OCR Scan", uploaded_by=self.admin, folder=self.folder)
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name="scan.pdf",
            extension=".pdf",
            extracted_text="",
            file_size=100,
            sha256="a" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])

        out = io.StringIO()
        with override_settings(OCR_ENABLED=False):
            call_command("ocr_backfill", stdout=out)
        self.assertIn("OCR_ENABLED is False", out.getvalue())

        out_enq = io.StringIO()
        with mock.patch("django_rq.enqueue") as mock_enq:
            call_command("ocr_backfill", "--enqueue", "--limit", "1", stdout=out_enq)
        mock_enq.assert_called_once()
        self.assertIn("enqueued: 1", out_enq.getvalue())

        out_sync = io.StringIO()
        with mock.patch(
            "library.management.commands.ocr_backfill.process_version",
            return_value=MaterialVersion.Status.READY,
        ):
            call_command("ocr_backfill", "--limit", "1", stdout=out_sync)
        self.assertIn("processed: 1", out_sync.getvalue())

    def test_archive_service_path_validation_tar_bz2_and_7z_slt_parsing(self):
        # detect_archive_format & validate_archive_member_path error branches
        self.assertEqual(archive_service.detect_archive_format("a.tbz2", ".tbz2"), "tar.bz2")
        self.assertEqual(archive_service.detect_archive_format("a.txz", ".txz"), "tar.xz")
        self.assertEqual(archive_service.detect_archive_format("a.tar", ".tar"), "tar")
        self.assertIsNone(archive_service.detect_archive_format("a.txt", ".txt"))

        for bad_path in ("", "a\x00b", "a\\b", "/etc/passwd", "C:/win", "../etc/passwd", "./", "a" * 256):
            with self.assertRaises(ValueError):
                archive_service.validate_archive_member_path(bad_path)
        self.assertEqual(
            archive_service.validate_archive_member_path("dir/sub/", allow_dir=True),
            ("dir/sub/", ("dir", "sub"), ""),
        )

        # _inspect_tar_archive with .tar.bz2 + symlink + oversize entry
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:bz2") as tf:
            info_reg = tarfile.TarInfo("notes/ok.txt")
            data_reg = b"hello bz2"
            info_reg.size = len(data_reg)
            tf.addfile(info_reg, io.BytesIO(data_reg))

            info_sym = tarfile.TarInfo("bad/link")
            info_sym.type = tarfile.SYMTYPE
            info_sym.linkname = "/etc/passwd"
            tf.addfile(info_sym)

            info_big = tarfile.TarInfo("bad/huge.bin")
            info_big.size = 200 * 1024 * 1024  # header-only size > MAX_UPLOAD_SIZE? Check with small fileobj
            # TarInfo size must match stream only when addfile reads; inspect only reads metadata unless data follows.
        field_mock = SimpleUploadedFile("bundle.tar.bz2", buf.getvalue(), content_type="application/x-bzip2")
        res_tar = archive_service._inspect_tar_archive(field_mock, "tar.bz2", 100)
        self.assertEqual(res_tar["archive_format"], "tar.bz2")
        paths = {e["path"]: e for e in res_tar["entries"]}
        self.assertTrue(paths["notes/ok.txt"]["is_safe"])
        self.assertFalse(paths["bad/link"]["is_safe"])
        self.assertEqual(paths["bad/link"]["unsafe_reason"], "symlink")

        # _parse_7z_slt_output + _inspect_7z_cli with mocked 7z output
        slt_text = (
            "Path = docs\n"
            "Folder = +\n"
            "Size = 0\n\n"
            "Path = docs/readme.md\n"
            "Size = 128\n"
            "Packed Size = 64\n"
            "Attributes = A\n\n"
            "Path = docs/evil_sym\n"
            "Size = 10\n"
            "Packed Size = 10\n"
            "Symbolic Link = /etc/shadow\n\n"
            "Path = docs/secret.zip\n"
            "Size = 50\n"
            "Packed Size = 50\n"
            "Encrypted = +\n\n"
        )
        parsed_records = archive_service._parse_7z_slt_output(slt_text)
        self.assertEqual(len(parsed_records), 4)
        with tempfile.NamedTemporaryFile(suffix=".7z") as tmp_7z:
            tmp_7z.write(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 16)
            tmp_7z.flush()
            with (
                mock.patch("library.services.archives.shutil.which", return_value="/usr/bin/7z"),
                mock.patch(
                    "library.services.archives.subprocess.run",
                    return_value=mock.MagicMock(returncode=0, stdout=slt_text),
                ),
            ):
                res_7z = archive_service._inspect_7z_cli(Path(tmp_7z.name), "7z", 100)
        self.assertEqual(res_7z["dir_count"], 1)
        by_p = {e["path"]: e for e in res_7z["entries"]}
        self.assertTrue(by_p["docs/readme.md"]["is_safe"])
        self.assertEqual(by_p["docs/evil_sym"]["unsafe_reason"], "symlink")
        self.assertEqual(by_p["docs/secret.zip"]["unsafe_reason"], "encrypted")

    def test_web_adopt_metadata_across_thesis_project_and_dataset_records(self):
        self.client.force_login(self.admin)
        for rec_type in (
            Material.RecordType.THESIS,
            Material.RecordType.PROJECT,
            Material.RecordType.MATERIAL,
        ):
            m = Material.objects.create(
                title="draft.pdf",
                uploaded_by=self.admin,
                folder=self.folder,
                record_type=rec_type,
            )
            m.groups.add(self.group)
            v = MaterialVersion.objects.create(
                material=m,
                version_number=1,
                original_name="draft.pdf",
                extension=".pdf",
                file_size=50,
                sha256=f"{rec_type[0]}" * 64,
                status=MaterialVersion.Status.READY,
                suggested_metadata={
                    "title": f"Adopted {rec_type}",
                    "description": "Auto desc",
                    "keywords": "tag1, tag2",
                    "document_date": "2026-04-01",
                    "author": "Linus Torvalds",
                    "doi": "10.1000/adopt",
                    "arxiv_id": "2604.00001",
                    "year": "2026",
                },
                created_by=self.admin,
            )
            m.current_version = v
            m.save(update_fields=["current_version"])
            r = self.client.post(
                reverse("material_adopt_metadata", args=[m.pk]),
                {
                    "mode": "selected",
                    "fields": [
                        "title",
                        "description",
                        "keywords",
                        "document_date",
                        "author",
                        "doi",
                        "arxiv_id",
                        "year",
                    ],
                    "overwrite": "1",
                },
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["ok"])
            m.refresh_from_db()
            self.assertEqual(m.title, f"Adopted {rec_type}")

    def test_archive_convert_to_zip_bytes_and_rar_inspection_branches(self):
        # Real .tar.gz -> zip conversion using stored MaterialVersion FieldFile
        tgz_buf = io.BytesIO()
        with tarfile.open(fileobj=tgz_buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("dir/data.txt")
            body = b"converted tar gz content"
            ti.size = len(body)
            tf.addfile(ti, io.BytesIO(body))
        tgz_mat = Material.objects.create(title="Tgz Conv", uploaded_by=self.admin, folder=self.folder)
        tgz_mat.groups.add(self.group)
        tgz_ver = MaterialVersion.objects.create(
            material=tgz_mat,
            version_number=1,
            original_file=SimpleUploadedFile("sample.tar.gz", tgz_buf.getvalue(), content_type="application/gzip"),
            original_name="sample.tar.gz",
            extension=".tar.gz",
            file_size=len(tgz_buf.getvalue()),
            sha256="c" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        out_name, zip_bytes = archive_service.convert_archive_to_zip_bytes(
            tgz_ver.original_file, filename="sample.tar.gz", extension=".tar.gz"
        )
        self.assertTrue(out_name.endswith(".zip"))
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            self.assertEqual(zf.read("dir/data.txt"), body)

        # Mocked RAR inspection via 7z CLI
        rar_slt = "Path = rardir/paper.pdf\nSize = 256\nPacked Size = 128\nAttributes = A\n\n"
        with tempfile.NamedTemporaryFile(suffix=".rar") as tmp_rar:
            tmp_rar.write(b"Rar!\x1a\x07\x01\x00" + b"\x00" * 16)
            tmp_rar.flush()
            with (
                mock.patch(
                    "library.services.archives.shutil.which", side_effect=lambda c: "/usr/bin/7z" if c == "7z" else None
                ),
                mock.patch(
                    "library.services.archives.subprocess.run",
                    return_value=mock.MagicMock(returncode=0, stdout=rar_slt),
                ),
            ):
                rar_meta = archive_service._inspect_rar_cli(Path(tmp_rar.name), 50)
        self.assertEqual(rar_meta["archive_format"], "rar")
        self.assertEqual(rar_meta["total_files"], 1)

    def test_bulk_metadata_parse_and_cell_value_edge_cases(self):
        import datetime

        self.assertEqual(exports_service._cell_to_str(None), "")
        self.assertEqual(exports_service._cell_to_str(True), "1")
        self.assertEqual(exports_service._cell_to_str(False), "0")
        self.assertEqual(exports_service._cell_to_str(42), "42")
        self.assertEqual(exports_service._cell_to_str(3.0), "3")
        self.assertEqual(exports_service._cell_to_str(3.25), "3.25")
        self.assertEqual(exports_service._cell_to_str(datetime.date(2026, 4, 5)), "2026-04-05")

        self.assertEqual(
            exports_service._parse_choice_value("in_review", Material.LifecycleStatus.choices), "in_review"
        )
        self.assertIsNone(exports_service._parse_choice_value("", Material.LifecycleStatus.choices))

        for bad_f in (
            None,
            SimpleUploadedFile("bad.txt", b"x", content_type="text/plain"),
            SimpleUploadedFile("corrupt.xlsx", b"not-zip", content_type="application/octet-stream"),
            SimpleUploadedFile("empty.csv", b"\n\n", content_type="text/csv"),
            SimpleUploadedFile("noid.csv", b"title,tags\nFoo,bar\n", content_type="text/csv"),
            SimpleUploadedFile("toomany.csv", b"material_id,title\n1,a\n2,b\n3,c\n", content_type="text/csv"),
        ):
            with self.assertRaises(ValueError):
                exports_service.parse_bulk_metadata_upload(bad_f, max_rows=2)

        # Valid XLSX upload parsing
        wb = Workbook()
        ws = wb.active
        ws.append(["material_id", "title", "tags"])
        ws.append([1, "Updated XLSX Title", "alpha, beta"])
        xbuf = io.BytesIO()
        wb.save(xbuf)
        headers, rows = exports_service.parse_bulk_metadata_upload(
            SimpleUploadedFile(
                "ok.xlsx",
                xbuf.getvalue(),
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        )
        self.assertEqual(headers, ["material_id", "title", "tags"])
        self.assertEqual(rows[0]["title"], "Updated XLSX Title")

    def test_preview_zip_path_cp437_gbk_and_zip_bomb_guards(self):
        from library.services import preview as preview_service

        # validate_zip_member_path error paths
        for bad_z in ("", "a\x00b", "a\\b", "/etc/passwd", "C:/x", "../x", "dir/", "a" * 256):
            with self.assertRaises(ValueError):
                preview_service.validate_zip_member_path(bad_z)
        self.assertEqual(
            preview_service.validate_zip_member_path("docs/sub/", allow_dir=True),
            ("docs/sub/", ("docs", "sub"), ""),
        )

        # decode_zip_entry_name recovers GBK bytes encoded without UTF-8 flag
        gbk_raw = "测试报告.txt".encode("gb18030")
        info = zipfile.ZipInfo(gbk_raw.decode("cp437"))
        info.flag_bits = 0
        self.assertEqual(preview_service.decode_zip_entry_name(info), "测试报告.txt")

        # _check_zip_bomb_entry oversize & ratio checks
        big_info = zipfile.ZipInfo("huge.bin")
        big_info.file_size = 500_000_000
        big_info.compress_size = 100
        with self.assertRaises(ValueError):
            preview_service._check_zip_bomb_entry(big_info, max_single_size=1024 * 1024, max_ratio=100)

        bomb_info = zipfile.ZipInfo("bomb.bin")
        bomb_info.compress_type = zipfile.ZIP_DEFLATED
        bomb_info.file_size = 100_000
        bomb_info.compress_size = 0
        with self.assertRaises(ValueError):
            preview_service._check_zip_bomb_entry(bomb_info, max_single_size=10 * 1024 * 1024, max_ratio=100)

        ratio_info = zipfile.ZipInfo("ratio.bin")
        ratio_info.compress_type = zipfile.ZIP_DEFLATED
        ratio_info.file_size = 500_000
        ratio_info.compress_size = 100
        with self.assertRaises(ValueError):
            preview_service._check_zip_bomb_entry(ratio_info, max_single_size=10 * 1024 * 1024, max_ratio=100)

    def test_bulk_metadata_preview_and_apply_all_fields_clear_and_errors(self):
        cat = MaterialCategory.objects.create(name="BulkCat", is_active=True)
        jrn = Journal.objects.create(name="BulkJournal", is_active=True)
        pub_m = Material.objects.create(
            title="Orig Pub",
            description="Orig desc",
            tags="oldtag",
            category=cat,
            uploaded_by=self.admin,
            folder=self.folder,
            record_type=Material.RecordType.PUBLICATION,
        )
        pub_m.groups.add(self.group)
        PublicationMetadata.objects.create(
            material=pub_m, authors="Old Auth", author_role=PublicationMetadata.AuthorRole.FIRST
        )

        other_u = User.objects.create_user("bulk_other", "bo@example.com", "StrongPass!234")
        other_g = ArchiveGroup.objects.create(name="BulkOtherGrp", is_public=False)
        other_g.members.add(other_u)
        foreign_m = Material.objects.create(title="Foreign Mat", uploaded_by=other_u)
        foreign_m.groups.add(other_g)

        gen_m = Material.objects.create(
            title="Orig Gen",
            document_date="2025-01-01",
            uploaded_by=self.admin,
            folder=self.folder,
            record_type=Material.RecordType.MATERIAL,
        )
        gen_m.groups.add(self.group)

        rows = [
            # Valid full publication update
            {
                "_row_num": 2,
                "material_id": str(pub_m.pk),
                "title": "Updated Pub",
                "description": "__CLEAR__",
                "category": "__CLEAR__",
                "tags": "newtag, secondtag",
                "lifecycle_status": Material.LifecycleStatus.APPROVED,
                "authors": "New Author",
                "author_role": PublicationMetadata.AuthorRole.CORRESPONDING,
                "corresponding_authors": "New Author",
                "publication_date": "2026-03-15",
                "journal_name": jrn.name,
                "volume": "12",
                "issue": "3",
                "pages": "10-20",
                "doi": "10.1000/bulk",
                "url": "https://example.com/bulk",
            },
            # Clear fields on general material + document_date
            {
                "_row_num": 3,
                "material_id": str(gen_m.pk),
                "document_date": "__CLEAR__",
                "tags": "__CLEAR__",
            },
            # Error row (bad fields on pub)
            {
                "_row_num": 4,
                "material_id": str(pub_m.pk),
                "title": "X" * 260,
                "category": "NonExistentCat",
                "record_type": "invalid_rt",
                "lifecycle_status": "invalid_lc",
                "author_role": "invalid_role",
                "publication_year": "9999",
                "publication_month": "99",
                "publication_date": "bad-date",
            },
            # Validation errors: non-pub with pub fields & invalid document_date
            {
                "_row_num": 5,
                "material_id": str(gen_m.pk),
                "document_date": "bad-date",
                "authors": "Should Fail",
            },
            # Invalid ID, foreign ID, and 409 lock conflict
            {"_row_num": 6, "material_id": "not-int", "title": "Bad"},
            {"_row_num": 7, "material_id": str(foreign_m.pk), "title": "Nope"},
            {
                "_row_num": 8,
                "material_id": str(pub_m.pk),
                "title": "Conflict",
                "expected_updated_at": "1999-01-01T00:00:00+00:00",
            },
        ]
        res_dry = exports_service.preview_and_apply_bulk_metadata(self.admin, rows, dry_run=True)
        self.assertGreaterEqual(res_dry["error_count"], 2)
        self.assertEqual(res_dry["conflict_count"], 1)

        res_acl = exports_service.preview_and_apply_bulk_metadata(
            other_u,
            [rows[0], {"_row_num": 9, "material_id": str(foreign_m.pk), "lifecycle_status": "archived"}],
            dry_run=True,
        )
        self.assertGreaterEqual(res_acl["acl_error_count"], 1)

        res_apply = exports_service.preview_and_apply_bulk_metadata(self.admin, rows[:2], dry_run=False)
        self.assertEqual(res_apply["updated_count"], 2)
        pub_m.refresh_from_db()
        self.assertEqual(pub_m.title, "Updated Pub")
        self.assertIsNone(pub_m.category)
        self.assertEqual(pub_m.publication.doi, "10.1000/bulk")

    def test_web_publications_import_bib_preview_pdf_match_and_confirm_validation(self):
        self.client.force_login(self.admin)
        imp_url = reverse("publications_import_bib")
        self.assertEqual(self.client.get(imp_url).status_code, 200)

        # Empty bib submission returns validation error
        r_empty = self.client.post(imp_url, {"step": "preview", "bibtex_text": ""})
        self.assertEqual(r_empty.status_code, 200)

        bib_bytes = (
            b"@article{Smith2025,\n"
            b"  title={Matched Bib Paper},\n"
            b"  author={Smith, Alice and Doe, Bob},\n"
            b"  journal={Nature},\n"
            b"  year={2025},\n"
            b"  doi={10.1000/bibmatch},\n"
            b"  abstract={Bib abstract},\n"
            b"  keywords={ai, ml}\n"
            b"}\n"
        )
        pdf_bytes = _make_blank_pdf_bytes(1)
        r_prev = self.client.post(
            imp_url,
            {
                "step": "preview",
                "groups": [str(self.group.pk)],
                "bib_file": SimpleUploadedFile("refs.bib", bib_bytes, content_type="text/plain"),
                "pdf_files": SimpleUploadedFile("10.1000_bibmatch.pdf", pdf_bytes, content_type="application/pdf"),
            },
        )
        self.assertEqual(r_prev.status_code, 200)

        # Confirm with invalid year/month/date/url exercises row_errors rendering
        r_bad_row = self.client.post(
            imp_url,
            {
                "step": "confirm",
                "groups": [str(self.group.pk)],
                "entry_indices": ["0"],
                "selected_entries": ["0"],
                "entry_0_title": "Matched Bib Paper",
                "entry_0_publication_year": "9999",
                "entry_0_publication_month": "99",
                "entry_0_publication_date": "bad-date",
                "entry_0_url": "not a valid url with spaces",
            },
        )
        self.assertEqual(r_bad_row.status_code, 200)

        # Confirm valid creation with bibtex_raw fallback backfill & matched PDF
        r_ok = self.client.post(
            imp_url,
            {
                "step": "confirm",
                "groups": [str(self.group.pk)],
                "folder_id": str(self.folder.pk),
                "entry_indices": ["0"],
                "selected_entries": ["0"],
                "entry_0_title": "Matched Bib Paper",
                "entry_0_authors": "Smith, Alice",
                "entry_0_journal_name": "Nature",
                "entry_0_publication_year": "2025",
                "entry_0_publication_month": "6",
                "entry_0_publication_date": "2025-06-01",
                "entry_0_doi": "10.1000/bibmatch",
                "entry_0_url": "https://doi.org/10.1000/bibmatch",
                "entry_0_bibtex_raw": bib_bytes.decode("utf-8"),
                "pdf_files": SimpleUploadedFile("matched.pdf", pdf_bytes, content_type="application/pdf"),
            },
        )
        self.assertEqual(r_ok.status_code, 302)
        created = Material.objects.get(title="Matched Bib Paper")
        self.assertIn("ai", created.tags)
        self.assertEqual(created.description, "Bib abstract")

    def test_preview_ipynb_outputs_stream_error_images_html_and_raw_cells(self):
        import base64

        from library.services import preview as preview_service

        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")
        jpg_b64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 16).decode("ascii")
        nb_payload = {
            "metadata": {"kernelspec": {"language": "python"}},
            "cells": [
                {"cell_type": "markdown", "source": ["# Heading"]},
                {
                    "cell_type": "code",
                    "execution_count": 1,
                    "source": ["print('hi')\n"],
                    "outputs": [
                        {"output_type": "stream", "text": ["hello\n", "world\n"]},
                        {
                            "output_type": "error",
                            "ename": "ValueError",
                            "evalue": "bad",
                            "traceback": ["\x1b[31mTraceback line\x1b[0m"],
                        },
                        {"output_type": "display_data", "data": {"image/png": png_b64}},
                        {"output_type": "execute_result", "data": {"image/jpeg": jpg_b64}},
                        {"output_type": "display_data", "data": {"text/html": ["<b>ok</b><script>bad()</script>"]}},
                        {"output_type": "execute_result", "data": {"text/plain": ["42"]}},
                    ],
                },
                {"cell_type": "raw", "source": "raw cell text"},
            ],
        }
        parsed = preview_service.parse_bounded_ipynb(json.dumps(nb_payload))
        self.assertEqual(parsed["cell_count"], 3)
        code_cell = parsed["cells"][1]
        kinds = [o["kind"] for o in code_cell["outputs"]]
        self.assertEqual(kinds, ["text", "error", "image", "image", "html", "text"])
        self.assertNotIn("<script>", code_cell["outputs"][4]["html"])
        self.assertEqual(parsed["cells"][2]["cell_type"], "raw")

    def test_bib_import_overrides_and_api_import_validation_branches(self):
        # extract_extra_bib_tags + validate_bib_entry_overrides branches
        hints = bib_import_service.extract_extra_bib_tags(
            "@article{K, author_role={first}, corresponding_authors={Alice}, shortjournal={Nat. Mach. Intell.}}"
        )
        self.assertEqual(hints["author_role"], "first")
        self.assertEqual(hints["corresponding_authors"], "Alice")
        self.assertEqual(hints["journal_abbreviation"], "Nat. Mach. Intell.")

        ok_dict, err_dict = bib_import_service.validate_bib_entry_overrides(
            {"0": {"author_role": "corresponding", "corresponding_authors": "Bob", "journal_abbreviation": "NMI"}},
            entry_count=2,
        )
        self.assertIsNone(err_dict)
        self.assertEqual(ok_dict[0]["author_role"], "corresponding")

        ok_list, err_list = bib_import_service.validate_bib_entry_overrides(
            [{"author_role": "", "corresponding_authors": None, "journal_abbreviation": None}],
            entry_count=1,
        )
        self.assertIsNone(err_list)
        self.assertEqual(ok_list[0]["author_role"], "")

        for bad_ov in (
            "not-list-or-dict",
            [1],
            [{"unknown": "x"}],
            [{"author_role": "bad_role"}],
            [{"corresponding_authors": 123}],
            [{"corresponding_authors": "x" * 501}],
            [{"journal_abbreviation": 123}],
            [{"journal_abbreviation": "x" * 121}],
            {"notint": {}},
            {"5": {}},
        ):
            _, ov_err = bib_import_service.validate_bib_entry_overrides(bad_ov, entry_count=1)
            self.assertIsNotNone(ov_err)

        # Agent API /api/v1/publications/import-bib/ validation & dry_run
        _, tok = PersonalAccessToken.create_token(user=self.admin, name="BibAPITok", scopes=["read", "write"])
        headers = {"HTTP_AUTHORIZATION": f"Bearer {tok}", "content_type": "application/json"}
        api_url = reverse("agent_api:publications_import_bib")
        bib_txt = "@article{T2026,\n  title={API Bib Paper},\n  author={Turing, A.},\n  year={2026}\n}"

        for bad_body in (
            {"bibtex": bib_txt, "author_role": "bad_role"},
            {"bibtex": bib_txt, "corresponding_authors": 123},
            {"bibtex": bib_txt, "corresponding_authors": "a" * 501},
            {"bibtex": bib_txt, "journal_abbreviation": 123},
            {"bibtex": bib_txt, "journal_abbreviation": "a" * 121},
            {"bibtex": bib_txt, "group_ids": [self.group.pk], "category_id": 999999},
        ):
            self.assertEqual(self.client.post(api_url, data=json.dumps(bad_body), **headers).status_code, 400)

        self.assertEqual(
            self.client.post(api_url, data=json.dumps({"bibtex": bib_txt, "folder_id": 999999}), **headers).status_code,
            404,
        )
        r_dry = self.client.post(
            api_url,
            data=json.dumps(
                {
                    "bibtex": bib_txt,
                    "group_ids": [self.group.pk],
                    "folder_id": self.folder.pk,
                    "dry_run": True,
                    "author_role": PublicationMetadata.AuthorRole.FIRST,
                    "corresponding_authors": "Turing, A.",
                    "journal_abbreviation": "Mind",
                }
            ),
            **headers,
        )
        self.assertEqual(r_dry.status_code, 200)
