"""Opaque-box E2E tests for F5: Material Detail, Preview, Download, Edit, Versioning & Recycle Bin."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import unittest

from django.utils import timezone

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_docx_bytes,
    make_pdf_bytes,
    make_png_bytes,
    make_text_bytes,
    make_zip_bytes,
)

ensure_e2e_django()


class F5MaterialsTests(unittest.TestCase):
    """Category-partition (Tier 1) and boundary/error-path (Tier 2) E2E tests for F5."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.owner = SeedFactory.create_user(
            "f5_owner",
            password=DEFAULT_E2E_PASSWORD,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "f5_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="李",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "F5 测试项目组",
            members=[cls.owner, cls.staff],
            managers=[cls.owner],
            with_default_folder=True,
            created_by=cls.owner,
        )
        cls.second_group = SeedFactory.create_group(
            "F5 协作组",
            members=[cls.owner, cls.staff],
            managers=[cls.owner],
            with_default_folder=True,
            created_by=cls.owner,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "实验文档", created_by=cls.owner)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1: Category-Partition Tests (>= 5)
    # ------------------------------------------------------------------

    def test_tier1_preview_pdf_png_and_docx_libreoffice(self) -> None:
        from library.models import Material

        pdf_bytes = make_pdf_bytes("F5 Preview PDF Payload")
        png_bytes = make_png_bytes(16, 16, (10, 120, 200, 255))
        docx_bytes = make_docx_bytes(("F5 LibreOffice DOCX Preview",))

        client = self.server.make_client()
        try:
            client.login(self.owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.upload_files(
                files=[
                    ("f5_sample.pdf", pdf_bytes, "application/pdf"),
                    ("f5_sample.png", png_bytes, "image/png"),
                    (
                        "f5_sample.docx",
                        docx_bytes,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ),
                ],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "folder": str(self.folder.pk),
                },
            )
            self.assertEqual(resp.status_code, 200)

            pdf_mat = Material.objects.get(title="f5_sample", current_version__extension=".pdf")
            png_mat = Material.objects.get(title="f5_sample", current_version__extension=".png")
            docx_mat = Material.objects.get(title="f5_sample", current_version__extension=".docx")

            self.assertTrue(
                docx_mat.current_version.preview_file,
                "Expected LibreOffice to generate preview_file for uploaded .docx",
            )

            cases = [
                (pdf_mat, "application/pdf", "<iframe", pdf_bytes),
                (png_mat, "image/png", "<img", png_bytes),
                (docx_mat, "application/pdf", "<iframe", None),
            ]
            for mat, expected_ctype, expected_tag, exact_bytes in cases:
                detail = client.get(f"/materials/{mat.pk}/")
                self.assertEqual(detail.status_code, 200)
                self.assertIn("在线预览", detail.text)
                self.assertIn(f"/materials/{mat.pk}/preview/", detail.text)

                preview_page = client.get(f"/materials/{mat.pk}/preview/")
                self.assertEqual(preview_page.status_code, 200)
                self.assertIn("no-store", preview_page.headers.get("Cache-Control", "").lower())
                self.assertIn(expected_tag, preview_page.text)
                self.assertIn(f"/materials/{mat.pk}/preview/content/", preview_page.text)

                content_resp = client.get(f"/materials/{mat.pk}/preview/content/")
                self.assertEqual(content_resp.status_code, 200)
                self.assertEqual(content_resp.headers.get("Content-Type"), expected_ctype)
                self.assertTrue(content_resp.headers.get("Content-Disposition", "").startswith("inline"))
                self.assertEqual(content_resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
                self.assertEqual(content_resp.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(content_resp.headers.get("Cache-Control"), "private, no-store")
                self.assertIn(
                    "frame-ancestors 'self'",
                    content_resp.headers.get("Content-Security-Policy", ""),
                )
                if exact_bytes is not None:
                    self.assertEqual(content_resp.content, exact_bytes)
                else:
                    self.assertTrue(content_resp.content.startswith(b"%PDF-"))
        finally:
            client.close()

    def test_tier1_download_current_and_historical_versions(self) -> None:
        from library.models import AuditLog

        v1_bytes = make_pdf_bytes("Version 1 Content")
        v2_bytes = make_pdf_bytes("Version 2 Content")
        mat, v1 = SeedFactory.create_material_with_version(
            title="F5 Multi-Version Download",
            uploaded_by=self.owner,
            groups=[self.group],
            folder=self.folder,
            file_name="report_v1.pdf",
            file_bytes=v1_bytes,
        )

        client = self.server.make_client()
        try:
            client.login(self.owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            replace_resp = client.post_multipart(
                f"/materials/{mat.pk}/replace/",
                files={"file": ("report_v2.pdf", v2_bytes, "application/pdf")},
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(replace_resp.status_code, 302)
            mat.refresh_from_db()
            self.assertEqual(mat.current_version.version_number, 2)

            dl_curr = client.get(f"/materials/{mat.pk}/download/")
            self.assertEqual(dl_curr.status_code, 200)
            self.assertEqual(dl_curr.content, v2_bytes)
            self.assertTrue(dl_curr.headers.get("Content-Disposition", "").startswith("attachment"))
            self.assertEqual(dl_curr.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(dl_curr.headers.get("Cache-Control"), "private, no-store")

            dl_v1 = client.get(f"/materials/{mat.pk}/versions/{v1.pk}/download/")
            self.assertEqual(dl_v1.status_code, 200)
            self.assertEqual(dl_v1.content, v1_bytes)
            self.assertTrue(dl_v1.headers.get("Content-Disposition", "").startswith("attachment"))
            self.assertEqual(dl_v1.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(dl_v1.headers.get("Cache-Control"), "private, no-store")

            logs = list(
                AuditLog.objects.filter(action="material.download", object_id=str(mat.pk))
                .order_by("id")
                .values_list("details", flat=True)
            )
            self.assertEqual(logs, [{"version": 2}, {"version": 1}])
        finally:
            client.close()

    def test_tier1_edit_metadata_and_toggle_record_type(self) -> None:
        from library.models import Material, PublicationMetadata

        cat = SeedFactory.create_category("F5 实验报告")
        journal = SeedFactory.create_journal("F5 Journal of Testing", abbreviation="F5JT")
        mat, _ = SeedFactory.create_material_with_version(
            title="F5 Toggle Title",
            uploaded_by=self.owner,
            groups=[self.group],
            folder=self.folder,
            file_name="toggle.txt",
            file_bytes=make_text_bytes("toggle body"),
            record_type="material",
            document_date=date(2025, 2, 10),
        )

        client = self.server.make_client()
        try:
            client.login(self.owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            # Toggle material -> publication
            to_pub = client.post(
                f"/materials/{mat.pk}/edit/",
                data={
                    "record_type": "publication",
                    "title": "F5 Published Title",
                    "description": "Updated description",
                    "category": str(cat.pk),
                    "tags": "alpha, beta",
                    "document_date": "2025-02-10",
                    "groups": [str(self.group.pk)],
                    "authors": "Zhang, Ming; Li, Hua",
                    "publication_year": "2024",
                    "publication_month": "11",
                    "journal": str(journal.pk),
                    "journal_name": journal.name,
                    "volume": "8",
                    "issue": "2",
                    "pages": "100-112",
                    "doi": "10.1000/f5.2024",
                    "url": "https://example.org/f5",
                },
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/edit/",
            )
            self.assertEqual(to_pub.status_code, 302)
            mat.refresh_from_db()
            self.assertEqual(mat.record_type, Material.RecordType.PUBLICATION)
            self.assertEqual(mat.title, "F5 Published Title")
            self.assertIsNone(mat.document_date)
            self.assertEqual(mat.category_id, cat.pk)
            pub = PublicationMetadata.objects.get(material=mat)
            self.assertEqual(pub.authors, "Zhang, Ming; Li, Hua")
            self.assertEqual(pub.doi, "10.1000/f5.2024")
            self.assertEqual(pub.journal_id, journal.pk)

            # Toggle publication -> material: PublicationMetadata MUST be preserved
            to_mat = client.post(
                f"/materials/{mat.pk}/edit/",
                data={
                    "record_type": "material",
                    "title": "F5 Reverted Material",
                    "description": "Back to general",
                    "category": str(cat.pk),
                    "tags": "gamma",
                    "document_date": "2025-03-20",
                    "groups": [str(self.group.pk)],
                },
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/edit/",
            )
            self.assertEqual(to_mat.status_code, 302)
            mat.refresh_from_db()
            self.assertEqual(mat.record_type, Material.RecordType.MATERIAL)
            self.assertEqual(mat.document_date, date(2025, 3, 20))
            pub.refresh_from_db()
            self.assertEqual(pub.doi, "10.1000/f5.2024")
            self.assertEqual(pub.authors, "Zhang, Ming; Li, Hua")

            # Toggle back to publication and verify document_date clears again
            to_pub_again = client.post(
                f"/materials/{mat.pk}/edit/",
                data={
                    "record_type": "publication",
                    "title": "F5 Re-Published",
                    "description": "Still has pub metadata",
                    "category": str(cat.pk),
                    "tags": "gamma",
                    "document_date": "2025-03-20",
                    "groups": [str(self.group.pk)],
                    "authors": pub.authors,
                    "publication_year": str(pub.publication_year),
                    "journal": str(journal.pk),
                    "journal_name": journal.name,
                    "doi": pub.doi,
                },
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/edit/",
            )
            self.assertEqual(to_pub_again.status_code, 302)
            mat.refresh_from_db()
            self.assertEqual(mat.record_type, Material.RecordType.PUBLICATION)
            self.assertIsNone(mat.document_date)
        finally:
            client.close()

    def test_tier1_replace_file_and_restore_historical_version(self) -> None:
        from library.models import AuditLog

        v1_bytes = make_text_bytes("version-one-body")
        v2_bytes = make_text_bytes("version-two-body")
        mat, v1 = SeedFactory.create_material_with_version(
            title="F5 Version Rollback",
            uploaded_by=self.owner,
            groups=[self.group],
            folder=self.folder,
            file_name="notes_v1.txt",
            file_bytes=v1_bytes,
        )

        client = self.server.make_client()
        try:
            client.login(self.owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            rep = client.post_multipart(
                f"/materials/{mat.pk}/replace/",
                files={"file": ("notes_v2.txt", v2_bytes, "text/plain")},
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(rep.status_code, 302)
            mat.refresh_from_db()
            self.assertEqual(mat.current_version.version_number, 2)

            confirm_get = client.get(f"/materials/{mat.pk}/versions/{v1.pk}/restore/")
            self.assertEqual(confirm_get.status_code, 200)
            self.assertIn("v1", confirm_get.text)

            restore_post = client.post(
                f"/materials/{mat.pk}/versions/{v1.pk}/restore/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/versions/{v1.pk}/restore/",
            )
            self.assertEqual(restore_post.status_code, 302)

            mat.refresh_from_db()
            self.assertEqual(mat.versions.count(), 3)
            self.assertEqual(mat.current_version.version_number, 3)
            self.assertEqual(mat.current_version.original_name, "notes_v1.txt")

            dl_v3 = client.get(f"/materials/{mat.pk}/download/")
            self.assertEqual(dl_v3.status_code, 200)
            self.assertEqual(dl_v3.content, v1_bytes)
            dl_v2 = client.get(f"/materials/{mat.pk}/versions/{mat.versions.get(version_number=2).pk}/download/")
            self.assertEqual(dl_v2.content, v2_bytes)
            self.assertTrue(AuditLog.objects.filter(action="material.version.restore", object_id=str(mat.pk)).exists())
        finally:
            client.close()

    def test_tier1_soft_delete_recycle_bin_and_restore(self) -> None:
        payload = make_text_bytes("soft-delete-keep-blob")
        mat, ver = SeedFactory.create_material_with_version(
            title="F5 Soft Delete Target",
            uploaded_by=self.owner,
            groups=[self.group],
            folder=self.folder,
            file_name="keep_blob.txt",
            file_bytes=payload,
        )
        blob_path = Path(self.server.media_root) / ver.stored_file.file.name
        self.assertTrue(blob_path.is_file())

        owner_client = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            owner_client.login(self.owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            del_resp = owner_client.post(
                f"/materials/{mat.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(del_resp.status_code, 302)
            mat.refresh_from_db()
            self.assertIsNotNone(mat.deleted_at)
            self.assertTrue(blob_path.is_file(), "Soft delete must never remove StoredFile blob")

            self.assertEqual(owner_client.get(f"/materials/{mat.pk}/").status_code, 404)
            self.assertEqual(owner_client.get(f"/materials/{mat.pk}/download/").status_code, 404)

            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            rb = staff_client.get("/recycle-bin/")
            self.assertEqual(rb.status_code, 200)
            self.assertIn("F5 Soft Delete Target", rb.text)

            rest = staff_client.post(
                f"/materials/{mat.pk}/restore/",
                data={},
                allow_redirects=False,
                csrf_from="/recycle-bin/",
            )
            self.assertEqual(rest.status_code, 302)
            self.assertEqual(rest.headers.get("Location"), "/recycle-bin/")

            mat.refresh_from_db()
            self.assertIsNone(mat.deleted_at)
            self.assertEqual(owner_client.get(f"/materials/{mat.pk}/").status_code, 200)
            self.assertEqual(owner_client.get(f"/materials/{mat.pk}/download/").content, payload)
        finally:
            owner_client.close()
            staff_client.close()

    # ------------------------------------------------------------------
    # Tier 2: Boundary Value & Error Paths (>= 5)
    # ------------------------------------------------------------------

    def test_tier2_unpreviewable_and_corrupt_signature_preview_paths(self) -> None:
        bin_mat, _ = SeedFactory.create_material_with_version(
            title="F5 Binary Blob",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="plain.bin",
            file_bytes=b"\x00\x01\x02\x03BIN_NOT_PREVIEWABLE",
        )
        zip_mat, _ = SeedFactory.create_material_with_version(
            title="F5 Zip Archive",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="bundle.zip",
            file_bytes=make_zip_bytes({"a.txt": b"1"}),
        )
        docx_no_preview, _ = SeedFactory.create_material_with_version(
            title="F5 DOCX Without Preview",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="noprev.docx",
            file_bytes=make_docx_bytes(("No preview PDF",)),
            preview_pdf_bytes=None,
        )
        corrupt_zip, _ = SeedFactory.create_material_with_version(
            title="F5 Corrupt ZIP",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="bad.zip",
            file_bytes=b"NOT_A_VALID_ZIP_FILE",
        )
        corrupt_png, _ = SeedFactory.create_material_with_version(
            title="F5 Corrupt PNG",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="bad.png",
            file_bytes=b"NOT_A_VALID_PNG_IMAGE",
        )
        corrupt_pdf, _ = SeedFactory.create_material_with_version(
            title="F5 Corrupt PDF",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="bad.pdf",
            file_bytes=b"NOT_A_VALID_PDF_FILE",
        )

        client = self.server.make_client()
        try:
            client.login(self.owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Valid .zip renders safe read-only directory tree on detail/preview, but NEVER streams inline on preview/content
            zip_detail = client.get(f"/materials/{zip_mat.pk}/")
            self.assertEqual(zip_detail.status_code, 200)
            self.assertIn("a.txt", zip_detail.text)
            zip_preview = client.get(f"/materials/{zip_mat.pk}/preview/")
            self.assertEqual(zip_preview.status_code, 200)
            self.assertIn("a.txt", zip_preview.text)
            zip_content = client.get(f"/materials/{zip_mat.pk}/preview/content/")
            self.assertEqual(zip_content.status_code, 404)

            for mat in (bin_mat, docx_no_preview):
                detail = client.get(f"/materials/{mat.pk}/")
                self.assertEqual(detail.status_code, 200)
                self.assertNotIn("在线预览<", detail.text)
                self.assertIn("该格式暂不支持在线预览", detail.text)

            for mat in (bin_mat, docx_no_preview, corrupt_zip, corrupt_png, corrupt_pdf):
                prev_redirect = client.get(f"/materials/{mat.pk}/preview/", allow_redirects=False)
                self.assertEqual(prev_redirect.status_code, 302)
                self.assertEqual(prev_redirect.headers.get("Location"), f"/materials/{mat.pk}/")
                followed = client.get(prev_redirect.headers["Location"])
                self.assertIn("该文件类型暂不支持在线预览，请下载查看。", followed.text)

                content_resp = client.get(f"/materials/{mat.pk}/preview/content/")
                self.assertEqual(content_resp.status_code, 404)
        finally:
            client.close()

    def test_tier2_edit_preserves_deactivated_category_and_journal_be03(self) -> None:
        cat = SeedFactory.create_category("F5 Deactivated Cat")
        journal = SeedFactory.create_journal("F5 Deactivated Journal")
        mat, _ = SeedFactory.create_material_with_version(
            title="F5 Preserved FK Material",
            uploaded_by=self.owner,
            groups=[self.group, self.second_group],
            folder=self.folder,
            file_name="fk.txt",
            file_bytes=make_text_bytes("fk"),
            record_type="publication",
            category=cat,
            pub_kwargs={
                "authors": "Author One",
                "publication_year": 2023,
                "journal": journal,
                "journal_name": journal.name,
            },
        )
        cat.is_active = False
        cat.save(update_fields=["is_active"])
        journal.is_active = False
        journal.save(update_fields=["is_active"])

        client = self.server.make_client()
        try:
            client.login(self.owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            edit_get = client.get(f"/materials/{mat.pk}/edit/")
            self.assertEqual(edit_get.status_code, 200)
            self.assertIn(cat.name, edit_get.text)
            self.assertIn(journal.name, edit_get.text)

            # Attempting to drop mat.folder.group must be blocked
            blocked = client.post(
                f"/materials/{mat.pk}/edit/",
                data={
                    "record_type": "publication",
                    "title": "F5 Folder Group Guard",
                    "category": str(cat.pk),
                    "groups": [str(self.second_group.pk)],
                    "authors": "Author One",
                    "publication_year": "2023",
                    "journal": str(journal.pk),
                    "journal_name": journal.name,
                },
                csrf_from=f"/materials/{mat.pk}/edit/",
            )
            self.assertEqual(blocked.status_code, 200)
            self.assertIn("所属目录的项目授权不可在此移除", blocked.text)

            # Valid edit keeps deactivated category & journal FKs (BE-03)
            saved = client.post(
                f"/materials/{mat.pk}/edit/",
                data={
                    "record_type": "publication",
                    "title": "F5 Updated Preserved FK",
                    "category": str(cat.pk),
                    "groups": [str(self.group.pk), str(self.second_group.pk)],
                    "authors": "Author One",
                    "publication_year": "2023",
                    "journal": str(journal.pk),
                    "journal_name": journal.name,
                },
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/edit/",
            )
            self.assertEqual(saved.status_code, 302)
            mat.refresh_from_db()
            self.assertEqual(mat.category_id, cat.pk)
            self.assertEqual(mat.publication.journal_id, journal.pk)
        finally:
            client.close()

    def test_tier2_retry_processing_failed_vs_stuck_pending_processing_be07(self) -> None:
        from library.models import AuditLog, MaterialVersion, UploadBatch, UploadBatchItem

        # 1) FAILED version with UploadBatchItem -> owner retry succeeds & resets batch item
        mat_failed, ver_failed = SeedFactory.create_material_with_version(
            title="F5 Failed Retry",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="retry_ok.txt",
            file_bytes=make_text_bytes("Retryable text"),
            status=MaterialVersion.Status.FAILED,
        )
        ver_failed.error_message = "simulated failure"
        ver_failed.save(update_fields=["error_message"])
        batch = UploadBatch.objects.create(created_by=self.owner, title="F5 Retry Batch")
        batch_item = UploadBatchItem.objects.create(
            batch=batch,
            material=mat_failed,
            original_name="retry_ok.txt",
            status=MaterialVersion.Status.FAILED,
            error_message="simulated failure",
        )

        # 2) Fresh (<10m) PENDING version -> blocked for regular owner, allowed for staff
        mat_pending, ver_pending = SeedFactory.create_material_with_version(
            title="F5 Fresh Pending",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="pending.txt",
            file_bytes=make_text_bytes("Pending text"),
            status=MaterialVersion.Status.PENDING,
        )

        # 3) Stale (>10m) PROCESSING version -> allowed for regular owner (BE-07)
        mat_stale, ver_stale = SeedFactory.create_material_with_version(
            title="F5 Stale Processing",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="stale.txt",
            file_bytes=make_text_bytes("Stale text"),
            status=MaterialVersion.Status.PROCESSING,
        )
        MaterialVersion.objects.filter(pk=ver_stale.pk).update(created_at=timezone.now() - timedelta(minutes=11))

        # 4) READY version -> never re-enqueued
        mat_ready, ver_ready = SeedFactory.create_material_with_version(
            title="F5 Ready No Retry",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="ready.txt",
            file_bytes=make_text_bytes("Ready text"),
            status=MaterialVersion.Status.READY,
        )

        owner_client = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            owner_client.login(self.owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Failed retry by owner
            r1 = owner_client.post(
                f"/materials/{mat_failed.pk}/versions/{ver_failed.pk}/retry/",
                data={},
                csrf_from=f"/materials/{mat_failed.pk}/",
            )
            self.assertEqual(r1.status_code, 200)
            self.assertIn("已重新提交文件处理任务。", r1.text)
            ver_failed.refresh_from_db()
            batch_item.refresh_from_db()
            self.assertEqual(ver_failed.status, MaterialVersion.Status.READY)
            self.assertEqual(batch_item.status, MaterialVersion.Status.READY)
            self.assertEqual(batch_item.error_message, "")

            # Fresh (<10m) PENDING rejected for regular owner
            r2 = owner_client.post(
                f"/materials/{mat_pending.pk}/versions/{ver_pending.pk}/retry/",
                data={},
                csrf_from=f"/materials/{mat_pending.pk}/",
            )
            self.assertEqual(r2.status_code, 200)
            self.assertIn("该版本不需要重新处理。", r2.text)
            ver_pending.refresh_from_db()
            self.assertEqual(ver_pending.status, MaterialVersion.Status.PENDING)

            # Fresh (<10m) PENDING allowed for staff immediately
            r3 = staff_client.post(
                f"/materials/{mat_pending.pk}/versions/{ver_pending.pk}/retry/",
                data={},
                csrf_from=f"/materials/{mat_pending.pk}/",
            )
            self.assertEqual(r3.status_code, 200)
            self.assertIn("已重新提交文件处理任务。", r3.text)
            ver_pending.refresh_from_db()
            self.assertEqual(ver_pending.status, MaterialVersion.Status.READY)

            # Stale (>10m) PROCESSING allowed for regular owner (BE-07)
            r4 = owner_client.post(
                f"/materials/{mat_stale.pk}/versions/{ver_stale.pk}/retry/",
                data={},
                csrf_from=f"/materials/{mat_stale.pk}/",
            )
            self.assertEqual(r4.status_code, 200)
            self.assertIn("已重新提交文件处理任务。", r4.text)
            ver_stale.refresh_from_db()
            self.assertEqual(ver_stale.status, MaterialVersion.Status.READY)

            # READY rejected even for staff
            r5 = staff_client.post(
                f"/materials/{mat_ready.pk}/versions/{ver_ready.pk}/retry/",
                data={},
                csrf_from=f"/materials/{mat_ready.pk}/",
            )
            self.assertEqual(r5.status_code, 200)
            self.assertIn("该版本不需要重新处理。", r5.text)
            self.assertFalse(
                AuditLog.objects.filter(action="material.processing.retry", object_id=str(mat_ready.pk)).exists()
            )
        finally:
            owner_client.close()
            staff_client.close()

    def test_tier2_missing_disk_blob_graceful_oserror_rel01(self) -> None:
        from library.models import AuditLog

        mat, ver = SeedFactory.create_material_with_version(
            title="F5 Missing Blob",
            uploaded_by=self.owner,
            groups=[self.group],
            file_name="missing.pdf",
            file_bytes=make_pdf_bytes("Ephemeral blob"),
        )
        blob_path = Path(self.server.media_root) / ver.stored_file.file.name
        self.assertTrue(blob_path.is_file())
        blob_path.unlink()

        client = self.server.make_client()
        try:
            client.login(self.owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            dl_redir = client.get(f"/materials/{mat.pk}/download/", allow_redirects=False)
            self.assertEqual(dl_redir.status_code, 302)
            self.assertEqual(dl_redir.headers.get("Location"), f"/materials/{mat.pk}/")
            detail = client.get(dl_redir.headers["Location"])
            self.assertEqual(detail.status_code, 200)
            self.assertIn("原文件暂时无法读取，请联系管理员检查存储。", detail.text)
            self.assertEqual(
                AuditLog.objects.filter(action="material.download", object_id=str(mat.pk)).count(),
                0,
            )

            preview_content = client.get(f"/materials/{mat.pk}/preview/content/")
            self.assertEqual(preview_content.status_code, 404)

            bulk_dl = client.post(
                "/materials/bulk/",
                data={"materials": [str(mat.pk)], "action": "download"},
                csrf_from="/",
            )
            self.assertEqual(bulk_dl.status_code, 200)
            self.assertIn("部分原文件暂时无法读取，请检查后重试。", bulk_dl.text)
        finally:
            client.close()

    def test_tier2_restore_material_inside_deleted_folder_guard_and_bulk_bounds(self) -> None:
        nested = SeedFactory.create_folder(self.group, "待恢复父目录", parent=self.folder, created_by=self.owner)
        mat, _ = SeedFactory.create_material_with_version(
            title="F5 Folder Guard Item",
            uploaded_by=self.owner,
            groups=[self.group],
            folder=nested,
            file_name="inside.txt",
            file_bytes=make_text_bytes("inside deleted folder"),
        )
        col = SeedFactory.create_collection(
            "F5 集合约束",
            groups=[self.group],
            created_by=self.owner,
        )
        mat.collections.add(col)

        staff_client = self.server.make_client()
        try:
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Soft-delete the parent folder
            del_folder = staff_client.post(
                f"/projects/{self.group.pk}/folders/{nested.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/projects/{self.group.pk}/files/{nested.pk}/",
            )
            self.assertEqual(del_folder.status_code, 302)
            mat.refresh_from_db()
            self.assertIsNotNone(mat.deleted_at)

            # Attempting to restore material before folder must redirect to /recycle-bin/ & keep deleted_at
            blocked_restore = staff_client.post(
                f"/materials/{mat.pk}/restore/",
                data={},
                allow_redirects=False,
                csrf_from="/recycle-bin/",
            )
            self.assertEqual(blocked_restore.status_code, 302)
            self.assertEqual(blocked_restore.headers.get("Location"), "/recycle-bin/")
            rb = staff_client.get("/recycle-bin/")
            self.assertIn("请先从回收站恢复所属文件夹。", rb.text)
            mat.refresh_from_db()
            self.assertIsNotNone(mat.deleted_at)

            # Restore parent folder -> material is restored together
            rest_folder = staff_client.post(
                f"/folders/{nested.pk}/restore/",
                data={},
                allow_redirects=False,
                csrf_from=f"/folders/{nested.pk}/restore/",
            )
            self.assertEqual(rest_folder.status_code, 302)
            mat.refresh_from_db()
            self.assertIsNone(mat.deleted_at)
            self.assertEqual(staff_client.get(f"/materials/{mat.pk}/").status_code, 200)

            # bulk_materials empty and >200 bounds
            empty_bulk = staff_client.post(
                "/materials/bulk/",
                data={},
                allow_redirects=False,
                csrf_from="/",
            )
            self.assertEqual(empty_bulk.status_code, 302)
            self.assertEqual(empty_bulk.headers.get("Location"), "/")

            too_many_bulk = staff_client.post(
                "/materials/bulk/",
                data=[("materials", str(i)) for i in range(1, 202)],
                allow_redirects=False,
                csrf_from="/",
            )
            self.assertEqual(too_many_bulk.status_code, 302)
            self.assertEqual(too_many_bulk.headers.get("Location"), "/")
            home_flash = staff_client.get("/")
            self.assertIn("请先选择 1–200 份资料。", home_flash.text)

            # bulk_materials remove_group guard (folder group / last group / incompatible collection)
            guard_resp = staff_client.post(
                "/materials/bulk/",
                data={
                    "materials": [str(mat.pk)],
                    "action": "remove_group",
                    "target": str(self.group.pk),
                },
                csrf_from="/",
            )
            self.assertEqual(guard_resp.status_code, 200)
            self.assertIn("移除后会有资料失去全部项目归属，或集合与项目不再匹配", guard_resp.text)
        finally:
            staff_client.close()


if __name__ == "__main__":
    unittest.main()
