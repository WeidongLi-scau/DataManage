"""Opaque-box E2E tests for Feature F2: Material Upload, BibTeX & Batch History."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import unittest

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_bibtex_str,
    make_many_files,
    make_pdf_bytes,
    make_png_bytes,
    make_text_bytes,
    run_node_playwright,
)

ensure_e2e_django()

from library.models import (  # noqa: E402
    Folder,
    Material,
    MaterialVersion,
    PublicationMetadata,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
)


class F2UploadAndBibtexTests(unittest.TestCase):
    """Tier 1 & Tier 2 opaque-box tests for uploads, BibTeX parsing, and batch history."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.member = SeedFactory.create_user(
            "f2_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="Upload",
            last_name="Member",
            must_change_password=False,
        )
        cls.other_user = SeedFactory.create_user(
            "f2_other_user",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "F2 Group Alpha",
            members=[cls.member],
            managers=[cls.member],
        )
        cls.other_group = SeedFactory.create_group(
            "F2 Group Beta",
            members=[cls.other_user],
            managers=[cls.other_user],
        )
        cls.cat1 = SeedFactory.create_category("F2 Cat Primary")
        cls.cat2 = SeedFactory.create_category("F2 Cat Secondary")
        cls.active_journal = SeedFactory.create_journal(
            "IEEE Internet of Things Journal",
            abbreviation="IEEE IoT J",
            is_active=True,
        )
        cls.inactive_journal = SeedFactory.create_journal(
            "Retired Journal",
            abbreviation="RET J",
            is_active=False,
        )
        cls.other_collection = SeedFactory.create_collection(
            "Beta Only Collection",
            groups=[cls.other_group],
            created_by=cls.other_user,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1: Category-Partition Tests (5)
    # ------------------------------------------------------------------

    def test_f2_t1_single_general_file_upload_and_batch_history(self) -> None:
        client = self.server.make_client()
        other_client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            pdf_bytes = make_pdf_bytes("hello pdf content")
            resp = client.upload_files(
                files=[("files", ("report_single.pdf", pdf_bytes, "application/pdf"))],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "category": str(self.cat1.pk),
                    "tags": "alpha, beta",
                    "document_date": "2025-05-01",
                },
                allow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)
            location = resp.headers.get("Location", "")
            batch_match = re.match(r"^/batches/(\d+)/$", location)
            self.assertIsNotNone(batch_match, f"Expected redirect to /batches/<id>/, got {location!r}")
            assert batch_match is not None
            batch_id = int(batch_match.group(1))

            batch_page = client.get(location, allow_redirects=False)
            self.assertEqual(batch_page.status_code, 200)
            self.assertIn("已完成", batch_page.text)
            self.assertIn("report_single.pdf", batch_page.text)

            material = Material.objects.get(upload_batch_id=batch_id)
            self.assertEqual(material.title, "report_single")
            self.assertEqual(material.category_id, self.cat1.pk)
            self.assertIsNotNone(material.folder)
            assert material.folder is not None
            self.assertEqual(material.folder.name, "待整理资料")
            self.assertEqual(material.current_version.status, MaterialVersion.Status.READY)
            self.assertIn("hello pdf content", material.current_version.extracted_text)
            self.assertIn(f"/materials/{material.pk}/", batch_page.text)

            my_uploads = client.get("/my/uploads/", allow_redirects=False)
            self.assertEqual(my_uploads.status_code, 200)
            self.assertIn(location, my_uploads.text)

            # Another user cannot see this batch in /my/uploads/ or /batches/<id>/
            other_client.login(self.other_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            other_batch = other_client.get(location, allow_redirects=False)
            self.assertEqual(other_batch.status_code, 404)
            other_uploads = other_client.get("/my/uploads/", allow_redirects=False)
            self.assertEqual(other_uploads.status_code, 200)
            self.assertIn("我的上传", other_uploads.text)
            self.assertNotIn(location, other_uploads.text)
        finally:
            client.close()
            other_client.close()

    def test_f2_t1_multi_file_batch_per_file_overrides_and_shared_fallback(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.upload_files(
                files=[
                    ("files", ("first_note.txt", make_text_bytes("note body 1"), "text/plain")),
                    ("files", ("second_img.png", make_png_bytes(), "image/png")),
                ],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "title": "Shared Batch Title",
                    "description": "Shared Desc",
                    "tags": "shared-tag",
                    "category": str(self.cat1.pk),
                    "document_date": "2025-01-10",
                    "file_0_title": "Custom File Zero",
                    "file_0_category": str(self.cat2.pk),
                    "file_0_tags": "",
                    "file_0_description": "",
                    "file_1_title": "",
                    "file_1_tags": "override-tag",
                    "file_1_document_date": "2025-02-20",
                },
                allow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)
            location = resp.headers.get("Location", "")
            batch_match = re.match(r"^/batches/(\d+)/$", location)
            self.assertIsNotNone(batch_match)
            assert batch_match is not None
            batch_id = int(batch_match.group(1))

            batch_page = client.get(location, allow_redirects=False)
            self.assertEqual(batch_page.status_code, 200)
            self.assertIn("2 个文件", batch_page.text)
            self.assertEqual(batch_page.text.count("已完成"), 2)

            items = list(UploadBatchItem.objects.filter(batch_id=batch_id).select_related("material").order_by("id"))
            self.assertEqual(len(items), 2)
            mat0 = items[0].material
            mat1 = items[1].material
            assert mat0 is not None and mat1 is not None
            self.assertEqual(mat0.title, "Custom File Zero")
            self.assertEqual(mat0.category_id, self.cat2.pk)
            self.assertEqual(mat0.description, "Shared Desc")
            self.assertEqual(mat0.tags, "shared-tag")
            self.assertEqual(str(mat0.document_date), "2025-01-10")

            self.assertEqual(mat1.title, "Shared Batch Title")
            self.assertEqual(mat1.category_id, self.cat1.pk)
            self.assertEqual(mat1.tags, "override-tag")
            self.assertEqual(str(mat1.document_date), "2025-02-20")
        finally:
            client.close()

    def test_f2_t1_directory_upload_relative_paths_nested_folders(self) -> None:
        root_folder = SeedFactory.create_folder(self.group, "F2_Dir_Root", created_by=self.member)
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.upload_files(
                files=[
                    ("directory_files", ("one.txt", make_text_bytes("dup 1"), "text/plain")),
                    ("directory_files", ("two.txt", make_text_bytes("two"), "text/plain")),
                    ("directory_files", ("one.txt", make_text_bytes("dup 2"), "text/plain")),
                ],
                folder_id=root_folder.pk,
                relative_paths=["subA/deepB/one.txt", "subA/deepB/two.txt", "subA/deepB/one.txt"],
                data={
                    "folder": str(root_folder.pk),
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                },
                allow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)
            location = resp.headers.get("Location", "")
            self.assertTrue(location.startswith("/batches/"))

            sub_a = Folder.objects.get(group=self.group, parent=root_folder, name="subA", deleted_at__isnull=True)
            deep_b = Folder.objects.get(group=self.group, parent=sub_a, name="deepB", deleted_at__isnull=True)
            deep_materials = list(Material.objects.filter(folder=deep_b, deleted_at__isnull=True).order_by("pk"))
            self.assertEqual(len(deep_materials), 3)
            self.assertEqual(
                sorted(m.current_version.original_name for m in deep_materials),
                ["one.txt", "one.txt", "two.txt"],
            )
        finally:
            client.close()

    def test_f2_t1_publication_upload_and_bibtex_parse_with_active_journal(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            bib_text = make_bibtex_str(
                key="iot2025",
                title="Edge Intelligence Survey",
                author="Zhang, Wei and Li, Ming",
                year="2025",
                month="sep",
                journal="IEEE IoT J",
                volume="12",
                number="3",
                pages="10--25",
                doi="10.1000/iot.2025",
                url="https://example.org/iot2025",
            )
            # AJAX parse against active journal abbreviation
            upload_page = client.get("/upload/", allow_redirects=False)
            self.assertEqual(upload_page.status_code, 200)
            parse_ajax = client.post("/bibliography/parse/", data={"bibtex": bib_text}, ajax=True)
            self.assertEqual(parse_ajax.status_code, 200)
            parsed = parse_ajax.json()
            self.assertEqual(parsed["title"], "Edge Intelligence Survey")
            self.assertEqual(parsed["journal_id"], self.active_journal.pk)
            self.assertEqual(parsed["journal_name"], "IEEE Internet of Things Journal")
            self.assertEqual(parsed["publication_year"], 2025)
            self.assertEqual(parsed["publication_month"], 9)
            self.assertIsNone(parsed["publication_date"])
            self.assertEqual(parsed["issue"], "3")

            # Form POST parse against inactive journal abbreviation -> journal_id None
            inactive_bib = make_bibtex_str(journal="RET J")
            parse_inactive = client.post("/bibliography/parse/", data={"bibtex": inactive_bib})
            self.assertEqual(parse_inactive.status_code, 200)
            inactive_json = parse_inactive.json()
            self.assertIsNone(inactive_json["journal_id"])
            self.assertEqual(inactive_json["journal_name"], "RET J")

            # Upload publication using journal_name="IEEE IoT J" (no hidden journal PK)
            upload_resp = client.upload_files(
                files=[("files", ("edge_survey.pdf", make_pdf_bytes("edge survey"), "application/pdf"))],
                data={
                    "record_type": "publication",
                    "groups": [str(self.group.pk)],
                    "title": parsed["title"],
                    "document_date": "2025-01-01",
                    "bibtex_raw": bib_text,
                    "authors": parsed["authors"],
                    "publication_year": str(parsed["publication_year"]),
                    "publication_month": str(parsed["publication_month"]),
                    "journal_name": "IEEE IoT J",
                    "volume": parsed["volume"],
                    "issue": parsed["issue"],
                    "pages": parsed["pages"],
                    "doi": parsed["doi"],
                    "url": parsed["url"],
                },
                allow_redirects=False,
            )
            self.assertEqual(upload_resp.status_code, 302)
            batch_id = int(re.match(r"^/batches/(\d+)/$", upload_resp.headers["Location"]).group(1))
            material = Material.objects.get(upload_batch_id=batch_id)
            self.assertEqual(material.record_type, Material.RecordType.PUBLICATION)
            self.assertIsNone(material.document_date)
            pub = PublicationMetadata.objects.get(material=material)
            self.assertEqual(pub.journal_id, self.active_journal.pk)
            self.assertEqual(pub.publication_year, 2025)
            self.assertEqual(pub.publication_month, 9)
            self.assertEqual(pub.doi, "10.1000/iot.2025")
        finally:
            client.close()

    def test_f2_t1_sha256_deduplication_across_uploads(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            shared_bytes = make_pdf_bytes("unique-dedup-blob-payload-2026")
            digest = hashlib.sha256(shared_bytes).hexdigest()

            r1 = client.upload_files(
                files=[("files", ("copy_one.pdf", shared_bytes, "application/pdf"))],
                data={"record_type": "material", "groups": [str(self.group.pk)], "title": "Dedup One"},
                allow_redirects=False,
            )
            r2 = client.upload_files(
                files=[("files", ("copy_two.pdf", shared_bytes, "application/pdf"))],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "title": "Dedup Two",
                    "duplicate_resolution": "separate",
                },
                allow_redirects=False,
            )
            self.assertEqual(r1.status_code, 302)
            self.assertEqual(r2.status_code, 302)

            b1 = int(re.match(r"^/batches/(\d+)/$", r1.headers["Location"]).group(1))
            b2 = int(re.match(r"^/batches/(\d+)/$", r2.headers["Location"]).group(1))
            m1 = Material.objects.get(upload_batch_id=b1)
            m2 = Material.objects.get(upload_batch_id=b2)

            self.assertEqual(StoredFile.objects.filter(sha256=digest).count(), 1)
            stored = StoredFile.objects.get(sha256=digest)
            self.assertEqual(m1.current_version.stored_file_id, stored.pk)
            self.assertEqual(m2.current_version.stored_file_id, stored.pk)
            self.assertEqual(stored.file.name, f"objects/{digest[:2]}/{digest}")
            assert self.server.media_root is not None
            blob_path = Path(self.server.media_root) / "objects" / digest[:2] / digest
            self.assertTrue(blob_path.is_file())

            # Soft-deleting m1 keeps m2 downloadable
            del_resp = client.post(f"/materials/{m1.pk}/delete/", data={}, allow_redirects=False)
            self.assertEqual(del_resp.status_code, 302)
            dl_m2 = client.get(f"/materials/{m2.pk}/download/", allow_redirects=False)
            self.assertEqual(dl_m2.status_code, 200)
            self.assertEqual(dl_m2.content, shared_bytes)
        finally:
            client.close()

    # ------------------------------------------------------------------
    # Tier 2: Boundary Value Analysis & Error Paths (5)
    # ------------------------------------------------------------------

    def test_f2_t2_empty_upload_and_invalid_group_or_collection_rejected(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            before_batches = UploadBatch.objects.count()
            before_stored = StoredFile.objects.count()

            # Empty file list
            empty_resp = client.upload_files(
                files=[],
                data={"record_type": "material", "groups": [str(self.group.pk)]},
            )
            self.assertEqual(empty_resp.status_code, 200)
            self.assertIn("请选择至少一个文件。", empty_resp.text)
            self.assertEqual(UploadBatch.objects.count(), before_batches)
            self.assertEqual(StoredFile.objects.count(), before_stored)

            # Missing groups
            no_group = client.upload_files(
                files=[("files", ("nogrp.txt", b"nogrp-unique-bytes", "text/plain"))],
                data={"record_type": "material"},
            )
            self.assertEqual(no_group.status_code, 200)
            self.assertIn("请至少选择一个所属项目/课题组。", no_group.text)
            self.assertEqual(UploadBatch.objects.count(), before_batches)
            self.assertEqual(StoredFile.objects.count(), before_stored)

            # Mismatched collection (group not matching collection)
            bad_col = client.upload_files(
                files=[("files", ("badcol.txt", b"badcol-unique-bytes", "text/plain"))],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "collections": [str(self.other_collection.pk)],
                },
            )
            self.assertEqual(bad_col.status_code, 200)
            self.assertEqual(UploadBatch.objects.count(), before_batches)
            self.assertEqual(StoredFile.objects.count(), before_stored)
        finally:
            client.close()

    def test_f2_t2_oversize_single_file_rejected_via_isolated_subprocess(self) -> None:
        with IsolatedSubprocessServer(isolated=True, max_upload_size=1024, dev_sync_processing=True) as srv:
            user = SeedFactory.create_user("f2_size_user", must_change_password=False)
            grp = SeedFactory.create_group("F2 Size Group", members=[user], managers=[user])
            client = srv.make_client()
            try:
                client.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

                # Exact 1024 bytes succeeds
                ok_resp = client.upload_files(
                    files=[("files", ("exact1024.txt", b"a" * 1024, "text/plain"))],
                    data={"record_type": "material", "groups": [str(grp.pk)]},
                    allow_redirects=False,
                )
                self.assertEqual(ok_resp.status_code, 302)
                self.assertEqual(Material.objects.count(), 1)
                self.assertEqual(UploadBatch.objects.count(), 1)

                # 1025 bytes fails with explicit upload size limit error
                over_resp = client.upload_files(
                    files=[("files", ("big.bin", b"b" * 1025, "application/octet-stream"))],
                    data={"record_type": "material", "groups": [str(grp.pk)]},
                )
                self.assertEqual(over_resp.status_code, 200)
                self.assertIn("超过单请求 1 KB 上限", over_resp.text)
                self.assertIn("big.bin", over_resp.text)
                self.assertEqual(Material.objects.count(), 1)
                self.assertEqual(UploadBatch.objects.count(), 1)
            finally:
                client.close()

    def test_f2_t2_file_count_bounds_over_100_succeeds_and_over_500_rejected(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            user = SeedFactory.create_user("f2_count_user", must_change_password=False)
            grp = SeedFactory.create_group("F2 Count Group", members=[user], managers=[user])
            client = srv.make_client()
            try:
                client.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

                # 105 files (> 100 default Django limit, <= 500) succeeds
                ok_resp = client.upload_files(
                    files=make_many_files(105, prefix="bulk105"),
                    data={"record_type": "material", "groups": [str(grp.pk)]},
                    allow_redirects=False,
                    timeout=30.0,
                )
                self.assertEqual(ok_resp.status_code, 302)
                batch_id = int(re.match(r"^/batches/(\d+)/$", ok_resp.headers["Location"]).group(1))
                self.assertEqual(UploadBatchItem.objects.filter(batch_id=batch_id).count(), 105)
                self.assertEqual(Material.objects.count(), 105)

                # 501 files (> MAX_UPLOAD_FILES=500, <= DATA_UPLOAD_MAX_NUMBER_FILES=1000) rejected cleanly
                over_resp = client.upload_files(
                    files=make_many_files(501, prefix="bulk501"),
                    data={"record_type": "material", "groups": [str(grp.pk)]},
                    timeout=30.0,
                )
                self.assertEqual(over_resp.status_code, 200)
                self.assertIn("单次最多上传 500 个文件", over_resp.text)
                self.assertEqual(Material.objects.count(), 105)
                self.assertEqual(UploadBatch.objects.count(), 1)
            finally:
                client.close()

    def test_f2_t2_filename_backslash_truncation_invalid_dates_and_path_traversal(self) -> None:
        root = SeedFactory.create_folder(self.group, "F2_Boundary_Root", created_by=self.member)
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Windows backslash filename sanitization + 255/500 truncation
            win_resp = client.upload_files(
                files=[("files", (r"C:\fakepath\report_win.txt", b"win payload", "text/plain"))],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "file_0_title": "T" * 300,
                    "file_0_tags": "a," * 300,
                },
                allow_redirects=False,
            )
            self.assertEqual(win_resp.status_code, 302)
            win_batch_id = int(re.match(r"^/batches/(\d+)/$", win_resp.headers["Location"]).group(1))
            win_mat = Material.objects.get(upload_batch_id=win_batch_id)
            self.assertEqual(win_mat.current_version.original_name, "report_win.txt")
            self.assertEqual(len(win_mat.title), 255)
            self.assertEqual(len(win_mat.tags), 500)

            before_batches = UploadBatch.objects.count()
            before_folders = Folder.objects.count()
            before_stored = StoredFile.objects.count()

            # Invalid per-file document_date & invalid shared document_date
            bad_per_file_date = client.upload_files(
                files=[("files", ("d1.txt", b"bad-date-1", "text/plain"))],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "file_0_document_date": "2024-02-31",
                },
            )
            self.assertEqual(bad_per_file_date.status_code, 200)
            self.assertIn("第 1 个文件的资料日期格式无效", bad_per_file_date.text)

            bad_shared_date = client.upload_files(
                files=[("files", ("d2.txt", b"bad-date-2", "text/plain"))],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "document_date": "not-a-date",
                },
            )
            self.assertEqual(bad_shared_date.status_code, 200)
            self.assertIn("field-error", bad_shared_date.text)

            # Path traversal, backslash, mismatch, and >20 nested directory levels
            deep_21 = "/".join(f"d{i}" for i in range(21)) + "/leaf.txt"
            bad_paths = [
                ("evil.txt", ["../evil.txt"]),
                ("evil.txt", ["/abs/evil.txt"]),
                ("b.txt", ["a\\b.txt"]),
                ("c.txt", ["a/b.txt"]),
                ("leaf.txt", [deep_21]),
            ]
            for fname, rel_paths in bad_paths:
                r = client.upload_files(
                    files=[("directory_files", (fname, b"bad-path-bytes", "text/plain"))],
                    folder_id=root.pk,
                    relative_paths=rel_paths,
                    data={
                        "folder": str(root.pk),
                        "record_type": "material",
                        "groups": [str(self.group.pk)],
                    },
                )
                self.assertEqual(r.status_code, 200, f"Expected 200 validation error for {rel_paths!r}")
                self.assertIn("alert error", r.text)

            self.assertEqual(UploadBatch.objects.count(), before_batches)
            self.assertEqual(Folder.objects.count(), before_folders)
            self.assertEqual(StoredFile.objects.count(), before_stored)

            # Exact depth-20 nested directory under root (depth 1 + 19 levels = MAX_FOLDER_DEPTH 20) succeeds
            deep_19 = "/".join(f"lvl{i}" for i in range(19)) + "/ok_leaf.txt"
            ok_20 = client.upload_files(
                files=[("directory_files", ("ok_leaf.txt", b"ok-20-levels", "text/plain"))],
                folder_id=root.pk,
                relative_paths=[deep_19],
                data={
                    "folder": str(root.pk),
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                },
                allow_redirects=False,
            )
            self.assertEqual(ok_20.status_code, 302)
            self.assertEqual(Folder.objects.count(), before_folders + 19)
        finally:
            client.close()

    def test_f2_t2_invalid_bibtex_400_and_corrupt_file_signatures_failed_in_batch(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # /bibliography/parse/ method, CSRF, and 400 invalid BibTeX checks
            self.assertEqual(client.get("/bibliography/parse/", allow_redirects=False).status_code, 405)
            self.assertEqual(
                client.post("/bibliography/parse/", data={"bibtex": make_bibtex_str()}, omit_csrf=True).status_code,
                403,
            )
            for bad_bib in ("", "not valid bibtex at all"):
                resp = client.post("/bibliography/parse/", data={"bibtex": bad_bib}, ajax=True)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json(), {"error": "无法识别这段 BibTeX / RIS；可保留原文并手动填写书目信息。"})

            # Corrupt .png, .pdf (must NOT start with %PDF-), and .docx fail signature validation
            corrupt_files = [
                ("files", ("corrupt.png", b"not-a-png", "image/png")),
                ("files", ("corrupt.pdf", b"not-a-pdf", "application/pdf")),
                (
                    "files",
                    (
                        "corrupt.docx",
                        b"not-a-docx",
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ),
                ),
            ]
            upload_resp = client.upload_files(
                files=corrupt_files,
                data={"record_type": "material", "groups": [str(self.group.pk)]},
                allow_redirects=False,
            )
            self.assertEqual(upload_resp.status_code, 302)
            batch_loc = upload_resp.headers["Location"]
            batch_id = int(re.match(r"^/batches/(\d+)/$", batch_loc).group(1))

            batch_page = client.get(batch_loc, allow_redirects=False)
            self.assertEqual(batch_page.status_code, 200)
            self.assertEqual(batch_page.text.count("processing-pill failed"), 3)
            self.assertEqual(batch_page.text.count("文件解析失败：ValueError"), 3)

            batch_items = list(
                UploadBatchItem.objects.filter(batch_id=batch_id).select_related("material__current_version")
            )
            self.assertEqual(len(batch_items), 3)
            for item in batch_items:
                self.assertEqual(item.status, MaterialVersion.Status.FAILED)
                self.assertEqual(item.error_message, "文件解析失败：ValueError")
                assert item.material is not None
                version = item.material.current_version
                assert version is not None
                self.assertEqual(version.status, MaterialVersion.Status.FAILED)
                self.assertFalse(bool(version.preview_file))

                prev_page = client.get(f"/materials/{item.material.pk}/preview/", allow_redirects=False)
                self.assertEqual(prev_page.status_code, 302)
                prev_content = client.get(f"/materials/{item.material.pk}/preview/content/", allow_redirects=False)
                self.assertEqual(prev_content.status_code, 404)
        finally:
            client.close()


class P3UploadAndDirectoryPlaywrightTests(unittest.TestCase):
    """Playwright E2E tests for P3-1 (upload queue hardening) and P3-4 (directory drag-drop)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.member = SeedFactory.create_user(
            "p3_upload_member",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        cls.private_group = SeedFactory.create_group(
            "P3 Private Group",
            members=[cls.member],
            managers=[cls.member],
            is_public=False,
        )
        cls.public_group = SeedFactory.create_group(
            "P3 Public Group",
            members=[cls.member],
            managers=[cls.member],
            is_public=True,
        )
        cls.public_folder = SeedFactory.create_folder(
            cls.public_group,
            "P3 Public Drop Folder",
            created_by=cls.member,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_p3_1_upload_queue_multichunk_halt_paused_public_confirm_and_retry(self) -> None:
        scenario_js = r"""
const pageErrors = [];
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 }, bypassCSP: false });
const page = await ctx.newPage();
page.on("pageerror", (err) => pageErrors.push(err.message));
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
  });
});

let uploadCallCount = 0;
await page.route("**/upload/", async (route) => {
  if (route.request().method() !== "POST") {
    await route.continue();
    return;
  }
  uploadCallCount += 1;
  if (uploadCallCount === 1) {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        ok: true,
        batch_id: 701,
        batch_url: "/batches/701/",
        items: [{ index: 0, ok: true }],
      }),
    });
  } else if (uploadCallCount === 2) {
    await route.fulfill({
      status: 400,
      contentType: "application/json",
      body: JSON.stringify({
        ok: false,
        batch_id: 701,
        batch_url: "/batches/701/",
        field_errors: { confirm_public: ["请确认公开可见性"] },
        errors: ["请确认公开可见性"],
      }),
    });
  } else {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        ok: true,
        batch_id: 701,
        batch_url: "/batches/701/",
        items: [{ index: 0, ok: true }],
      }),
    });
  }
});

let appCssHref = "";
// Intercept redirect to /batches/701/ cleanly on final success
await page.route("**/batches/701/", async (route) => {
  const linkTag = appCssHref ? `<link rel="stylesheet" href="${appCssHref}">` : "";
  await route.fulfill({
    status: 200,
    contentType: "text/html; charset=utf-8",
    body: `<!doctype html><html><head><meta charset="utf-8">${linkTag}</head><body>Batch 701 Done</body></html>`,
  });
});

try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
  await page.waitForSelector("#upload-drop-zone");
  appCssHref = await page.evaluate(() => {
    const link = document.querySelector('link[rel="stylesheet"][href*="library/css/app"]');
    return link ? link.getAttribute("href") || "" : "";
  });

  // Force 1 file per chunk so 3 files trigger 3 chunks
  await page.evaluate(() => {
    const dz = document.getElementById("upload-drop-zone");
    dz.dataset.chunkMaxFiles = "1";
    dz.dataset.chunkConcurrency = "1";
  });

  await page.setInputFiles("#id_files", [
    { name: "p3_a.txt", mimeType: "text/plain", buffer: Buffer.from("aaaaaaaaaa", "utf-8") },
    { name: "p3_b.txt", mimeType: "text/plain", buffer: Buffer.from("bbbbbbbbbb", "utf-8") },
    { name: "p3_c.txt", mimeType: "text/plain", buffer: Buffer.from("cccccccccc", "utf-8") },
  ]);

  // Select private group initially so client validation passes and hits server chunk 1 & 2
  await page.locator(`#upload-groups input[type="checkbox"][value="${payload.privateGroupId}"]`).check();
  await page.click("#upload-submit-btn");

  // Wait for retry button to appear after multi-chunk halt on chunk 2
  await page.waitForSelector("#retry-failed-uploads:not([hidden])");

  const haltState = await page.evaluate(() => {
    const confirmBox = document.getElementById("public-confirm-box");
    const rows = Array.from(document.querySelectorAll("#per-file-metadata .file-metadata-row"));
    const thirdRow = rows[2];
    return {
      confirmBoxHidden: confirmBox ? confirmBox.hidden : null,
      confirmErrCount: confirmBox ? confirmBox.querySelectorAll("[data-server-field-error]").length : 0,
      thirdPaused: thirdRow ? thirdRow.classList.contains("is-paused") : false,
      thirdText: thirdRow ? thirdRow.textContent : "",
      rowCount: rows.length,
    };
  });

  if (
    haltState.rowCount !== 3 ||
    haltState.confirmBoxHidden !== false ||
    haltState.confirmErrCount < 1 ||
    haltState.thirdPaused !== true ||
    haltState.thirdText.includes("已取消")
  ) {
    throw new Error(`P3-1 halt state invalid: ${JSON.stringify(haltState)}`);
  }

  // Select public group WITHOUT checking confirm_public, then click retry -> validateBeforeUpload must block XHR
  await page.locator(`#upload-groups input[type="checkbox"][value="${payload.publicGroupId}"]`).check();
  const callsBeforeRetry = uploadCallCount;
  await page.click("#retry-failed-uploads");
  await page.waitForTimeout(100);
  if (uploadCallCount !== callsBeforeRetry) {
    throw new Error(`Retry fired ${uploadCallCount - callsBeforeRetry} XHRs despite missing confirm_public validation`);
  }

  // Now check #id_confirm_public and retry -> should complete and navigate to /batches/701/
  await page.check("#id_confirm_public");
  await Promise.all([
    page.waitForNavigation({ waitUntil: "load" }),
    page.click("#retry-failed-uploads"),
  ]);
  await page.evaluate(async () => {
    if (typeof document.getAnimations === "function") {
      await Promise.allSettled(document.getAnimations().map((a) => a.finished));
    }
  });

  const violations = await page.evaluate(() => window.__cspViolations || []);
  if (violations.length) {
    throw new Error(`Strict CSP violations: ${JSON.stringify(violations)}`);
  }
} finally {
  await ctx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
}
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
                "privateGroupId": self.private_group.pk,
                "publicGroupId": self.public_group.pk,
            },
        )

    def test_p3_4_directory_drag_drop_public_dialog_chunking_and_batch_link(self) -> None:
        scenario_js = r"""
const pageErrors = [];
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 }, bypassCSP: false });
const page = await ctx.newPage();
page.on("pageerror", (err) => pageErrors.push(err.message));
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
  });
});

const uploadRequests = [];
await page.route("**/upload/", async (route) => {
  if (route.request().method() !== "POST") {
    await route.continue();
    return;
  }
  const body = route.request().postData() || "";
  uploadRequests.push(body);
  if (uploadRequests.length === 1) {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        ok: true,
        batch_id: 801,
        batch_url: "/batches/801/",
        success_count: 2,
        failed_count: 0,
      }),
    });
  } else {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        ok: true,
        batch_id: 801,
        batch_url: "/batches/801/",
        success_count: 0,
        failed_count: 1,
      }),
    });
  }
});

try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  await page.goto(`${payload.baseUrl}${payload.folderUrl}`, { waitUntil: "networkidle" });
  const domAttrs = await page.evaluate(() => {
    const sec = document.querySelector("section.directory-main");
    const dlg = document.getElementById("drop-public-confirm-dialog");
    return {
      hasSection: Boolean(sec),
      groupIsPublic: sec?.dataset.groupIsPublic || null,
      hasPrivateGroups: sec?.dataset.hasPrivateGroups || null,
      chunkMaxFiles: sec?.dataset.chunkMaxFiles || null,
      chunkMaxSizeMb: sec?.dataset.chunkMaxSizeMb || null,
      hasDialog: Boolean(dlg),
    };
  });
  if (
    !domAttrs.hasSection ||
    domAttrs.groupIsPublic !== "1" ||
    domAttrs.hasPrivateGroups !== "1" ||
    domAttrs.chunkMaxFiles !== "50" ||
    domAttrs.chunkMaxSizeMb !== "200" ||
    !domAttrs.hasDialog
  ) {
    throw new Error(`P3-4 directory DOM attributes/dialog missing: ${JSON.stringify(domAttrs)}`);
  }

  // Override chunkMaxFiles to 2 and dispatch synthetic drop of 3 files
  await page.evaluate(() => {
    const sec = document.querySelector("section.directory-main");
    sec.dataset.chunkMaxFiles = "2";
    const dt = new DataTransfer();
    dt.items.add(new File(["one"], "d1.txt", { type: "text/plain" }));
    dt.items.add(new File(["two"], "d2.txt", { type: "text/plain" }));
    dt.items.add(new File(["three"], "d3.txt", { type: "text/plain" }));
    sec.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
  });

  await page.waitForSelector("#drop-public-confirm-dialog[open]");
  if (uploadRequests.length !== 0) {
    throw new Error(`Expected 0 upload requests before dialog confirmation, got ${uploadRequests.length}`);
  }

  // Check optional checkbox inside dialog if present, then click confirm button
  const checkbox = page.locator('#drop-public-confirm-dialog input[type="checkbox"]');
  if ((await checkbox.count()) > 0) {
    await checkbox.first().check();
  }
  const confirmBtn = page.locator(
    '#drop-public-confirm-dialog [data-drop-public-confirm], #drop-public-confirm-dialog button.primary, #drop-public-confirm-dialog button[type="submit"]'
  );
  await confirmBtn.first().click();

  await page.waitForSelector('[data-drop-progress] a[href="/batches/801/"]');

  if (uploadRequests.length !== 2) {
    throw new Error(`Expected 2 sequential chunk requests, got ${uploadRequests.length}`);
  }
  if (!uploadRequests[0].includes('name="confirm_public"') || !uploadRequests[0].includes("yes")) {
    throw new Error("Chunk 1 missing confirm_public=yes");
  }
  if (!uploadRequests[1].includes('name="batch_id"') || !uploadRequests[1].includes("801")) {
    throw new Error("Chunk 2 missing batch_id=801");
  }

  const violations = await page.evaluate(() => window.__cspViolations || []);
  if (violations.length) {
    throw new Error(`Strict CSP violations: ${JSON.stringify(violations)}`);
  }
} finally {
  await ctx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
}
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
                "folderUrl": f"/projects/{self.public_group.pk}/files/{self.public_folder.pk}/",
            },
        )


if __name__ == "__main__":
    unittest.main()
