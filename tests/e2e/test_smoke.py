"""Opaque-box E2E infrastructure smoke tests for TeamInfo."""

from __future__ import annotations

import os
from pathlib import Path
import re
import tempfile
import unittest

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    REPO_ROOT,
    SeedFactory,
    ensure_e2e_django,
)

ensure_e2e_django()


class SmokeTests(unittest.TestCase):
    """Verify isolated E2E server startup, auth flow, /system/ gate, and /tmp cleanup."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.member = SeedFactory.create_user(
            "smoke_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "smoke_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="李",
            must_change_password=False,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_health_endpoint_ok(self) -> None:
        client = self.server.make_client()
        try:
            resp = client.get("/health/")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("application/json", resp.headers.get("Content-Type", ""))
            self.assertEqual(resp.json(), {"status": "ok", "database": "ok"})
        finally:
            client.close()

    def test_login_page_and_authenticated_redirect(self) -> None:
        client = self.server.make_client()
        try:
            anon_home = client.get("/", allow_redirects=False)
            self.assertEqual(anon_home.status_code, 302)
            self.assertEqual(anon_home.headers.get("Location"), "/login/?next=/")

            login_page = client.get("/login/")
            self.assertEqual(login_page.status_code, 200)
            self.assertIn('name="csrfmiddlewaretoken"', login_page.text)
            self.assertIn('name="username"', login_page.text)
            self.assertIn('name="password"', login_page.text)
            self.assertIn("登录资料库", login_page.text)

            # Verify static CSS asset served cleanly even in DEBUG=0 (ManifestStaticFilesStorage).
            css_match = re.search(r'href="(/static/[^"]+\.css)"', login_page.text)
            self.assertIsNotNone(css_match, "Expected stylesheet link in /login/ HTML")
            css_resp = client.get(css_match.group(1))
            self.assertEqual(css_resp.status_code, 200)

            login_post = client.post(
                "/login/",
                data={"username": self.member.username, "password": DEFAULT_E2E_PASSWORD},
                allow_redirects=False,
                csrf_from=None,
            )
            self.assertEqual(login_post.status_code, 302)
            self.assertEqual(login_post.headers.get("Location"), "/")

            home_resp = client.get("/")
            self.assertEqual(home_resp.status_code, 200)
            self.assertIn("资料检索", home_resp.text)
        finally:
            client.close()

    def test_system_status_access_control_and_diagnostics(self) -> None:
        member_client = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            member_client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            member_sys = member_client.get("/system/")
            self.assertEqual(member_sys.status_code, 404)

            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            staff_sys = staff_client.get("/system/")
            self.assertEqual(staff_sys.status_code, 200)
            cache_control = staff_sys.headers.get("Cache-Control", "").lower()
            self.assertIn("no-store", cache_control)
            self.assertIn("no-cache", cache_control)
            self.assertIn("系统状态", staff_sys.text)
            self.assertIn("磁盘可用空间", staff_sys.text)
            self.assertIn("同步处理模式", staff_sys.text)
            self.assertIn("已关闭（数据库回退模式）", staff_sys.text)
        finally:
            member_client.close()
            staff_client.close()

    def test_isolated_temp_paths_and_cleanup(self) -> None:
        from django.conf import settings

        local_data_dir = REPO_ROOT / ".local-data"
        repo_data_dir = REPO_ROOT / "data"
        local_snapshot = (
            sorted((p.name, p.stat().st_mtime_ns) for p in local_data_dir.iterdir())
            if local_data_dir.exists()
            else None
        )

        tmp_root = Path(tempfile.gettempdir()).resolve()
        isolated_srv = LiveE2EServer(isolated=True)
        srv_temp_dir: Path | None = None
        try:
            isolated_srv.start()
            srv_temp_dir = isolated_srv.temp_dir
            self.assertIsNotNone(srv_temp_dir)
            assert srv_temp_dir is not None
            self.assertTrue(srv_temp_dir.exists())
            self.assertTrue(srv_temp_dir.resolve().is_relative_to(tmp_root))
            self.assertNotEqual(isolated_srv.port, 8000)

            assert isolated_srv.db_path is not None
            assert isolated_srv.data_root is not None
            assert isolated_srv.media_root is not None
            self.assertTrue(isolated_srv.db_path.resolve().is_relative_to(srv_temp_dir.resolve()))
            self.assertTrue(isolated_srv.data_root.resolve().is_relative_to(srv_temp_dir.resolve()))
            self.assertTrue(isolated_srv.media_root.resolve().is_relative_to(srv_temp_dir.resolve()))

            active_db = Path(str(settings.DATABASES["default"]["NAME"])).resolve()
            active_data = Path(settings.DATA_ROOT).resolve()
            self.assertEqual(active_db, isolated_srv.db_path.resolve())
            self.assertEqual(active_data, isolated_srv.data_root.resolve())
            self.assertFalse(active_db.is_relative_to(repo_data_dir.resolve()))
            if local_data_dir.exists():
                self.assertFalse(active_db.is_relative_to(local_data_dir.resolve()))

            client = isolated_srv.make_client()
            try:
                health = client.get("/health/")
                self.assertEqual(health.status_code, 200)
                self.assertEqual(health.json(), {"status": "ok", "database": "ok"})
            finally:
                client.close()
        finally:
            isolated_srv.stop()

        self.assertIsNotNone(srv_temp_dir)
        assert srv_temp_dir is not None
        self.assertFalse(srv_temp_dir.exists(), f"Server temp dir leaked: {srv_temp_dir}")

        if local_snapshot is not None:
            after_snapshot = sorted((p.name, p.stat().st_mtime_ns) for p in local_data_dir.iterdir())
            self.assertEqual(local_snapshot, after_snapshot)


if __name__ == "__main__":
    unittest.main()
