"""Opaque-box E2E test harness for TeamInfo.

Provides:
- `ensure_e2e_django()`: Safe `/tmp`-isolated Django bootstrap for direct `unittest` runs.
- `LiveE2EServer` & `IsolatedSubprocessServer`: Per-server `/tmp`-isolated threaded
  WSGI server (or child-process WSGI server for env overrides) binding `127.0.0.1:0`
  (never port `8000`) with static serving in both `DEBUG=False` and `DEBUG=True`.
- `E2EHttpClient`: `requests.Session` wrapper with HTML CSRF extraction, cookie jar,
  multipart/directory upload, AJAX CSRF header support, login/logout, and initial
  forced-password-change helpers.
- `SeedFactory` + module-level seed helpers for `User`, `ArchiveGroup`, `Folder`,
  `MaterialCategory`, `Journal`, `MaterialCollection`, `Material`, `MaterialVersion`.
- Minimal valid file/text generators (`make_png_bytes`, `make_pdf_bytes`,
  `make_docx_bytes`, `make_bibtex_str`, `make_zip_bytes`, `make_text_bytes`,
  `make_many_files`).
- Lazy-imported Playwright capability probe & browser context helpers.
"""

from __future__ import annotations

import atexit
from contextlib import contextmanager
import hashlib
from html.parser import HTMLParser
import importlib.util
import io
import json
import mimetypes
import os
from pathlib import Path
import secrets
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from urllib.parse import urlencode
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_FALLBACK_TMP_DIR: Path | None = None
_TEMPLATE_DB_PATH: Path | None = None
_ACTIVE_SERVERS: set[LiveE2EServer] = set()
_SQLITE_HOOK_REGISTERED = False


def _configure_sqlite_connection(sender, connection, **kwargs):  # pragma: no cover - hook
    if connection.vendor == "sqlite":
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=15000;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
        finally:
            cursor.close()


def apply_sqlite_pragmas(db_path: Path | str) -> None:
    """Enable WAL mode, NORMAL sync, and 15s busy timeout on a SQLite file."""
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.commit()
    finally:
        conn.close()


def copy_sqlite_db(src_path: Path, dst_path: Path) -> None:
    """Copy a SQLite database safely via sqlite3 backup API."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_path), timeout=15.0)
    dst_conn = sqlite3.connect(str(dst_path), timeout=15.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    apply_sqlite_pragmas(dst_path)


def register_sqlite_connection_hook() -> None:
    """Ensure every Django SQLite thread connection gets busy_timeout & sync PRAGMAs."""
    global _SQLITE_HOOK_REGISTERED
    if _SQLITE_HOOK_REGISTERED:
        return
    from django.db.backends.signals import connection_created

    connection_created.connect(_configure_sqlite_connection, dispatch_uid="teaminfo_e2e_sqlite_pragma")
    _SQLITE_HOOK_REGISTERED = True


def configure_sqlite_database_options(db_path: Path | str | None = None) -> None:
    """Configure SQLite IMMEDIATE transactions, 15s timeout, and CONN_MAX_AGE=0."""
    from django.conf import settings
    from django.db import connections

    default_db = settings.DATABASES.get("default")
    if not default_db or "sqlite" not in str(default_db.get("ENGINE", "")):
        return

    connections.close_all()

    def _patch_cfg(cfg: dict[str, Any]) -> None:
        if db_path is not None:
            cfg["NAME"] = str(db_path)
        opts = dict(cfg.get("OPTIONS") or {})
        opts["transaction_mode"] = "IMMEDIATE"
        opts["timeout"] = 15
        cfg["OPTIONS"] = opts
        cfg["CONN_MAX_AGE"] = 0

    _patch_cfg(default_db)
    if "default" in connections.settings:
        _patch_cfg(connections.settings["default"])
    _patch_cfg(connections["default"].settings_dict)


def _reset_django_storages() -> None:
    """Clear Django's cached storage instances so overridden STATIC_ROOT/STORAGES take effect."""
    from django.contrib.staticfiles.storage import staticfiles_storage
    from django.core.files.storage import default_storage, storages
    from django.utils.functional import empty

    try:
        del storages.backends
    except AttributeError:
        pass
    storages._backends = None
    storages._storages.clear()
    default_storage._wrapped = empty
    staticfiles_storage._wrapped = empty


def set_template_db_path(db_path: Path) -> None:
    """Record a clean pre-migrated SQLite snapshot for fast per-server cloning."""
    global _TEMPLATE_DB_PATH
    _TEMPLATE_DB_PATH = Path(db_path)


def _cleanup_fallback_tmp() -> None:
    for srv in list(_ACTIVE_SERVERS):
        try:
            srv.stop()
        except Exception:
            pass
    try:
        from django.db import connections

        connections.close_all()
    except Exception:
        pass
    if _FALLBACK_TMP_DIR is not None:
        shutil.rmtree(_FALLBACK_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup_fallback_tmp)


def ensure_e2e_django(*, debug: bool | None = None) -> Path:
    """Guarantee Django is initialized against an isolated `/tmp` workspace.

    Safe to call when tests are launched directly via `python -m unittest`
    without `tests/e2e/run_e2e.py`. Never touches `.local-data/` or `data/`.
    Returns the path to the active/template SQLite database.
    """
    global _FALLBACK_TMP_DIR, _TEMPLATE_DB_PATH

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    import django
    from django.conf import settings

    if not settings.configured:
        if _FALLBACK_TMP_DIR is None:
            _FALLBACK_TMP_DIR = Path(tempfile.mkdtemp(prefix="teaminfo-e2e-fallback-"))
        tmp_dir = _FALLBACK_TMP_DIR
        data_dir = tmp_dir / "data"
        (data_dir / "files").mkdir(parents=True, exist_ok=True)
        static_dir = tmp_dir / "staticfiles"
        static_dir.mkdir(parents=True, exist_ok=True)
        db_path = tmp_dir / "e2e.sqlite3"

        os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
        os.environ["DB_ENGINE"] = "sqlite"
        os.environ["SQLITE_PATH"] = str(db_path)
        os.environ["DATA_ROOT"] = str(data_dir)
        os.environ["STATIC_ROOT"] = str(static_dir)
        if debug is not None:
            os.environ["DJANGO_DEBUG"] = "1" if debug else "0"
        else:
            os.environ.setdefault("DJANGO_DEBUG", "0")
        current_secret = os.environ.get("DJANGO_SECRET_KEY", "")
        if len(current_secret) < 64 or "replace-with" in current_secret:
            os.environ["DJANGO_SECRET_KEY"] = secrets.token_urlsafe(64)
        os.environ["DJANGO_ALLOWED_HOSTS"] = "127.0.0.1,localhost,testserver"
        os.environ["ENABLE_HTTPS"] = "0"
        os.environ["MEILI_ENABLED"] = "0"
        os.environ["DEV_SYNC_FILE_PROCESSING"] = "1"
        os.environ["REDIS_URL"] = "redis://127.0.0.1:0/0"
        os.environ["CACHE_BACKEND"] = "locmem"

        django.setup()
        configure_sqlite_database_options()
        register_sqlite_connection_hook()

        from django.core.management import call_command
        from django.db import connections

        call_command("migrate", "--noinput", verbosity=0)
        apply_sqlite_pragmas(db_path)
        if not settings.DEBUG:
            call_command("collectstatic", "--noinput", verbosity=0)

        template_path = tmp_dir / "template.sqlite3"
        connections.close_all()
        copy_sqlite_db(db_path, template_path)
        _TEMPLATE_DB_PATH = template_path
        return template_path

    configure_sqlite_database_options()
    register_sqlite_connection_hook()
    if _TEMPLATE_DB_PATH is not None and _TEMPLATE_DB_PATH.exists():
        return _TEMPLATE_DB_PATH

    current_db = Path(str(settings.DATABASES["default"]["NAME"]))
    return current_db


class _ThreadedWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class _QuietWSGIRequestHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _StaticRootMiddleware:
    """Serve `/static/*` safely from `STATIC_ROOT` when `DEBUG=False`."""

    def __init__(self, app, static_root: Path | str, static_url: str = "/static/"):
        self.app = app
        self.static_root = Path(static_root).resolve()
        self.static_url = static_url if static_url.startswith("/") else f"/{static_url}"

    def __call__(self, environ, start_response):
        path_info = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "GET").upper()
        if method in {"GET", "HEAD"} and path_info.startswith(self.static_url):
            rel = path_info[len(self.static_url) :].lstrip("/")
            if not rel:
                return self._not_found(start_response)
            candidate = (self.static_root / rel).resolve()
            if not candidate.is_relative_to(self.static_root) or not candidate.is_file():
                return self._not_found(start_response)
            content_type, _ = mimetypes.guess_type(str(candidate))
            ctype = content_type or "application/octet-stream"
            data = candidate.read_bytes()
            headers = [
                ("Content-Type", ctype),
                ("Content-Length", str(len(data))),
                ("X-Content-Type-Options", "nosniff"),
            ]
            start_response("200 OK", headers)
            return [b""] if method == "HEAD" else [data]
        return self.app(environ, start_response)

    @staticmethod
    def _not_found(start_response):
        body = b"Not Found"
        start_response(
            "404 Not Found",
            [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", str(len(body)))],
        )
        return [body]


_SUBPROCESS_SERVER_SCRIPT = r"""
import os
import sys
import socketserver
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

repo_root = Path(os.environ["TEAMINFO_REPO_ROOT"])
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

import django
from django.conf import settings
from django.core.management import call_command
from django.core.wsgi import get_wsgi_application
from django.db import connections
from django.db.backends.signals import connection_created

def _sqlite_pragma(sender, connection, **kwargs):
    if connection.vendor == "sqlite":
        cur = connection.cursor()
        try:
            cur.execute("PRAGMA busy_timeout=15000;")
            cur.execute("PRAGMA synchronous=NORMAL;")
        finally:
            cur.close()

connection_created.connect(_sqlite_pragma, dispatch_uid="teaminfo_sub_sqlite_pragma")
django.setup()

_default_db = settings.DATABASES.get("default")
if _default_db and "sqlite" in str(_default_db.get("ENGINE", "")):
    connections.close_all()
    for _cfg in (_default_db, connections.settings["default"], connections["default"].settings_dict):
        _opts = dict(_cfg.get("OPTIONS") or {})
        _opts["transaction_mode"] = "IMMEDIATE"
        _opts["timeout"] = 15
        _cfg["OPTIONS"] = _opts
        _cfg["CONN_MAX_AGE"] = 0

if os.environ.get("TEAMINFO_SUB_MIGRATE", "0") == "1":
    call_command("migrate", "--noinput", verbosity=0)
    if _default_db and "sqlite" in str(_default_db.get("ENGINE", "")):
        with connections["default"].cursor() as _cur:
            _cur.execute("PRAGMA journal_mode=WAL;")
            _cur.execute("PRAGMA synchronous=NORMAL;")
            _cur.execute("PRAGMA busy_timeout=15000;")

if not settings.DEBUG:
    static_root = Path(settings.STATIC_ROOT)
    manifest = static_root / "staticfiles.json"
    if not manifest.exists():
        call_command("collectstatic", "--noinput", verbosity=0)

import mimetypes

class StaticRootMiddleware:
    def __init__(self, app, static_root, static_url="/static/"):
        self.app = app
        self.static_root = Path(static_root).resolve()
        self.static_url = static_url

    def __call__(self, environ, start_response):
        path_info = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "GET").upper()
        if method in {"GET", "HEAD"} and path_info.startswith(self.static_url):
            rel = path_info[len(self.static_url):].lstrip("/")
            candidate = (self.static_root / rel).resolve() if rel else None
            if not candidate or not candidate.is_relative_to(self.static_root) or not candidate.is_file():
                start_response("404 Not Found", [("Content-Type", "text/plain"), ("Content-Length", "9")])
                return [b"Not Found"]
            ctype, _ = mimetypes.guess_type(str(candidate))
            data = candidate.read_bytes()
            start_response(
                "200 OK",
                [
                    ("Content-Type", ctype or "application/octet-stream"),
                    ("Content-Length", str(len(data))),
                    ("X-Content-Type-Options", "nosniff"),
                ],
            )
            return [b""] if method == "HEAD" else [data]
        return self.app(environ, start_response)

if os.environ.get("TEAMINFO_SUB_ROOT_URLCONF"):
    settings.ROOT_URLCONF = os.environ["TEAMINFO_SUB_ROOT_URLCONF"]

app = get_wsgi_application()
if settings.DEBUG:
    from django.contrib.staticfiles.handlers import StaticFilesHandler
    app = StaticFilesHandler(app)
else:
    app = StaticRootMiddleware(app, settings.STATIC_ROOT, settings.STATIC_URL)

class ThreadedWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True

class QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        return

httpd = ThreadedWSGIServer(("127.0.0.1", 0), QuietHandler)
httpd.set_app(app)
port = httpd.server_address[1]
assert port != 8000, "Refusing to bind port 8000"
print(f"TEAMINFO_E2E_PORT={port}", flush=True)
try:
    httpd.serve_forever(poll_interval=0.05)
except KeyboardInterrupt:
    pass
finally:
    httpd.server_close()
"""


class LiveE2EServer:
    """Isolated live HTTP server for opaque-box E2E tests.

    Always binds `127.0.0.1:0` (ephemeral port, asserted `!= 8000`).
    When `isolated=True` (default), allocates a dedicated `/tmp/teaminfo-e2e-srv-*`
    directory with a fresh pre-migrated SQLite database and `DATA_ROOT`, swaps
    Django settings/connections cleanly, and deletes the `/tmp` directory on
    `stop()` / `__exit__`.
    """

    def __init__(
        self,
        *,
        isolated: bool = True,
        mode: str = "wsgi",
        debug: bool | None = None,
        meili_enabled: bool | None = None,
        meili_url: str | None = None,
        dev_sync_processing: bool | None = None,
        login_throttle_limit: int | None = None,
        max_upload_size: int | None = None,
        max_upload_files: int | None = None,
        max_batch_upload_size: int | None = None,
        trusted_proxy_cidrs: list[str] | None = None,
        extra_settings: dict[str, Any] | None = None,
        extra_env: dict[str, str] | None = None,
        startup_timeout: float = 15.0,
    ) -> None:
        if mode not in {"wsgi", "subprocess"}:
            raise ValueError(f"Unsupported LiveE2EServer mode: {mode!r}")
        self.isolated = isolated
        self.mode = mode
        self.debug = debug
        self.meili_enabled = meili_enabled
        self.meili_url = meili_url
        self.dev_sync_processing = dev_sync_processing
        self.login_throttle_limit = login_throttle_limit
        self.max_upload_size = max_upload_size
        self.max_upload_files = max_upload_files
        self.max_batch_upload_size = max_batch_upload_size
        self.trusted_proxy_cidrs = trusted_proxy_cidrs
        self.extra_settings = dict(extra_settings or {})
        self.extra_env = dict(extra_env or {})
        self.startup_timeout = startup_timeout

        self.temp_dir: Path | None = None
        self.db_path: Path | None = None
        self.data_root: Path | None = None
        self.media_root: Path | None = None
        self.static_root: Path | None = None
        self.port: int | None = None
        self.base_url: str = ""

        self._httpd: _ThreadedWSGIServer | None = None
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._override_cm: Any = None
        self._prev_db_name: Any = None
        self._started = False

    def __enter__(self) -> LiveE2EServer:
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def start(self) -> LiveE2EServer:
        if self._started:
            return self

        template_db = ensure_e2e_django(debug=self.debug if self.mode == "wsgi" else None)

        from django.conf import settings
        from django.core.management import call_command
        from django.test import override_settings

        _ACTIVE_SERVERS.add(self)
        try:
            if self.isolated:
                self.temp_dir = Path(tempfile.mkdtemp(prefix="teaminfo-e2e-srv-"))
                self.data_root = self.temp_dir / "data"
                self.media_root = self.data_root / "files"
                self.media_root.mkdir(parents=True, exist_ok=True)
                self.db_path = self.temp_dir / "db.sqlite3"
                self.static_root = self.temp_dir / "staticfiles"

                if template_db and template_db.exists():
                    copy_sqlite_db(template_db, self.db_path)
                    need_migrate = False
                else:
                    need_migrate = True

                self._prev_db_name = settings.DATABASES["default"]["NAME"]
                configure_sqlite_database_options(db_path=self.db_path)

                if need_migrate:
                    call_command("migrate", "--noinput", verbosity=0)
                    apply_sqlite_pragmas(self.db_path)
            else:
                configure_sqlite_database_options()
                self.db_path = Path(str(settings.DATABASES["default"]["NAME"]))
                self.data_root = Path(settings.DATA_ROOT)
                self.media_root = Path(settings.MEDIA_ROOT)
                self.static_root = Path(settings.STATIC_ROOT)

            overrides: dict[str, Any] = {}
            if self.isolated:
                overrides["DATA_ROOT"] = self.data_root
                overrides["MEDIA_ROOT"] = self.media_root
            if self.debug is not None:
                overrides["DEBUG"] = self.debug
            effective_debug = bool(settings.DEBUG) if self.debug is None else bool(self.debug)
            if self.mode == "wsgi":
                if not effective_debug:
                    if self.isolated and self.static_root is not None:
                        self.static_root.mkdir(parents=True, exist_ok=True)
                        overrides["STATIC_ROOT"] = str(self.static_root)
                    storages_cfg = {k: dict(v) for k, v in settings.STORAGES.items()}
                    storages_cfg["staticfiles"] = {
                        "BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"
                    }
                    overrides["STORAGES"] = storages_cfg
                elif self.debug is True:
                    storages_cfg = {k: dict(v) for k, v in settings.STORAGES.items()}
                    storages_cfg["staticfiles"] = {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}
                    overrides["STORAGES"] = storages_cfg
            if self.meili_enabled is not None:
                overrides["MEILI_ENABLED"] = self.meili_enabled
            if self.meili_url is not None:
                overrides["MEILI_URL"] = self.meili_url
            if self.dev_sync_processing is not None:
                overrides["DEV_SYNC_FILE_PROCESSING"] = self.dev_sync_processing
            if self.login_throttle_limit is not None:
                overrides["LOGIN_THROTTLE_LIMIT"] = self.login_throttle_limit
            if self.max_upload_size is not None:
                overrides["MAX_UPLOAD_SIZE"] = self.max_upload_size
            if self.max_upload_files is not None:
                overrides["MAX_UPLOAD_FILES"] = self.max_upload_files
            if self.max_batch_upload_size is not None:
                overrides["MAX_BATCH_UPLOAD_SIZE"] = self.max_batch_upload_size
            if self.trusted_proxy_cidrs is not None:
                overrides["TRUSTED_PROXY_CIDRS"] = list(self.trusted_proxy_cidrs)
            overrides.update(self.extra_settings)

            if overrides:
                self._override_cm = override_settings(**overrides)
                self._override_cm.__enter__()
                _reset_django_storages()

            if self.mode == "wsgi":
                self._start_wsgi()
            else:
                self._start_subprocess()

            self._wait_until_healthy()
            self._started = True
            return self
        except Exception:
            self.stop()
            raise

    def _start_wsgi(self) -> None:
        from django.conf import settings
        from django.core.management import call_command
        from django.core.wsgi import get_wsgi_application

        app = get_wsgi_application()
        if settings.DEBUG:
            from django.contrib.staticfiles.handlers import StaticFilesHandler

            app = StaticFilesHandler(app)
        else:
            static_root = Path(settings.STATIC_ROOT)
            if not (static_root / "staticfiles.json").exists():
                static_root.mkdir(parents=True, exist_ok=True)
                call_command("collectstatic", "--noinput", verbosity=0)
            app = _StaticRootMiddleware(app, static_root, settings.STATIC_URL)

        httpd = _ThreadedWSGIServer(("127.0.0.1", 0), _QuietWSGIRequestHandler)
        httpd.set_app(app)
        port = httpd.server_address[1]
        assert port != 8000, "E2E server must never bind port 8000"
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self._httpd = httpd

        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name=f"teaminfo-e2e-wsgi-{port}",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def _start_subprocess(self) -> None:
        from django.conf import settings

        debug_flag = self.debug if self.debug is not None else False
        static_root = Path(settings.STATIC_ROOT)
        if self.isolated and self.static_root is not None:
            if not debug_flag and (static_root / "staticfiles.json").exists():
                use_static_root = static_root
            else:
                self.static_root.mkdir(parents=True, exist_ok=True)
                use_static_root = self.static_root
        else:
            use_static_root = static_root

        env = os.environ.copy()
        env.update(
            {
                "TEAMINFO_REPO_ROOT": str(REPO_ROOT),
                "TEAMINFO_SUB_MIGRATE": "0" if (self.db_path and self.db_path.exists()) else "1",
                "DJANGO_SETTINGS_MODULE": "config.settings",
                "DB_ENGINE": "sqlite",
                "SQLITE_PATH": str(self.db_path),
                "DATA_ROOT": str(self.data_root),
                "STATIC_ROOT": str(use_static_root),
                "DJANGO_DEBUG": "1" if debug_flag else "0",
                "DJANGO_SECRET_KEY": os.environ.get("DJANGO_SECRET_KEY") or secrets.token_urlsafe(64),
                "DJANGO_ALLOWED_HOSTS": "127.0.0.1,localhost,testserver",
                "ENABLE_HTTPS": "0",
                "REDIS_URL": "redis://127.0.0.1:0/0",
                "CACHE_BACKEND": "locmem",
                "PYTHONUNBUFFERED": "1",
            }
        )
        if self.meili_enabled is not None:
            env["MEILI_ENABLED"] = "1" if self.meili_enabled else "0"
        else:
            env.setdefault("MEILI_ENABLED", "0")
        if self.meili_url is not None:
            env["MEILI_URL"] = self.meili_url
        if self.dev_sync_processing is not None:
            env["DEV_SYNC_FILE_PROCESSING"] = "1" if self.dev_sync_processing else "0"
        else:
            env.setdefault("DEV_SYNC_FILE_PROCESSING", "1")
        if self.login_throttle_limit is not None:
            env["LOGIN_THROTTLE_LIMIT"] = str(self.login_throttle_limit)
        if self.max_upload_size is not None:
            env["MAX_UPLOAD_SIZE"] = str(self.max_upload_size)
        if self.max_upload_files is not None:
            env["MAX_UPLOAD_FILES"] = str(self.max_upload_files)
        if self.max_batch_upload_size is not None:
            env["MAX_BATCH_UPLOAD_SIZE"] = str(self.max_batch_upload_size)
        if self.trusted_proxy_cidrs is not None:
            env["TRUSTED_PROXY_CIDRS"] = ",".join(self.trusted_proxy_cidrs)
        env.update(self.extra_env)

        proc = subprocess.Popen(
            [sys.executable, "-c", _SUBPROCESS_SERVER_SCRIPT],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._proc = proc
        deadline = time.monotonic() + self.startup_timeout
        port: int | None = None
        assert proc.stdout is not None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr_out = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"IsolatedSubprocessServer exited early (rc={proc.returncode}):\n{stderr_out}")
            line = proc.stdout.readline()
            if line.startswith("TEAMINFO_E2E_PORT="):
                port = int(line.strip().split("=", 1)[1])
                break
        if port is None:
            stderr_out = ""
            if proc.poll() is not None and proc.stderr:
                stderr_out = proc.stderr.read()
            raise TimeoutError(f"Timed out waiting for subprocess port binding.\n{stderr_out}")
        assert port != 8000, "E2E subprocess server must never bind port 8000"
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"

    def _wait_until_healthy(self) -> None:
        deadline = time.monotonic() + self.startup_timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                stderr_out = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"Subprocess server died during startup:\n{stderr_out}")
            try:
                resp = requests.get(f"{self.base_url}/health/", timeout=1.0)
                if resp.status_code == 200 and resp.json().get("status") == "ok":
                    return
            except Exception as exc:
                last_err = exc
            time.sleep(0.05)
        raise TimeoutError(f"LiveE2EServer at {self.base_url} failed health check: {last_err}")

    def stop(self) -> None:
        self._started = False
        _ACTIVE_SERVERS.discard(self)

        if self._httpd is not None:
            try:
                self._httpd.shutdown()
            except Exception:
                pass
            try:
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None

        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

        if self._proc is not None:
            proc = self._proc
            self._proc = None
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5.0)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

        try:
            from django.db import connections

            connections.close_all()
        except Exception:
            pass

        if self._override_cm is not None:
            try:
                self._override_cm.__exit__(None, None, None)
            except Exception:
                pass
            self._override_cm = None
            try:
                _reset_django_storages()
            except Exception:
                pass

        if self.isolated and self._prev_db_name is not None:
            try:
                configure_sqlite_database_options(db_path=self._prev_db_name)
            except Exception:
                pass
            self._prev_db_name = None

        if self.isolated and self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None

    def make_client(self) -> E2EHttpClient:
        if not self.base_url:
            raise RuntimeError("LiveE2EServer must be started before creating a client.")
        return E2EHttpClient(self.base_url)


class IsolatedSubprocessServer(LiveE2EServer):
    """Convenience `LiveE2EServer` defaulting to `mode='subprocess'` for env overrides."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("mode", "subprocess")
        super().__init__(**kwargs)


class _CsrfInputParser(HTMLParser):
    """Extract `<input name="csrfmiddlewaretoken" value="...">` from HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.tokens: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "input":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if attr_map.get("name") == "csrfmiddlewaretoken" and attr_map.get("value"):
            self.tokens.append(attr_map["value"])


def extract_csrf_token(html_text: str) -> str | None:
    """Parse the first hidden `csrfmiddlewaretoken` value from rendered HTML."""
    parser = _CsrfInputParser()
    parser.feed(html_text)
    parser.close()
    return parser.tokens[0] if parser.tokens else None


class E2EHttpClient:
    """Opaque-box cookie-jar HTTP client with automatic CSRF handling."""

    def __init__(self, base_url: str, *, timeout: float = 20.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.last_csrf_token: str | None = None

    def close(self) -> None:
        self.session.close()

    def _url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self.base_url}{path}"

    def _capture_csrf(self, response: requests.Response) -> None:
        if response.status_code in {301, 302, 303, 307, 308}:
            # Auth transitions often rotate CSRF secrets on redirect; clear stale HTML token.
            self.last_csrf_token = None
            return
        ctype = response.headers.get("Content-Type", "")
        if "text/html" in ctype:
            token = extract_csrf_token(response.text)
            if token:
                self.last_csrf_token = token

    def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        allow_redirects: bool = True,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> requests.Response:
        resp = self.session.get(
            self._url(path),
            params=params,
            allow_redirects=allow_redirects,
            headers=headers,
            timeout=timeout or self.timeout,
        )
        self._capture_csrf(resp)
        return resp

    def _resolve_csrf_token(self, path: str, csrf_from: str | None) -> str | None:
        if csrf_from is not None:
            self.get(csrf_from)
            if self.last_csrf_token:
                return self.last_csrf_token
        if self.last_csrf_token:
            return self.last_csrf_token
        cookie_token = self.session.cookies.get("csrftoken")
        if cookie_token:
            return cookie_token
        # Fetch the target page as fallback if it serves HTML (e.g., GET/POST form views).
        if csrf_from is None:
            probe = self.get(path)
            if probe.status_code < 400 and self.last_csrf_token:
                return self.last_csrf_token
        return self.session.cookies.get("csrftoken")

    def post(
        self,
        path: str,
        data: dict[str, Any] | list[tuple[str, Any]] | None = None,
        *,
        files: Any = None,
        allow_redirects: bool = True,
        headers: dict[str, str] | None = None,
        csrf_from: str | None = None,
        omit_csrf: bool = False,
        ajax: bool = False,
        timeout: float | None = None,
    ) -> requests.Response:
        req_headers = dict(headers or {})
        is_list_payload = isinstance(data, list)
        payload: Any = list(data) if is_list_payload else dict(data or {})

        if not omit_csrf:
            has_csrf_in_data = (
                any(k == "csrfmiddlewaretoken" for k, _ in payload)
                if is_list_payload
                else "csrfmiddlewaretoken" in payload
            )
            token = None if has_csrf_in_data else self._resolve_csrf_token(path, csrf_from)
            req_headers.setdefault("Referer", self._url(csrf_from or path))
            if ajax or "X-Requested-With" in req_headers:
                if token and "X-CSRFToken" not in req_headers:
                    req_headers["X-CSRFToken"] = token
            elif token and not has_csrf_in_data:
                if is_list_payload:
                    payload.append(("csrfmiddlewaretoken", token))
                else:
                    payload["csrfmiddlewaretoken"] = token

        resp = self.session.post(
            self._url(path),
            data=payload,
            files=files,
            allow_redirects=allow_redirects,
            headers=req_headers,
            timeout=timeout or self.timeout,
        )
        self._capture_csrf(resp)
        return resp

    def post_multipart(
        self,
        path: str,
        *,
        files: list[Any] | dict[str, Any] | None = None,
        data: dict[str, Any] | list[tuple[str, Any]] | None = None,
        relative_paths: list[str] | str | None = None,
        allow_redirects: bool = True,
        headers: dict[str, str] | None = None,
        csrf_from: str | None = None,
        omit_csrf: bool = False,
        timeout: float | None = None,
    ) -> requests.Response:
        normalized_files: list[tuple[str, Any]] = []
        if isinstance(files, dict):
            for key, val in files.items():
                normalized_files.append((key, val))
        elif files:
            for item in files:
                if (
                    isinstance(item, tuple)
                    and len(item) == 2
                    and isinstance(item[0], str)
                    and isinstance(item[1], tuple)
                ):
                    normalized_files.append(item)
                else:
                    normalized_files.append(("files", item))

        if isinstance(data, list):
            payload: Any = list(data)
            if relative_paths is not None:
                rel_val = relative_paths if isinstance(relative_paths, str) else json.dumps(relative_paths)
                payload.append(("relative_paths", rel_val))
        else:
            payload = dict(data or {})
            if relative_paths is not None:
                payload["relative_paths"] = (
                    relative_paths if isinstance(relative_paths, str) else json.dumps(relative_paths)
                )

        return self.post(
            path,
            data=payload,
            files=normalized_files or None,
            allow_redirects=allow_redirects,
            headers=headers,
            csrf_from=csrf_from,
            omit_csrf=omit_csrf,
            timeout=timeout,
        )

    def upload_files(
        self,
        files: list[Any] | None = None,
        *,
        data: dict[str, Any] | list[tuple[str, Any]] | None = None,
        folder_id: int | None = None,
        relative_paths: list[str] | str | None = None,
        allow_redirects: bool = True,
        omit_csrf: bool = False,
        timeout: float | None = None,
    ) -> requests.Response:
        path = f"/upload/?folder={folder_id}" if folder_id is not None else "/upload/"
        return self.post_multipart(
            path,
            files=files,
            data=data,
            relative_paths=relative_paths,
            allow_redirects=allow_redirects,
            csrf_from=path,
            omit_csrf=omit_csrf,
            timeout=timeout,
        )

    def login(
        self,
        username: str,
        password: str,
        *,
        next_url: str | None = None,
        allow_redirects: bool = True,
        expect_success: bool = False,
    ) -> requests.Response:
        login_path = "/login/"
        if next_url:
            login_path = f"/login/?{urlencode({'next': next_url})}"
        self.get(login_path)
        return_resp = self.post(
            login_path,
            data={"username": username, "password": password},
            allow_redirects=allow_redirects,
            csrf_from=None,
        )
        if expect_success and allow_redirects:
            if return_resp.status_code >= 400 or "/login/" in return_resp.url:
                raise AssertionError(
                    f"Expected successful login for {username!r}, got status={return_resp.status_code}, url={return_resp.url}"
                )
        return return_resp

    def logout(self, *, allow_redirects: bool = True) -> requests.Response:
        return self.post("/logout/", data={}, allow_redirects=allow_redirects)

    def change_initial_password(
        self,
        old_password: str,
        new_password1: str,
        new_password2: str | None = None,
        *,
        allow_redirects: bool = True,
    ) -> requests.Response:
        self.get("/password/change/")
        return self.post(
            "/password/change/",
            data={
                "old_password": old_password,
                "new_password1": new_password1,
                "new_password2": new_password2 if new_password2 is not None else new_password1,
            },
            allow_redirects=allow_redirects,
            csrf_from=None,
        )


DEFAULT_E2E_PASSWORD = "Safe-E2E-Password!2026"


class SeedFactory:
    """Synthetic ORM fixture builders respecting TeamInfo invariants."""

    @staticmethod
    def create_user(
        username: str,
        password: str = DEFAULT_E2E_PASSWORD,
        *,
        is_staff: bool = False,
        is_superuser: bool = False,
        is_active: bool = True,
        first_name: str = "",
        last_name: str = "",
        email: str = "",
        must_change_password: bool = False,
    ):
        from django.contrib.auth import get_user_model

        from library.models import UserAccountState

        user_model = get_user_model()
        if is_superuser:
            user = user_model.objects.create_superuser(
                username=username,
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
            )
            user.is_active = is_active
            user.save(update_fields=["is_active"])
        else:
            user = user_model.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
                is_staff=is_staff,
                is_active=is_active,
            )
        UserAccountState.objects.update_or_create(
            user=user,
            defaults={"must_change_password": must_change_password},
        )
        return user

    @staticmethod
    def create_group(
        name: str,
        *,
        is_public: bool = False,
        is_active: bool = True,
        description: str = "",
        members: tuple[Any, ...] | list[Any] = (),
        managers: tuple[Any, ...] | list[Any] = (),
        with_default_folder: bool = False,
        created_by: Any = None,
    ):
        from library.models import ArchiveGroup, Folder

        group = ArchiveGroup.objects.create(
            name=name,
            description=description,
            is_public=is_public,
            is_active=is_active,
        )
        all_members = list(dict.fromkeys([*members, *managers]))
        if all_members:
            group.members.add(*all_members)
        if managers:
            group.managers.add(*managers)
        if with_default_folder:
            Folder.objects.create(
                group=group,
                parent=None,
                name="待整理资料",
                created_by=created_by or (all_members[0] if all_members else None),
            )
        return group

    @staticmethod
    def seed_public_group(name: str = "公共资料", **kwargs):
        from library.models import ArchiveGroup

        existing = ArchiveGroup.objects.filter(is_public=True).first()
        if existing is not None:
            return existing
        return SeedFactory.create_group(name, is_public=True, **kwargs)

    @staticmethod
    def create_category(name: str, *, is_active: bool = True):
        from library.models import MaterialCategory

        return MaterialCategory.objects.create(name=name, is_active=is_active)

    @staticmethod
    def create_journal(name: str, *, abbreviation: str = "", is_active: bool = True):
        from library.models import Journal

        return Journal.objects.create(name=name, abbreviation=abbreviation, is_active=is_active)

    @staticmethod
    def create_collection(
        name: str,
        *,
        groups,
        created_by,
        description: str = "",
        is_active: bool = True,
    ):
        from library.models import MaterialCollection

        collection = MaterialCollection.objects.create(
            name=name,
            description=description,
            created_by=created_by,
            is_active=is_active,
        )
        collection.groups.set(groups)
        return collection

    @staticmethod
    def create_folder(
        group,
        name: str,
        *,
        parent=None,
        created_by=None,
        description: str = "",
    ):
        from library.models import Folder

        return Folder.objects.create(
            group=group,
            parent=parent,
            name=name,
            description=description,
            created_by=created_by,
        )

    @staticmethod
    def create_material_with_version(
        *,
        title: str,
        uploaded_by,
        groups,
        folder=None,
        file_name: str = "doc.txt",
        file_bytes: bytes = b"hello",
        extension: str | None = None,
        content_type: str | None = None,
        status: str = "ready",
        extracted_text: str = "",
        preview_pdf_bytes: bytes | None = None,
        record_type: str = "material",
        description: str = "",
        category=None,
        tags: str = "",
        document_date=None,
        collections=(),
        pub_kwargs: dict[str, Any] | None = None,
    ):
        from django.core.files.base import ContentFile

        from library.models import Material, MaterialVersion, PublicationMetadata, StoredFile

        digest = hashlib.sha256(file_bytes).hexdigest()
        guessed_ctype, _ = mimetypes.guess_type(file_name)
        ctype = content_type or guessed_ctype or "application/octet-stream"
        ext = extension if extension is not None else Path(file_name).suffix.lower()[:20]

        stored_file = StoredFile.objects.filter(sha256=digest).first()
        if stored_file is None:
            stored_file = StoredFile(sha256=digest, file_size=len(file_bytes), content_type=ctype)
            stored_file.file.save(digest, ContentFile(file_bytes), save=False)
            stored_file.save()

        material = Material.objects.create(
            title=title,
            folder=folder,
            description=description,
            category=category,
            tags=tags,
            record_type=record_type,
            document_date=document_date,
            uploaded_by=uploaded_by,
        )
        material.groups.set(groups)
        if collections:
            material.collections.set(collections)

        version = MaterialVersion.objects.create(
            material=material,
            version_number=1,
            original_file=stored_file.file.name,
            stored_file=stored_file,
            original_name=file_name,
            extension=ext,
            content_type=ctype,
            file_size=len(file_bytes),
            sha256=digest,
            extracted_text=extracted_text,
            status=status,
            created_by=uploaded_by,
        )
        if preview_pdf_bytes is not None:
            version.preview_file.save("preview.pdf", ContentFile(preview_pdf_bytes), save=True)
        material.current_version = version
        material.save(update_fields=["current_version", "updated_at"])

        if pub_kwargs is not None:
            PublicationMetadata.objects.create(material=material, **pub_kwargs)

        return material, version


# Module-level convenience aliases
create_user = SeedFactory.create_user
create_group = SeedFactory.create_group
seed_public_group = SeedFactory.seed_public_group
create_category = SeedFactory.create_category
create_journal = SeedFactory.create_journal
create_collection = SeedFactory.create_collection
create_folder = SeedFactory.create_folder
create_material_with_version = SeedFactory.create_material_with_version


def make_png_bytes(width: int = 2, height: int = 2, color: tuple[int, int, int, int] = (0, 128, 255, 255)) -> bytes:
    """Create a valid minimal PNG image in memory via Pillow."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGBA", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def make_pdf_bytes(text: str = "TeamInfo E2E PDF") -> bytes:
    """Create a valid minimal single-page PDF parseable by `pypdf.PdfReader`."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream_data = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1", errors="replace")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream\nendobj\n"
        ),
    ]
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write((f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n").encode("ascii"))
    return buf.getvalue()


def make_docx_bytes(paragraphs: tuple[str, ...] | list[str] = ("TeamInfo E2E DOCX",)) -> bytes:
    """Create a valid minimal DOCX file in memory via python-docx."""
    from docx import Document

    doc = Document()
    for para in paragraphs:
        doc.add_paragraph(para)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def make_bibtex_str(
    *,
    key: str = "e2e2025",
    title: str = "E2E Test Paper",
    author: str = "Zhang, San and Li, Si",
    year: str = "2025",
    month: str = "sep",
    journal: str = "Test Journal",
    volume: str = "12",
    number: str = "3",
    pages: str = "10--25",
    doi: str = "10.1000/e2e.2025",
    url: str = "https://example.org/e2e2025",
) -> str:
    """Create a valid BibTeX `@article` entry parseable by `bibtexparser`."""
    return (
        f"@article{{{key},\n"
        f"  title = {{{title}}},\n"
        f"  author = {{{author}}},\n"
        f"  journal = {{{journal}}},\n"
        f"  year = {{{year}}},\n"
        f"  month = {{{month}}},\n"
        f"  volume = {{{volume}}},\n"
        f"  number = {{{number}}},\n"
        f"  pages = {{{pages}}},\n"
        f"  doi = {{{doi}}},\n"
        f"  url = {{{url}}}\n"
        f"}}\n"
    )


def make_zip_bytes(entries: dict[str, bytes] | None = None) -> bytes:
    """Create a valid in-memory ZIP archive."""
    import zipfile

    buf = io.BytesIO()
    items = entries if entries is not None else {"hello.txt": b"hello"}
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in items.items():
            zf.writestr(name, data)
    return buf.getvalue()


def make_text_bytes(text: str = "TeamInfo E2E plain text") -> bytes:
    """Create UTF-8 text payload."""
    return text.encode("utf-8")


def make_jpeg_bytes(width: int = 32, height: int = 32, color: tuple[int, int, int] = (40, 90, 160)) -> bytes:
    """Create a valid minimal JPEG image in memory via Pillow."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG")
    return buf.getvalue()


def make_webp_bytes(width: int = 32, height: int = 32, color: tuple[int, int, int] = (40, 160, 90)) -> bytes:
    """Create a valid minimal WEBP image in memory via Pillow."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="WEBP")
    return buf.getvalue()


def _xlsx_col_letter(index: int) -> str:
    label = ""
    num = index + 1
    while num > 0:
        num, rem = divmod(num - 1, 26)
        label = chr(ord("A") + rem) + label
    return label


def make_xlsx_bytes(rows: list[list[Any]] | tuple[tuple[Any, ...], ...] | None = None) -> bytes:
    """Create a minimal valid OOXML `.xlsx` archive convertible by LibreOffice Headless."""
    from xml.sax.saxutils import escape
    import zipfile

    table_rows = list(rows) if rows is not None else [["Metric", "Value"], ["Accuracy", "0.985"]]
    row_xml_parts: list[str] = []
    for r_idx, row in enumerate(table_rows, start=1):
        cells: list[str] = []
        for c_idx, val in enumerate(row):
            ref = f"{_xlsx_col_letter(c_idx)}{r_idx}"
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>')
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{''.join(row_xml_parts)}</sheetData>"
            "</worksheet>",
        )
    return buf.getvalue()


def make_pptx_bytes(title: str = "Slide Title", body: str = "Slide Body") -> bytes:
    """Create a minimal valid OOXML `.pptx` archive convertible by LibreOffice Headless."""
    from xml.sax.saxutils import escape
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/ppt/presentation.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            '<Override PartName="/ppt/slides/slide1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
            '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
            '<Override PartName="/ppt/slideMasters/slideMaster1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
            '<Override PartName="/ppt/theme/theme1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="ppt/presentation.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" '
            'Target="slideMasters/slideMaster1.xml"/>'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
            'Target="slides/slide1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/presentation.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
            '<p:sldIdLst><p:sldId id="256" r:id="rId2"/></p:sldIdLst>'
            '<p:sldSz cx="9144000" cy="6858000" type="screen4x3"/>'
            '<p:notesSz cx="6858000" cy="9144000"/>'
            "</p:presentation>",
        )
        zf.writestr(
            "ppt/slideMasters/_rels/slideMaster1.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" '
            'Target="../slideLayouts/slideLayout1.xml"/>'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" '
            'Target="../theme/theme1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/slideMasters/slideMaster1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sldMaster xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            "<p:grpSpPr/></p:spTree></p:cSld>"
            '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
            'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" '
            'hlink="hlink" folHlink="folHlink"/>'
            '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
            "</p:sldMaster>",
        )
        zf.writestr(
            "ppt/slideLayouts/_rels/slideLayout1.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" '
            'Target="../slideMasters/slideMaster1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/slideLayouts/slideLayout1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sldLayout xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'type="title" preserve="1">'
            '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            "<p:grpSpPr/></p:spTree></p:cSld>"
            "</p:sldLayout>",
        )
        zf.writestr(
            "ppt/theme/theme1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office Theme">'
            "<a:themeElements>"
            '<a:clrScheme name="Office">'
            '<a:dk1><a:srgbClr val="000000"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
            '<a:dk2><a:srgbClr val="1F497D"/></a:dk2><a:lt2><a:srgbClr val="EEECE1"/></a:lt2>'
            '<a:accent1><a:srgbClr val="4F81BD"/></a:accent1><a:accent2><a:srgbClr val="C0504D"/></a:accent2>'
            '<a:accent3><a:srgbClr val="9BBB59"/></a:accent3><a:accent4><a:srgbClr val="8064A2"/></a:accent4>'
            '<a:accent5><a:srgbClr val="4BACC6"/></a:accent5><a:accent6><a:srgbClr val="F79646"/></a:accent6>'
            '<a:hlink><a:srgbClr val="0000FF"/></a:hlink><a:folHlink><a:srgbClr val="800080"/></a:folHlink>'
            "</a:clrScheme>"
            '<a:fontScheme name="Office"><a:majorFont><a:latin typeface="Calibri"/></a:majorFont>'
            '<a:minorFont><a:latin typeface="Calibri"/></a:minorFont></a:fontScheme>'
            '<a:fmtScheme name="Office">'
            '<a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
            '<a:lnStyleLst><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
            "<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>"
            '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst>'
            "</a:fmtScheme>"
            "</a:themeElements></a:theme>",
        )
        zf.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" '
            'Target="../slideLayouts/slideLayout1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/slides/slide1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree>"
            '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
            '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
            '<p:spPr><a:xfrm><a:off x="457200" y="274638"/><a:ext cx="8229600" cy="1143000"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
            f"<p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>{escape(title)}</a:t></a:r></a:p></p:txBody></p:sp>"
            '<p:sp><p:nvSpPr><p:cNvPr id="3" name="Body"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
            '<p:spPr><a:xfrm><a:off x="457200" y="1600200"/><a:ext cx="8229600" cy="4525963"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
            f"<p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>{escape(body)}</a:t></a:r></a:p></p:txBody></p:sp>"
            "</p:spTree></p:cSld></p:sld>",
        )
    return buf.getvalue()


def make_many_files(
    count: int,
    *,
    prefix: str = "file",
    ext: str = ".txt",
    content_type: str = "text/plain",
) -> list[tuple[str, tuple[str, bytes, str]]]:
    """Generate `count` distinct multipart file tuples for `/upload/` boundary tests."""
    return [
        ("files", (f"{prefix}_{i:04d}{ext}", f"{prefix} payload #{i}\n".encode(), content_type)) for i in range(count)
    ]


class PlaywrightUnavailableError(RuntimeError):
    """Raised when Playwright Python package or headless browser binary is unavailable."""


def detect_playwright_runtime() -> dict[str, Any]:
    """Probe Python Playwright, Node Playwright, and Chromium executable availability."""
    py_playwright = importlib.util.find_spec("playwright") is not None
    system_chromium = None
    for candidate in ("chromium", "chromium-browser", "google-chrome", "google-chrome-beta"):
        found = shutil.which(candidate)
        if found:
            system_chromium = found
            break

    node_bin = shutil.which("node")
    node_playwright_dir = None
    for candidate_dir in (
        REPO_ROOT / "node_modules" / "playwright",
        Path("/tmp/teaminfo-ui-tools/node_modules/playwright"),
    ):
        if candidate_dir.exists():
            node_playwright_dir = str(candidate_dir)
            break

    cache_dir = Path.home() / ".cache" / "ms-playwright"
    cached_browsers: list[str] = []
    if cache_dir.exists():
        for entry in cache_dir.iterdir():
            if (
                entry.is_dir()
                and not entry.name.startswith(".")
                and entry.name.lower().startswith(("chromium", "chrome"))
            ):
                cached_browsers.append(entry.name)

    chromium_available = bool(system_chromium or cached_browsers)
    python_ready = bool(py_playwright and chromium_available)

    reason_parts = []
    if not py_playwright:
        reason_parts.append("Python 'playwright' package is not installed in .venv")
    if not chromium_available:
        reason_parts.append(f"No Chromium browser binary in PATH or {cache_dir}")

    return {
        "python_playwright": py_playwright,
        "system_chromium": system_chromium,
        "node_bin": node_bin,
        "node_playwright_dir": node_playwright_dir,
        "ms_playwright_cache": str(cache_dir),
        "cached_browsers": cached_browsers,
        "chromium_available": chromium_available,
        "python_ready": python_ready,
        "reason": "; ".join(reason_parts) if reason_parts else "ready",
    }


def skip_if_no_playwright(test_case: unittest.TestCase | None = None) -> dict[str, Any]:
    """Skip a Playwright test cleanly if runtime/browser is unavailable."""
    info = detect_playwright_runtime()
    if not info["python_ready"]:
        msg = f"Playwright Chromium runtime unavailable: {info['reason']}"
        if test_case is not None:
            test_case.skipTest(msg)
        raise unittest.SkipTest(msg)
    return info


@contextmanager
def launch_browser(*, headless: bool = True, **launch_kwargs: Any):
    """Lazy-imported Playwright Chromium launcher context manager."""
    info = detect_playwright_runtime()
    if not info["python_playwright"]:
        raise PlaywrightUnavailableError(
            f"Cannot launch browser: {info['reason']}. "
            "Install python playwright + chromium before running browser tests."
        )
    from playwright.sync_api import sync_playwright

    if info["system_chromium"] and "executable_path" not in launch_kwargs and not info["cached_browsers"]:
        launch_kwargs["executable_path"] = info["system_chromium"]

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=headless, **launch_kwargs)
            try:
                yield browser
            finally:
                browser.close()
    except Exception as exc:
        raise PlaywrightUnavailableError(f"Playwright failed to launch Chromium ({info['reason']}): {exc}") from exc


@contextmanager
def browser_context(*, base_url: str | None = None, headless: bool = True, **context_kwargs: Any):
    """Lazy-imported Playwright BrowserContext helper."""
    with launch_browser(headless=headless) as browser:
        if base_url is not None:
            context_kwargs["base_url"] = base_url
        context = browser.new_context(**context_kwargs)
        try:
            yield context
        finally:
            context.close()


def _find_chromium_executable(info: dict[str, Any]) -> str | None:
    cache_dir = Path(info["ms_playwright_cache"])
    if cache_dir.exists():
        for pattern in (
            "chromium-*/chrome-linux64/chrome",
            "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        ):
            matches = sorted(cache_dir.glob(pattern))
            if matches and matches[0].is_file():
                return str(matches[0])
    return info.get("system_chromium")


_NODE_PLAYWRIGHT_RUNNER_JS = r"""
const fs = require("fs");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const { chromium } = require(payload.nodePlaywrightDir);

function isLaunchError(err) {
  const msg = String(err && (err.message || err));
  return (
    msg.includes("Executable doesn't exist") ||
    msg.includes("Failed to launch") ||
    msg.includes("ENOENT") ||
    msg.includes("spawn ")
  );
}

async function launchChromium() {
  try {
    return await chromium.launch({ headless: true });
  } catch (err) {
    if (payload.executablePath) {
      try {
        return await chromium.launch({ headless: true, executablePath: payload.executablePath });
      } catch (err2) {
        if (isLaunchError(err2)) return { unavailableReason: String(err2.message || err2) };
        throw err2;
      }
    }
    if (isLaunchError(err)) return { unavailableReason: String(err.message || err) };
    throw err;
  }
}

function isAllowedOrigin(urlStr, baseOrigin) {
  if (!urlStr) return true;
  if (urlStr.startsWith("data:") || urlStr.startsWith("blob:") || urlStr === "about:blank") {
    return true;
  }
  try {
    const parsed = new URL(urlStr);
    if (parsed.origin === baseOrigin) return true;
    return parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost";
  } catch (_) {
    return false;
  }
}

(async () => {
  const launched = await launchChromium();
  if (launched && launched.unavailableReason) {
    process.stdout.write(JSON.stringify({ status: "unavailable", reason: launched.unavailableReason }));
    process.exitCode = 1;
    return;
  }
  const browser = launched;
  const helpers = {
    chromium,
    axeSrc: payload.axeSrc || "",
    axePath: payload.axePath || "",
    isAllowedOrigin,
  };
  try {
    const runScenario = new Function(
      "browser",
      "payload",
      "helpers",
      `return (async () => {\n${payload.scenarioJs}\n})();`
    );
    const data = await runScenario(browser, payload, helpers);
    process.stdout.write(JSON.stringify({ status: "ok", data: data === undefined ? {} : data }));
  } catch (err) {
    process.stdout.write(
      JSON.stringify({
        status: "failed",
        error: String(err && (err.stack || err.message || err)),
      })
    );
    process.exitCode = 1;
  } finally {
    await browser.close().catch(() => {});
  }
})();
"""


def run_node_playwright(
    test_case: unittest.TestCase | None,
    scenario_js: str,
    payload: dict[str, Any] | None = None,
    *,
    include_axe: bool = False,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Execute a Node Playwright scenario passing JSON payload strictly via `stdin`.

    `scenario_js` executes inside `async (browser, payload, helpers) => { ... }` where
    `helpers` exposes `{ chromium, axeSrc, axePath, isAllowedOrigin }`.
    Raises `AssertionError` / `RuntimeError` if runtime is unavailable or execution fails
    (never skips).
    """
    info = detect_playwright_runtime()
    if not (info["node_bin"] and info["node_playwright_dir"] and info["chromium_available"]):
        msg = (
            f"Node Playwright / Chromium runtime unavailable: node={info['node_bin']}, "
            f"node_pw={info['node_playwright_dir']}, reason={info['reason']}"
        )
        if test_case is not None:
            test_case.fail(msg)
        raise RuntimeError(msg)

    full_payload: dict[str, Any] = dict(payload or {})
    full_payload["nodePlaywrightDir"] = info["node_playwright_dir"]
    full_payload["executablePath"] = _find_chromium_executable(info)
    full_payload["scenarioJs"] = scenario_js
    if include_axe:
        axe_path = Path(__file__).resolve().parent / "vendor" / "axe.min.js"
        if not axe_path.is_file():
            msg = f"Vendored axe-core not found at {axe_path}"
            if test_case is not None:
                test_case.fail(msg)
            raise RuntimeError(msg)
        full_payload["axePath"] = str(axe_path)
        full_payload["axeSrc"] = axe_path.read_text(encoding="utf-8")

    proc = subprocess.run(
        [info["node_bin"], "-e", _NODE_PLAYWRIGHT_RUNNER_JS],
        input=json.dumps(full_payload),
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    stdout = proc.stdout.strip()
    if not stdout:
        msg = f"Node Playwright runner produced no output (rc={proc.returncode}): stderr={proc.stderr}"
        if test_case is not None:
            test_case.fail(msg)
        raise RuntimeError(msg)

    try:
        result = json.loads(stdout.splitlines()[-1])
    except json.JSONDecodeError as exc:
        msg = f"Invalid JSON from Node Playwright (rc={proc.returncode}): {exc}\nstdout={stdout}\nstderr={proc.stderr}"
        if test_case is not None:
            test_case.fail(msg)
        raise RuntimeError(msg) from exc

    if result.get("status") == "unavailable":
        msg = f"Chromium failed to launch: {result.get('reason')}"
        if test_case is not None:
            test_case.fail(msg)
        raise RuntimeError(msg)

    if result.get("status") != "ok" or proc.returncode != 0:
        msg = f"Node Playwright scenario failed: {result.get('error') or proc.stderr}"
        if test_case is not None:
            test_case.fail(msg)
        raise AssertionError(msg)

    data = result.get("data")
    return dict(data) if isinstance(data, dict) else {"value": data}


def seed_in_subprocess_db(
    server: LiveE2EServer,
    script_body: str,
    *,
    extra_payload: dict[str, Any] | None = None,
    timeout: float = 60.0,
) -> str:
    """Execute an ORM seeding snippet against an `IsolatedSubprocessServer` database."""
    if not server.db_path or not server.data_root or not server.static_root:
        raise RuntimeError("Server must be started with valid db_path, data_root, and static_root before seeding.")

    env = os.environ.copy()
    env.update(
        {
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DB_ENGINE": "sqlite",
            "SQLITE_PATH": str(server.db_path),
            "DATA_ROOT": str(server.data_root),
            "STATIC_ROOT": str(server.static_root),
            "DJANGO_DEBUG": "1" if server.debug else "0",
            "DJANGO_SECRET_KEY": os.environ.get("DJANGO_SECRET_KEY") or secrets.token_urlsafe(64),
            "DJANGO_ALLOWED_HOSTS": "127.0.0.1,localhost,testserver",
            "ENABLE_HTTPS": "0",
            "MEILI_ENABLED": "0",
            "DEV_SYNC_FILE_PROCESSING": "1",
            "CACHE_BACKEND": "locmem",
        }
    )
    env.update(server.extra_env)

    wrapper = (
        "import json, sys\n"
        f"repo_root = {str(REPO_ROOT)!r}\n"
        "if repo_root not in sys.path:\n"
        "    sys.path.insert(0, repo_root)\n"
        "import django\n"
        "django.setup()\n"
        "from tests.e2e.harness import (\n"
        "    DEFAULT_E2E_PASSWORD, SeedFactory, configure_sqlite_database_options, register_sqlite_connection_hook\n"
        ")\n"
        "configure_sqlite_database_options()\n"
        "register_sqlite_connection_hook()\n"
        "payload = json.loads(sys.stdin.read() or '{}')\n"
        "exec(compile(payload['__script_body__'], '<seed_in_subprocess_db>', 'exec'), {\n"
        "    'payload': payload['__extra_payload__'],\n"
        "    'SeedFactory': SeedFactory,\n"
        "    'DEFAULT_E2E_PASSWORD': DEFAULT_E2E_PASSWORD,\n"
        "})\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", wrapper],
        cwd=str(REPO_ROOT),
        env=env,
        input=json.dumps({"__script_body__": script_body, "__extra_payload__": dict(extra_payload or {})}),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"seed_in_subprocess_db failed (rc={proc.returncode}):\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )
    return proc.stdout.strip()
