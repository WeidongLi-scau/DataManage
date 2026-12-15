from __future__ import annotations

from datetime import timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
import yaml

from library.context_processors import _resolve_unread_notification_count, unread_notification_cache_key
from library.middleware import PasswordChangeRequiredMiddleware
from library.models import (
    ArchiveGroup,
    AuditLog,
    ChunkedUploadSession,
    Folder,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialRelation,
    MaterialTextChunk,
    MaterialVersion,
    Notification,
    StoredFile,
    Tag,
    UserSession,
)
from library.services.material_ops import notify_annotation_activity
from library.services.notifications import dispatch_email_notification_task
from library.services.search.meili import (
    _meili_cb_settings,
    is_meili_circuit_open,
    record_meili_failure,
    reset_meili_circuit,
)
from library.services.storage_governance import estimate_orphan_storage, run_storage_gc
from library.services.uploads import _get_or_create_stored_file_from_stream
from library.views.search import get_facet_catalog_version

User = get_user_model()
REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_settings_probe(expr: str, env_overrides: dict[str, str | None]) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYTHONPATH": str(REPO_ROOT),
        "SQLITE_PATH": "/tmp/teaminfo-settings-probe-unused.sqlite3",
        "DATA_ROOT": "/tmp/teaminfo-settings-probe-data",
        "STATIC_ROOT": "/tmp/teaminfo-settings-probe-static",
    }
    for key, val in env_overrides.items():
        if val is None:
            env.pop(key, None)
        else:
            env[key] = val
    return subprocess.run(
        [sys.executable, "-c", expr],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class TrackB1SettingsAndComposeTests(SimpleTestCase):
    EXPECTED_WIRED_SETTINGS = (
        "PUBLIC_BASE_URL",
        "EMAIL_BACKEND",
        "EMAIL_HOST",
        "EMAIL_PORT",
        "EMAIL_HOST_USER",
        "EMAIL_HOST_PASSWORD",
        "EMAIL_USE_TLS",
        "EMAIL_USE_SSL",
        "DEFAULT_FROM_EMAIL",
        "API_AUTH_AUDIT_WINDOW_SECONDS",
        "API_AUTH_AUDIT_BURST",
        "PUBLICATION_EXPORT_MAX_ROWS",
        "SEARCH_EXPORT_MAX_ROWS",
        "RQ_MIN_WORKERS",
        "MEILI_REQUIRED_FOR_READY",
        "MEILI_CB_FAILURE_THRESHOLD",
        "MEILI_CB_OPEN_SECONDS",
        "MEILI_CB_FAILURE_WINDOW_SECONDS",
        "PREVIEW_TIFF_MAX_PAGES",
        "PREVIEW_XLSX_MAX_SHEETS",
        "PREVIEW_ZIP_MAX_ENTRIES",
        "PREVIEW_ZIP_MAX_COMPRESSION_RATIO",
        "MAX_IMAGE_PIXELS",
        "PENDING_UPLOAD_TTL_SECONDS",
        "USER_SESSION_STALE_SECONDS",
        "USER_SESSION_LAST_SEEN_THROTTLE_SECONDS",
        "NOTIFICATION_WEBHOOK_TIMEOUT",
        "NOTIFICATION_WEBHOOK_ALLOW_PRIVATE_URLS",
        "OIDC_JWKS_URI",
        "OIDC_SCOPE",
        "OIDC_TIMEOUT_SECONDS",
        "OIDC_AUTO_CREATE_USER",
        "LDAP_AUTO_CREATE_USER",
        "AUDIT_LOG_RETENTION_DAYS",
        "NOTIFICATION_RETENTION_DAYS",
        "CHUNKED_UPLOAD_RETENTION_DAYS",
    )

    def test_all_36_settings_declared_and_env_wired(self):
        for attr in self.EXPECTED_WIRED_SETTINGS:
            with self.subTest(setting=attr):
                self.assertTrue(hasattr(settings, attr), f"Missing setting {attr}")

        probe = (
            "import json; from django.conf import settings; "
            "print(json.dumps({"
            "'PUBLIC_BASE_URL': settings.PUBLIC_BASE_URL, "
            "'MEILI_REQUIRED_FOR_READY': settings.MEILI_REQUIRED_FOR_READY, "
            "'MEILI_CB_FAILURE_THRESHOLD': settings.MEILI_CB_FAILURE_THRESHOLD, "
            "'PREVIEW_TIFF_MAX_PAGES': settings.PREVIEW_TIFF_MAX_PAGES, "
            "'MAX_IMAGE_PIXELS': settings.MAX_IMAGE_PIXELS, "
            "'USER_SESSION_LAST_SEEN_THROTTLE_SECONDS': settings.USER_SESSION_LAST_SEEN_THROTTLE_SECONDS, "
            "'OIDC_AUTO_CREATE_USER': settings.OIDC_AUTO_CREATE_USER, "
            "'LDAP_AUTO_CREATE_USER': settings.LDAP_AUTO_CREATE_USER, "
            "'AUDIT_LOG_RETENTION_DAYS': settings.AUDIT_LOG_RETENTION_DAYS, "
            "'NOTIFICATION_RETENTION_DAYS': settings.NOTIFICATION_RETENTION_DAYS, "
            "'CHUNKED_UPLOAD_RETENTION_DAYS': settings.CHUNKED_UPLOAD_RETENTION_DAYS, "
            "'RQ_MIN_WORKERS': settings.RQ_MIN_WORKERS"
            "}))"
        )
        res = _run_settings_probe(
            probe,
            {
                "DJANGO_SETTINGS_MODULE": "config.settings",
                "DJANGO_DEBUG": "1",
                "PUBLIC_BASE_URL": "https://archive.example.edu/",
                "MEILI_REQUIRED_FOR_READY": "1",
                "MEILI_CB_FAILURE_THRESHOLD": "7",
                "PREVIEW_TIFF_MAX_PAGES": "18",
                "MAX_IMAGE_PIXELS": "1234567",
                "USER_SESSION_LAST_SEEN_THROTTLE_SECONDS": "45",
                "OIDC_AUTO_CREATE_USER": "1",
                "LDAP_AUTO_CREATE_USER": "0",
                "AUDIT_LOG_RETENTION_DAYS": "90",
                "NOTIFICATION_RETENTION_DAYS": "30",
                "CHUNKED_UPLOAD_RETENTION_DAYS": "14",
                "RQ_MIN_WORKERS": "3",
            },
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["PUBLIC_BASE_URL"], "https://archive.example.edu")
        self.assertTrue(data["MEILI_REQUIRED_FOR_READY"])
        self.assertEqual(data["MEILI_CB_FAILURE_THRESHOLD"], 7)
        self.assertEqual(data["PREVIEW_TIFF_MAX_PAGES"], 18)
        self.assertEqual(data["MAX_IMAGE_PIXELS"], 1234567)
        self.assertEqual(data["USER_SESSION_LAST_SEEN_THROTTLE_SECONDS"], 45)
        self.assertTrue(data["OIDC_AUTO_CREATE_USER"])
        self.assertFalse(data["LDAP_AUTO_CREATE_USER"])
        self.assertEqual(data["AUDIT_LOG_RETENTION_DAYS"], 90)
        self.assertEqual(data["NOTIFICATION_RETENTION_DAYS"], 30)
        self.assertEqual(data["CHUNKED_UPLOAD_RETENTION_DAYS"], 14)
        self.assertEqual(data["RQ_MIN_WORKERS"], 3)

    def test_email_tls_and_ssl_mutual_exclusion(self):
        res = _run_settings_probe(
            "import config.settings",
            {
                "DJANGO_DEBUG": "1",
                "EMAIL_USE_TLS": "1",
                "EMAIL_USE_SSL": "1",
            },
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ImproperlyConfigured", res.stderr)
        self.assertIn("EMAIL_USE_TLS", res.stderr)

    def test_meili_cb_failure_threshold_unification(self):
        reset_meili_circuit()
        with override_settings(
            MEILI_ENABLED=True,
            MEILI_CB_FAILURE_THRESHOLD=2,
            MEILI_CB_OPEN_SECONDS=30,
            MEILI_CB_FAILURE_WINDOW_SECONDS=60,
        ):
            threshold, open_s, win_s = _meili_cb_settings()
            self.assertEqual((threshold, open_s, win_s), (2, 30, 60))
            record_meili_failure("boom1")
            self.assertFalse(is_meili_circuit_open())
            record_meili_failure("boom2")
            self.assertTrue(is_meili_circuit_open())
        reset_meili_circuit()

        res = _run_settings_probe(
            "from django.conf import settings; print(settings.MEILI_CB_FAILURE_THRESHOLD)",
            {
                "DJANGO_SETTINGS_MODULE": "config.settings",
                "DJANGO_DEBUG": "1",
                "MEILI_CIRCUIT_FAILURE_THRESHOLD": "9",
            },
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stdout.strip(), "9")

    def test_fast_hashers_blocked_when_not_testing_and_not_debug(self):
        res = _run_settings_probe(
            "import json; from django.conf import settings; print(json.dumps(settings.PASSWORD_HASHERS))",
            {
                "DJANGO_SETTINGS_MODULE": "config.settings",
                "DJANGO_DEBUG": "0",
                "DJANGO_SECRET_KEY": "a" * 64,
                "TEAMINFO_TEST_FAST_HASHERS": "1",
            },
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        hashers = json.loads(res.stdout)
        self.assertFalse(any("MD5PasswordHasher" in item for item in hashers))

    def test_redis_url_password_encoding_empty_password_and_locmem_fallback(self):
        probe = (
            "import json; from django.conf import settings; "
            "print(json.dumps({'redis_url': settings.RQ_QUEUES['default']['URL'], 'cache': settings.CACHES['default']}))"
        )
        special_pw = "p@ss:/+?=#"
        res_pw = _run_settings_probe(
            probe,
            {
                "DJANGO_SETTINGS_MODULE": "config.settings",
                "DJANGO_DEBUG": "1",
                "CACHE_BACKEND": "redis",
                "REDIS_HOST": "redis",
                "REDIS_CACHE_HOST": "redis-cache",
                "REDIS_PASSWORD": special_pw,
            },
        )
        self.assertEqual(res_pw.returncode, 0, msg=res_pw.stderr)
        data_pw = json.loads(res_pw.stdout)
        self.assertEqual(data_pw["redis_url"], "redis://:p%40ss%3A%2F%2B%3F%3D%23@redis:6379/0")
        self.assertEqual(
            data_pw["cache"]["LOCATION"],
            "redis://:p%40ss%3A%2F%2B%3F%3D%23@redis-cache:6379/0",
        )

        res_empty_pw = _run_settings_probe(
            probe,
            {
                "DJANGO_SETTINGS_MODULE": "config.settings",
                "DJANGO_DEBUG": "1",
                "CACHE_BACKEND": "redis",
                "REDIS_HOST": "redis",
                "REDIS_CACHE_HOST": "redis-cache",
                "REDIS_PASSWORD": "",
            },
        )
        self.assertEqual(res_empty_pw.returncode, 0, msg=res_empty_pw.stderr)
        data_empty_pw = json.loads(res_empty_pw.stdout)
        self.assertEqual(data_empty_pw["redis_url"], "redis://redis:6379/0")
        self.assertNotIn(":@", data_empty_pw["redis_url"])
        self.assertEqual(data_empty_pw["cache"]["LOCATION"], "redis://redis-cache:6379/0")

        res_locmem = _run_settings_probe(
            probe,
            {
                "DJANGO_SETTINGS_MODULE": "config.settings",
                "DJANGO_DEBUG": "0",
                "DJANGO_SECRET_KEY": "a" * 64,
                "REDIS_URL": "",
                "REDIS_CACHE_URL": "",
            },
        )
        self.assertEqual(res_locmem.returncode, 0, msg=res_locmem.stderr)
        data_locmem = json.loads(res_locmem.stdout)
        self.assertEqual(data_locmem["redis_url"], "")
        self.assertEqual(data_locmem["cache"]["BACKEND"], "django.core.cache.backends.locmem.LocMemCache")

    def test_compose_and_egress_structure(self):
        compose = yaml.safe_load((REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
        egress = yaml.safe_load((REPO_ROOT / "compose.egress.yaml").read_text(encoding="utf-8"))

        services = compose["services"]
        for svc_name in ("web", "worker", "maintenance"):
            self.assertEqual(services[svc_name]["environment"]["RUNNING_UNDER_COMPOSE"], "1")

        redis_cmd = " ".join(services["redis"]["command"])
        redis_cache_cmd = " ".join(services["redis-cache"]["command"])
        self.assertIn("--maxmemory-policy noeviction", redis_cmd)
        self.assertIn("--maxmemory-policy allkeys-lru", redis_cache_cmd)

        maint = services["maintenance"]
        maint_cmd = "\n".join(maint["command"])
        self.assertIn("trap on_term TERM INT", maint_cmd)
        self.assertIn("run_maintenance", maint_cmd)
        self.assertIn("maintenance-heartbeat", maint_cmd)
        self.assertIn("healthcheck", maint)

        for svc_name in ("web", "worker", "maintenance"):
            self.assertIn("egress", egress["services"][svc_name]["networks"])


class TrackB2ConstraintsSignalsAndNotificationsTests(TestCase):
    def setUp(self):
        self.group = ArchiveGroup.objects.create(name="B2组", is_public=True)
        self.user = User.objects.create_user(username="b2user", password="Password123!", email="b2@example.com")
        self.mention_user = User.objects.create_user(
            username="b2mention", password="Password123!", email="mention@example.com"
        )
        GroupMembership.objects.create(user=self.user, group=self.group, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(user=self.mention_user, group=self.group, role=GroupMembership.Role.VIEWER)
        self.material = Material.objects.create(title="Track B2 Material", uploaded_by=self.user)
        self.material.groups.add(self.group)
        self.material2 = Material.objects.create(title="Track B2 Material 2", uploaded_by=self.user)
        self.material2.groups.add(self.group)
        self.version = MaterialVersion.objects.create(
            material=self.material,
            version_number=1,
            original_name="b2.txt",
            extracted_text="initial extracted text for b2",
            created_by=self.user,
        )
        self.material.current_version = self.version
        self.material.save(update_fields=["current_version"])

    def test_database_constraints_enforced(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            MaterialTextChunk.objects.create(version=self.version, seq=0, content="duplicate seq")

        Tag.objects.create(name="Quantum")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tag.objects.create(name="quantum")

        folder = Folder.objects.create(group=self.group, name="RootFolder")
        folder.parent = folder
        with self.assertRaises(IntegrityError), transaction.atomic():
            folder.save()

        MaterialRelation.objects.create(
            from_material=self.material,
            to_material=self.material2,
            relation_type=MaterialRelation.RelationType.RELATED,
            created_by=self.user,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            MaterialRelation.objects.create(
                from_material=self.material2,
                to_material=self.material,
                relation_type=MaterialRelation.RelationType.RELATED,
                created_by=self.user,
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            MaterialRelation.objects.create(
                from_material=self.material,
                to_material=self.material,
                relation_type=MaterialRelation.RelationType.RELATED,
                created_by=self.user,
            )

        with self.assertRaises(IntegrityError), transaction.atomic():
            ChunkedUploadSession.objects.create(
                user=self.user,
                group=self.group,
                filename="neg.bin",
                total_size=-1,
                chunk_size=1024,
                total_chunks=1,
                expires_at=timezone.now() + timedelta(hours=1),
            )

    def test_material_version_dirty_text_chunk_sync_tracking(self):
        loaded = MaterialVersion.objects.get(pk=self.version.pk)
        with patch("library.services.search.sync_version_text_chunks") as mock_sync:
            loaded.change_note = "note 1"
            loaded.save()
            mock_sync.assert_not_called()

        deferred = MaterialVersion.objects.defer("extracted_text").get(pk=self.version.pk)
        with patch("library.services.search.sync_version_text_chunks") as mock_sync:
            deferred.change_note = "note 2"
            deferred.save()
            mock_sync.assert_not_called()

        loaded.refresh_from_db()
        with patch("library.services.search.sync_version_text_chunks") as mock_sync:
            loaded.change_note = "note 3"
            loaded.save()
            mock_sync.assert_not_called()

            loaded.extracted_text = "updated extracted text body"
            loaded.save()
            mock_sync.assert_called_once_with(loaded)

        loaded.refresh_from_db()
        with patch("library.services.search.sync_version_text_chunks") as mock_sync:
            loaded.change_note = "note 4"
            loaded.save()
            mock_sync.assert_not_called()

    def test_0027_migration_cleans_dirty_data_and_applies_constraints(self):
        with tempfile.TemporaryDirectory(prefix="teaminfo-mig0027-") as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "mig.sqlite3"
            data_root = tmp_dir / "data"
            static_root = tmp_dir / "static"
            data_root.mkdir()
            static_root.mkdir()

            env = {
                **os.environ,
                "DB_ENGINE": "sqlite",
                "SQLITE_PATH": str(db_path),
                "DATA_ROOT": str(data_root),
                "STATIC_ROOT": str(static_root),
                "DJANGO_DEBUG": "1",
            }
            res_auth = subprocess.run(
                [sys.executable, "manage.py", "migrate", "auth", "--noinput"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_auth.returncode, 0, msg=res_auth.stderr)
            res_26 = subprocess.run(
                [sys.executable, "manage.py", "migrate", "library", "0026", "--noinput"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_26.returncode, 0, msg=res_26.stderr)

            seed_script = """
import django
django.setup()
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

executor = MigrationExecutor(connection)
apps_0026 = executor.loader.project_state(list(executor.loader.applied_migrations)).apps
ArchiveGroup = apps_0026.get_model("library", "ArchiveGroup")
ChunkedUploadSession = apps_0026.get_model("library", "ChunkedUploadSession")
Material = apps_0026.get_model("library", "Material")
MaterialRelation = apps_0026.get_model("library", "MaterialRelation")
MaterialTextChunk = apps_0026.get_model("library", "MaterialTextChunk")
MaterialVersion = apps_0026.get_model("library", "MaterialVersion")
Tag = apps_0026.get_model("library", "Tag")

User = get_user_model()
u = User.objects.create_user(username="u1", password="Password123!")
g = ArchiveGroup.objects.create(name="G1", is_public=True)
m1 = Material.objects.create(title="M1", uploaded_by_id=u.pk)
m2 = Material.objects.create(title="M2", uploaded_by_id=u.pk)
m1.groups.add(g)
m2.groups.add(g)
v = MaterialVersion.objects.create(material=m1, version_number=1, original_name="a.txt", created_by_id=u.pk)
MaterialTextChunk.objects.bulk_create([
    MaterialTextChunk(version=v, seq=0, content="keep"),
    MaterialTextChunk(version=v, seq=0, content="drop"),
])
t_keep = Tag.objects.create(name="Optics", slug="optics")
t_dup = Tag.objects.create(name="optics", slug="optics-2")
m1.tag_items.add(t_keep)
m2.tag_items.add(t_dup)
MaterialRelation.objects.bulk_create([
    MaterialRelation(from_material=m1, to_material=m2, created_by_id=u.pk),
    MaterialRelation(from_material=m2, to_material=m1, created_by_id=u.pk),
])
ChunkedUploadSession.objects.create(
    user_id=u.pk,
    group=g,
    filename="neg.bin",
    total_size=-50,
    chunk_size=1024,
    total_chunks=1,
    expires_at=timezone.now() + timedelta(hours=1),
)
print(t_keep.pk)
"""
            res_seed = subprocess.run(
                [sys.executable, "-c", seed_script],
                cwd=str(REPO_ROOT),
                env={**env, "DJANGO_SETTINGS_MODULE": "config.settings"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_seed.returncode, 0, msg=res_seed.stderr)
            tag_keep = int(res_seed.stdout.strip().splitlines()[-1])

            res_27 = subprocess.run(
                [sys.executable, "manage.py", "migrate", "library", "0027", "--noinput"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_27.returncode, 0, msg=res_27.stderr)

            conn = sqlite3.connect(str(db_path))
            try:
                cur = conn.cursor()
                self.assertEqual(cur.execute("SELECT COUNT(*) FROM library_materialtextchunk").fetchone()[0], 1)
                self.assertEqual(cur.execute("SELECT COUNT(*) FROM library_tag").fetchone()[0], 1)
                m2m_tags = cur.execute("SELECT tag_id FROM library_material_tag_items").fetchall()
                self.assertEqual(m2m_tags, [(tag_keep,), (tag_keep,)])
                self.assertEqual(cur.execute("SELECT COUNT(*) FROM library_materialrelation").fetchone()[0], 1)
                self.assertEqual(cur.execute("SELECT total_size FROM library_chunkeduploadsession").fetchone()[0], 0)
            finally:
                conn.close()

    def test_facet_cache_signals_bump_version(self):
        cache.clear()
        with override_settings(TESTING=False):
            v0 = get_facet_catalog_version()

            tag = Tag.objects.create(name="SignalTag")
            v1 = get_facet_catalog_version()
            self.assertGreater(v1, v0)

            self.material.tag_items.add(tag)
            v2 = get_facet_catalog_version()
            self.assertGreater(v2, v1)

            cat = MaterialCategory.objects.create(name="SignalCat")
            v3 = get_facet_catalog_version()
            self.assertGreater(v3, v2)

            other = User.objects.create_user(username="b2siguser", password="Password123!")
            membership = GroupMembership.objects.create(user=other, group=self.group, role=GroupMembership.Role.VIEWER)
            v4 = get_facet_catalog_version()
            self.assertGreater(v4, v3)

            membership.delete()
            cat.delete()
            tag.delete()
            self.assertGreater(get_facet_catalog_version(), v4)
        cache.clear()

    def test_unread_notification_cache_resilience_and_invalidation(self):
        Notification.objects.create(
            recipient=self.user,
            kind=Notification.Kind.MENTION,
            title="Unread 1",
            is_read=False,
        )
        req = self.client.request().wsgi_request
        cache.clear()

        with patch("library.context_processors.cache.get", side_effect=ConnectionError("redis down")):
            self.assertEqual(_resolve_unread_notification_count(req, self.user), 1)

        req2 = self.client.request().wsgi_request
        with patch("library.context_processors.cache.set", side_effect=ConnectionError("redis down")):
            self.assertEqual(_resolve_unread_notification_count(req2, self.user), 1)

        cache.set(unread_notification_cache_key(self.user.pk), 99, timeout=300)
        self.client.force_login(self.user)
        resp = self.client.post(reverse("notification_mark_all_read"), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(cache.get(unread_notification_cache_key(self.user.pk)))

    def test_notify_annotation_activity_and_public_base_url_email_link(self):
        annot = MaterialAnnotation.objects.create(
            material=self.material,
            version=self.version,
            author=self.user,
            body=f"Please check @{self.mention_user.username}",
        )
        recipient_ids = notify_annotation_activity(annot, actor=self.user)
        self.assertEqual(recipient_ids, [self.mention_user.pk])

        notif = Notification.objects.filter(recipient=self.mention_user).latest("id")
        self.assertTrue(notif.link_url.startswith("/"))

        mail.outbox.clear()
        with override_settings(
            NOTIFICATION_EMAIL_ENABLED=True,
            PUBLIC_BASE_URL="https://library.team.internal",
            DEFAULT_FROM_EMAIL="noreply@team.internal",
        ):
            res = dispatch_email_notification_task(notif.pk)
        self.assertTrue(res["email_sent"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].from_email, "noreply@team.internal")
        self.assertIn(f"https://library.team.internal{notif.link_url}", mail.outbox[0].body)


class TrackB3StorageThrottleAndMaintenanceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="b3user", password="Password123!")
        self.group = ArchiveGroup.objects.create(name="B3组", is_public=False)
        GroupMembership.objects.create(user=self.user, group=self.group, role=GroupMembership.Role.EDITOR)
        self.material = Material.objects.create(title="B3 Material", uploaded_by=self.user)
        self.material.groups.add(self.group)

    def test_tiff_pages_orphan_estimation_gc_and_query_bound(self):
        with tempfile.TemporaryDirectory(prefix="teaminfo-b3-tiff-") as tmp_media:
            media_root = Path(tmp_media)
            active_sha = "a" * 64
            orphan_sha = "b" * 64
            StoredFile.objects.create(
                sha256=active_sha,
                file_size=10,
                content_type="image/tiff",
                file=f"objects/{active_sha[:2]}/{active_sha}",
            )
            tiff_dir = media_root / "tiff_pages"
            active_dir = tiff_dir / active_sha[:2]
            orphan_dir = tiff_dir / orphan_sha[:2]
            active_dir.mkdir(parents=True)
            orphan_dir.mkdir(parents=True)

            active_pngs = [active_dir / f"{active_sha}_p{i}.png" for i in range(1, 11)]
            orphan_pngs = [orphan_dir / f"{orphan_sha}_p{i}.png" for i in range(1, 5)]
            old_ts = (timezone.now() - timedelta(hours=48)).timestamp()
            for p in [*active_pngs, *orphan_pngs]:
                p.write_bytes(b"png-data")
                os.utime(p, (old_ts, old_ts))

            with override_settings(MEDIA_ROOT=str(media_root)):
                with CaptureQueriesContext(connection) as est_ctx:
                    est = estimate_orphan_storage(grace_hours=24)
                self.assertLessEqual(len(est_ctx), 12)
                self.assertEqual(est["orphan_tiff_page_count"], 4)

                with CaptureQueriesContext(connection) as dry_gc_ctx:
                    dry_stats = run_storage_gc(grace_hours=24, dry_run=True)
                self.assertLessEqual(len(dry_gc_ctx), 12)
                self.assertEqual(dry_stats["orphan_tiff_pages_deleted"], 4)

                stats = run_storage_gc(grace_hours=24, dry_run=False)
                self.assertEqual(stats["orphan_tiff_pages_deleted"], 4)
                for p in active_pngs:
                    self.assertTrue(p.exists())
                for p in orphan_pngs:
                    self.assertFalse(p.exists())

    def test_dedup_upload_rebuilds_missing_blob_and_refreshes_mtime(self):
        with tempfile.TemporaryDirectory(prefix="teaminfo-b3-dedup-") as tmp_media:
            media_root = Path(tmp_media)
            payload = b"dedup-content-track-b3"
            digest = hashlib.sha256(payload).hexdigest()
            legacy_rel = f"materials/legacy_{digest[:8]}.bin"
            legacy_path = media_root / legacy_rel
            legacy_path.parent.mkdir(parents=True, exist_ok=True)

            StoredFile.objects.create(
                sha256=digest,
                file_size=len(payload),
                content_type="application/octet-stream",
                file=legacy_rel,
            )
            storage_override = FileSystemStorage(location=str(media_root))
            # Case 1: Missing blob on disk -> rebuilt to exact stored_file.file.name
            with (
                override_settings(MEDIA_ROOT=str(media_root)),
                patch("library.services.uploads.default_storage", storage_override),
            ):
                sf1, newly_saved = _get_or_create_stored_file_from_stream(
                    sha256=digest,
                    file_size=len(payload),
                    content_type="application/octet-stream",
                    open_file_cb=lambda: io.BytesIO(payload),
                )
            self.assertIsNone(newly_saved)
            self.assertEqual(sf1.file.name, legacy_rel)
            self.assertTrue(legacy_path.is_file())
            self.assertEqual(legacy_path.read_bytes(), payload)

            # Case 2: Existing blob with old mtime -> refreshed on dedup hit
            stale_ts = (timezone.now() - timedelta(days=10)).timestamp()
            os.utime(legacy_path, (stale_ts, stale_ts))
            with (
                override_settings(MEDIA_ROOT=str(media_root)),
                patch("library.services.uploads.default_storage", storage_override),
            ):
                sf2, _ = _get_or_create_stored_file_from_stream(
                    sha256=digest,
                    file_size=len(payload),
                    content_type="application/octet-stream",
                    open_file_cb=lambda: io.BytesIO(payload),
                )
            self.assertEqual(sf2.pk, sf1.pk)
            self.assertGreater(legacy_path.stat().st_mtime, stale_ts + 3600)

    def test_user_session_last_seen_throttle(self):
        cache.clear()
        old_seen = timezone.now() - timedelta(minutes=20)
        us = UserSession.objects.create(user=self.user, session_key="b3-sess-key-1")
        UserSession.objects.filter(pk=us.pk).update(last_seen_at=old_seen)

        with override_settings(TESTING=False, USER_SESSION_LAST_SEEN_THROTTLE_SECONDS=300):
            # Cache miss + stale DB row -> updates last_seen_at and populates cache
            PasswordChangeRequiredMiddleware._touch_active_user_session("b3-sess-key-1")
            us.refresh_from_db()
            self.assertGreater(us.last_seen_at, old_seen)

            # Cache hit -> 0 DB queries
            with self.assertNumQueries(0):
                PasswordChangeRequiredMiddleware._touch_active_user_session("b3-sess-key-1")

            # Cache miss + fresh DB row -> conditional update affects 0 rows
            cache.delete("usess_seen:v1:b3-sess-key-1")
            before_ts = us.last_seen_at
            PasswordChangeRequiredMiddleware._touch_active_user_session("b3-sess-key-1")
            us.refresh_from_db()
            self.assertEqual(us.last_seen_at, before_ts)

        # throttle=0 -> updates unconditionally
        UserSession.objects.filter(pk=us.pk).update(last_seen_at=old_seen)
        with override_settings(TESTING=False, USER_SESSION_LAST_SEEN_THROTTLE_SECONDS=0):
            PasswordChangeRequiredMiddleware._touch_active_user_session("b3-sess-key-1")
            us.refresh_from_db()
            self.assertGreater(us.last_seen_at, old_seen)
        cache.clear()

    def test_run_maintenance_batches_500plus_sessions_dry_run_and_retention(self):
        with tempfile.TemporaryDirectory(prefix="teaminfo-b3-maint-") as tmp_media:
            now = timezone.now()
            stale_dt = now - timedelta(days=60)
            expire_future = now + timedelta(days=3)

            django_sessions = []
            user_sessions = []
            for idx in range(520):
                skey = f"b3exp_{idx:04d}_{uuid.uuid4().hex[:8]}"
                django_sessions.append(Session(session_key=skey, session_data="abc", expire_date=expire_future))
                user_sessions.append(UserSession(user=self.user, session_key=skey))
            Session.objects.bulk_create(django_sessions, batch_size=250)
            UserSession.objects.bulk_create(user_sessions, batch_size=250)
            UserSession.objects.filter(session_key__startswith="b3exp_").update(last_seen_at=stale_dt)

            old_audit = AuditLog.objects.create(actor=self.user, action="b3.old.audit")
            AuditLog.objects.filter(pk=old_audit.pk).update(created_at=now - timedelta(days=400))

            old_notif = Notification.objects.create(
                recipient=self.user,
                kind=Notification.Kind.MENTION,
                title="Old read notif",
                is_read=True,
                read_at=now - timedelta(days=120),
            )
            Notification.objects.filter(pk=old_notif.pk).update(created_at=now - timedelta(days=120))

            old_chunk = ChunkedUploadSession.objects.create(
                user=self.user,
                group=self.group,
                filename="old.bin",
                total_size=10,
                chunk_size=10,
                total_chunks=1,
                status=ChunkedUploadSession.Status.COMPLETED,
                expires_at=now - timedelta(days=30),
            )
            ChunkedUploadSession.objects.filter(pk=old_chunk.pk).update(updated_at=now - timedelta(days=30))

            with override_settings(
                MEDIA_ROOT=tmp_media,
                USER_SESSION_STALE_SECONDS=86400,
                AUDIT_LOG_RETENTION_DAYS=365,
                NOTIFICATION_RETENTION_DAYS=90,
                CHUNKED_UPLOAD_RETENTION_DAYS=14,
            ):
                dry_out = io.StringIO()
                call_command("run_maintenance", "--dry-run", "--json", stdout=dry_out)
                dry_data = json.loads(dry_out.getvalue())
                self.assertEqual(dry_data["expired_user_sessions"], 520)
                self.assertEqual(dry_data["expired_django_sessions"], 520)
                self.assertEqual(Session.objects.filter(session_key__startswith="b3exp_").count(), 520)
                self.assertTrue(AuditLog.objects.filter(pk=old_audit.pk).exists())
                self.assertTrue(Notification.objects.filter(pk=old_notif.pk).exists())
                self.assertTrue(ChunkedUploadSession.objects.filter(pk=old_chunk.pk).exists())

                out = io.StringIO()
                with patch("library.management.commands.run_maintenance.call_command") as mock_subcmd:
                    call_command("run_maintenance", "--json", stdout=out)
                mock_subcmd.assert_any_call("clearsessions")
                data = json.loads(out.getvalue())
                self.assertEqual(data["expired_user_sessions"], 520)
                self.assertEqual(data["expired_django_sessions"], 520)
                self.assertGreaterEqual(data["purged_audit_logs"], 1)
                self.assertGreaterEqual(data["purged_notifications"], 1)
                self.assertGreaterEqual(data["purged_chunk_sessions"], 1)
                self.assertEqual(Session.objects.filter(session_key__startswith="b3exp_").count(), 0)
                self.assertFalse(AuditLog.objects.filter(pk=old_audit.pk).exists())
                self.assertFalse(Notification.objects.filter(pk=old_notif.pk).exists())
                self.assertFalse(ChunkedUploadSession.objects.filter(pk=old_chunk.pk).exists())


class TrackB4BackupAndRestoreHardeningTests(SimpleTestCase):
    BACKUP_SCRIPT = str(REPO_ROOT / "scripts" / "backup.sh")
    RESTORE_SCRIPT = str(REPO_ROOT / "scripts" / "restore.sh")
    RESTORE_CHECK_SCRIPT = str(REPO_ROOT / "scripts" / "restore-check.sh")

    def _seed_sqlite_and_media(self, root: Path) -> tuple[Path, Path]:
        db_path = root / "app.sqlite3"
        data_root = root / "data"
        files_dir = data_root / "files"
        (files_dir / "objects" / "ab").mkdir(parents=True)
        (files_dir / "objects" / "ab" / ("ab" * 32)).write_bytes(b"cas-blob-payload")
        (files_dir / "previews").mkdir()
        (files_dir / "previews" / "p.png").write_bytes(b"preview-png")
        (files_dir / "thumbnails").mkdir()
        (files_dir / "thumbnails" / "t.png").write_bytes(b"thumb-png")
        (files_dir / "tiff_pages").mkdir()
        (files_dir / "tiff_pages" / "page1.png").write_bytes(b"tiff-png")
        (files_dir / "_chunk_uploads").mkdir()
        (files_dir / "_chunk_uploads" / "part.bin").write_bytes(b"transient-chunk")
        (files_dir / "_pending_uploads").mkdir()
        (files_dir / "_pending_uploads" / "pend.bin").write_bytes(b"transient-pending")
        (files_dir / ".gc_storage.lock").write_bytes(b"lock")

        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO items (name) VALUES ('track-b4-row')")
            conn.commit()
        finally:
            conn.close()
        return db_path, data_root

    def _run_bash(self, cmd: list[str], *, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = {**os.environ, **(env_extra or {})}
        return subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=False)

    def test_backup_restore_check_and_restore_formats_and_excludes(self):
        with tempfile.TemporaryDirectory(prefix="teaminfo-b4-rt-") as tmp:
            root = Path(tmp)
            db_path, data_root = self._seed_sqlite_and_media(root)
            out_dir = root / "backups"
            stage_dir = root / "stage"
            stage_dir.mkdir()

            # Format 3 + --exclude-previews + --stage-dir
            res_b3 = self._run_bash(
                [
                    "bash",
                    self.BACKUP_SCRIPT,
                    "--mode",
                    "sqlite",
                    "--format",
                    "3",
                    "--sqlite-path",
                    str(db_path),
                    "--data-root",
                    str(data_root),
                    "--output-dir",
                    str(out_dir),
                    "--stage-dir",
                    str(stage_dir),
                    "--exclude-previews",
                ]
            )
            self.assertEqual(res_b3.returncode, 0, msg=res_b3.stderr)
            f3_archive = next(out_dir.glob("teaminfo-backup-sqlite-*.tar.gz"))

            # Verify excludes in format 3 archive
            tar_list = self._run_bash(["tar", "-tzf", str(f3_archive)])
            self.assertEqual(tar_list.returncode, 0, msg=tar_list.stderr)
            members = tar_list.stdout.splitlines()
            self.assertTrue(any(m.endswith("/files/objects/ab/" + ("ab" * 32)) for m in members))
            for excluded in (
                "previews/",
                "thumbnails/",
                "tiff_pages/",
                "_chunk_uploads",
                "_pending_uploads",
                ".gc_storage.lock",
            ):
                self.assertFalse(any(excluded in m for m in members), f"Unexpected excluded member {excluded}")

            res_rc3 = self._run_bash(
                ["bash", self.RESTORE_CHECK_SCRIPT, "--archive", str(f3_archive), "--stage-dir", str(stage_dir)]
            )
            self.assertEqual(res_rc3.returncode, 0, msg=res_rc3.stderr)

            # Mutate live DB and files, then restore format 3
            conn = sqlite3.connect(str(db_path))
            conn.execute("DELETE FROM items")
            conn.commit()
            conn.close()
            shutil.rmtree(data_root / "files" / "objects")

            res_r3 = self._run_bash(
                [
                    "bash",
                    self.RESTORE_SCRIPT,
                    "--archive",
                    str(f3_archive),
                    "--sqlite-path",
                    str(db_path),
                    "--data-root",
                    str(data_root),
                    "--stage-dir",
                    str(stage_dir),
                    "--yes",
                ]
            )
            self.assertEqual(res_r3.returncode, 0, msg=res_r3.stderr)
            conn = sqlite3.connect(str(db_path))
            rows = conn.execute("SELECT name FROM items").fetchall()
            conn.close()
            self.assertEqual(rows, [("track-b4-row",)])
            self.assertTrue((data_root / "files" / "objects" / "ab" / ("ab" * 32)).is_file())

            # Format 2 roundtrip
            out_dir2 = root / "backups2"
            res_b2 = self._run_bash(
                [
                    "bash",
                    self.BACKUP_SCRIPT,
                    "--mode",
                    "sqlite",
                    "--format",
                    "2",
                    "--sqlite-path",
                    str(db_path),
                    "--data-root",
                    str(data_root),
                    "--output-dir",
                    str(out_dir2),
                ]
            )
            self.assertEqual(res_b2.returncode, 0, msg=res_b2.stderr)
            f2_archive = next(out_dir2.glob("teaminfo-backup-sqlite-*.tar.gz"))
            res_rc2 = self._run_bash(["bash", self.RESTORE_CHECK_SCRIPT, "--archive", str(f2_archive)])
            self.assertEqual(res_rc2.returncode, 0, msg=res_rc2.stderr)

            # Format 1 legacy compatibility roundtrip (crafted from format 2 bundle with gzipped files.tar.gz)
            f1_work = root / "f1_work"
            f1_work.mkdir()
            self.assertEqual(self._run_bash(["tar", "-xzf", str(f2_archive), "-C", str(f1_work)]).returncode, 0)
            bundle_dir = next(f1_work.iterdir())
            self.assertEqual(self._run_bash(["gzip", "-f", str(bundle_dir / "files.tar")]).returncode, 0)
            (bundle_dir / "metadata.txt").write_text(
                (bundle_dir / "metadata.txt").read_text(encoding="utf-8").replace("format=2", "format=1"),
                encoding="utf-8",
            )
            db_entry_name = next(bundle_dir.glob("db.*")).name
            sums_text = "".join(
                f"{hashlib.sha256((bundle_dir / fname).read_bytes()).hexdigest()}  {fname}\n"
                for fname in ("metadata.txt", db_entry_name, "files.tar.gz")
            )
            (bundle_dir / "SHA256SUMS").write_text(sums_text, encoding="utf-8")
            f1_archive = root / "teaminfo-backup-sqlite-f1.tar.gz"
            self.assertEqual(
                self._run_bash(["tar", "-C", str(f1_work), "-czf", str(f1_archive), bundle_dir.name]).returncode, 0
            )
            res_rc1 = self._run_bash(["bash", self.RESTORE_CHECK_SCRIPT, "--archive", str(f1_archive)])
            self.assertEqual(res_rc1.returncode, 0, msg=res_rc1.stderr)

    def test_safe_env_parsing_no_command_execution(self):
        with tempfile.TemporaryDirectory(prefix="teaminfo-b4-env-") as tmp:
            root = Path(tmp)
            pwned = root / "pwned.txt"
            env_file = root / "safe.env"
            env_file.write_text(
                f'SAFE_VAL="$(touch {pwned})"\nBACKTICK_VAL=`touch {pwned}`\nQUOTED_HASH="abc#def"\n',
                encoding="utf-8",
            )
            res = self._run_bash(
                [
                    "bash",
                    "-c",
                    f'source "{REPO_ROOT / "scripts" / "_archive_verify.sh"}"; load_env_file_safe "{env_file}"; printf "%s|%s|%s" "$SAFE_VAL" "$BACKTICK_VAL" "$QUOTED_HASH"',
                ]
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertFalse(pwned.exists())
            self.assertEqual(res.stdout, f"$(touch {pwned})|`touch {pwned}`|abc#def")

            bad_env = root / "bad.env"
            bad_env.write_text("NOT_A_VALID_LINE\n", encoding="utf-8")
            res_bad = self._run_bash(
                [
                    "bash",
                    "-c",
                    f'source "{REPO_ROOT / "scripts" / "_archive_verify.sh"}"; load_env_file_safe "{bad_env}"',
                ]
            )
            self.assertNotEqual(res_bad.returncode, 0)

    def test_tar_exit1_tolerance_and_failure_status_json_trap(self):
        with tempfile.TemporaryDirectory(prefix="teaminfo-b4-tar-") as tmp:
            root = Path(tmp)
            db_path, data_root = self._seed_sqlite_and_media(root)
            out_dir = root / "backups"
            status_dir = data_root / "backup-status"
            status_dir.mkdir()
            sentinel = status_dir / "status.json"
            sentinel.write_text('{"ok": true, "sentinel": 1}\n', encoding="utf-8")

            # Bad CLI arg and --dry-run must NOT clobber existing status.json
            res_bad_cli = self._run_bash(["bash", self.BACKUP_SCRIPT, "--unknown-flag"])
            self.assertNotEqual(res_bad_cli.returncode, 0)
            self.assertIn('"sentinel": 1', sentinel.read_text(encoding="utf-8"))

            res_dry = self._run_bash(
                [
                    "bash",
                    self.BACKUP_SCRIPT,
                    "--mode",
                    "sqlite",
                    "--sqlite-path",
                    str(db_path),
                    "--data-root",
                    str(data_root),
                    "--output-dir",
                    str(out_dir),
                    "--dry-run",
                ]
            )
            self.assertEqual(res_dry.returncode, 0, msg=res_dry.stderr)
            self.assertIn('"sentinel": 1', sentinel.read_text(encoding="utf-8"))

            # Fake tar exiting 1 with "file changed as we read it" -> tolerated
            bin_changed = root / "bin_changed"
            bin_changed.mkdir()
            real_tar = shutil.which("tar")
            tar_changed = bin_changed / "tar"
            tar_changed.write_text(
                f'#!/usr/bin/env bash\n"{real_tar}" "$@"\nprintf "tar: files/a: file changed as we read it\\n" >&2\nexit 1\n',
                encoding="utf-8",
            )
            tar_changed.chmod(0o755)
            res_tol = self._run_bash(
                [
                    "bash",
                    self.BACKUP_SCRIPT,
                    "--mode",
                    "sqlite",
                    "--sqlite-path",
                    str(db_path),
                    "--data-root",
                    str(data_root),
                    "--output-dir",
                    str(out_dir),
                ],
                env_extra={"PATH": f"{bin_changed}:{os.environ['PATH']}"},
            )
            self.assertEqual(res_tol.returncode, 0, msg=res_tol.stderr)
            self.assertTrue(json.loads(sentinel.read_text(encoding="utf-8"))["ok"])

            # Fake tar exiting 1 with real error -> aborts and EXIT trap writes ok=false status.json
            bin_fail = root / "bin_fail"
            bin_fail.mkdir()
            tar_fail = bin_fail / "tar"
            tar_fail.write_text(
                '#!/usr/bin/env bash\nprintf "tar: files/a: Cannot open: Permission denied\\n" >&2\nexit 1\n',
                encoding="utf-8",
            )
            tar_fail.chmod(0o755)
            res_abort = self._run_bash(
                [
                    "bash",
                    self.BACKUP_SCRIPT,
                    "--mode",
                    "sqlite",
                    "--sqlite-path",
                    str(db_path),
                    "--data-root",
                    str(data_root),
                    "--output-dir",
                    str(out_dir),
                ],
                env_extra={"PATH": f"{bin_fail}:{os.environ['PATH']}"},
            )
            self.assertNotEqual(res_abort.returncode, 0)
            fail_status = json.loads(sentinel.read_text(encoding="utf-8"))
            self.assertFalse(fail_status["ok"])
            self.assertIn("backup failed", fail_status["error"])

    def test_encrypt_gpg_mock_roundtrip_and_postgres_stub(self):
        with tempfile.TemporaryDirectory(prefix="teaminfo-b4-enc-") as tmp:
            root = Path(tmp)
            db_path, data_root = self._seed_sqlite_and_media(root)
            out_dir = root / "backups"
            bin_dir = root / "bin"
            bin_dir.mkdir()

            # Stub gpg that copies input <-> output so we test --encrypt gpg & --decrypt gpg flags cleanly
            gpg_stub = bin_dir / "gpg"
            gpg_stub.write_text(
                """#!/usr/bin/env python3
import shutil, sys
args = sys.argv[1:]
if "-o" in args:
    out_path = args[args.index("-o") + 1]
    in_path = args[-1]
    shutil.copyfile(in_path, out_path)
sys.exit(0)
""",
                encoding="utf-8",
            )
            gpg_stub.chmod(0o755)

            key_file = root / "passphrase.txt"
            key_file.write_text("dummy-passphrase\n", encoding="utf-8")

            res_enc = self._run_bash(
                [
                    "bash",
                    self.BACKUP_SCRIPT,
                    "--mode",
                    "sqlite",
                    "--sqlite-path",
                    str(db_path),
                    "--data-root",
                    str(data_root),
                    "--output-dir",
                    str(out_dir),
                    "--encrypt",
                    "gpg",
                    "--encrypt-recipient",
                    "backup@example.org",
                ],
                env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            )
            self.assertEqual(res_enc.returncode, 0, msg=res_enc.stderr)
            enc_archive = next(out_dir.glob("teaminfo-backup-sqlite-*.tar.gz.gpg"))

            res_dec_check = self._run_bash(
                [
                    "bash",
                    self.RESTORE_CHECK_SCRIPT,
                    "--archive",
                    str(enc_archive),
                    "--decrypt",
                    "gpg",
                    "--identity",
                    str(key_file),
                ],
                env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            )
            self.assertEqual(res_dec_check.returncode, 0, msg=res_dec_check.stderr)

            # Stub docker for postgres backup + restore-check + restore ordering
            pg_log = root / "docker_pg.log"
            docker_stub = bin_dir / "docker"
            docker_stub.write_text(
                f"""#!/usr/bin/env python3
import pathlib, sys
args = sys.argv[1:]
with open({str(pg_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
if "pg_dump" in args:
    sys.stdout.buffer.write(b"PGDMP_TRACK_B4_STUB")
elif "pg_restore" in args and "--list" in args:
    sys.stdout.write("1; 1234 TABLE public library_material teaminfo\\n")
sys.exit(0)
""",
                encoding="utf-8",
            )
            docker_stub.chmod(0o755)

            compose_file = root / "compose.stub.yaml"
            compose_file.write_text("services:\n  db:\n    image: postgres:18-alpine\n", encoding="utf-8")
            pg_out = root / "pg_backups"
            res_pg_bk = self._run_bash(
                [
                    "bash",
                    self.BACKUP_SCRIPT,
                    "--mode",
                    "postgres",
                    "--compose-file",
                    str(compose_file),
                    "--data-root",
                    str(data_root),
                    "--output-dir",
                    str(pg_out),
                ],
                env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}", "DATABASE_PASSWORD": "pg-secret-password"},
            )
            self.assertEqual(res_pg_bk.returncode, 0, msg=res_pg_bk.stderr)
            pg_archive = next(pg_out.glob("teaminfo-backup-postgres-*.tar.gz"))

            # Ensure explicit --compose-file routes pg_restore through Docker Compose
            # even when an incompatible host pg_restore binary is installed on PATH.
            bad_pg_restore = bin_dir / "pg_restore"
            bad_pg_restore.write_text(
                "#!/usr/bin/env sh\necho 'pg_restore: error: unsupported version in file header' >&2\nexit 1\n",
                encoding="utf-8",
            )
            bad_pg_restore.chmod(0o755)

            res_pg_rc = self._run_bash(
                [
                    "bash",
                    self.RESTORE_CHECK_SCRIPT,
                    "--archive",
                    str(pg_archive),
                    "--compose-file",
                    str(compose_file),
                ],
                env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            )
            self.assertEqual(res_pg_rc.returncode, 0, msg=res_pg_rc.stderr)

            res_pg_rs = self._run_bash(
                [
                    "bash",
                    self.RESTORE_SCRIPT,
                    "--archive",
                    str(pg_archive),
                    "--compose-file",
                    str(compose_file),
                    "--data-root",
                    str(data_root),
                    "--yes",
                ],
                env_extra={"PATH": f"{bin_dir}:{os.environ['PATH']}", "DATABASE_PASSWORD": "pg-secret-password"},
            )
            self.assertEqual(res_pg_rs.returncode, 0, msg=res_pg_rs.stderr)
            log_text = pg_log.read_text(encoding="utf-8")
            self.assertIn("stop web worker maintenance nginx", log_text)
            self.assertIn("pg_restore", log_text)
            self.assertIn("up -d", log_text)
