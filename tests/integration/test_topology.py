from datetime import timedelta
import importlib
from io import BytesIO
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urljoin

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import OperationalError, connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
import django_rq
from pypdf import PdfWriter
import requests

from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Material,
    MaterialVersion,
    UploadBatch,
    UploadBatchItem,
)
from library.services import search as search_service

PG_ALL_INDEX_NAMES = importlib.import_module("library.migrations.0011_postgres_search_indexes").ALL_INDEX_NAMES

User = get_user_model()


def _is_postgres_configured() -> bool:
    return settings.DATABASES["default"]["ENGINE"].endswith("postgresql")


def _extract_expected_token(html: str) -> str:
    match = re.search(r'name="expected_updated_at"\s+value="([^"]+)"', html)
    if not match:
        raise AssertionError("Could not find expected_updated_at hidden input in HTML")
    return match.group(1)


def _sample_pdf_bytes(text: str = "Perovskite Quantum Efficiency Topology") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": text})
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


@unittest.skipUnless(
    os.environ.get("RUN_TOPOLOGY_TESTS") == "1" and _is_postgres_configured(),
    "Requires RUN_TOPOLOGY_TESTS=1 with PostgreSQL backend",
)
class PostgresAndServicesTopologyTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.staff = User.objects.create_user(username="topo_staff", password="Password123!", is_staff=True)
        self.member = User.objects.create_user(username="topo_member", password="Password123!")
        self.other = User.objects.create_user(username="topo_other", password="Password123!")

        self.group_a = ArchiveGroup.objects.create(name="拓扑测试组A", is_active=True)
        self.group_a.members.add(self.staff, self.member)
        self.group_b = ArchiveGroup.objects.create(name="拓扑机密组B", is_active=True)
        self.group_b.members.add(self.staff, self.other)

        self.folder = Folder.objects.create(group=self.group_a, name="实验目录")
        self.target_folder = Folder.objects.create(group=self.group_a, name="归档目录")

    def test_postgres_trgm_extension_and_all_gin_indexes_and_queries(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT extname FROM pg_extension WHERE extname = 'pg_trgm';")
            ext_row = cursor.fetchone()
            self.assertIsNotNone(ext_row)
            self.assertEqual(ext_row[0], "pg_trgm")

            cursor.execute(
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE schemaname = 'public' AND indexname = ANY(%s);
                """,
                [list(PG_ALL_INDEX_NAMES)],
            )
            rows = cursor.fetchall()

        found = {name: defn for name, defn in rows}
        self.assertEqual(set(found.keys()), set(PG_ALL_INDEX_NAMES))
        for name, defn in found.items():
            self.assertIn("USING gin", defn, f"Index {name} is not GIN: {defn}")

        mat = Material.objects.create(
            title="钙钛矿电池稳定性测试报告",
            description="用于验证 PostgreSQL pg_trgm 与 jsonb 查询",
            tags="钙钛矿,量子效率",
            uploaded_by=self.staff,
            folder=self.folder,
        )
        mat.groups.add(self.group_a)
        AuditLog.objects.create(
            actor=self.staff,
            action="topology.verify",
            object_type="material",
            object_id=str(mat.pk),
            details={"mode": "postgres", "tag": "pg_trgm"},
        )

        self.assertTrue(Material.objects.filter(title__icontains="钙钛矿").filter(pk=mat.pk).exists())
        self.assertTrue(AuditLog.objects.filter(details__contains={"mode": "postgres"}).exists())

    def test_select_for_update_of_self_with_nullable_and_nonnull_folder_locks_rows(self):
        for folder in (None, self.folder):
            mat = Material.objects.create(
                title=f"初始锁标题-{bool(folder)}",
                uploaded_by=self.staff,
                folder=folder,
            )
            mat.groups.add(self.group_a)

            locked_event = threading.Event()
            release_event = threading.Event()
            thread_errors: list[BaseException] = []

            def holder(
                mat_pk=mat.pk,
                has_folder=bool(folder),
                acq_evt=locked_event,
                rel_evt=release_event,
                errors=thread_errors,
            ):
                try:
                    with transaction.atomic():
                        locked = (
                            Material.objects.select_for_update(of=("self",)).select_related("folder").get(pk=mat_pk)
                        )
                        acq_evt.set()
                        rel_evt.wait(timeout=5)
                        locked.title = f"已提交新标题-{has_folder}"
                        locked.save(update_fields=["title", "updated_at"])
                except BaseException as exc:  # pragma: no cover - surfaced by assertion
                    errors.append(exc)
                    acq_evt.set()
                finally:
                    connections.close_all()

            worker = threading.Thread(target=holder, daemon=True)
            worker.start()
            self.assertTrue(locked_event.wait(timeout=5))

            try:
                with transaction.atomic():
                    with self.assertRaises(OperationalError):
                        Material.objects.select_for_update(of=("self",), nowait=True).select_related("folder").get(
                            pk=mat.pk
                        )
            finally:
                release_event.set()

            with transaction.atomic():
                waited = Material.objects.select_for_update(of=("self",)).select_related("folder").get(pk=mat.pk)
                self.assertEqual(waited.title, f"已提交新标题-{bool(folder)}")

            worker.join(timeout=5)
            self.assertEqual(thread_errors, [])

    def test_optimistic_concurrency_409_on_edit_material_and_folder_actions(self):
        mat = Material.objects.create(
            title="并发基线标题",
            uploaded_by=self.staff,
            folder=self.folder,
        )
        mat.groups.add(self.group_a)
        self.client.force_login(self.staff)

        edit_url = reverse("edit_material", args=[mat.pk])
        get_resp = self.client.get(edit_url)
        self.assertEqual(get_resp.status_code, 200)
        stale_token = _extract_expected_token(get_resp.content.decode())

        # Concurrent update advances updated_at
        Material.objects.filter(pk=mat.pk).update(
            title="先行并发修改",
            updated_at=timezone.now() + timedelta(seconds=5),
        )

        conflict_resp = self.client.post(
            edit_url,
            data={
                "title": "过时覆盖提交",
                "description": "",
                "tags": "",
                "groups": [str(self.group_a.pk)],
                "record_type": Material.RecordType.MATERIAL,
                "expected_updated_at": stale_token,
            },
        )
        self.assertEqual(conflict_resp.status_code, 409)
        self.assertIn("并发编辑冲突", conflict_resp.content.decode())
        mat.refresh_from_db()
        self.assertEqual(mat.title, "先行并发修改")

        force_resp = self.client.post(
            edit_url,
            data={
                "title": "确认强制覆盖",
                "description": "",
                "tags": "",
                "groups": [str(self.group_a.pk)],
                "record_type": Material.RecordType.MATERIAL,
                "expected_updated_at": stale_token,
                "force_overwrite": "1",
            },
        )
        self.assertEqual(force_resp.status_code, 302)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "确认强制覆盖")

        # Folder rename & move 409
        rename_url = reverse("folder_rename", args=[self.group_a.pk, self.folder.pk])
        rename_get = self.client.get(rename_url)
        self.assertEqual(rename_get.status_code, 200)
        folder_stale_token = _extract_expected_token(rename_get.content.decode())

        Folder.objects.filter(pk=self.folder.pk).update(
            name="并发目录名",
            updated_at=timezone.now() + timedelta(seconds=5),
        )

        rename_conflict = self.client.post(
            rename_url,
            data={
                "name": "过时目录名",
                "description": "",
                "expected_updated_at": folder_stale_token,
            },
        )
        self.assertEqual(rename_conflict.status_code, 409)
        self.assertIn("并发修改冲突", rename_conflict.content.decode())

        move_url = reverse("folder_move", args=[self.group_a.pk, self.folder.pk])
        move_conflict = self.client.post(
            move_url,
            data={
                "name": "并发目录名",
                "parent": str(self.target_folder.pk),
                "expected_updated_at": folder_stale_token,
            },
        )
        self.assertEqual(move_conflict.status_code, 409)
        self.assertIn("并发修改冲突", move_conflict.content.decode())

        move_force = self.client.post(
            move_url,
            data={
                "name": "并发目录名",
                "parent": str(self.target_folder.pk),
                "expected_updated_at": folder_stale_token,
                "force_overwrite": "1",
            },
        )
        self.assertEqual(move_force.status_code, 302)
        self.folder.refresh_from_db()
        self.assertEqual(self.folder.parent_id, self.target_folder.pk)

    def test_redis_rq_worker_burst_processing_and_stale_recovery(self):
        self.client.force_login(self.staff)
        queue = django_rq.get_queue("default")
        queue.empty()

        with (
            tempfile.TemporaryDirectory() as tmp_data,
            override_settings(
                DATA_ROOT=Path(tmp_data),
                MEDIA_ROOT=Path(tmp_data) / "files",
                DEV_SYNC_FILE_PROCESSING=False,
                MEILI_ENABLED=False,
            ),
        ):
            (Path(tmp_data) / "files").mkdir(parents=True, exist_ok=True)
            txt_file = SimpleUploadedFile(
                "experiment.txt", b"Topology RQ worker text check\n", content_type="text/plain"
            )
            pdf_file = SimpleUploadedFile("paper.pdf", _sample_pdf_bytes(), content_type="application/pdf")

            upload_resp = self.client.post(
                reverse("upload"),
                data={
                    "title": "RQ 异步处理样本",
                    "description": "Redis + RQ burst test",
                    "tags": "rq,redis",
                    "groups": [str(self.group_a.pk)],
                    "record_type": Material.RecordType.MATERIAL,
                    "files": [txt_file, pdf_file],
                },
            )
            self.assertEqual(upload_resp.status_code, 302)
            self.assertGreaterEqual(queue.count, 2)

            worker_env = os.environ.copy()
            worker_env["DATABASE_NAME"] = connection.settings_dict["NAME"]
            worker_env["DATA_ROOT"] = tmp_data
            worker_env["DEV_SYNC_FILE_PROCESSING"] = "0"
            worker_env["MEILI_ENABLED"] = "0"
            proc = subprocess.run(
                [sys.executable, "manage.py", "rqworker", "default", "--burst"],
                env=worker_env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"rqworker failed:\n{proc.stdout}\n{proc.stderr}")

            versions = list(MaterialVersion.objects.order_by("id"))
            self.assertEqual(len(versions), 2)
            for version in versions:
                version.refresh_from_db()
                self.assertEqual(version.status, MaterialVersion.Status.READY)
                self.assertTrue(bool(version.sha256))
            txt_ver = MaterialVersion.objects.get(original_name="experiment.txt")
            self.assertIn("Topology RQ worker text check", txt_ver.extracted_text)

            # Stale recovery via /system/recover-stale/
            stale_mat = Material.objects.create(title="僵死任务样本", uploaded_by=self.staff, folder=self.folder)
            stale_mat.groups.add(self.group_a)
            stale_ver = MaterialVersion.objects.create(
                material=stale_mat,
                version_number=1,
                original_file=SimpleUploadedFile("stale.txt", b"stale", content_type="text/plain"),
                original_name="stale.txt",
                extension=".txt",
                file_size=5,
                status=MaterialVersion.Status.PROCESSING,
                created_by=self.staff,
            )
            stale_mat.current_version = stale_ver
            stale_mat.save(update_fields=["current_version"])
            batch = UploadBatch.objects.create(uploaded_by=self.staff, title="僵死批次", total_files=1)
            batch_item = UploadBatchItem.objects.create(
                batch=batch,
                material=stale_mat,
                original_name="stale.txt",
                status=MaterialVersion.Status.PROCESSING,
            )
            MaterialVersion.objects.filter(pk=stale_ver.pk).update(updated_at=timezone.now() - timedelta(minutes=60))

            rec_resp = self.client.post(reverse("recover_stale_tasks"))
            self.assertEqual(rec_resp.status_code, 302)
            stale_ver.refresh_from_db()
            batch_item.refresh_from_db()
            self.assertEqual(stale_ver.status, MaterialVersion.Status.FAILED)
            self.assertIn("后台处理超时", stale_ver.error_message)
            self.assertEqual(batch_item.status, MaterialVersion.Status.FAILED)

            second_rec = self.client.post(reverse("recover_stale_tasks"), follow=True)
            self.assertIn("当前没有超时的僵尸处理任务", second_rec.content.decode())

    def test_meilisearch_cjk_english_tokenization_and_disconnect_fallback(self):
        if not settings.MEILI_ENABLED:
            self.skipTest("MEILI_ENABLED is 0")

        call_command("configure_search")

        with (
            tempfile.TemporaryDirectory() as tmp_data,
            override_settings(
                DATA_ROOT=Path(tmp_data),
                MEDIA_ROOT=Path(tmp_data) / "files",
            ),
        ):
            (Path(tmp_data) / "files").mkdir(parents=True, exist_ok=True)
            cjk_mat = Material.objects.create(
                title="基于钙钛矿太阳能电池的量子效率研究",
                description="中英文混合分词检索实验",
                tags="钙钛矿,量子效率",
                uploaded_by=self.staff,
                folder=self.folder,
            )
            cjk_mat.groups.add(self.group_a)
            cjk_ver = MaterialVersion.objects.create(
                material=cjk_mat,
                version_number=1,
                original_file=SimpleUploadedFile("cjk.txt", b"cjk payload", content_type="text/plain"),
                original_name="cjk.txt",
                extension=".txt",
                file_size=11,
                extracted_text="钙钛矿材料在光电器件中的量子效率分析",
                status=MaterialVersion.Status.READY,
                created_by=self.staff,
            )
            cjk_mat.current_version = cjk_ver
            cjk_mat.save(update_fields=["current_version"])

            en_mat = Material.objects.create(
                title="Perovskite Solar Cell Characterization",
                description="English benchmark dataset",
                tags="perovskite,solar",
                uploaded_by=self.staff,
                folder=self.folder,
            )
            en_mat.groups.add(self.group_a)
            en_ver = MaterialVersion.objects.create(
                material=en_mat,
                version_number=1,
                original_file=SimpleUploadedFile("en.txt", b"en payload", content_type="text/plain"),
                original_name="en.txt",
                extension=".txt",
                file_size=10,
                extracted_text="Perovskite tandem solar efficiency measurements",
                status=MaterialVersion.Status.READY,
                created_by=self.staff,
            )
            en_mat.current_version = en_ver
            en_mat.save(update_fields=["current_version"])

            secret_mat = Material.objects.create(
                title="钙钛矿机密配方未授权记录",
                description="不可跨组泄露",
                tags="钙钛矿",
                uploaded_by=self.staff,
            )
            secret_mat.groups.add(self.group_b)
            secret_ver = MaterialVersion.objects.create(
                material=secret_mat,
                version_number=1,
                original_file=SimpleUploadedFile("secret.txt", b"secret", content_type="text/plain"),
                original_name="secret.txt",
                extension=".txt",
                file_size=6,
                extracted_text="钙钛矿机密配方",
                status=MaterialVersion.Status.READY,
                created_by=self.staff,
            )
            secret_mat.current_version = secret_ver
            secret_mat.save(update_fields=["current_version"])

            synced = search_service.rebuild_search_index_all()
            self.assertGreaterEqual(synced, 3)

            self.client.force_login(self.member)
            for term, expected_title in (
                ("钙钛矿", cjk_mat.title),
                ("量子效率", cjk_mat.title),
                ("Perovskite", en_mat.title),
            ):
                resp = self.client.get(reverse("home"), {"q": term})
                self.assertEqual(resp.status_code, 200)
                html = resp.content.decode()
                self.assertIn('<mark class="search-hl">', html)
                # Strip <mark> tags when verifying title substring
                plain_html = re.sub(r"</?mark[^>]*>", "", html)
                self.assertIn(expected_title, plain_html)
                self.assertNotIn(secret_mat.title, plain_html)

            # Simulate Meilisearch outage and verify DB fallback + /system/ banner
            with override_settings(MEILI_URL="http://127.0.0.1:17799"):
                fallback_resp = self.client.get(reverse("home"), {"q": "钙钛矿"})
                self.assertEqual(fallback_resp.status_code, 200)
                fallback_plain = re.sub(r"</?mark[^>]*>", "", fallback_resp.content.decode())
                self.assertIn(cjk_mat.title, fallback_plain)
                self.assertNotIn(secret_mat.title, fallback_plain)
                self.assertIn('<mark class="search-hl">', fallback_resp.content.decode())

                self.client.force_login(self.staff)
                sys_resp = self.client.get(reverse("system_status"))
                self.assertEqual(sys_resp.status_code, 200)
                self.assertIn("连接异常（数据库回退模式）", sys_resp.content.decode())


@unittest.skipUnless(
    bool(os.environ.get("TOPOLOGY_BASE_URL")),
    "Requires TOPOLOGY_BASE_URL pointing to a live Nginx + Gunicorn + worker stack",
)
class LiveNginxEdgeTopologyTests(unittest.TestCase):
    base_url: str = ""
    session: requests.Session
    group_id: str = ""
    txt_material_id: str = ""
    pdf_material_id: str = ""
    payload: bytes = b"0123456789ABCDEF0123456789abcdef"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.base_url = os.environ["TOPOLOGY_BASE_URL"].rstrip("/") + "/"
        username = os.environ.get("TOPOLOGY_USERNAME", "topo_edge_user")
        password = os.environ.get("TOPOLOGY_PASSWORD", "TopologyEdgePass123!")
        cls.group_id = os.environ.get("TOPOLOGY_GROUP_ID", "")

        cls.session = requests.Session()
        login_url = urljoin(cls.base_url, "login/")
        login_page = cls.session.get(login_url, timeout=10)
        login_page.raise_for_status()
        csrf = cls.session.cookies.get("csrftoken") or re.search(
            r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', login_page.text
        ).group(1)
        login_resp = cls.session.post(
            login_url,
            data={"username": username, "password": password, "csrfmiddlewaretoken": csrf},
            headers={"Referer": login_url},
            allow_redirects=True,
            timeout=10,
        )
        if login_resp.status_code != 200 or "/login/" in login_resp.url:
            raise AssertionError(f"Edge topology login failed: status={login_resp.status_code} url={login_resp.url}")

        cls.txt_material_id = cls._upload_sample("edge-payload.txt", cls.payload, "text/plain", "Edge 32B Payload")
        cls.pdf_material_id = cls._upload_sample(
            "edge-preview.pdf",
            _sample_pdf_bytes("Edge Nginx Preview"),
            "application/pdf",
            "Edge PDF Preview",
        )
        cls._wait_until_ready(cls.txt_material_id)
        cls._wait_until_ready(cls.pdf_material_id)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "session"):
            cls.session.close()
        super().tearDownClass()

    @classmethod
    def _upload_sample(cls, filename: str, content: bytes, mime: str, title: str) -> str:
        upload_url = urljoin(cls.base_url, "upload/")
        page = cls.session.get(upload_url, timeout=10)
        page.raise_for_status()
        csrf = cls.session.cookies.get("csrftoken") or re.search(
            r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', page.text
        ).group(1)
        group_id = cls.group_id
        if not group_id:
            match = re.search(r'name="groups"\s+value="(\d+)"', page.text)
            if not match:
                raise AssertionError("No group checkbox found on /upload/ page")
            group_id = match.group(1)
        resp = cls.session.post(
            upload_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "title": title,
                "description": "Live Nginx edge topology check",
                "tags": "edge,nginx",
                "groups": [group_id],
                "record_type": "material",
            },
            files={"files": (filename, content, mime)},
            headers={"Referer": upload_url},
            allow_redirects=True,
            timeout=20,
        )
        resp.raise_for_status()
        match = re.search(r"/materials/(\d+)/", resp.url)
        if not match:
            match = re.search(r"/materials/(\d+)/", resp.text)
        if not match:
            raise AssertionError(f"Could not extract uploaded material ID from {resp.url}")
        return match.group(1)

    @classmethod
    def _wait_until_ready(cls, material_id: str, timeout: float = 45.0):
        detail_url = urljoin(cls.base_url, f"materials/{material_id}/")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            resp = cls.session.get(detail_url, timeout=10)
            resp.raise_for_status()
            if "已就绪" in resp.text:
                return
            if "处理失败" in resp.text:
                raise AssertionError(f"Worker marked material {material_id} as FAILED")
            time.sleep(0.5)
        raise TimeoutError(f"Timed out waiting for worker to process material {material_id}")

    def _assert_aligned_security_headers(self, headers):
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(headers.get("Referrer-Policy"), "same-origin")
        self.assertEqual(headers.get("Permissions-Policy"), "camera=(), microphone=(), geolocation=()")
        self.assertEqual(headers.get("Cross-Origin-Opener-Policy"), "same-origin")

    def test_nginx_x_accel_redirect_range_etag_and_internal_blocking(self):
        dl_url = urljoin(self.base_url, f"materials/{self.txt_material_id}/download/")
        full = self.session.get(dl_url, timeout=10)
        self.assertEqual(full.status_code, 200)
        self.assertNotIn("X-Accel-Redirect", full.headers)
        self.assertIn("nginx", full.headers.get("Server", "").lower())
        self.assertEqual(full.headers.get("Cache-Control"), "private, no-store")
        self._assert_aligned_security_headers(full.headers)
        self.assertEqual(full.content, self.payload)
        etag = full.headers.get("ETag")
        self.assertTrue(bool(etag))

        # Prefix Range 0-3
        r_prefix = self.session.get(dl_url, headers={"Range": "bytes=0-3"}, timeout=10)
        self.assertEqual(r_prefix.status_code, 206)
        self.assertEqual(r_prefix.headers.get("Content-Range"), "bytes 0-3/32")
        self.assertEqual(r_prefix.content, self.payload[:4])

        # Suffix Range -4
        r_suffix = self.session.get(dl_url, headers={"Range": "bytes=-4"}, timeout=10)
        self.assertEqual(r_suffix.status_code, 206)
        self.assertEqual(r_suffix.headers.get("Content-Range"), "bytes 28-31/32")
        self.assertEqual(r_suffix.content, self.payload[-4:])

        # Out-of-bounds Range -> 416
        r_oob = self.session.get(dl_url, headers={"Range": "bytes=100-200"}, timeout=10)
        self.assertEqual(r_oob.status_code, 416)
        self.assertEqual(r_oob.headers.get("Content-Range"), "bytes */32")
        self.assertEqual(r_oob.headers.get("Cache-Control"), "private, no-store")
        self._assert_aligned_security_headers(r_oob.headers)

        # Conditional If-None-Match -> 304
        r_304 = self.session.get(dl_url, headers={"If-None-Match": etag}, timeout=10)
        self.assertEqual(r_304.status_code, 304)
        self.assertEqual(r_304.content, b"")
        self.assertEqual(r_304.headers.get("Cache-Control"), "private, no-store")
        self._assert_aligned_security_headers(r_304.headers)

        # Direct internal-files access blocked by Nginx `internal;`
        direct_internal = self.session.get(urljoin(self.base_url, "internal-files/objects/00/nonexistent"), timeout=10)
        self.assertEqual(direct_internal.status_code, 404)

    def test_nginx_preview_sandbox_csp_and_aligned_html_static_headers(self):
        home = self.session.get(self.base_url, timeout=10)
        self.assertEqual(home.status_code, 200)
        self._assert_aligned_security_headers(home.headers)
        self.assertIn("script-src 'self' 'nonce-", home.headers.get("Content-Security-Policy", ""))

        css_resp = self.session.get(urljoin(self.base_url, "static/library/css/app.css"), timeout=10)
        self.assertEqual(css_resp.status_code, 200)
        self._assert_aligned_security_headers(css_resp.headers)

        preview_url = urljoin(self.base_url, f"materials/{self.pdf_material_id}/preview/content/")
        prev_resp = self.session.get(preview_url, timeout=10)
        self.assertIn(prev_resp.status_code, (200, 206))
        self._assert_aligned_security_headers(prev_resp.headers)
        self.assertEqual(prev_resp.headers.get("Cache-Control"), "private, no-store")
        self.assertIn("default-src 'none'", prev_resp.headers.get("Content-Security-Policy", ""))
