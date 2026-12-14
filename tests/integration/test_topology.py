from datetime import timedelta
import importlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import OperationalError, connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
import django_rq

from tests.integration.test_nginx_edge import LiveNginxEdgeTopologyTests, _sample_pdf_bytes

__all__ = ["LiveNginxEdgeTopologyTests", "PostgresAndServicesTopologyTests"]


def _is_postgres_configured() -> bool:
    from django.conf import settings

    if not settings.configured:
        return False
    return settings.DATABASES["default"]["ENGINE"].endswith("postgresql")


def _extract_expected_token(html: str) -> str:
    match = re.search(r'name="expected_updated_at"\s+value="([^"]+)"', html)
    if not match:
        raise AssertionError("Could not find expected_updated_at hidden input in HTML")
    return match.group(1)


@unittest.skipUnless(
    os.environ.get("RUN_TOPOLOGY_TESTS") == "1" and _is_postgres_configured(),
    "Requires RUN_TOPOLOGY_TESTS=1 with PostgreSQL backend",
)
class PostgresAndServicesTopologyTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model

        from library.models import ArchiveGroup, Folder

        user_model = get_user_model()
        self.staff = user_model.objects.create_user(username="topo_staff", password="Password123!", is_staff=True)
        self.member = user_model.objects.create_user(username="topo_member", password="Password123!")
        self.other = user_model.objects.create_user(username="topo_other", password="Password123!")

        self.group_a = ArchiveGroup.objects.create(name="拓扑测试组A", is_active=True)
        self.group_a.members.add(self.staff, self.member)
        self.group_b = ArchiveGroup.objects.create(name="拓扑机密组B", is_active=True)
        self.group_b.members.add(self.staff, self.other)

        self.folder = Folder.objects.create(group=self.group_a, name="实验目录")
        self.target_folder = Folder.objects.create(group=self.group_a, name="归档目录")

    def test_postgres_trgm_extension_and_all_gin_indexes_and_queries(self):
        pg_all_index_names = importlib.import_module("library.migrations.0011_postgres_search_indexes").ALL_INDEX_NAMES
        dropped_0011_indexes = {"pg_mat_search_tsv_idx", "pg_mv_search_tsv_idx"}
        expected_gin_indexes = (set(pg_all_index_names) - dropped_0011_indexes) | {
            "pg_pub_authors_search_trgm_idx",
            "pg_pub_corresp_trgm_idx",
        }
        all_checked_names = sorted(expected_gin_indexes | dropped_0011_indexes | {"mv_sha256_idx"})

        from library.models import AuditLog, Material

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
                [all_checked_names],
            )
            rows = cursor.fetchall()

        found = {name: defn for name, defn in rows}
        for dropped_name in dropped_0011_indexes:
            self.assertNotIn(dropped_name, found, f"Dropped redundant index still present: {dropped_name}")
        for gin_name in expected_gin_indexes:
            self.assertIn(gin_name, found, f"Missing GIN index: {gin_name}")
            self.assertIn("USING gin", found[gin_name], f"Index {gin_name} is not GIN: {found[gin_name]}")
        self.assertIn("mv_sha256_idx", found, "Missing B-tree index mv_sha256_idx on library_materialversion")
        self.assertIn("USING btree", found["mv_sha256_idx"], f"mv_sha256_idx must be btree: {found['mv_sha256_idx']}")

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
        from library.models import Material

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
        from library.models import Folder, Material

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
        from library.models import Material, MaterialVersion, UploadBatch, UploadBatchItem

        self.client.force_login(self.staff)
        default_queue = django_rq.get_queue("default")
        ocr_queue = django_rq.get_queue("ocr")
        default_queue.empty()
        ocr_queue.empty()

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
            self.assertGreaterEqual(default_queue.count, 1)
            self.assertGreaterEqual(ocr_queue.count, 1)
            self.assertGreaterEqual(default_queue.count + ocr_queue.count, 2)

            worker_env = os.environ.copy()
            worker_env["DATABASE_NAME"] = connection.settings_dict["NAME"]
            worker_env["DATA_ROOT"] = tmp_data
            worker_env["DEV_SYNC_FILE_PROCESSING"] = "0"
            worker_env["MEILI_ENABLED"] = "0"
            proc = subprocess.run(
                [sys.executable, "manage.py", "rqworker", "default", "ocr", "--burst"],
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
            batch = UploadBatch.objects.create(created_by=self.staff, title="僵死批次")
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
            self.assertIn("当前没有超时停滞的处理任务", second_rec.content.decode())

    def test_meilisearch_cjk_english_tokenization_and_disconnect_fallback(self):
        from django.conf import settings

        if not settings.MEILI_ENABLED:
            self.skipTest("MEILI_ENABLED is 0")

        from library.models import Material, MaterialVersion
        from library.services import search as search_service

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
                self.assertIn("连接异常（已切换至数据库检索）", sys_resp.content.decode())

    def test_postgres_0018_pub_date_idx_and_max_db_int32_text_offset_boundary(self):
        from library.api.views_read import MAX_DB_INT32
        from library.models import Material, MaterialVersion, PersonalAccessToken, UserAccountState

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = 'pub_date_idx';"
            )
            row = cursor.fetchone()
        self.assertIsNotNone(row, "Missing PostgreSQL 0018 index pub_date_idx")
        self.assertIn("using btree", row[0].lower(), f"Expected B-tree pub_date_idx, got: {row[0]}")

        UserAccountState.objects.update_or_create(user=self.member, defaults={"must_change_password": False})
        mat = Material.objects.create(title="PG Boundary Mat", uploaded_by=self.member, folder=self.folder)
        mat.groups.add(self.group_a)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile("b.txt", b"hello", content_type="text/plain"),
            original_name="b.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=5,
            extracted_text="hello",
            status=MaterialVersion.Status.READY,
            created_by=self.member,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        _, pat = PersonalAccessToken.create_token(user=self.member, name="topo-pg-boundary", scopes=["read"])

        resp_bad = self.client.get(
            f"/api/v1/materials/{mat.pk}/text/?offset={MAX_DB_INT32}&limit=10",
            HTTP_AUTHORIZATION=f"Bearer {pat}",
        )
        self.assertEqual(resp_bad.status_code, 400, f"Expected 400 at MAX_DB_INT32, got {resp_bad.status_code}")
        self.assertEqual(resp_bad.json()["error"]["code"], "VALIDATION_ERROR")

        resp_ok = self.client.get(
            f"/api/v1/materials/{mat.pk}/text/?offset={MAX_DB_INT32 - 1}&limit=10",
            HTTP_AUTHORIZATION=f"Bearer {pat}",
        )
        self.assertEqual(resp_ok.status_code, 200, f"Expected 200 at MAX_DB_INT32 - 1, got {resp_ok.status_code}")


def load_tests(loader, standard_tests, pattern):
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromTestCase(PostgresAndServicesTopologyTests))
    return suite
