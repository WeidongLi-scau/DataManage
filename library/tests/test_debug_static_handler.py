from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from wsgiref.util import setup_testing_defaults

from django.conf import settings
from django.contrib.staticfiles.handlers import StaticFilesHandler
from django.core.wsgi import get_wsgi_application
from django.templatetags.static import static as static_url
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from library.middleware import StrictCSPMiddleware
from library.views.system import server_error

REPO_ROOT = Path(settings.BASE_DIR)


def _call_wsgi(app, path: str) -> tuple[int, dict[str, str], bytes]:
    environ: dict[str, object] = {}
    setup_testing_defaults(environ)
    environ["REQUEST_METHOD"] = "GET"
    environ["PATH_INFO"] = path
    environ["SCRIPT_NAME"] = ""
    environ["SERVER_NAME"] = "127.0.0.1"
    environ["SERVER_PORT"] = "8000"
    environ["HTTP_HOST"] = "127.0.0.1:8000"
    environ["wsgi.input"] = BytesIO(b"")

    captured_status: list[str] = []
    captured_headers: list[tuple[str, str]] = []

    def start_response(status: str, headers: list[tuple[str, str]], exc_info=None):
        captured_status.append(status)
        captured_headers.extend(headers)
        return lambda _chunk: None

    chunks = list(app(environ, start_response))
    try:
        close = getattr(chunks, "close", None)
        if callable(close):
            close()
    finally:
        body = b"".join(chunks)

    status_code = int(captured_status[0].split(" ", 1)[0])
    header_map = {k.lower(): v for k, v in captured_headers}
    return status_code, header_map, body


class DebugSettingsContractTests(SimpleTestCase):
    """Verify DEBUG=1 vs DEBUG=0 settings evaluation outside manage.py test argv."""

    def _eval_settings_in_subprocess(self, env_overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", "/tmp"),
            "PYTHONPATH": str(REPO_ROOT),
            **env_overrides,
        }
        code = (
            "import json, config.settings as s; "
            "print(json.dumps({"
            "'debug': s.DEBUG, "
            "'testing': s.TESTING, "
            "'staticfiles': s.STORAGES['staticfiles']['BACKEND'], "
            "'enable_https': s.ENABLE_HTTPS, "
            "'secure_ssl_redirect': getattr(s, 'SECURE_SSL_REDIRECT', False), "
            "'session_cookie_secure': getattr(s, 'SESSION_COOKIE_SECURE', False), "
            "'csrf_cookie_secure': getattr(s, 'CSRF_COOKIE_SECURE', False), "
            "'secret_key_len': len(s.SECRET_KEY)"
            "}))"
        )
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_debug_1_uses_staticfiles_storage_and_allows_dev_defaults(self):
        proc = self._eval_settings_in_subprocess(
            {
                "DJANGO_DEBUG": "1",
                "ENABLE_HTTPS": "0",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        import json

        data = json.loads(proc.stdout.strip())
        self.assertTrue(data["debug"])
        self.assertFalse(data["testing"])
        self.assertEqual(data["staticfiles"], "django.contrib.staticfiles.storage.StaticFilesStorage")
        self.assertFalse(data["enable_https"])
        self.assertFalse(data["secure_ssl_redirect"])
        self.assertFalse(data["session_cookie_secure"])
        self.assertFalse(data["csrf_cookie_secure"])
        self.assertGreater(data["secret_key_len"], 0)

    def test_debug_0_requires_strong_secret_and_enables_manifest_storage(self):
        bad = self._eval_settings_in_subprocess(
            {
                "DJANGO_DEBUG": "0",
                "DJANGO_SECRET_KEY": "short-dev-key",
            }
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("ImproperlyConfigured", bad.stderr)

        good = self._eval_settings_in_subprocess(
            {
                "DJANGO_DEBUG": "0",
                "DJANGO_SECRET_KEY": "a" * 64,
            }
        )
        self.assertEqual(good.returncode, 0, good.stderr)
        import json

        data = json.loads(good.stdout.strip())
        self.assertFalse(data["debug"])
        self.assertFalse(data["testing"])
        self.assertEqual(data["staticfiles"], "django.contrib.staticfiles.storage.ManifestStaticFilesStorage")


class DebugStaticHandlerAndRenderingTests(TestCase):
    """Fast (<5s) verification of DEBUG=1 StaticFilesHandler, non-prod behavior, and error/template rendering."""

    def test_static_files_handler_serves_uncollected_assets_in_debug_mode(self):
        with (
            tempfile.TemporaryDirectory(prefix="ti-debug-static-") as empty_static_root,
            override_settings(
                DEBUG=True,
                STATIC_ROOT=Path(empty_static_root),
                ALLOWED_HOSTS=["127.0.0.1", "localhost", "testserver"],
            ),
        ):
            handler = StaticFilesHandler(get_wsgi_application())

            css_status, css_headers, css_body = _call_wsgi(handler, "/static/library/css/app.css")
            self.assertEqual(css_status, 200)
            self.assertIn("text/css", css_headers.get("content-type", ""))
            expected_css = (REPO_ROOT / "library" / "static" / "library" / "css" / "app.css").read_bytes()
            self.assertEqual(css_body, expected_css)

            js_status, js_headers, js_body = _call_wsgi(handler, "/static/library/js/app-core.js")
            self.assertEqual(js_status, 200)
            self.assertIn("javascript", js_headers.get("content-type", ""))
            expected_js = (REPO_ROOT / "library" / "static" / "library" / "js" / "app-core.js").read_bytes()
            self.assertEqual(js_body, expected_js)

            missing_status, _, _ = _call_wsgi(handler, "/static/library/css/does-not-exist-debug.css")
            self.assertEqual(missing_status, 404)

            self.assertEqual(static_url("library/css/app.css"), "/static/library/css/app.css")

    def test_debug_mode_templates_security_headers_and_error_rendering(self):
        with override_settings(
            DEBUG=True,
            ALLOWED_HOSTS=["127.0.0.1", "localhost", "testserver"],
        ):
            client = Client(raise_request_exception=False)

            login_resp = client.get(reverse("login"))
            self.assertEqual(login_resp.status_code, 200)
            login_html = login_resp.content.decode("utf-8")
            self.assertIn("/static/library/css/app.css", login_html)
            self.assertIn("/static/library/js/app-core.js", login_html)
            self.assertIn("script-src 'self' 'nonce-", login_resp["Content-Security-Policy"])
            self.assertEqual(login_resp["X-Content-Type-Options"], "nosniff")
            self.assertEqual(login_resp["X-Frame-Options"], "SAMEORIGIN")
            self.assertEqual(login_resp["Referrer-Policy"], "same-origin")
            self.assertEqual(login_resp["Cross-Origin-Opener-Policy"], "same-origin")

            health_resp = client.get(reverse("health"))
            self.assertEqual(health_resp.status_code, 200)
            self.assertEqual(health_resp.json(), {"status": "ok", "database": "ok"})

            debug_404 = client.get("/nonexistent-debug-route-404/")
            self.assertEqual(debug_404.status_code, 404)
            self.assertIn("Using the URLconf defined in", debug_404.content.decode("utf-8"))

            api_unauth = client.get("/api/v1/nonexistent-debug-endpoint/")
            self.assertEqual(api_unauth.status_code, 401)
            self.assertEqual(api_unauth.json()["error"]["code"], "AUTH_INVALID")

            rf = RequestFactory()
            req_500 = rf.get("/debug-boom/")
            resp_500 = StrictCSPMiddleware(lambda r: server_error(r))(req_500)
            self.assertEqual(resp_500.status_code, 500)
            self.assertIn("服务暂时遇到问题", resp_500.content.decode("utf-8"))

            from django.views.defaults import permission_denied

            req_403 = rf.get("/debug-forbidden/")
            resp_403 = StrictCSPMiddleware(lambda r: permission_denied(r, Exception("forbidden")))(req_403)
            self.assertEqual(resp_403.status_code, 403)
            self.assertIn("403", resp_403.content.decode("utf-8"))
