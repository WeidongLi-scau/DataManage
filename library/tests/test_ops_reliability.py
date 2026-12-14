from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
import threading
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.datastructures import MultiValueDict
from pypdf import PdfWriter

from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    GroupMembership,
    Material,
    MaterialVersion,
    Notification,
    NotificationWebhook,
    UserAccountState,
)
from library.services.ocr import OCRResult
from library.services.tasks import _enrich_office_text_from_preview_pdf, ocr_office_preview_task, process_version
from library.services.watermark import (
    apply_pdf_watermark_to_file,
    get_or_build_watermarked_pdf_file,
    is_watermark_disk_cache_enabled,
    prune_watermark_disk_cache,
    resolve_watermark_cache_dir,
)
from library.views.management import _has_sensitivity_name_mismatch
from library.views.system import _build_config_overview_matrix, _read_backup_status

User = get_user_model()


def _make_blank_pdf_bytes(*, pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=400, height=500)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


class _BoundedReadSpyFile:
    """In-memory upload stub recording read() sizes and spoofing .size if desired."""

    def __init__(self, name: str, payload: bytes, *, reported_size: int | None = None):
        self.name = name
        self._buf = BytesIO(payload)
        self.size = len(payload) if reported_size is None else reported_size
        self.read_calls: list[int | None] = []

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._buf.seek(offset, whence)

    def read(self, size: int | None = -1) -> bytes:
        self.read_calls.append(size)
        return self._buf.read(size)


class OpsReliabilityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(
            username="ops_rel_admin",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(user=self.admin, must_change_password=False)

        self.ops_admin = User.objects.create_user(username="ops_rel_ops", password="Password123!")
        UserAccountState.objects.create(
            user=self.ops_admin,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
        )

        self.auditor = User.objects.create_user(username="ops_rel_aud", password="Password123!")
        UserAccountState.objects.create(
            user=self.auditor,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.AUDITOR,
        )

        self.group = ArchiveGroup.objects.create(name="Ops Reliability Group", is_public=False, is_active=True)
        self.secret_group = ArchiveGroup.objects.create(
            name="Top Secret Ops Group",
            is_public=False,
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
        )

    def tearDown(self):
        cache.clear()

    def test_settings_defaults_declared(self):
        self.assertEqual(settings.BACKUP_STALE_HOURS, 36)
        self.assertEqual(settings.MAINTENANCE_STALE_HOURS, 24)
        self.assertEqual(settings.SYSTEM_OPS_MAX_QUEUE_DEPTH, 500)

    def test_webhook_test_ping_blocked_when_disabled_zero_outbound_html_and_json(self):
        hook = NotificationWebhook.objects.create(
            name="Disabled Test Hook",
            provider=NotificationWebhook.Provider.GENERIC_JSON,
            url="https://hooks.example.com/secret-token-path",
            secret="super_secret_webhook_key",
            group=self.group,
            event_types=[Notification.Kind.MENTION],
            is_active=True,
            created_by=self.admin,
        )
        wh_url = reverse("manage_webhooks")
        self.client.force_login(self.admin)

        with (
            override_settings(NOTIFICATION_WEBHOOK_ENABLED=False),
            mock.patch("library.views.notifications.requests.post") as post_mock,
            mock.patch("requests.Session.post") as sess_post_mock,
        ):
            html_resp = self.client.post(
                wh_url,
                {"action": "test_ping", "webhook_id": str(hook.pk)},
            )
            self.assertEqual(html_resp.status_code, 403)
            post_mock.assert_not_called()
            sess_post_mock.assert_not_called()
            self.assertIn("NOTIFICATION_WEBHOOK_ENABLED", html_resp.content.decode("utf-8"))

            json_resp = self.client.post(
                wh_url,
                {"action": "test_ping", "webhook_id": str(hook.pk)},
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(json_resp.status_code, 403)
            post_mock.assert_not_called()
            sess_post_mock.assert_not_called()
            payload = json_resp.json()
            self.assertFalse(payload["ok"])
            self.assertIn("NOTIFICATION_WEBHOOK_ENABLED", payload["error"])

        logs = list(
            AuditLog.objects.filter(
                action="notification.webhook.test_ping",
                object_id=str(hook.pk),
            )
        )
        self.assertEqual(len(logs), 2)
        for entry in logs:
            serialized = json.dumps(entry.details, ensure_ascii=False)
            self.assertEqual(entry.details.get("status"), "blocked_disabled")
            self.assertNotIn("secret-token-path", serialized)
            self.assertNotIn("super_secret_webhook_key", serialized)

    def test_watermark_resolver_config_matrix_and_concurrent_single_flight_flock(self):
        raw_pdf = _make_blank_pdf_bytes(pages=2)
        sha = hashlib.sha256(raw_pdf).hexdigest()

        with tempfile.TemporaryDirectory() as tmpdir:
            media_root = Path(tmpdir)
            with override_settings(
                MEDIA_ROOT=media_root,
                WATERMARK_DISK_CACHE_DIR="",
                WATERMARK_DISK_CACHE_TTL_SECONDS=300,
            ):
                self.assertEqual(resolve_watermark_cache_dir(), media_root / "_watermark_cache")
                self.assertTrue(is_watermark_disk_cache_enabled())
                matrix = {row["key"]: row for row in _build_config_overview_matrix()}
                self.assertTrue(matrix["watermark_cache"]["enabled"])
                self.assertEqual(matrix["watermark_cache"]["status_label"], "已启用")

            with override_settings(
                MEDIA_ROOT=media_root,
                WATERMARK_DISK_CACHE_DIR="",
                WATERMARK_DISK_CACHE_TTL_SECONDS=0,
            ):
                self.assertFalse(is_watermark_disk_cache_enabled())
                matrix_off = {row["key"]: row for row in _build_config_overview_matrix()}
                self.assertFalse(matrix_off["watermark_cache"]["enabled"])

            src = media_root / "source.pdf"
            src.write_bytes(raw_pdf)

            render_lock = threading.Lock()
            render_calls = 0
            barrier = threading.Barrier(4)

            def counting_apply(source_path, output_path, **kwargs):
                nonlocal render_calls
                with render_lock:
                    render_calls += 1
                return apply_pdf_watermark_to_file(source_path, output_path, **kwargs)

            with (
                override_settings(
                    MEDIA_ROOT=media_root,
                    WATERMARK_DISK_CACHE_DIR="",
                    WATERMARK_DISK_CACHE_TTL_SECONDS=300,
                ),
                mock.patch("library.services.watermark.apply_pdf_watermark_to_file", side_effect=counting_apply),
            ):

                def worker(_idx: int) -> tuple[Path, bytes]:
                    barrier.wait(timeout=5)
                    cached_path = get_or_build_watermarked_pdf_file(
                        src,
                        file_sha256=sha,
                        watermark_identity="user:42:concurrent",
                        username="concurrent_user",
                    )
                    return cached_path, cached_path.read_bytes()

                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(worker, range(4)))

                self.assertEqual(render_calls, 1)
                paths = {r[0] for r in results}
                blobs = {r[1] for r in results}
                self.assertEqual(len(paths), 1)
                self.assertEqual(len(blobs), 1)
                cache_dir = media_root / "_watermark_cache"
                self.assertEqual(list(cache_dir.glob("*.pdf.tmp")), [])
                self.assertEqual(len(list(cache_dir.glob("*.lock"))), 1)
                prune_stats = prune_watermark_disk_cache(ttl_seconds=0, max_bytes=0)
                self.assertEqual(prune_stats["removed_files"], 1)

    def test_journal_import_preflight_bounded_read_rejects_over_5mb(self):
        from library.services.journal_rankings import MAX_JOURNAL_IMPORT_BYTES

        self.client.force_login(self.admin)
        oversized = b"name,issn\n" + (b"a" * MAX_JOURNAL_IMPORT_BYTES)
        # Reported size is small to exercise the bounded read(MAX_JOURNAL_IMPORT_BYTES + 1) guard directly
        spy_upload = _BoundedReadSpyFile("oversized.csv", oversized, reported_size=128)

        with mock.patch("library.views.management.import_journals_csv_xlsx") as import_mock:
            rf = RequestFactory().post(reverse("manage_journals"), {"action": "import_preview"})
            _ = rf.POST
            rf.user = self.admin
            rf._files = MultiValueDict({"journal_file": [spy_upload]})
            from django.contrib.messages.storage.fallback import FallbackStorage

            rf.session = self.client.session
            rf._messages = FallbackStorage(rf)

            from library.views.management import manage_journals

            resp = manage_journals(rf)
            self.assertEqual(resp.status_code, 200)
            import_mock.assert_not_called()
            self.assertEqual(spy_upload.read_calls, [MAX_JOURNAL_IMPORT_BYTES + 1])
            msgs = [str(m) for m in rf._messages]
            self.assertTrue(any("5 MB" in msg for msg in msgs))

        # Standard HTTP upload exceeding 5 MB via client is also rejected cleanly before parsing
        big_file = SimpleUploadedFile("big.csv", b"x" * (MAX_JOURNAL_IMPORT_BYTES + 64), content_type="text/csv")
        with mock.patch("library.views.management.import_journals_csv_xlsx") as import_mock:
            r_http = self.client.post(
                reverse("manage_journals"),
                {"action": "import_preview", "journal_file": big_file},
            )
            self.assertEqual(r_http.status_code, 200)
            import_mock.assert_not_called()
            self.assertIn("5 MB", r_http.content.decode("utf-8"))

    def test_sensitivity_keywords_expansion_and_group_sod_delegation(self):
        for name in (
            "受限科研组",
            "私密存档",
            "隐私数据",
            "内部材料",
            "Restricted Lab",
            "Private Vault",
            "Internal Ops",
        ):
            grp = ArchiveGroup(name=name, sensitivity=ArchiveGroup.Sensitivity.NORMAL)
            self.assertTrue(_has_sensitivity_name_mismatch(grp), msg=f"Expected mismatch for {name}")

        non_normal = ArchiveGroup(name="Restricted Lab", sensitivity=ArchiveGroup.Sensitivity.CONFIDENTIAL)
        self.assertFalse(_has_sensitivity_name_mismatch(non_normal))

        mismatch_grp = ArchiveGroup.objects.create(
            name="Restricted Dataset",
            is_public=False,
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.NORMAL,
        )

        self.client.force_login(self.admin)
        r_groups = self.client.get(reverse("manage_groups"))
        self.assertEqual(r_groups.status_code, 200)
        self.assertIn(mismatch_grp, r_groups.context["sensitivity_mismatch_groups"])

        r_sys = self.client.get(reverse("system_status"))
        self.assertEqual(r_sys.status_code, 200)
        self.assertIn(mismatch_grp, r_sys.context["sensitivity_mismatch_groups"])
        self.assertIn("Restricted Dataset", r_sys.content.decode("utf-8"))

        # SoD in group_membership_manage cleanly blocks restricted security roles on SECRET groups
        membership_url = reverse("group_membership_manage", args=[self.secret_group.pk])
        r_sod = self.client.post(
            membership_url,
            {"action": "set_role", "user_id": str(self.auditor.pk), "role": GroupMembership.Role.VIEWER},
            follow=True,
        )
        self.assertEqual(r_sod.status_code, 200)
        self.assertFalse(GroupMembership.objects.filter(group=self.secret_group, user=self.auditor).exists())

    def test_system_status_backup_staleness_maintenance_heartbeat_and_csp(self):
        self.client.force_login(self.admin)
        sys_url = reverse("system_status")

        with tempfile.TemporaryDirectory() as tmpdir:
            missing_status_path = Path(tmpdir) / "missing_status.json"
            with override_settings(
                BACKUP_STATUS_FILE=missing_status_path, BACKUP_STALE_HOURS=36, MAINTENANCE_STALE_HOURS=24
            ):
                self.assertIsNone(_read_backup_status())
                r_missing = self.client.get(sys_url)
                self.assertEqual(r_missing.status_code, 200)
                html_missing = r_missing.content.decode("utf-8")
                self.assertIn("缺少备份状态", html_missing)
                self.assertIn("缺少心跳记录", html_missing)
                self.assertIn("maintenance", html_missing)
                self.assertIsNone(re.search(r"\son[a-z]+\s*=", html_missing, re.IGNORECASE))
                self.assertIsNone(re.search(r"\sstyle\s*=", html_missing, re.IGNORECASE))

            stale_path = Path(tmpdir) / "stale_status.json"
            stale_ts = (timezone.now() - timedelta(hours=40)).isoformat()
            stale_path.write_text(
                json.dumps({"ok": True, "status": "ok", "finished_at": stale_ts, "mode": "sqlite", "bytes": 2048}),
                encoding="utf-8",
            )
            old_maint = AuditLog.objects.create(
                actor=None,
                action="system.maintenance",
                object_type="System",
                object_id="maintenance",
                details={"dry_run": False},
            )
            AuditLog.objects.filter(pk=old_maint.pk).update(created_at=timezone.now() - timedelta(hours=30))

            with override_settings(BACKUP_STATUS_FILE=stale_path, BACKUP_STALE_HOURS=36, MAINTENANCE_STALE_HOURS=24):
                parsed = _read_backup_status()
                self.assertIsNotNone(parsed)
                self.assertTrue(parsed["is_stale"])
                self.assertGreater(parsed["age_hours"], 36)
                r_stale = self.client.get(sys_url)
                html_stale = r_stale.content.decode("utf-8")
                self.assertIn("校验通过（已过期）", html_stale)
                self.assertIn("心跳已过期", html_stale)
                self.assertNotIn('processing-pill ready">校验通过', html_stale)

            fresh_path = Path(tmpdir) / "fresh_status.json"
            fresh_ts = (timezone.now() - timedelta(hours=2)).isoformat()
            fresh_path.write_text(
                json.dumps({"ok": True, "timestamp": fresh_ts, "mode": "postgres", "bytes": 4096}),
                encoding="utf-8",
            )
            AuditLog.objects.create(
                actor=None,
                action="system.maintenance",
                object_type="System",
                object_id="maintenance",
                details={"dry_run": False},
            )
            with override_settings(BACKUP_STATUS_FILE=fresh_path, BACKUP_STALE_HOURS=36, MAINTENANCE_STALE_HOURS=24):
                parsed_fresh = _read_backup_status()
                self.assertFalse(parsed_fresh["is_stale"])
                r_fresh = self.client.get(sys_url)
                html_fresh = r_fresh.content.decode("utf-8")
                self.assertIn("运行正常", html_fresh)
                self.assertNotIn("校验通过（已过期）", html_fresh)

    def test_system_ops_queue_depth_guard_and_60s_cooldown(self):
        folder = Folder.objects.create(group=self.group, name="SysOps", normalized_name="sysops", created_by=self.admin)
        mat = Material.objects.create(title="Empty PDF", folder=folder, uploaded_by=self.admin)
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile("scan.pdf", _make_blank_pdf_bytes(), content_type="application/pdf"),
            original_name="scan.pdf",
            extension=".pdf",
            file_size=128,
            sha256="d" * 64,
            extracted_text="",
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])

        sys_url = reverse("system_status")
        self.client.force_login(self.ops_admin)
        fake_ocr_q = mock.MagicMock()

        for action in ("reindex_pdf_pages", "ocr_backfill"):
            cache.clear()
            fake_ocr_q.enqueue.reset_mock()
            with (
                override_settings(
                    DEV_SYNC_FILE_PROCESSING=False,
                    SYSTEM_OPS_MAX_QUEUE_DEPTH=50,
                    RQ_QUEUES={
                        "default": {"URL": "redis://127.0.0.1:6379/0"},
                        "ocr": {"URL": "redis://127.0.0.1:6379/0"},
                    },
                ),
                mock.patch("library.views._helpers._rq_queue_depth", return_value=50),
                mock.patch("django_rq.get_queue", return_value=fake_ocr_q),
            ):
                r_full = self.client.post(sys_url, {"action": action, "confirm_ops": "1"}, follow=True)
                self.assertEqual(r_full.status_code, 200)
                fake_ocr_q.enqueue.assert_not_called()
                self.assertIn("积压", r_full.content.decode("utf-8"))

            with (
                override_settings(
                    DEV_SYNC_FILE_PROCESSING=False,
                    SYSTEM_OPS_MAX_QUEUE_DEPTH=50,
                    RQ_QUEUES={
                        "default": {"URL": "redis://127.0.0.1:6379/0"},
                        "ocr": {"URL": "redis://127.0.0.1:6379/0"},
                    },
                ),
                mock.patch("library.views._helpers._rq_queue_depth", return_value=5),
                mock.patch("django_rq.get_queue", return_value=fake_ocr_q),
            ):
                r_first = self.client.post(sys_url, {"action": action, "confirm_ops": "1"})
                self.assertEqual(r_first.status_code, 302)
                self.assertEqual(fake_ocr_q.enqueue.call_count, 1)

                r_second = self.client.post(sys_url, {"action": action, "confirm_ops": "1"}, follow=True)
                self.assertEqual(r_second.status_code, 200)
                self.assertEqual(fake_ocr_q.enqueue.call_count, 1)
                self.assertIn("60 秒", r_second.content.decode("utf-8"))

    def test_office_preview_pdf_ocr_fallback_strict_ocr_queue_and_sync_recovery(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            mat = Material.objects.create(title="Scanned Docx", uploaded_by=self.admin)
            mat.groups.add(self.group)
            ver = MaterialVersion.objects.create(
                material=mat,
                version_number=1,
                original_file=SimpleUploadedFile("scan.docx", b"PK\x03\x04dummy"),
                preview_file=SimpleUploadedFile("scan_preview.pdf", _make_blank_pdf_bytes(pages=1)),
                original_name="scan.docx",
                extension=".docx",
                file_size=64,
                sha256="e" * 64,
                extracted_text="",
                status=MaterialVersion.Status.READY,
                created_by=self.admin,
            )
            mat.current_version = ver
            mat.save(update_fields=["current_version"])

            # 1) Async mode routes Office preview OCR strictly to the "ocr" queue (never default/search)
            ocr_q = mock.MagicMock()
            default_q = mock.MagicMock()
            search_q = mock.MagicMock()

            def get_q(name="default"):
                return {"ocr": ocr_q, "default": default_q, "search": search_q}[name]

            with (
                override_settings(
                    DEV_SYNC_FILE_PROCESSING=False,
                    OCR_ENABLED=True,
                    OCR_BACKEND="auto",
                    RQ_QUEUES={
                        "default": {"URL": "redis://127.0.0.1:6379/0"},
                        "search": {"URL": "redis://127.0.0.1:6379/0"},
                        "ocr": {"URL": "redis://127.0.0.1:6379/0"},
                    },
                ),
                mock.patch("django_rq.get_queue", side_effect=get_q) as get_q_mock,
                mock.patch("library.services.tasks.run_ocr") as run_ocr_mock,
            ):
                _enrich_office_text_from_preview_pdf(ver)

            get_q_mock.assert_called_once_with("ocr")
            ocr_q.enqueue.assert_called_once()
            default_q.enqueue.assert_not_called()
            search_q.enqueue.assert_not_called()
            run_ocr_mock.assert_not_called()

            # 2) ocr_office_preview_task (or sync mode) executes OCR and persists extracted text + meta
            fake_ocr = OCRResult(
                pages=[(1, "Recovered scanned office text from preview PDF")],
                combined_text="Recovered scanned office text from preview PDF",
                backend_used="rapidocr",
                ocr_applied=True,
                page_count=1,
                avg_chars_per_page=40.0,
                status="ok",
                attempted_pages=1,
                succeeded_pages=1,
            )
            with (
                override_settings(DEV_SYNC_FILE_PROCESSING=True, OCR_ENABLED=True, OCR_BACKEND="auto"),
                mock.patch("library.services.tasks.run_ocr", return_value=fake_ocr) as run_ocr_mock,
                mock.patch("library.services.tasks.index_version"),
            ):
                ocr_office_preview_task(ver.pk, force_ocr=True)

            run_ocr_mock.assert_called_once()
            ver.refresh_from_db()
            self.assertIn("Recovered scanned office text from preview PDF", ver.extracted_text)
            self.assertTrue(ver.extraction_meta.get("ocr_applied"))

            # 3) Exception inside run_ocr is isolated safely without crashing process_version
            ver.extracted_text = ""
            ver.save(update_fields=["extracted_text"])
            with (
                override_settings(DEV_SYNC_FILE_PROCESSING=True, OCR_ENABLED=True, OCR_BACKEND="auto"),
                mock.patch("library.services.tasks._is_docx", return_value=True),
                mock.patch("library.services.tasks._extract_docx_text", return_value=""),
                mock.patch("library.services.tasks.extract_ooxml_metadata", return_value={}),
                mock.patch(
                    "library.services.tasks._create_docx_preview",
                    side_effect=lambda v, p: v.preview_file.save(
                        f"p_{v.pk}.pdf", SimpleUploadedFile("p.pdf", _make_blank_pdf_bytes()), save=False
                    ),
                ),
                mock.patch("library.services.tasks.run_ocr", side_effect=RuntimeError("ocr crashed")),
                mock.patch("library.services.tasks.index_version"),
            ):
                status = process_version(ver.pk, force=True)
            self.assertEqual(status, MaterialVersion.Status.READY)
