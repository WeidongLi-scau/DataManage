import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
import yaml

from library.models import ArchiveGroup, Material, MaterialVersion, UserAccountState
from library.services import storage_governance, telemetry
from library.views._helpers import _enqueue_processing, _rq_queue_depth

User = get_user_model()
REPO_ROOT = Path(settings.BASE_DIR)


class TrackCObservabilityQueuesTests(TestCase):
    def setUp(self):
        cache.clear()
        telemetry.reset_telemetry_for_tests()
        self.admin = User.objects.create_user(
            username="trackc_m3_admin",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.update_or_create(
            user=self.admin,
            defaults={"must_change_password": False},
        )
        self.group = ArchiveGroup.objects.create(name="Track C M3 Group", is_public=True)

    def tearDown(self):
        cache.clear()
        telemetry.reset_telemetry_for_tests()

    def _create_version(self, name: str, ext: str, payload: bytes = b"hello") -> MaterialVersion:
        mat = Material.objects.create(
            title=f"Mat {name}",
            uploaded_by=self.admin,
            record_type=Material.RecordType.MATERIAL,
        )
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile(name, payload, content_type="application/octet-stream"),
            original_name=name,
            extension=ext,
            content_type="application/octet-stream",
            file_size=len(payload),
            sha256="a" * 64,
            status=MaterialVersion.Status.PENDING,
            created_by=self.admin,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return ver

    def test_settings_declare_four_rq_queues_and_track_c_defaults(self):
        self.assertEqual(set(settings.RQ_QUEUES.keys()), {"default", "search", "notifications", "ocr"})
        default_url = settings.RQ_QUEUES["default"]["URL"]
        for qname in ("default", "search", "notifications", "ocr"):
            self.assertEqual(settings.RQ_QUEUES[qname]["URL"], default_url)

        self.assertEqual(settings.HYBRID_EMBED_BATCH_SIZE, 32)
        self.assertEqual(settings.HYBRID_EMBED_CACHE_TTL, 604800)
        self.assertEqual(settings.HYBRID_QUERY_EMBED_CACHE_TTL, 60)
        self.assertEqual(settings.EMBEDDING_QUERY_TIMEOUT_SECONDS, 2)
        self.assertIs(settings.EMBEDDING_SEND_DIMENSIONS, False)
        self.assertEqual(settings.EMBEDDING_MAX_RESPONSE_BYTES, 4 * 1024 * 1024)
        self.assertEqual(settings.EMBEDDING_CB_FAILURE_THRESHOLD, 5)
        self.assertEqual(settings.EMBEDDING_CB_OPEN_SECONDS, 30)
        self.assertEqual(settings.EMBEDDING_CB_FAILURE_WINDOW_SECONDS, 60)
        self.assertEqual(settings.OCR_HTTP_MAX_RESPONSE_BYTES, 16 * 1024 * 1024)
        self.assertEqual(settings.WATERMARK_DISK_CACHE_DIR, "")
        self.assertEqual(settings.WATERMARK_DISK_CACHE_TTL_SECONDS, 300)
        self.assertEqual(settings.WATERMARK_DISK_CACHE_BUCKET_SECONDS, 300)
        self.assertEqual(settings.WATERMARK_DISK_CACHE_MAX_BYTES, 2 * 1024 * 1024 * 1024)
        self.assertEqual(settings.METRICS_DB_CACHE_TTL_SECONDS, 15)
        self.assertIs(settings.TELEMETRY_ENABLED, True)

    def test_enqueue_processing_routes_ocr_and_aggregates_queue_depth(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            pdf_ver = self._create_version("paper.pdf", ".pdf", b"%PDF-1.4\n")
            png_ver = self._create_version("scan.png", ".png", b"\x89PNG\r\n\x1a\n")
            txt_ver = self._create_version("notes.txt", ".txt", b"plain text")

            ocr_q = MagicMock()
            with (
                override_settings(
                    DEV_SYNC_FILE_PROCESSING=False,
                    RQ_QUEUES={
                        "default": {"URL": "redis://127.0.0.1:6379/0"},
                        "ocr": {"URL": "redis://127.0.0.1:6379/0"},
                    },
                ),
                patch("library.views._helpers._rq_queue_depth", return_value=0),
                patch("django_rq.get_queue", return_value=ocr_q) as mock_get_q,
                patch("django_rq.enqueue") as mock_default_enq,
            ):
                _enqueue_processing(pdf_ver.pk)
                _enqueue_processing(png_ver.pk)
                _enqueue_processing(txt_ver.pk)

            self.assertEqual([c.args[0] for c in mock_get_q.call_args_list], ["ocr", "ocr"])
            self.assertEqual(ocr_q.enqueue.call_count, 2)
            mock_default_enq.assert_called_once()
            self.assertEqual(mock_default_enq.call_args.args[1], txt_ver.pk)

            # Fallback to default when "ocr" queue is not configured
            with (
                override_settings(
                    DEV_SYNC_FILE_PROCESSING=False,
                    RQ_QUEUES={"default": {"URL": "redis://127.0.0.1:6379/0"}},
                ),
                patch("library.views._helpers._rq_queue_depth", return_value=0),
                patch("django_rq.get_queue") as mock_get_q_absent,
                patch("django_rq.enqueue") as mock_fallback_enq,
            ):
                _enqueue_processing(pdf_ver.pk)
            mock_get_q_absent.assert_not_called()
            mock_fallback_enq.assert_called_once()

        # _rq_queue_depth aggregates default + ocr
        q_counts = {"default": SimpleNamespace(count=12), "ocr": SimpleNamespace(count=8)}
        with (
            override_settings(
                RQ_MAX_QUEUE_DEPTH=500,
                RQ_QUEUES={
                    "default": {"URL": "redis://127.0.0.1:6379/0"},
                    "ocr": {"URL": "redis://127.0.0.1:6379/0"},
                },
            ),
            patch("django_rq.get_queue", side_effect=lambda name: q_counts[name]),
        ):
            self.assertEqual(_rq_queue_depth(), 20)

        with (
            override_settings(
                RQ_MAX_QUEUE_DEPTH=500,
                RQ_QUEUES={"default": {"URL": "redis://127.0.0.1:6379/0"}},
            ),
            patch("django_rq.get_queue", side_effect=lambda name: q_counts[name]),
        ):
            self.assertEqual(_rq_queue_depth(), 12)

    def test_system_status_displays_all_four_queues_and_handles_dlq_actions(self):
        self.client.force_login(self.admin)
        fake_conn = MagicMock()
        fake_conn.ping.return_value = True

        queue_counts = {"default": 3, "search": 1, "notifications": 2, "ocr": 7}
        failed_counts = {"default": 0, "search": 0, "notifications": 1, "ocr": 1}
        dlq_ids = {"default": [], "search": [], "notifications": ["job-notif-1"], "ocr": ["job-ocr-1"]}
        registries = {}

        def make_registry(qname, connection=None):
            reg = MagicMock()
            reg.count = failed_counts[qname]
            reg.get_job_ids.return_value = list(dlq_ids[qname])
            registries[qname] = reg
            return reg

        fake_jobs = {
            "job-notif-1": SimpleNamespace(
                id="job-notif-1",
                func_name="library.services.notifications.dispatch_webhook_delivery_task",
                ended_at=None,
                created_at=None,
                exc_info="token=secret123",
            ),
            "job-ocr-1": SimpleNamespace(
                id="job-ocr-1",
                func_name="library.tasks.process_version",
                ended_at=None,
                created_at=None,
                exc_info="OCR timeout",
            ),
        }

        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                REDIS_URL="redis://127.0.0.1:6379/0",
                MEILI_ENABLED=False,
            ),
            patch("redis.from_url", return_value=fake_conn),
            patch("rq.Queue", side_effect=lambda qname, connection=None: SimpleNamespace(count=queue_counts[qname])),
            patch("rq.Worker.all", return_value=["w1"]),
            patch("rq.registry.FailedJobRegistry", side_effect=make_registry),
            patch("rq.job.Job.fetch_many", side_effect=lambda ids, connection=None: [fake_jobs.get(i) for i in ids]),
        ):
            resp = self.client.get(reverse("system_status"))
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode("utf-8")
            self.assertNotIn("style=", html)
            self.assertIn("处理队列 (default)", html)
            self.assertIn("OCR 队列 (ocr)", html)
            self.assertIn("索引队列 (search)", html)
            self.assertIn("通知队列 (notifications)", html)
            self.assertIn("job-notif-1", html)
            self.assertIn("job-ocr-1", html)
            self.assertNotIn("secret123", html)

            r_retry_ocr = self.client.post(
                reverse("system_status"),
                {"action": "dlq_retry", "queue_name": "ocr", "job_id": "job-ocr-1"},
            )
            self.assertEqual(r_retry_ocr.status_code, 302)
            registries["ocr"].requeue.assert_called_once_with("job-ocr-1")

            r_discard_notif = self.client.post(
                reverse("system_status"),
                {"action": "dlq_discard", "queue_name": "notifications", "job_id": "job-notif-1"},
            )
            self.assertEqual(r_discard_notif.status_code, 302)
            registries["notifications"].remove.assert_called_once_with("job-notif-1", delete_job=True)

    def test_metrics_view_zero_os_walk_readonly_cache_and_db_aggregate_caching(self):
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(
                DATA_ROOT=Path(tmpdir),
                MEDIA_ROOT=Path(tmpdir) / "files",
                METRICS_BEARER_TOKEN="prom-tok",
                DEV_SYNC_FILE_PROCESSING=True,
                MEILI_ENABLED=False,
            ),
        ):
            (Path(tmpdir) / "files").mkdir(parents=True, exist_ok=True)

            # 1. Cold cache -> -1 and cache_hit 0, zero os.walk
            with patch(
                "library.services.storage_governance.os.walk",
                side_effect=AssertionError("os.walk must not run in /metrics"),
            ):
                r_cold = self.client.get("/metrics", HTTP_AUTHORIZATION="Bearer prom-tok")
            self.assertEqual(r_cold.status_code, 200)
            cold_body = r_cold.content.decode("utf-8")
            self.assertIn("teaminfo_orphan_storage_bytes -1", cold_body)
            self.assertIn("teaminfo_orphan_storage_cache_hit 0", cold_body)
            self.assertIsNone(storage_governance.get_cached_orphan_storage_readonly())

            # 2. run_maintenance refreshes orphan storage cache asynchronously -> cache hit 1
            call_command("run_maintenance", stdout=io.StringIO())
            with patch(
                "library.services.storage_governance.os.walk",
                side_effect=AssertionError("os.walk must not run in /metrics"),
            ):
                r_warm = self.client.get("/metrics", HTTP_AUTHORIZATION="Bearer prom-tok")
            self.assertEqual(r_warm.status_code, 200)
            warm_body = r_warm.content.decode("utf-8")
            self.assertIn("teaminfo_orphan_storage_bytes 0", warm_body)
            self.assertIn("teaminfo_orphan_storage_cache_hit 1", warm_body)

            # 3. DB aggregate caching when TESTING=False
            cache.delete("teaminfo:metrics:db_aggregates:v1")
            with override_settings(TESTING=False, METRICS_DB_CACHE_TTL_SECONDS=15):
                with CaptureQueriesContext(connection) as q_first:
                    r_db1 = self.client.get("/metrics", HTTP_AUTHORIZATION="Bearer prom-tok")
                self.assertEqual(r_db1.status_code, 200)
                self.assertGreater(len(q_first), 0)

                with CaptureQueriesContext(connection) as q_second:
                    r_db2 = self.client.get("/metrics", HTTP_AUTHORIZATION="Bearer prom-tok")
                self.assertEqual(r_db2.status_code, 200)
                self.assertEqual(len(q_second), 0)

    def test_metrics_view_emits_telemetry_and_redis_memory_metrics_and_middleware_zero_sql(self):
        telemetry.reset_telemetry_for_tests()
        # Middleware HTTP recording adds zero SQL queries
        with CaptureQueriesContext(connection) as ctx:
            r_live = self.client.get("/health/live")
        self.assertEqual(r_live.status_code, 200)
        self.assertEqual(len(ctx), 0)

        telemetry.record_rq_job_metric("ocr", "ok", 1.25)
        telemetry.record_rq_job_metric("notifications", "failed", 0.4)
        telemetry.record_ocr_metric("partial")
        telemetry.record_libreoffice_metric("timeout")

        rq_conn = MagicMock()
        rq_conn.ping.return_value = True
        rq_conn.info.return_value = {"used_memory": 128 * 1024 * 1024, "maxmemory": 256 * 1024 * 1024}

        cache_conn = MagicMock()
        cache_conn.ping.return_value = True
        cache_conn.info.return_value = {"used_memory": 64 * 1024 * 1024, "maxmemory": 0}

        def redis_from_url_side_effect(url, **kwargs):
            if "redis-cache" in str(url):
                return cache_conn
            return rq_conn

        q_depths = {"default": 2, "search": 1, "notifications": 3, "ocr": 4}
        f_counts = {"default": 0, "search": 1, "notifications": 0, "ocr": 2}

        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                RQ_QUEUES={
                    "default": {"URL": "redis://redis-rq:6379/0"},
                    "search": {"URL": "redis://redis-rq:6379/0"},
                    "notifications": {"URL": "redis://redis-rq:6379/0"},
                    "ocr": {"URL": "redis://redis-rq:6379/0"},
                },
                CACHES={
                    "default": {
                        "BACKEND": "django.core.cache.backends.redis.RedisCache",
                        "LOCATION": "redis://redis-cache:6379/0",
                    }
                },
                METRICS_BEARER_TOKEN="prom-tok",
                MEILI_ENABLED=False,
            ),
            patch("redis.from_url", side_effect=redis_from_url_side_effect),
            patch("rq.Queue", side_effect=lambda q, connection=None: SimpleNamespace(count=q_depths[q])),
            patch("rq.Worker.all", return_value=["w1", "w2"]),
            patch(
                "rq.registry.FailedJobRegistry",
                side_effect=lambda q, connection=None: SimpleNamespace(count=f_counts[q]),
            ),
        ):
            r_met = self.client.get("/metrics", HTTP_AUTHORIZATION="Bearer prom-tok")

        self.assertEqual(r_met.status_code, 200)
        body = r_met.content.decode("utf-8")
        self.assertIn('teaminfo_http_requests_total{method="GET",status_class="2xx"}', body)
        self.assertIn('teaminfo_http_request_duration_seconds_bucket{le="+Inf"}', body)
        self.assertIn("teaminfo_http_request_duration_seconds_sum", body)
        self.assertIn("teaminfo_http_request_duration_seconds_count", body)
        self.assertIn('teaminfo_rq_jobs_total{queue="ocr",status="ok"} 1', body)
        self.assertIn('teaminfo_rq_jobs_total{queue="notifications",status="failed"} 1', body)
        self.assertIn('teaminfo_rq_job_duration_seconds_sum{queue="ocr"} 1.250000', body)
        self.assertIn('teaminfo_rq_job_duration_seconds_count{queue="ocr"} 1', body)
        self.assertIn('teaminfo_rq_queue_depth{queue="ocr"} 4', body)
        self.assertIn('teaminfo_rq_queue_depth{queue="notifications"} 3', body)
        self.assertIn('teaminfo_rq_failed_jobs_by_queue{queue="ocr"} 2', body)
        self.assertIn("teaminfo_rq_failed_jobs 3", body)
        self.assertIn('teaminfo_ocr_runs_total{outcome="partial"} 1', body)
        self.assertIn('teaminfo_libreoffice_runs_total{outcome="timeout"} 1', body)
        self.assertIn('teaminfo_redis_memory_used_bytes{role="rq"} 134217728', body)
        self.assertIn('teaminfo_redis_memory_max_bytes{role="rq"} 268435456', body)
        self.assertIn('teaminfo_redis_memory_usage_ratio{role="rq"} 0.500000', body)
        self.assertIn('teaminfo_redis_memory_used_bytes{role="cache"} 67108864', body)
        self.assertIn('teaminfo_redis_memory_max_bytes{role="cache"} 0', body)
        self.assertIn('teaminfo_redis_memory_usage_ratio{role="cache"} 0.000000', body)

    def test_watermark_cache_excluded_from_storage_gc_and_pruned_by_maintenance(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            media_root = Path(tmpdir)
            wm_dir = media_root / "_watermark_cache"
            wm_dir.mkdir(parents=True, exist_ok=True)
            expired_pdf = wm_dir / "old_cached.pdf"
            fresh_pdf = wm_dir / "fresh_cached.pdf"
            expired_pdf.write_bytes(b"%PDF-expired-payload")
            fresh_pdf.write_bytes(b"%PDF-fresh-payload")
            old_ts = time.time() - 7200
            os.utime(expired_pdf, (old_ts, old_ts))

            # storage_governance ignores _watermark_cache completely
            est = storage_governance.estimate_orphan_storage(grace_hours=0)
            self.assertEqual(est["orphan_file_count"], 0)
            self.assertEqual(list(storage_governance._iter_files_under(wm_dir)), [])
            gc_stats = storage_governance.run_storage_gc(dry_run=False, grace_hours=0)
            self.assertEqual(gc_stats["reclaimed_bytes"], 0)
            self.assertTrue(expired_pdf.exists())
            self.assertTrue(fresh_pdf.exists())

            # run_maintenance --dry-run reports watermark cache prune candidates without deleting
            dry_out = io.StringIO()
            call_command("run_maintenance", "--dry-run", "--json", stdout=dry_out)
            dry_data = json.loads(dry_out.getvalue())
            self.assertEqual(dry_data["watermark_cache_removed_files"], 1)
            self.assertEqual(dry_data["watermark_cache_reclaimed_bytes"], len(b"%PDF-expired-payload"))
            self.assertTrue(expired_pdf.exists())

            # run_maintenance apply prunes expired watermark cache while keeping fresh entries
            apply_out = io.StringIO()
            call_command("run_maintenance", "--json", stdout=apply_out)
            apply_data = json.loads(apply_out.getvalue())
            self.assertEqual(apply_data["watermark_cache_removed_files"], 1)
            self.assertEqual(apply_data["watermark_cache_reclaimed_bytes"], len(b"%PDF-expired-payload"))
            self.assertFalse(expired_pdf.exists())
            self.assertTrue(fresh_pdf.exists())

    def test_backup_sh_excludes_watermark_cache_in_archive(self):
        backup_sh = REPO_ROOT / "scripts" / "backup.sh"
        script_text = backup_sh.read_text(encoding="utf-8")
        self.assertIn("_watermark_cache", script_text)

        if not shutil.which("sqlite3"):
            self.skipTest("sqlite3 binary not installed")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            data_root = tmp / "data"
            files_dir = data_root / "files"
            (files_dir / "objects").mkdir(parents=True, exist_ok=True)
            (files_dir / "objects" / "keep.bin").write_bytes(b"keep-me")
            (files_dir / "_watermark_cache").mkdir(parents=True, exist_ok=True)
            (files_dir / "_watermark_cache" / "cached.pdf").write_bytes(b"skip-me")

            db_path = data_root / "teaminfo.sqlite3"
            subprocess.run(["sqlite3", str(db_path), "CREATE TABLE t (x INT);"], check=True)

            out_dir = tmp / "backups"
            stage_dir = tmp / "stage"
            proc = subprocess.run(
                [
                    "bash",
                    str(backup_sh),
                    "--mode",
                    "sqlite",
                    "--data-root",
                    str(data_root),
                    "--sqlite-path",
                    str(db_path),
                    "--output-dir",
                    str(out_dir),
                    "--stage-dir",
                    str(stage_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            archives = list(out_dir.glob("teaminfo-backup-sqlite-*.tar.gz"))
            self.assertEqual(len(archives), 1)
            with tarfile.open(archives[0], "r:gz") as tf:
                names = tf.getnames()
            self.assertTrue(any(n.endswith("/files/objects/keep.bin") for n in names), msg=names)
            self.assertFalse(any("_watermark_cache" in n for n in names), msg=names)

    def test_compose_and_deploy_monitoring_configs_valid(self):
        compose = yaml.safe_load((REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
        worker = compose["services"]["worker"]
        self.assertEqual(
            worker["command"],
            ["python", "manage.py", "rqworker", "search", "notifications", "default", "ocr"],
        )
        worker_heavy = compose["services"]["worker-heavy"]
        self.assertEqual(worker_heavy["profiles"], ["scaled"])
        self.assertEqual(
            worker_heavy["command"],
            ["python", "manage.py", "rqworker", "default", "ocr"],
        )
        self.assertIn("healthcheck", worker_heavy)
        self.assertEqual(worker_heavy["logging"]["driver"], "json-file")
        self.assertEqual(worker_heavy["logging"]["options"]["max-size"], "20m")
        self.assertEqual(worker_heavy["logging"]["options"]["max-file"], "5")

        alerts_path = REPO_ROOT / "deploy" / "monitoring" / "prometheus_alerts.yml"
        alerts = yaml.safe_load(alerts_path.read_text(encoding="utf-8"))
        rules = alerts["groups"][0]["rules"]
        alert_names = {rule["alert"] for rule in rules}
        self.assertGreaterEqual(len(alert_names), 10)
        for expected_expr in (
            "up{job=",
            "teaminfo_http_requests_total",
            "teaminfo_http_request_duration_seconds_bucket",
            "teaminfo_rq_queue_depth",
            "teaminfo_rq_failed_jobs",
            "teaminfo_ocr_runs_total",
            "teaminfo_libreoffice_runs_total",
            "teaminfo_meili_circuit_open",
            "teaminfo_redis_memory_usage_ratio",
            "teaminfo_disk_free_bytes",
        ):
            self.assertTrue(any(expected_expr in rule["expr"] for rule in rules), f"Missing expr {expected_expr}")

        service_text = (REPO_ROOT / "deploy" / "monitoring" / "systemd" / "teaminfo-backup.service").read_text(
            encoding="utf-8"
        )
        timer_text = (REPO_ROOT / "deploy" / "monitoring" / "systemd" / "teaminfo-backup.timer").read_text(
            encoding="utf-8"
        )
        self.assertIn("[Unit]", service_text)
        self.assertIn("[Service]", service_text)
        self.assertIn("scripts/backup.sh", service_text)
        self.assertIn("[Unit]", timer_text)
        self.assertIn("[Timer]", timer_text)
        self.assertIn("OnCalendar=", timer_text)
        self.assertIn("teaminfo-backup.service", timer_text)
