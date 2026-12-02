from datetime import timedelta
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import (
    ArchiveGroup,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialVersion,
    PublicationMetadata,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from ..services.bibliography import parse_bibtex
from ..services.exports import format_citation_apa, format_citation_gbt7714
from ..services.folders import create_folder
from ..services.search import build_search_snippet, highlight_text
from ..services.tasks import process_version, recover_stale_processing_versions
from ..services.uploads import create_version
from ..templatetags.library_extras import format_authors, format_pages, friendly_error
from ..views._helpers import _enqueue_processing, _version_token
from ..views.files import _safe_x_accel_uri


class Phase2UpgradesTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.staff = users.objects.create_user(
            "p2-staff",
            password="Safe-password-!2026",
            is_staff=True,
            first_name="志远",
            last_name="陈",
        )
        cls.member = users.objects.create_user(
            "p2-member",
            password="Safe-password-!2026",
            first_name="思齐",
            last_name="林",
        )
        cls.outsider = users.objects.create_user(
            "p2-outsider",
            password="Safe-password-!2026",
        )
        for u in (cls.staff, cls.member, cls.outsider):
            UserAccountState.objects.create(user=u, must_change_password=False)

        cls.group = ArchiveGroup.objects.create(name="具身智能研究组")
        cls.group.members.add(cls.staff, cls.member)
        cls.group.managers.add(cls.staff)
        cls.root_folder = create_folder(cls.group, None, "实验归档", cls.staff)
        cls.child_folder = create_folder(cls.group, cls.root_folder, "Sim2Real", cls.staff)
        cls.category = MaterialCategory.objects.create(name="学术论文")
        cls.journal = Journal.objects.create(
            name="IEEE Transactions on Robotics",
            abbreviation="T-RO",
        )

    def _create_material_with_file(
        self,
        *,
        title="触觉仿真实验记录",
        content=b"0123456789ABCDEFGHIJ",
        filename="sample.txt",
        folder=None,
        uploaded_by=None,
        record_type=Material.RecordType.MATERIAL,
        extracted_text="",
        status=MaterialVersion.Status.READY,
    ):
        owner = uploaded_by or self.staff
        material = Material.objects.create(
            title=title,
            description="用于验证第二阶段检索与并发特性",
            record_type=record_type,
            folder=folder or self.root_folder,
            category=self.category,
            uploaded_by=owner,
        )
        material.groups.add(self.group)
        uploaded = SimpleUploadedFile(filename, content, content_type="application/octet-stream")
        version = create_version(material=material, uploaded_file=uploaded, user=owner, version_number=1)
        version.status = status
        version.extracted_text = extracted_text
        version.save(update_fields=["status", "extracted_text"])
        material.current_version = version
        material.save(update_fields=["current_version"])
        return material, version

    # ------------------------------------------------------------------
    # 1. HTTP Range, ETag/304, 416, Cache-Control & Nginx X-Accel-Redirect
    # ------------------------------------------------------------------
    def test_download_supports_rfc9110_range_etag_304_416_and_private_no_store(self):
        self.client.force_login(self.staff)
        payload = b"0123456789ABCDEFGHIJ"  # 20 bytes
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            material, _ = self._create_material_with_file(content=payload, filename="range_test.bin")
            url = reverse("download_material", args=[material.pk])

            # Full download
            r_full = self.client.get(url)
            self.assertEqual(r_full.status_code, 200)
            self.assertEqual(r_full["Accept-Ranges"], "bytes")
            self.assertIn("private", r_full["Cache-Control"])
            self.assertIn("no-store", r_full["Cache-Control"])
            self.assertEqual(r_full["X-Content-Type-Options"], "nosniff")
            self.assertTrue(r_full.get("ETag"))
            self.assertTrue(r_full.get("Last-Modified"))
            self.assertEqual(b"".join(r_full.streaming_content), payload)
            etag = r_full["ETag"]

            # 304 Not Modified on exact, weak, and wildcard ETag
            for inm in (etag, f"W/{etag}", "*"):
                r_304 = self.client.get(url, HTTP_IF_NONE_MATCH=inm)
                self.assertEqual(r_304.status_code, 304)
                self.assertEqual(r_304["ETag"], etag)
                self.assertIn("private", r_304["Cache-Control"])
                self.assertIn("no-store", r_304["Cache-Control"])

            # Explicit range bytes=0-3
            r_part = self.client.get(url, HTTP_RANGE="bytes=0-3")
            self.assertEqual(r_part.status_code, 206)
            self.assertEqual(r_part["Content-Range"], "bytes 0-3/20")
            self.assertEqual(r_part["Content-Length"], "4")
            self.assertIn("no-store", r_part["Cache-Control"])
            self.assertEqual(b"".join(r_part.streaming_content), b"0123")

            # Open-ended range bytes=15-
            r_open = self.client.get(url, HTTP_RANGE="bytes=15-")
            self.assertEqual(r_open.status_code, 206)
            self.assertEqual(r_open["Content-Range"], "bytes 15-19/20")
            self.assertEqual(b"".join(r_open.streaming_content), b"FGHIJ")

            # Suffix range bytes=-5
            r_suffix = self.client.get(url, HTTP_RANGE="bytes=-5")
            self.assertEqual(r_suffix.status_code, 206)
            self.assertEqual(r_suffix["Content-Range"], "bytes 15-19/20")
            self.assertEqual(b"".join(r_suffix.streaming_content), b"FGHIJ")

            # Unsatisfiable / malformed ranges -> 416
            for bad_range in ("bytes=20-25", "bytes=10-5", "bytes=-0", "bytes=-"):
                r_416 = self.client.get(url, HTTP_RANGE=bad_range)
                self.assertEqual(r_416.status_code, 416, bad_range)
                self.assertEqual(r_416["Content-Range"], "bytes */20")
                self.assertIn("private", r_416["Cache-Control"])
                self.assertIn("no-store", r_416["Cache-Control"])

            # Multi-range falls back to full 200 per RFC 9110
            r_multi = self.client.get(url, HTTP_RANGE="bytes=0-2, 5-7")
            self.assertEqual(r_multi.status_code, 200)
            self.assertEqual(b"".join(r_multi.streaming_content), payload)

            # X-Accel-Redirect mode
            with override_settings(NGINX_X_ACCEL_REDIRECT_PREFIX="/internal-files"):
                r_accel = self.client.get(url)
                self.assertEqual(r_accel.status_code, 200)
                self.assertEqual(r_accel.content, b"")
                self.assertTrue(r_accel["X-Accel-Redirect"].startswith("/internal-files/objects/"))
                self.assertIn("private", r_accel["Cache-Control"])
                self.assertIn("no-store", r_accel["Cache-Control"])

                # Unsatisfiable Range returns 416 directly with Cache-Control intact (not lost behind X-Accel-Redirect)
                r_accel_416 = self.client.get(url, HTTP_RANGE="bytes=100-200")
                self.assertEqual(r_accel_416.status_code, 416)
                self.assertEqual(r_accel_416["Content-Range"], "bytes */20")
                self.assertNotIn("X-Accel-Redirect", r_accel_416)
                self.assertIn("private", r_accel_416["Cache-Control"])
                self.assertIn("no-store", r_accel_416["Cache-Control"])

                # Out-of-bounds Range returns 416 with Cache-Control directly instead of delegating to Nginx
                r_accel_416 = self.client.get(url, HTTP_RANGE="bytes=100-200")
                self.assertEqual(r_accel_416.status_code, 416)
                self.assertEqual(r_accel_416["Content-Range"], "bytes */20")
                self.assertNotIn("X-Accel-Redirect", r_accel_416)
                self.assertIn("private", r_accel_416["Cache-Control"])
                self.assertIn("no-store", r_accel_416["Cache-Control"])

                # Unsatisfiable Range returns 416 directly with private/no-store before X-Accel-Redirect
                r_accel_416 = self.client.get(url, HTTP_RANGE="bytes=100-200")
                self.assertEqual(r_accel_416.status_code, 416)
                self.assertNotIn("X-Accel-Redirect", r_accel_416)
                self.assertEqual(r_accel_416["Content-Range"], "bytes */20")
                self.assertIn("private", r_accel_416["Cache-Control"])
                self.assertIn("no-store", r_accel_416["Cache-Control"])

    def test_safe_x_accel_uri_blocks_path_traversal(self):
        with override_settings(NGINX_X_ACCEL_REDIRECT_PREFIX="/internal-files"):
            self.assertIsNone(_safe_x_accel_uri(SimpleNamespace(name="../etc/passwd")))
            self.assertIsNone(_safe_x_accel_uri(SimpleNamespace(name="objects/../../secret")))
            self.assertEqual(
                _safe_x_accel_uri(SimpleNamespace(name="objects/ab/abcdef")),
                "/internal-files/objects/ab/abcdef",
            )

    def test_preview_content_supports_range_for_pdf(self):
        self.client.force_login(self.staff)
        pdf_bytes = b"%PDF-1.4\n%fake pdf stream payload for byte range test 1234567890\n%%EOF"
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            material, _ = self._create_material_with_file(content=pdf_bytes, filename="paper.pdf")
            url = reverse("preview_content", args=[material.pk])
            resp = self.client.get(url, HTTP_RANGE="bytes=0-7")
            self.assertEqual(resp.status_code, 206)
            self.assertEqual(b"".join(resp.streaming_content), b"%PDF-1.4")
            self.assertEqual(resp["Content-Type"], "application/pdf")
            self.assertIn("private", resp["Cache-Control"])
            self.assertIn("no-store", resp["Cache-Control"])
            self.assertEqual(resp["X-Frame-Options"], "SAMEORIGIN")

    # ------------------------------------------------------------------
    # 2. Optimistic Concurrency Control (Material Edit & Folder Rename/Move)
    # ------------------------------------------------------------------
    def test_edit_material_optimistic_lock_conflict_and_force_overwrite(self):
        self.client.force_login(self.staff)
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            material, _ = self._create_material_with_file(title="初始标题")
            edit_url = reverse("edit_material", args=[material.pk])

            # Capture stale token before concurrent update
            stale_token = _version_token(material.updated_at)
            # Simulate another member updating the material
            Material.objects.filter(pk=material.pk).update(
                title="他人已更新的标题",
                updated_at=material.updated_at + timedelta(seconds=5),
            )

            post_data = {
                "title": "我的过时修改",
                "description": "冲突说明",
                "record_type": Material.RecordType.MATERIAL,
                "category": self.category.pk,
                "groups": [self.group.pk],
                "tags": "test",
                "expected_updated_at": stale_token,
            }
            conflict_resp = self.client.post(edit_url, post_data)
            self.assertEqual(conflict_resp.status_code, 409)
            self.assertContains(conflict_resp, "并发编辑冲突", status_code=409)
            material.refresh_from_db()
            self.assertEqual(material.title, "他人已更新的标题")

            # Force overwrite resolves conflict intentionally
            post_data["force_overwrite"] = "1"
            force_resp = self.client.post(edit_url, post_data)
            self.assertRedirects(force_resp, reverse("material_detail", args=[material.pk]))
            material.refresh_from_db()
            self.assertEqual(material.title, "我的过时修改")

            # Backward-compatible POST without expected_updated_at still works
            compat_data = {**post_data, "title": "兼容无令牌更新"}
            compat_data.pop("expected_updated_at")
            compat_data.pop("force_overwrite")
            compat_resp = self.client.post(edit_url, compat_data)
            self.assertRedirects(compat_resp, reverse("material_detail", args=[material.pk]))
            material.refresh_from_db()
            self.assertEqual(material.title, "兼容无令牌更新")

    def test_folder_rename_and_move_optimistic_lock_conflict(self):
        self.client.force_login(self.staff)
        folder = create_folder(self.group, self.root_folder, "待重命名目录", self.staff)
        stale_token = _version_token(folder.updated_at)
        Folder.objects.filter(pk=folder.pk).update(
            name="并发已改名目录",
            updated_at=folder.updated_at + timedelta(seconds=5),
        )

        rename_url = reverse("folder_rename", args=[self.group.pk, folder.pk])
        r_conflict = self.client.post(
            rename_url,
            {"name": "旧表单改名", "description": "", "expected_updated_at": stale_token},
        )
        self.assertEqual(r_conflict.status_code, 409)
        self.assertContains(r_conflict, "并发修改冲突", status_code=409)
        folder.refresh_from_db()
        self.assertEqual(folder.name, "并发已改名目录")

        r_force = self.client.post(
            rename_url,
            {
                "name": "强制覆盖目录名",
                "description": "",
                "expected_updated_at": stale_token,
                "force_overwrite": "1",
            },
        )
        self.assertRedirects(r_force, reverse("folder_browse", args=[self.group.pk, folder.pk]))
        folder.refresh_from_db()
        self.assertEqual(folder.name, "强制覆盖目录名")

        # Move conflict check
        folder.refresh_from_db()
        stale_move_token = _version_token(folder.updated_at)
        Folder.objects.filter(pk=folder.pk).update(updated_at=folder.updated_at + timedelta(seconds=5))
        move_url = reverse("folder_move", args=[self.group.pk, folder.pk])
        r_move_conflict = self.client.post(
            move_url,
            {"parent": "", "expected_updated_at": stale_move_token},
        )
        self.assertEqual(r_move_conflict.status_code, 409)

    # ------------------------------------------------------------------
    # 3. RQ Hardening: Idempotency, Zombie Recovery, Backpressure
    # ------------------------------------------------------------------
    def test_process_version_idempotent_skip_still_reindexes(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            material, version = self._create_material_with_file(
                content=b"hello world",
                filename="notes.txt",
                extracted_text="already extracted text",
                status=MaterialVersion.Status.READY,
            )
            with (
                patch("library.services.tasks.Path") as mock_path,
                patch("library.tasks.index_version") as mock_index,
            ):
                result = process_version(version.pk)
            self.assertEqual(result, MaterialVersion.Status.READY)
            mock_path.assert_not_called()
            mock_index.assert_called_once_with(version)

    def test_recover_stale_processing_versions_and_staff_endpoint(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            _, stale_v = self._create_material_with_file(
                title="超时僵死版本",
                status=MaterialVersion.Status.PROCESSING,
            )
            _, fresh_v = self._create_material_with_file(
                title="正在处理中的新版本",
                status=MaterialVersion.Status.PROCESSING,
            )
            old_ts = timezone.now() - timedelta(minutes=90)
            MaterialVersion.objects.filter(pk=stale_v.pk).update(updated_at=old_ts)

            # Regular member gets 404 on staff recovery endpoint
            self.client.force_login(self.member)
            self.assertEqual(self.client.post(reverse("recover_stale_tasks")).status_code, 404)

            # Staff triggers recovery
            self.client.force_login(self.staff)
            resp = self.client.post(reverse("recover_stale_tasks"))
            self.assertRedirects(resp, reverse("system_status"))
            stale_v.refresh_from_db()
            fresh_v.refresh_from_db()
            self.assertEqual(stale_v.status, MaterialVersion.Status.FAILED)
            self.assertIn("超时", stale_v.error_message)
            self.assertEqual(fresh_v.status, MaterialVersion.Status.PROCESSING)

            # Idempotent second call recovers 0
            self.assertEqual(recover_stale_processing_versions(stale_minutes=30), 0)

    def test_rq_backpressure_marks_version_failed_when_queue_saturated(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(
                MEDIA_ROOT=Path(tmpdir),
                DEV_SYNC_FILE_PROCESSING=False,
                RQ_MAX_QUEUE_DEPTH=5,
            ),
        ):
            _, version = self._create_material_with_file(
                title="背压测试文件",
                status=MaterialVersion.Status.PENDING,
            )
            with patch("library.views._helpers._rq_queue_depth", return_value=5):
                _enqueue_processing(version.pk)
            version.refresh_from_db()
            self.assertEqual(version.status, MaterialVersion.Status.FAILED)
            self.assertIn("繁忙", version.error_message)

    # ------------------------------------------------------------------
    # 4. Search Highlighting, XSS Safety & Active Filter Chips
    # ------------------------------------------------------------------
    def test_search_highlight_xss_safe_and_snippet_parity(self):
        highlighted = highlight_text("<script>alert(1)</script> Tactile Control", "tactile")
        self.assertNotIn("<script>", highlighted)
        self.assertIn("&lt;script&gt;", highlighted)
        self.assertIn('<mark class="search-hl">Tactile</mark>', highlighted)

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            material, version = self._create_material_with_file(
                title="Bimanual Tactile Manipulation",
                extracted_text="Differentiable tactile simulation enables zero-shot transfer.",
            )
            snippet, source = build_search_snippet(material, "tactile", extracted_text=version.extracted_text)
            self.assertEqual(source, "正文")
            self.assertIn('<mark class="search-hl">tactile</mark>', snippet)

            self.client.force_login(self.staff)
            resp = self.client.get(reverse("home"), {"q": "tactile", "category": str(self.category.pk)})
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, '<mark class="search-hl">Tactile</mark>')
            chips = resp.context["active_filter_chips"]
            self.assertEqual(len(chips), 2)
            # Removing q chip preserves category filter
            q_chip = next(c for c in chips if c["key"] == "q")
            self.assertIn(f"category={self.category.pk}", q_chip["remove_url"])
            self.assertNotIn("q=tactile", q_chip["remove_url"])

            resp_body = self.client.get(reverse("home"), {"q": "simulation", "category": str(self.category.pk)})
            self.assertEqual(resp_body.status_code, 200)
            self.assertContains(resp_body, '<mark class="search-hl">simulation</mark>')

    # ------------------------------------------------------------------
    # 5. Enhanced BibTeX, GB/T 7714, APA Citations & Friendly Error Filter
    # ------------------------------------------------------------------
    def test_bibtex_latex_cleanup_warnings_and_citation_formats(self):
        raw = r"""
        @article{chen2026tactile,
          title = {Differentiable {Tactile} Control \& Sim2Real},
          author = {Chen, Zhiyuan and M\"{u}ller, Anna},
          journal = {IEEE Transactions on Robotics},
          volume = {42},
          number = {2},
          pages = {412--428},
          doi = {10.1109/TRO.2026.1048219}
        }
        """
        parsed = parse_bibtex(raw)
        self.assertEqual(parsed["entry_type"], "article")
        self.assertEqual(parsed["citation_key"], "chen2026tactile")
        self.assertIn("Tactile Control & Sim2Real", parsed["title"])
        self.assertIn("ü", parsed["authors"])
        self.assertTrue(any("年份" in w for w in parsed["warnings"]))

        # Verify citation formatters & template filters
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            material, _ = self._create_material_with_file(
                title="Differentiable Tactile Control",
                record_type=Material.RecordType.PUBLICATION,
            )
            PublicationMetadata.objects.create(
                material=material,
                authors="Chen, Zhiyuan and Lin, Siqi",
                journal=self.journal,
                journal_name=self.journal.name,
                publication_year=2026,
                volume="42",
                issue="2",
                pages="412--428",
                doi="10.1109/TRO.2026.1048219",
            )
            gbt = format_citation_gbt7714(material)
            apa = format_citation_apa(material)
            self.assertIn("[J]", gbt)
            self.assertIn("2026, 42(2): 412–428", gbt)
            self.assertIn("(2026).", apa)
            self.assertIn("42(2), 412–428", apa)
            self.assertIn("https://doi.org/10.1109/TRO.2026.1048219", apa)

        self.assertEqual(format_authors("Chen, Zhiyuan and Lin, Siqi"), "Chen, Zhiyuan · Lin, Siqi")
        self.assertEqual(format_pages("412--428"), "412–428")
        self.assertEqual(
            friendly_error("文件解析失败：ValueError（文件头签名与扩展名不匹配）"),
            "文件解析失败：文件头签名与扩展名不匹配",
        )

    def test_friendly_error_masks_bare_python_exception_names(self):
        from library.templatetags.library_extras import friendly_error

        self.assertEqual(friendly_error("文件解析失败：ValueError"), "文件解析失败")
        self.assertEqual(friendly_error("文件解析失败：BadZipFile"), "文件解析失败")
        self.assertEqual(friendly_error("文件解析失败：RuntimeError"), "文件解析失败")
        self.assertEqual(
            friendly_error("ValueError"),
            "文件解析或转换未通过，请重试或下载原件检查。",
        )
        self.assertEqual(
            friendly_error("文件解析失败：ValueError（文件头签名与扩展名不匹配）"),
            "文件解析失败：文件头签名与扩展名不匹配",
        )

    # ------------------------------------------------------------------
    # 6. Recycle Bin Filtering, Batch Restore, Shared-Blob-Safe Purge & Undo
    # ------------------------------------------------------------------
    def test_soft_delete_undo_session_and_recycle_bin_batch_restore_and_safe_purge(self):
        self.client.force_login(self.staff)
        shared_bytes = b"shared-content-blob-for-dedup-verification"
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            mat_active, ver_active = self._create_material_with_file(
                title="仍有效引用共享对象",
                content=shared_bytes,
                filename="shared_a.txt",
            )
            mat_del_1, ver_del_1 = self._create_material_with_file(
                title="待恢复软删除资料",
                content=b"unique-restore-payload",
                filename="restore_me.txt",
            )
            mat_del_2, ver_del_2 = self._create_material_with_file(
                title="待清理共享对象资料",
                content=shared_bytes,
                filename="shared_b.txt",
            )
            self.assertEqual(ver_active.stored_file_id, ver_del_2.stored_file_id)

            # Soft-delete sets undo session payload, rendered once on home and then popped
            del_resp = self.client.post(reverse("delete_material", args=[mat_del_1.pk]))
            self.assertEqual(del_resp.status_code, 302)
            self.assertIn("undo_deleted_material", self.client.session)

            # Visiting home renders Undo button once and consumes session flag
            home_resp = self.client.get(reverse("home"))
            self.assertContains(home_resp, "撤销移入回收站")
            self.assertNotIn("undo_deleted_material", self.client.session)

            # Soft-delete second material and a folder
            self.client.post(reverse("delete_material", args=[mat_del_2.pk]))
            del_folder = create_folder(self.group, self.root_folder, "废弃目录", self.staff)
            self.client.post(
                reverse("folder_delete", args=[self.group.pk, del_folder.pk]),
                {"confirmed": "yes"},
            )

            # Recycle bin type & search filters
            r_mat_only = self.client.get(reverse("recycle_bin"), {"type": "materials", "q": "待恢复"})
            self.assertEqual(r_mat_only.status_code, 200)
            self.assertEqual(len(r_mat_only.context["materials"]), 1)
            self.assertEqual(len(r_mat_only.context["folders"]), 0)

            r_folder_only = self.client.get(reverse("recycle_bin"), {"type": "folders"})
            self.assertEqual(len(r_folder_only.context["folders"]), 1)

            # Batch restore mat_del_1
            batch_url = reverse("recycle_bin_batch")
            r_restore = self.client.post(
                batch_url,
                {"operation": "restore_materials", "materials": [mat_del_1.pk]},
            )
            self.assertRedirects(r_restore, reverse("recycle_bin"))
            mat_del_1.refresh_from_db()
            self.assertIsNone(mat_del_1.deleted_at)

            # Purge without confirmation is rejected
            self.client.post(
                batch_url,
                {"operation": "purge_materials", "materials": [mat_del_2.pk]},
            )
            self.assertTrue(Material.objects.filter(pk=mat_del_2.pk).exists())

            # Confirmed purge removes mat_del_2 but PRESERVES shared StoredFile & blob!
            self.client.post(
                batch_url,
                {"operation": "purge_materials", "materials": [mat_del_2.pk], "confirmed": "yes"},
            )
            self.assertFalse(Material.objects.filter(pk=mat_del_2.pk).exists())
            self.assertTrue(StoredFile.objects.filter(pk=ver_active.stored_file_id).exists())
            self.assertTrue(Path(ver_active.original_file.path).is_file())

            # Confirmed folder purge deletes folder
            self.client.post(
                batch_url,
                {"operation": "purge_folder", "folder_id": del_folder.pk, "confirmed": "yes"},
            )
            self.assertFalse(Folder.objects.filter(pk=del_folder.pk).exists())

    # ------------------------------------------------------------------
    # 7. AJAX JSON Upload Mode & Batch Tracking Filters
    # ------------------------------------------------------------------
    def test_ajax_json_upload_and_batch_detail_status_filter(self):
        self.client.force_login(self.staff)
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(
                MEDIA_ROOT=Path(tmpdir),
                DEV_SYNC_FILE_PROCESSING=True,
            ),
        ):
            # Missing group returns HTTP 400 JSON
            f1 = SimpleUploadedFile("demo.txt", b"hello ajax queue", content_type="text/plain")
            r_err = self.client.post(
                reverse("upload"),
                {"files": [f1], "record_type": Material.RecordType.MATERIAL},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r_err.status_code, 400)
            err_body = json.loads(r_err.content)
            self.assertFalse(err_body["ok"])
            self.assertTrue(err_body["errors"])

            # Valid AJAX JSON upload
            f2 = SimpleUploadedFile("demo_ok.txt", b"hello ajax queue ok", content_type="text/plain")
            r_ok = self.client.post(
                reverse("upload"),
                {
                    "files": [f2],
                    "record_type": Material.RecordType.MATERIAL,
                    "groups": [self.group.pk],
                    "folder": str(self.root_folder.pk),
                },
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r_ok.status_code, 200)
            ok_body = json.loads(r_ok.content)
            self.assertTrue(ok_body["ok"])
            self.assertEqual(ok_body["success_count"], 1)
            self.assertEqual(ok_body["failed_count"], 0)
            self.assertTrue(ok_body["batch_url"].startswith("/batches/"))

            # Batch detail status filter + reupload_url + my_upload_batches counts
            batch = UploadBatch.objects.order_by("-pk").first()
            UploadBatchItem.objects.create(
                batch=batch,
                original_name="bad.pdf",
                status=MaterialVersion.Status.FAILED,
                error_message="模拟失败明细",
            )
            r_failed = self.client.get(reverse("upload_batch_detail", args=[batch.pk]), {"status": "failed"})
            self.assertEqual(r_failed.status_code, 200)
            self.assertEqual(len(r_failed.context["items"]), 1)
            self.assertEqual(r_failed.context["failed_count"], 1)
            self.assertIn(f"folder={self.root_folder.pk}", r_failed.context["reupload_url"])

            r_history = self.client.get(reverse("my_upload_batches"))
            self.assertEqual(r_history.status_code, 200)
            self.assertContains(r_history, "bad.pdf" if False else "1 失败")

    # ------------------------------------------------------------------
    # 8. Code-Review Hardening Regressions (Range DoS/If-Range, 409 Form Preserve,
    #    Purge Subfolder Safety, RQ Active Processing Skip, LaTeX \cite Safety)
    # ------------------------------------------------------------------
    def test_code_review_hardening_regressions(self):
        self.client.force_login(self.staff)
        payload = b"0123456789ABCDEFGHIJ"
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            material, version = self._create_material_with_file(content=payload, filename="hardening.bin")
            url = reverse("download_material", args=[material.pk])

            # Case-insensitive BYTES= range works
            r_upper = self.client.get(url, HTTP_RANGE="BYTES=0-3")
            self.assertEqual(r_upper.status_code, 206)
            self.assertEqual(b"".join(r_upper.streaming_content), b"0123")

            # Huge 5000-digit Range header does NOT crash 500 (returns 416)
            r_dos = self.client.get(url, HTTP_RANGE="bytes=0-" + ("9" * 5000))
            self.assertEqual(r_dos.status_code, 416)

            # If-Range mismatch falls back to full 200 instead of mismatched 206
            r_if_mismatch = self.client.get(url, HTTP_RANGE="bytes=0-3", HTTP_IF_RANGE='"stale-etag"')
            self.assertEqual(r_if_mismatch.status_code, 200)
            self.assertEqual(b"".join(r_if_mismatch.streaming_content), payload)

            # Active PROCESSING version is skipped by duplicate RQ delivery
            MaterialVersion.objects.filter(pk=version.pk).update(
                status=MaterialVersion.Status.PROCESSING,
                updated_at=timezone.now(),
            )
            with patch("library.services.tasks.Path") as mock_path:
                res = process_version(version.pk)
            self.assertEqual(res, MaterialVersion.Status.PROCESSING)
            mock_path.assert_not_called()

        # Folder 409 preserves user's submitted name rather than overwriting with latest_folder.name
        folder = create_folder(self.group, self.root_folder, "原始名称", self.staff)
        stale_token = _version_token(folder.updated_at)
        Folder.objects.filter(pk=folder.pk).update(
            name="并发他人修改名",
            updated_at=folder.updated_at + timedelta(seconds=5),
        )
        r_409 = self.client.post(
            reverse("folder_rename", args=[self.group.pk, folder.pk]),
            {"name": "我提交的新名称", "description": "我的说明", "expected_updated_at": stale_token},
        )
        self.assertEqual(r_409.status_code, 409)
        self.assertContains(r_409, 'value="我提交的新名称"', status_code=409)
        self.assertContains(r_409, "并发他人修改名", status_code=409)

        # purge_folder with earlier-deleted child subfolder safely rejects instead of ProtectedError 500
        parent_f = create_folder(self.group, self.root_folder, "父目录待删", self.staff)
        child_f = create_folder(self.group, parent_f, "早先删除的子目录", self.staff)
        self.client.post(reverse("folder_delete", args=[self.group.pk, child_f.pk]), {"confirmed": "yes"})
        self.client.post(reverse("folder_delete", args=[self.group.pk, parent_f.pk]), {"confirmed": "yes"})
        r_purge = self.client.post(
            reverse("recycle_bin_batch"),
            {"operation": "purge_folder", "folder_id": parent_f.pk, "confirmed": "yes"},
            follow=True,
        )
        self.assertEqual(r_purge.status_code, 200)
        self.assertContains(r_purge, "子目录")
        self.assertTrue(Folder.objects.filter(pk=parent_f.pk).exists())

        # LaTeX \cite is not mangled by cedilla regex, while \c{c} -> ç
        parsed = parse_bibtex(r"@article{k1, title={See \cite{ref} and Fran\c{c}ois}, year={2026}}")
        self.assertIn(r"\cite", parsed["title"])
        self.assertIn("François", parsed["title"])
