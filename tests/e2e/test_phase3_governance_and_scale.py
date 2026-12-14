"""Opaque-box E2E tests for Phase 3 Governance & Scale (F4, F10, F11, F12, F13, F14)."""

from __future__ import annotations

import csv
from datetime import timedelta
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any
import unittest
from urllib.parse import urlparse

from django.test import override_settings

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    REPO_ROOT,
    LiveE2EServer,
    SeedFactory,
    copy_sqlite_db,
    ensure_e2e_django,
    make_pdf_bytes,
    make_text_bytes,
    run_node_playwright,
)

ensure_e2e_django()


def _manage_env(
    *,
    sqlite_path: Path,
    data_root: Path,
    static_root: Path | None = None,
    debug: str = "0",
) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "DB_ENGINE": "sqlite",
            "SQLITE_PATH": str(sqlite_path),
            "DATA_ROOT": str(data_root),
            "STATIC_ROOT": str(static_root or (data_root / "staticfiles")),
            "DJANGO_DEBUG": debug,
            "DJANGO_SECRET_KEY": env.get("DJANGO_SECRET_KEY") or secrets.token_urlsafe(64),
            "DJANGO_ALLOWED_HOSTS": "127.0.0.1,localhost,testserver",
            "ENABLE_HTTPS": "0",
            "MEILI_ENABLED": "0",
            "DEV_SYNC_FILE_PROCESSING": "1",
            "REDIS_URL": "redis://127.0.0.1:0/0",
            "CACHE_BACKEND": "locmem",
        }
    )
    return env


def _run_manage(
    args: list[str],
    *,
    env: dict[str, str],
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "manage.py", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _reset_isolated_server_state(server: LiveE2EServer, clean_db_path: Path) -> None:
    """Restore an isolated LiveE2EServer's SQLite DB, media directory, and cache between tests."""
    from django.core.cache import cache
    from django.db import connections

    connections.close_all()
    assert server.db_path is not None and server.media_root is not None
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{server.db_path}{suffix}")
        if candidate.exists():
            candidate.unlink()
    copy_sqlite_db(clean_db_path, server.db_path)
    shutil.rmtree(server.media_root, ignore_errors=True)
    server.media_root.mkdir(parents=True, exist_ok=True)
    cache.clear()


class _ObsMockMeiliState:
    """In-memory Meilisearch HTTP simulator for /system/ health, drift, and reindex E2E checks."""

    default_index = "teaminfo_documents"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.indexes: dict[str, dict[str, Any]] = {self.default_index: {"docs": {}, "settings": {}}}
        self.reindex_calls = 0
        self._task_seq = 0

    def reset(self) -> None:
        with self.lock:
            self.indexes = {self.default_index: {"docs": {}, "settings": {}}}
            self.reindex_calls = 0
            self._task_seq = 0

    def next_task(self) -> int:
        with self.lock:
            self._task_seq += 1
            return self._task_seq

    @property
    def index_created(self) -> bool:
        with self.lock:
            return self.default_index in self.indexes

    @property
    def docs(self) -> dict[int, dict[str, Any]]:
        return self.indexes.setdefault(self.default_index, {"docs": {}, "settings": {}})["docs"]

    def has_index(self, uid: str) -> bool:
        with self.lock:
            return uid in self.indexes

    def create_index(self, uid: str) -> bool:
        with self.lock:
            if not uid or uid in self.indexes:
                return False
            self.indexes[uid] = {"docs": {}, "settings": {}}
            return True

    def delete_index(self, uid: str) -> bool:
        with self.lock:
            if uid not in self.indexes:
                return False
            del self.indexes[uid]
            self.reindex_calls += 1
            return True

    def swap_indexes(self, pairs: list[tuple[str, str]]) -> bool:
        with self.lock:
            for a, b in pairs:
                if a not in self.indexes or b not in self.indexes:
                    return False
                self.indexes[a], self.indexes[b] = self.indexes[b], self.indexes[a]
            return True

    def update_settings(self, uid: str, payload: dict[str, Any]) -> bool:
        with self.lock:
            idx = self.indexes.get(uid)
            if idx is None:
                return False
            idx["settings"] = payload
            return True

    def reset_docs(self, uid: str | None = None) -> bool:
        with self.lock:
            target = uid or self.default_index
            idx = self.indexes.get(target)
            if idx is None:
                return False
            idx["docs"].clear()
            self.reindex_calls += 1
            return True

    def upsert_docs(self, items: list[dict[str, Any]], uid: str | None = None) -> bool:
        with self.lock:
            target = uid or self.default_index
            idx = self.indexes.setdefault(target, {"docs": {}, "settings": {}})
            for item in items:
                idx["docs"][int(item["id"])] = item
            return True

    def delete_batch(self, doc_ids: list[int], uid: str | None = None) -> bool:
        with self.lock:
            target = uid or self.default_index
            idx = self.indexes.get(target)
            if idx is None:
                return False
            for doc_id in doc_ids:
                idx["docs"].pop(int(doc_id), None)
            return True

    def stats(self, uid: str | None = None) -> tuple[int, int]:
        with self.lock:
            target = uid or self.default_index
            docs = self.indexes.get(target, {}).get("docs", {})
            total = len(docs)
            active = sum(1 for d in docs.values() if not d.get("is_deleted"))
            return total, active


def _start_obs_mock_meili() -> tuple[ThreadingHTTPServer, _ObsMockMeiliState, str]:
    state = _ObsMockMeiliState()

    def _parse_index_path(path: str) -> tuple[str, str] | None:
        if not path.startswith("/indexes/"):
            return None
        rest = path[len("/indexes/") :]
        if "/" not in rest:
            return (rest, "") if rest else None
        uid, sub = rest.split("/", 1)
        return (uid, "/" + sub) if uid else None

    class _Handler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, body: Any) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Any:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/health":
                self._send_json(200, {"status": "available"})
                return
            if path.startswith("/tasks/"):
                raw_uid = path.rsplit("/", 1)[-1]
                task_uid = int(raw_uid) if raw_uid.isdigit() else 1
                self._send_json(200, {"uid": task_uid, "status": "succeeded"})
                return
            parsed = _parse_index_path(path)
            if parsed is not None:
                uid, sub = parsed
                if sub == "":
                    if state.has_index(uid):
                        self._send_json(200, {"uid": uid, "primaryKey": "id"})
                    else:
                        self._send_json(404, {"message": "Index not found"})
                    return
                if sub == "/stats":
                    if not state.has_index(uid):
                        self._send_json(404, {"message": "Index not found"})
                        return
                    total, _ = state.stats(uid)
                    self._send_json(200, {"numberOfDocuments": total, "isIndexing": False})
                    return
            self._send_json(404, {"message": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            body = self._read_json()
            if path == "/indexes":
                uid = str(body.get("uid") or state.default_index)
                if not state.create_index(uid):
                    self._send_json(409, {"message": "Index already exists"})
                    return
                self._send_json(202, {"taskUid": state.next_task()})
                return
            if path == "/swap-indexes":
                pairs = [tuple(entry.get("indexes") or []) for entry in (body if isinstance(body, list) else [])]
                if (
                    not pairs
                    or any(len(p) != 2 for p in pairs)
                    or not state.swap_indexes([(p[0], p[1]) for p in pairs])
                ):
                    self._send_json(404, {"message": "Index not found"})
                    return
                self._send_json(202, {"taskUid": state.next_task()})
                return
            parsed = _parse_index_path(path)
            if parsed is not None:
                uid, sub = parsed
                if sub == "/search":
                    if not state.has_index(uid):
                        self._send_json(404, {"message": "Index not found"})
                        return
                    _, active = state.stats(uid)
                    self._send_json(200, {"hits": [], "estimatedTotalHits": active})
                    return
                if sub == "/documents/delete-batch":
                    ids = [int(x) for x in (body if isinstance(body, list) else [])]
                    if not state.delete_batch(ids, uid):
                        self._send_json(404, {"message": "Index not found"})
                        return
                    self._send_json(202, {"taskUid": state.next_task()})
                    return
            self._send_json(404, {"message": "Not found"})

        def do_PATCH(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            body = self._read_json()
            parsed = _parse_index_path(path)
            if parsed is not None:
                uid, sub = parsed
                if sub == "/settings":
                    if not state.update_settings(uid, body):
                        self._send_json(404, {"message": "Index not found"})
                        return
                    self._send_json(202, {"taskUid": state.next_task()})
                    return
            self._send_json(404, {"message": "Not found"})

        def do_PUT(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            body = self._read_json()
            parsed = _parse_index_path(path)
            if parsed is not None:
                uid, sub = parsed
                if sub == "/documents":
                    if not state.has_index(uid):
                        self._send_json(404, {"message": "Index not found"})
                        return
                    docs = body if isinstance(body, list) else [body]
                    state.upsert_docs(docs, uid)
                    self._send_json(202, {"taskUid": state.next_task()})
                    return
            self._send_json(404, {"message": "Not found"})

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            parsed = _parse_index_path(path)
            if parsed is not None:
                uid, sub = parsed
                if sub == "":
                    if not state.delete_index(uid):
                        self._send_json(404, {"message": "Index not found"})
                        return
                    self._send_json(202, {"taskUid": state.next_task()})
                    return
                if sub == "/documents":
                    if not state.reset_docs(uid):
                        self._send_json(404, {"message": "Index not found"})
                        return
                    self._send_json(202, {"taskUid": state.next_task()})
                    return
            self._send_json(404, {"message": "Not found"})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, state, f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# F4: Audit & PG Scale Indexes (10 tests)
# ---------------------------------------------------------------------------


class F4AuditAndPgScaleIndexesE2ETests(unittest.TestCase):
    """F4 (Tier 1 + Tier 2): Migrations, AuditLog filtering/pagination, and search parity."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "f4_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="伟",
            last_name="张",
        )
        cls.actor_a = SeedFactory.create_user(
            "f4_actor_a",
            password=DEFAULT_E2E_PASSWORD,
            first_name="芳",
            last_name="王",
        )
        cls.actor_b = SeedFactory.create_user(
            "f4_actor_b",
            password=DEFAULT_E2E_PASSWORD,
            first_name="敏",
            last_name="李",
        )
        cls.group = SeedFactory.create_group(
            "F4 检索索引课题组",
            members=[cls.staff, cls.actor_a, cls.actor_b],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "F4 目录", created_by=cls.staff)
        cls.journal = SeedFactory.create_journal("Nature Photonics", abbreviation="Nat. Photon.")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # F4-T1-1
    def test_f4_t1_sqlite_migration_clean_no_pending_drift(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="teaminfo-e2e-f4-mig-"))
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        sqlite_path = tmp_dir / "f4_mig.sqlite3"
        data_root = tmp_dir / "data"
        (data_root / "files").mkdir(parents=True, exist_ok=True)
        env = _manage_env(sqlite_path=sqlite_path, data_root=data_root)

        mig_res = _run_manage(["migrate", "--noinput"], env=env)
        self.assertEqual(mig_res.returncode, 0, f"migrate failed:\n{mig_res.stdout}\n{mig_res.stderr}")

        drift_res = _run_manage(["makemigrations", "--check", "--dry-run"], env=env)
        self.assertEqual(
            drift_res.returncode,
            0,
            f"Pending migration drift detected:\n{drift_res.stdout}\n{drift_res.stderr}",
        )

        show_res = _run_manage(["showmigrations", "library"], env=env)
        self.assertEqual(show_res.returncode, 0, show_res.stderr)
        self.assertIn("[X] 0011_postgres_search_indexes", show_res.stdout)

    # F4-T1-2
    def test_f4_t1_audit_filter_by_action_and_actor_returns_exact_rows(self) -> None:
        from library.models import AuditLog

        AuditLog.objects.create(
            actor=self.actor_a,
            action="material.download",
            object_type="Material",
            object_id="F4A-DL-01",
            details={"tag": "f4-exact-hit"},
        )
        AuditLog.objects.create(
            actor=self.actor_b,
            action="material.download",
            object_type="Material",
            object_id="F4B-DL-02",
            details={"tag": "f4-other-actor"},
        )
        AuditLog.objects.create(
            actor=self.actor_a,
            action="material.upload",
            object_type="Material",
            object_id="F4A-UP-03",
            details={"tag": "f4-other-action"},
        )
        AuditLog.objects.create(
            actor=None,
            action="system.tasks.recover_stale",
            object_type="System",
            object_id="F4SYS-04",
            details={"tag": "f4-system-row"},
        )

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get(f"/manage/audit/?action=material.download&actor={self.actor_a.pk}")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("F4A-DL-01", resp.text)
            self.assertNotIn("F4B-DL-02", resp.text)
            self.assertNotIn("F4A-UP-03", resp.text)
            self.assertNotIn("F4SYS-04", resp.text)

            sys_resp = client.get("/manage/audit/?actor=__system__")
            self.assertEqual(sys_resp.status_code, 200)
            self.assertIn("F4SYS-04", sys_resp.text)
            self.assertNotIn("F4A-DL-01", sys_resp.text)
        finally:
            client.close()

    # F4-T1-3
    def test_f4_t1_audit_filter_by_date_range_and_keyword(self) -> None:
        from django.utils import timezone

        from library.models import AuditLog

        now = timezone.now()
        old_entry = AuditLog.objects.create(
            actor=self.actor_a,
            action="material.update",
            object_type="Material",
            object_id="F4DATE-OLD",
            details={"marker": "f4-date-keyword"},
        )
        mid_older = AuditLog.objects.create(
            actor=self.actor_a,
            action="material.update",
            object_type="Material",
            object_id="F4DATE-MID1",
            details={"marker": "f4-date-keyword"},
        )
        mid_newer = AuditLog.objects.create(
            actor=self.actor_a,
            action="material.update",
            object_type="Material",
            object_id="F4DATE-MID2",
            details={"marker": "f4-date-keyword"},
        )
        AuditLog.objects.filter(pk=old_entry.pk).update(created_at=now - timedelta(days=30))
        AuditLog.objects.filter(pk=mid_older.pk).update(created_at=now - timedelta(days=3))
        AuditLog.objects.filter(pk=mid_newer.pk).update(created_at=now - timedelta(days=1))

        d_from = timezone.localdate(now - timedelta(days=5)).isoformat()
        d_to = timezone.localdate(now).isoformat()

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get(f"/manage/audit/?date_from={d_from}&date_to={d_to}&q=f4-date-keyword")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("F4DATE-MID2", resp.text)
            self.assertIn("F4DATE-MID1", resp.text)
            self.assertNotIn("F4DATE-OLD", resp.text)
            self.assertLess(resp.text.index("F4DATE-MID2"), resp.text.index("F4DATE-MID1"))
        finally:
            client.close()

    # F4-T1-4
    def test_f4_t1_home_fulltext_and_cjk_search_parity_sqlite(self) -> None:
        SeedFactory.create_material_with_version(
            title="Quantum Interferometry Whitepaper",
            description="Detailed English optical setup notes.",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            file_name="quantum_setup.txt",
            file_bytes=make_text_bytes("Mach-Zehnder calibration procedure"),
            extracted_text="Extracted phrase: cryogenic_detector_calibration_991",
        )
        SeedFactory.create_material_with_version(
            title="超导量子计算实验记录",
            description="低温稀释制冷机测量原始报告",
            tags="超导芯片,低温测试",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            record_type="publication",
            file_name="cjk_pub.pdf",
            file_bytes=make_pdf_bytes("CJK Pub"),
            extracted_text="相干时间测量达到百微秒量级",
            pub_kwargs={
                "authors": "Zhang, Wei; Wang, Fang",
                "journal": self.journal,
                "journal_name": self.journal.name,
                "publication_year": 2026,
                "doi": "10.1038/f4.cjk.2026.01",
            },
        )

        client = self.server.make_client()
        try:
            client.login(self.actor_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for query, expected_title, excluded_title in [
                ("Interferometry", "Quantum Interferometry Whitepaper", "超导量子计算实验记录"),
                ("cryogenic_detector_calibration_991", "Quantum Interferometry Whitepaper", "超导量子计算实验记录"),
                ("超导量子", "超导量子计算实验记录", "Quantum Interferometry Whitepaper"),
                ("百微秒量级", "超导量子计算实验记录", "Quantum Interferometry Whitepaper"),
                ("10.1038/f4.cjk.2026.01", "超导量子计算实验记录", "Quantum Interferometry Whitepaper"),
            ]:
                resp = client.get("/", params={"q": query})
                self.assertEqual(resp.status_code, 200, f"Search failed for {query}")
                self.assertIn(expected_title, resp.text, f"Missing expected result for {query}")
                self.assertNotIn(excluded_title, resp.text, f"Unexpected result for {query}")
        finally:
            client.close()

    # F4-T1-5
    def test_f4_t1_audit_pagination_consistent_across_pages(self) -> None:
        from library.models import AuditLog

        rows = [
            AuditLog(
                actor=self.staff,
                action="material.preview",
                object_type="Material",
                object_id=f"F4PG-{idx:03d}",
                details={"seq": idx},
            )
            for idx in range(1, 66)
        ]
        AuditLog.objects.bulk_create(rows)

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            p1 = client.get("/manage/audit/?q=F4PG-&page=1")
            p2 = client.get("/manage/audit/?q=F4PG-&page=2")
            self.assertEqual(p1.status_code, 200)
            self.assertEqual(p2.status_code, 200)

            ids_p1 = re.findall(r"F4PG-\d{3}", p1.text)
            ids_p2 = re.findall(r"F4PG-\d{3}", p2.text)
            self.assertEqual(len(set(ids_p1)), 50)
            self.assertEqual(len(set(ids_p2)), 15)
            self.assertEqual(set(ids_p1) & set(ids_p2), set())
            self.assertIn("65", p1.text)
            self.assertIn("第 1 / 2 页", p1.text)
            self.assertIn("第 2 / 2 页", p2.text)
        finally:
            client.close()

    # F4-T2-1
    def test_f4_t2_audit_invalid_date_range_or_reversed_dates(self) -> None:
        from library.models import AuditLog

        AuditLog.objects.create(
            actor=self.staff,
            action="login.success",
            object_type="User",
            object_id="F4REV-001",
            details={"marker": "f4-rev-marker"},
        )
        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            rev_resp = client.get("/manage/audit/?date_from=2026-12-31&date_to=2026-01-01&q=f4-rev-marker")
            self.assertEqual(rev_resp.status_code, 200)
            self.assertIn("未找到符合条件的审计记录", rev_resp.text)
            self.assertNotIn("F4REV-001", rev_resp.text)

            bad_resp = client.get("/manage/audit/?date_from=not-a-date&date_to=2026-99-99")
            self.assertEqual(bad_resp.status_code, 200)
        finally:
            client.close()

    # F4-T2-2
    def test_f4_t2_audit_invalid_page_and_int64_overflow_bounds(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for page_val in ("abc", "-1", "0", "99999999999999999999"):
                resp = client.get("/manage/audit/", params={"page": page_val})
                self.assertEqual(resp.status_code, 200, f"Unexpected status for page={page_val}")
        finally:
            client.close()

    # F4-T2-3
    def test_f4_t2_audit_special_sql_like_chars_in_keyword(self) -> None:
        from library.models import AuditLog

        AuditLog.objects.create(
            actor=self.staff,
            action="material.update",
            object_type="Material",
            object_id="F4LIKE-MATCH\\slash",
            details={"token": "100%alpha_beta_slash'quote"},
        )
        AuditLog.objects.create(
            actor=self.staff,
            action="material.update",
            object_type="Material",
            object_id="F4LIKE-DECOY",
            details={"token": "100XalphaZbeta"},
        )

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for q_val in ("100%alpha", "alpha_beta", "MATCH\\slash", "slash'quote"):
                resp = client.get("/manage/audit/", params={"q": q_val})
                self.assertEqual(resp.status_code, 200, f"LIKE char failed for {q_val}")
                self.assertIn("F4LIKE-MATCH", resp.text, f"Missed literal match for {q_val}")
                self.assertNotIn("F4LIKE-DECOY", resp.text, f"Wildcard leaked decoy for {q_val}")
        finally:
            client.close()

    # F4-T2-4
    def test_f4_t2_home_search_special_chars_and_long_query_sqlite(self) -> None:
        SeedFactory.create_material_with_version(
            title="Literal %_\\'\" Special Material",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            file_name="f4_special.txt",
            file_bytes=make_text_bytes("special chars"),
        )
        SeedFactory.create_material_with_version(
            title="Literal XYZ Special Decoy",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            file_name="f4_decoy.txt",
            file_bytes=make_text_bytes("decoy"),
        )

        client = self.server.make_client()
        try:
            client.login(self.actor_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp_special = client.get("/", params={"q": "%_\\'\""})
            self.assertEqual(resp_special.status_code, 200)
            self.assertIn("Literal %_\\&#x27;&quot; Special Material", resp_special.text)
            self.assertNotIn("Literal XYZ Special Decoy", resp_special.text)

            long_q = "LongQueryToken_" + ("A" * 485)
            self.assertEqual(len(long_q), 500)
            resp_long = client.get("/", params={"q": long_q})
            self.assertEqual(resp_long.status_code, 200)
        finally:
            client.close()

    # F4-T2-5
    def test_f4_t2_pg_conditional_migration_and_search_parity(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="teaminfo-e2e-f4-pgcond-"))
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        sqlite_path = tmp_dir / "f4_cond.sqlite3"
        data_root = tmp_dir / "data"
        (data_root / "files").mkdir(parents=True, exist_ok=True)
        env = _manage_env(sqlite_path=sqlite_path, data_root=data_root)

        res_to_10 = _run_manage(["migrate", "library", "0010", "--noinput"], env=env)
        self.assertEqual(res_to_10.returncode, 0, res_to_10.stderr)
        res_to_11 = _run_manage(["migrate", "library", "0011", "--noinput"], env=env)
        self.assertEqual(res_to_11.returncode, 0, res_to_11.stderr)
        res_back_10 = _run_manage(["migrate", "library", "0010", "--noinput"], env=env)
        self.assertEqual(res_back_10.returncode, 0, res_back_10.stderr)
        res_final = _run_manage(["migrate", "--noinput"], env=env)
        self.assertEqual(res_final.returncode, 0, res_final.stderr)

        SeedFactory.create_material_with_version(
            title="F4 条件迁移检索一致性测试文档",
            description="Parity check across English and CJK tokens",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            file_name="f4_parity.txt",
            file_bytes=make_text_bytes("parity body"),
            extracted_text="extracted_parity_token_42",
        )

        client = self.server.make_client()
        try:
            client.login(self.actor_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for token in ("条件迁移检索", "extracted_parity_token_42", "Parity check"):
                resp = client.get("/", params={"q": token})
                self.assertEqual(resp.status_code, 200)
                self.assertIn("F4 条件迁移检索一致性测试文档", resp.text)
        finally:
            client.close()

        pg_url = os.environ.get("TEST_POSTGRES_URL", "").strip()
        if pg_url or os.environ.get("DB_ENGINE") == "postgres":
            pg_env = os.environ.copy()
            if pg_url:
                parsed = urlparse(pg_url)
                pg_env.update(
                    {
                        "DB_ENGINE": "postgres",
                        "DATABASE_HOST": parsed.hostname or "127.0.0.1",
                        "DATABASE_PORT": str(parsed.port or 5432),
                        "DATABASE_NAME": parsed.path.lstrip("/") or "teaminfo",
                        "DATABASE_USER": parsed.username or "teaminfo",
                        "DATABASE_PASSWORD": parsed.password or "",
                    }
                )
            pg_mig = _run_manage(["migrate", "--noinput"], env=pg_env)
            self.assertEqual(pg_mig.returncode, 0, pg_mig.stderr)


# ---------------------------------------------------------------------------
# F10: Storage GC, Verify & Backup Check (10 tests)
# ---------------------------------------------------------------------------


class F10StorageGovernanceAndBackupE2ETests(unittest.TestCase):
    """F10 (Tier 1 + Tier 2): gc_storage, verify_storage, backup.sh & restore-check.sh."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.addClassCleanup(cls.server.stop)
        assert cls.server.db_path is not None and cls.server.temp_dir is not None
        cls._clean_db_path = cls.server.temp_dir / "clean_template.sqlite3"
        copy_sqlite_db(cls.server.db_path, cls._clean_db_path)

    def setUp(self) -> None:
        super().setUp()
        _reset_isolated_server_state(self.server, self._clean_db_path)

    def _start_isolated_corpus(self) -> tuple[LiveE2EServer, Any, Any, Any, dict[str, str]]:
        server = self.server
        staff = SeedFactory.create_user(
            "f10_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
        )
        group = SeedFactory.create_group(
            "F10 存储治理组",
            members=[staff],
            managers=[staff],
            with_default_folder=True,
            created_by=staff,
        )
        folder = SeedFactory.create_folder(group, "F10 目录", created_by=staff)
        assert server.db_path is not None and server.data_root is not None and server.static_root is not None
        env = _manage_env(sqlite_path=server.db_path, data_root=server.data_root, static_root=server.static_root)
        return server, staff, group, folder, env

    def _create_aged_orphan_stored_file(self, data_root: Path, payload: bytes, *, age_hours: float = 48.0):
        from django.core.files.base import ContentFile
        from django.utils import timezone

        from library.models import StoredFile

        digest = hashlib.sha256(payload).hexdigest()
        sf = StoredFile(sha256=digest, file_size=len(payload), content_type="application/octet-stream")
        sf.file.save(digest, ContentFile(payload), save=False)
        sf.save()
        if age_hours > 0:
            old_dt = timezone.now() - timedelta(hours=age_hours)
            StoredFile.objects.filter(pk=sf.pk).update(created_at=old_dt)
            blob_path = data_root / "files" / sf.file.name
            old_ts = old_dt.timestamp()
            os.utime(blob_path, (old_ts, old_ts))
        return sf, data_root / "files" / sf.file.name

    # F10-T1-1
    def test_f10_t1_gc_storage_dry_run_reports_orphans_without_deleting(self) -> None:
        from library.models import StoredFile

        server, staff, group, folder, env = self._start_isolated_corpus()
        assert server.media_root is not None and server.data_root is not None

        active_mat, active_ver = SeedFactory.create_material_with_version(
            title="F10 Active PDF",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="active.pdf",
            file_bytes=make_pdf_bytes("F10 Active"),
            preview_pdf_bytes=make_pdf_bytes("F10 Active Preview"),
        )
        orphan_sf, orphan_blob = self._create_aged_orphan_stored_file(
            server.data_root, b"orphan-stored-file-blob-f10-dryrun"
        )
        untracked_obj = server.media_root / "objects" / "aa" / ("aa" + "0" * 62)
        untracked_obj.parent.mkdir(parents=True, exist_ok=True)
        untracked_obj.write_bytes(b"untracked-object-bytes")
        orphan_preview = server.media_root / "previews" / "99999" / "1" / "orphan_preview.pdf"
        orphan_preview.parent.mkdir(parents=True, exist_ok=True)
        orphan_preview.write_bytes(make_pdf_bytes("orphan preview"))

        res = _run_manage(["gc_storage", "--dry-run", "--grace-hours", "0", "--json"], env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        stats = json.loads(res.stdout)
        self.assertTrue(stats["dry_run"])
        self.assertGreaterEqual(stats["orphan_stored_files_deleted"], 1)
        self.assertGreaterEqual(stats["orphan_objects_deleted"], 2)
        self.assertGreaterEqual(stats["orphan_previews_deleted"], 1)
        self.assertGreater(stats["reclaimed_bytes"], 0)

        self.assertTrue(StoredFile.objects.filter(pk=orphan_sf.pk).exists())
        self.assertTrue(orphan_blob.is_file())
        self.assertTrue(untracked_obj.is_file())
        self.assertTrue(orphan_preview.is_file())
        self.assertTrue((server.media_root / active_ver.stored_file.file.name).is_file())

    # F10-T1-2
    def test_f10_t1_gc_storage_cleans_expired_orphans_only(self) -> None:
        from library.models import StoredFile

        server, staff, group, folder, env = self._start_isolated_corpus()
        assert server.media_root is not None and server.data_root is not None

        _, active_ver = SeedFactory.create_material_with_version(
            title="F10 Kept Material",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="kept.pdf",
            file_bytes=make_pdf_bytes("F10 Kept"),
            preview_pdf_bytes=make_pdf_bytes("F10 Kept Preview"),
        )
        orphan_sf, orphan_blob = self._create_aged_orphan_stored_file(server.data_root, b"orphan-clean-payload")
        untracked_obj = server.media_root / "objects" / "bb" / ("bb" + "1" * 62)
        untracked_obj.parent.mkdir(parents=True, exist_ok=True)
        untracked_obj.write_bytes(b"untracked-clean-payload")
        orphan_preview = server.media_root / "previews" / "88888" / "1" / "stale_preview.pdf"
        orphan_preview.parent.mkdir(parents=True, exist_ok=True)
        orphan_preview.write_bytes(make_pdf_bytes("stale preview"))
        old_ts = time.time() - 7200
        os.utime(untracked_obj, (old_ts, old_ts))
        os.utime(orphan_preview, (old_ts, old_ts))

        res = _run_manage(["gc_storage", "--grace-hours", "0", "--json"], env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        stats = json.loads(res.stdout)
        self.assertFalse(stats["dry_run"])
        self.assertEqual(stats["orphan_stored_files_deleted"], 1)
        self.assertEqual(stats["orphan_objects_deleted"], 2)
        self.assertEqual(stats["orphan_previews_deleted"], 1)

        self.assertFalse(StoredFile.objects.filter(pk=orphan_sf.pk).exists())
        self.assertFalse(orphan_blob.exists())
        self.assertFalse(untracked_obj.exists())
        self.assertFalse(orphan_preview.exists())

        self.assertTrue(StoredFile.objects.filter(pk=active_ver.stored_file_id).exists())
        self.assertTrue((server.media_root / active_ver.stored_file.file.name).is_file())
        self.assertTrue((server.media_root / active_ver.preview_file.name).is_file())

    # F10-T1-3
    def test_f10_t1_verify_storage_passes_on_healthy_corpus(self) -> None:
        server, staff, group, folder, env = self._start_isolated_corpus()
        shared_bytes = make_pdf_bytes("F10 Shared Deduplicated PDF")
        SeedFactory.create_material_with_version(
            title="F10 Dedup One",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="dup1.pdf",
            file_bytes=shared_bytes,
            preview_pdf_bytes=make_pdf_bytes("Preview 1"),
        )
        SeedFactory.create_material_with_version(
            title="F10 Dedup Two",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="dup2.pdf",
            file_bytes=shared_bytes,
            preview_pdf_bytes=make_pdf_bytes("Preview 2"),
        )

        res = _run_manage(["verify_storage", "--json"], env=env)
        self.assertEqual(res.returncode, 0, f"verify_storage failed:\n{res.stdout}\n{res.stderr}")
        report = json.loads(res.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked_versions"], 2)
        self.assertEqual(report["active_issues"], 0)
        self.assertEqual(report["total_issues"], 0)

    # F10-T1-4
    def test_f10_t1_backup_and_restore_check_roundtrip_sqlite(self) -> None:
        server, staff, group, folder, _ = self._start_isolated_corpus()
        assert server.db_path is not None and server.data_root is not None

        SeedFactory.create_material_with_version(
            title="F10 Backup Roundtrip Material",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="backup_doc.pdf",
            file_bytes=make_pdf_bytes("Backup Roundtrip Content"),
        )

        backup_dir = Path(tempfile.mkdtemp(prefix="teaminfo-e2e-f10-bak-"))
        self.addCleanup(shutil.rmtree, backup_dir, True)

        bak_res = subprocess.run(
            [
                "bash",
                "scripts/backup.sh",
                "--mode",
                "sqlite",
                "--sqlite-path",
                str(server.db_path),
                "--data-root",
                str(server.data_root),
                "--output-dir",
                str(backup_dir),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60.0,
        )
        self.assertEqual(bak_res.returncode, 0, f"backup.sh failed:\n{bak_res.stdout}\n{bak_res.stderr}")
        archives = list(backup_dir.glob("teaminfo-backup-sqlite-*.tar.gz"))
        self.assertEqual(len(archives), 1, f"Expected 1 archive, got {archives}")
        archive_path = archives[0]
        self.assertTrue(Path(f"{archive_path}.sha256").is_file())

        chk_res = subprocess.run(
            ["bash", "scripts/restore-check.sh", "--archive", str(archive_path), "--mode", "sqlite"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60.0,
        )
        self.assertEqual(chk_res.returncode, 0, f"restore-check.sh failed:\n{chk_res.stdout}\n{chk_res.stderr}")
        self.assertIn("Restore check PASSED", chk_res.stdout)

    # F10-T1-5
    def test_f10_t1_gc_storage_post_cleanup_download_and_preview_intact(self) -> None:
        server, staff, group, folder, env = self._start_isolated_corpus()
        assert server.data_root is not None

        pdf_bytes = make_pdf_bytes("F10 Post-GC Download Integrity")
        mat, _ = SeedFactory.create_material_with_version(
            title="F10 Post-GC Material",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="post_gc.pdf",
            file_bytes=pdf_bytes,
        )
        self._create_aged_orphan_stored_file(server.data_root, b"f10-orphan-to-purge")

        gc_res = _run_manage(["gc_storage", "--grace-hours", "0", "--json"], env=env)
        self.assertEqual(gc_res.returncode, 0, gc_res.stderr)

        client = server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            dl_resp = client.get(f"/materials/{mat.pk}/download/")
            self.assertEqual(dl_resp.status_code, 200)
            self.assertEqual(dl_resp.content, pdf_bytes)

            prev_resp = client.get(f"/materials/{mat.pk}/preview/content/")
            self.assertEqual(prev_resp.status_code, 200)
            self.assertEqual(prev_resp.content, pdf_bytes)
        finally:
            client.close()

    # F10-T2-1
    def test_f10_t2_gc_storage_preserves_soft_deleted_recycle_bin_refs(self) -> None:
        from django.utils import timezone

        from library.models import StoredFile

        server, staff, group, folder, env = self._start_isolated_corpus()
        assert server.media_root is not None

        recycled_bytes = make_pdf_bytes("F10 Recycled Blob Must Stay")
        mat, ver = SeedFactory.create_material_with_version(
            title="F10 Recycled Blob Material",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="recycled.pdf",
            file_bytes=recycled_bytes,
        )
        mat.deleted_at = timezone.now()
        mat.deleted_by = staff
        mat.save(update_fields=["deleted_at", "deleted_by"])

        gc_res = _run_manage(["gc_storage", "--grace-hours", "0", "--json"], env=env)
        self.assertEqual(gc_res.returncode, 0, gc_res.stderr)
        stats = json.loads(gc_res.stdout)
        self.assertGreaterEqual(stats["referenced_kept"], 1)
        self.assertTrue(StoredFile.objects.filter(pk=ver.stored_file_id).exists())
        self.assertTrue((server.media_root / ver.stored_file.file.name).is_file())

        client = server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            rest_resp = client.post(f"/materials/{mat.pk}/restore/")
            self.assertIn(rest_resp.status_code, (200, 302))
            dl_resp = client.get(f"/materials/{mat.pk}/download/")
            self.assertEqual(dl_resp.status_code, 200)
            self.assertEqual(dl_resp.content, recycled_bytes)
        finally:
            client.close()

    # F10-T2-2
    def test_f10_t2_gc_storage_respects_grace_hours_window(self) -> None:
        from library.models import StoredFile

        server, _, _, _, env = self._start_isolated_corpus()
        assert server.data_root is not None

        fresh_sf, fresh_blob = self._create_aged_orphan_stored_file(
            server.data_root, b"fresh-upload-in-grace-window", age_hours=0.0
        )

        res = _run_manage(["gc_storage", "--grace-hours", "24", "--json"], env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        stats = json.loads(res.stdout)
        self.assertGreaterEqual(stats["skipped_grace"], 1)
        self.assertEqual(stats["orphan_stored_files_deleted"], 0)
        self.assertTrue(StoredFile.objects.filter(pk=fresh_sf.pk).exists())
        self.assertTrue(fresh_blob.is_file())

    # F10-T2-3
    def test_f10_t2_verify_storage_detects_missing_and_corrupted_blob(self) -> None:
        server, staff, group, folder, env = self._start_isolated_corpus()
        assert server.media_root is not None

        _, ver_missing = SeedFactory.create_material_with_version(
            title="F10 Missing Blob Material",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="missing.pdf",
            file_bytes=make_pdf_bytes("Missing Blob Payload"),
        )
        _, ver_corrupt = SeedFactory.create_material_with_version(
            title="F10 Corrupt Blob Material",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="corrupt.pdf",
            file_bytes=make_pdf_bytes("Corrupt Blob Payload"),
        )

        (server.media_root / ver_missing.stored_file.file.name).unlink()
        corrupt_path = server.media_root / ver_corrupt.stored_file.file.name
        raw = bytearray(corrupt_path.read_bytes())
        raw[-1] ^= 0xFF
        corrupt_path.write_bytes(bytes(raw))

        res = _run_manage(["verify_storage", "--json"], env=env)
        self.assertNotEqual(res.returncode, 0)
        report = json.loads(res.stdout)
        self.assertFalse(report["ok"])
        self.assertGreaterEqual(report["active_issues"], 2)
        issue_types = {item["issue_type"] for item in report["issues"]}
        self.assertIn("missing_file", issue_types)
        self.assertIn("sha256_mismatch", issue_types)

    # F10-T2-4
    def test_f10_t2_restore_check_detects_corrupted_archive_or_missing_blob(self) -> None:
        server, staff, group, folder, _ = self._start_isolated_corpus()
        assert server.db_path is not None and server.data_root is not None

        SeedFactory.create_material_with_version(
            title="F10 Tamper Target",
            uploaded_by=staff,
            groups=[group],
            folder=folder,
            file_name="tamper.txt",
            file_bytes=make_text_bytes("archive tamper target"),
        )

        backup_dir = Path(tempfile.mkdtemp(prefix="teaminfo-e2e-f10-tamper-"))
        self.addCleanup(shutil.rmtree, backup_dir, True)

        bak_res = subprocess.run(
            [
                "bash",
                "scripts/backup.sh",
                "--mode",
                "sqlite",
                "--sqlite-path",
                str(server.db_path),
                "--data-root",
                str(server.data_root),
                "--output-dir",
                str(backup_dir),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60.0,
        )
        self.assertEqual(bak_res.returncode, 0, bak_res.stderr)
        archive_path = next(backup_dir.glob("teaminfo-backup-sqlite-*.tar.gz"))

        # Case A: missing media payload inside re-checksummed archive (supports format=3 files/ and format=1/2 files.tar*)
        repack_dir = backup_dir / "repack"
        repack_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive_path, "r:gz") as tf:
            tf.extractall(repack_dir)
        bundle_dir = next(repack_dir.iterdir())
        legacy_tar = list(bundle_dir.glob("files.tar*"))
        if legacy_tar:
            legacy_tar[0].unlink()
        elif (bundle_dir / "files").is_dir():
            shutil.rmtree(bundle_dir / "files")
        missing_archive = backup_dir / "missing_files.tar.gz"
        with tarfile.open(missing_archive, "w:gz") as tf:
            tf.add(bundle_dir, arcname=bundle_dir.name)
        chk_missing = subprocess.run(
            ["bash", "scripts/restore-check.sh", "--archive", str(missing_archive), "--mode", "sqlite"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60.0,
        )
        self.assertNotEqual(chk_missing.returncode, 0)

        # Case B: tamper archive bytes so .sha256 check fails
        raw_archive = bytearray(archive_path.read_bytes())
        raw_archive[-10] ^= 0x55
        archive_path.write_bytes(bytes(raw_archive))
        chk_tampered = subprocess.run(
            ["bash", "scripts/restore-check.sh", "--archive", str(archive_path), "--mode", "sqlite"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60.0,
        )
        self.assertNotEqual(chk_tampered.returncode, 0)

    # F10-T2-5
    def test_f10_t2_gc_storage_concurrent_upload_safety(self) -> None:
        from library.models import MaterialVersion, StoredFile, UploadBatch, UploadBatchItem

        server, staff, _, _, env = self._start_isolated_corpus()
        assert server.media_root is not None and server.data_root is not None

        orphan_sf, orphan_blob = self._create_aged_orphan_stored_file(
            server.data_root, b"concurrent-upload-protected-blob"
        )

        # 1) Lock contention: holding .gc_storage.lock must reject concurrent gc_storage cleanly
        lock_path = server.media_root / ".gc_storage.lock"
        lock_handle = lock_path.open("a+b")
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked_res = _run_manage(["gc_storage", "--grace-hours", "0"], env=env)
            self.assertNotEqual(locked_res.returncode, 0)
            self.assertIn("无法获取文件锁", locked_res.stderr)
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            lock_handle.close()

        # 2) Active in-flight UploadBatchItem must prevent GC from deleting orphan StoredFile/blob
        batch = UploadBatch.objects.create(created_by=staff, title="In-flight Batch")
        UploadBatchItem.objects.create(
            batch=batch,
            material=None,
            original_name="inflight.bin",
            status=MaterialVersion.Status.PROCESSING,
        )
        active_res = _run_manage(["gc_storage", "--grace-hours", "0", "--json"], env=env)
        self.assertEqual(active_res.returncode, 0, active_res.stderr)
        stats = json.loads(active_res.stdout)
        self.assertGreaterEqual(stats["skipped_active_batch"], 1)
        self.assertEqual(stats["orphan_stored_files_deleted"], 0)
        self.assertTrue(StoredFile.objects.filter(pk=orphan_sf.pk).exists())
        self.assertTrue(orphan_blob.is_file())


# ---------------------------------------------------------------------------
# F11: Audit Log Center (10 tests)
# ---------------------------------------------------------------------------


class F11AuditLogCenterE2ETests(unittest.TestCase):
    """F11 (Tier 1 + Tier 2): /manage/audit/ filters, CSV safety, concealment, & no-JS."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "f11_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="晨",
            last_name="周",
        )
        cls.member = SeedFactory.create_user(
            "f11_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="磊",
            last_name="陈",
        )
        cls.manager = SeedFactory.create_user(
            "f11_manager",
            password=DEFAULT_E2E_PASSWORD,
            first_name="婷",
            last_name="赵",
        )
        cls.group = SeedFactory.create_group(
            "F11 审计中心测试组",
            members=[cls.staff, cls.member, cls.manager],
            managers=[cls.manager],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "F11 目录", created_by=cls.staff)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # F11-T1-1
    def test_f11_t1_staff_views_audit_center_and_action_coverage(self) -> None:
        from library.models import AuditLog

        actions = (
            "login.success",
            "material.download",
            "material.preview",
            "material.update",
            "material.delete",
            "material.purge",
            "group.members.update",
            "account.password.reset",
        )
        AuditLog.objects.bulk_create(
            [
                AuditLog(
                    actor=self.staff,
                    action=act,
                    object_type="AuditCoverage",
                    object_id=f"COV-{idx}",
                    details={"coverage": act},
                )
                for idx, act in enumerate(actions, start=1)
            ]
        )

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get("/manage/audit/?q=AuditCoverage")
            self.assertEqual(resp.status_code, 200)
            for act in actions:
                self.assertIn(act, resp.text, f"Missing audit action {act} in audit table")
        finally:
            client.close()

    # F11-T1-2
    def test_f11_t1_filter_by_actor_action_date_and_keyword(self) -> None:
        from django.utils import timezone

        from library.models import AuditLog

        now = timezone.now()
        today_str = timezone.localdate(now).isoformat()
        hits = [
            AuditLog(
                actor=self.member,
                action="material.preview",
                object_type="Material",
                object_id=f"F11FLT-{idx:03d}",
                details={"marker": "f11-multi-facet"},
            )
            for idx in range(1, 56)
        ]
        AuditLog.objects.bulk_create(hits)
        AuditLog.objects.create(
            actor=self.manager,
            action="material.download",
            object_type="Material",
            object_id="F11FLT-OTHER",
            details={"marker": "f11-multi-facet"},
        )

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            query = (
                f"actor={self.member.pk}&action=material.preview"
                f"&date_from={today_str}&date_to={today_str}&q=f11-multi-facet"
            )
            resp = client.get(f"/manage/audit/?{query}")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("F11FLT-055", resp.text)
            self.assertNotIn("F11FLT-OTHER", resp.text)
            self.assertIn(f"actor={self.member.pk}", resp.text)
            self.assertIn("action=material.preview", resp.text)
            self.assertIn("page=2", resp.text)
        finally:
            client.close()

    # F11-T1-3
    def test_f11_t1_csv_export_matches_filtered_results(self) -> None:
        from library.models import AuditLog

        AuditLog.objects.create(
            actor=self.member,
            action="material.download",
            object_type="Material",
            object_id="F11CSV-KEEP",
            details={"token": "f11-csv-scope"},
        )
        AuditLog.objects.create(
            actor=self.member,
            action="material.upload",
            object_type="Material",
            object_id="F11CSV-SKIP",
            details={"token": "f11-csv-scope"},
        )

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get("/manage/audit/?action=material.download&q=f11-csv-scope&export=csv")
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.content.startswith(b"\xef\xbb\xbf"))
            text = resp.content.decode("utf-8-sig")
            rows = list(csv.reader(io.StringIO(text)))
            self.assertEqual(
                rows[0], ["时间", "操作人", "动作分类", "动作标识", "动作说明", "对象类型", "对象 ID", "详情"]
            )
            joined = "\n".join(",".join(r) for r in rows[1:])
            self.assertIn("F11CSV-KEEP", joined)
            self.assertNotIn("F11CSV-SKIP", joined)
            self.assertTrue(AuditLog.objects.filter(action="audit.export", actor=self.staff).exists())
        finally:
            client.close()

    # F11-T1-4
    def test_f11_t1_audit_center_pagination_and_empty_state(self) -> None:
        from library.models import AuditLog

        AuditLog.objects.bulk_create(
            [
                AuditLog(
                    actor=self.staff,
                    action="material.preview",
                    object_type="AuditPag",
                    object_id=f"F11PG-{idx:03d}",
                )
                for idx in range(1, 59)
            ]
        )

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            p1 = client.get("/manage/audit/?q=F11PG-&page=1")
            p2 = client.get("/manage/audit/?q=F11PG-&page=2")
            self.assertEqual(p1.status_code, 200)
            self.assertEqual(p2.status_code, 200)
            self.assertEqual(len(set(re.findall(r"F11PG-\d{3}", p1.text))), 50)
            self.assertEqual(len(set(re.findall(r"F11PG-\d{3}", p2.text))), 8)

            empty_resp = client.get("/manage/audit/?q=f11_definitely_missing_token_999")
            self.assertEqual(empty_resp.status_code, 200)
            self.assertIn("未找到符合条件的审计记录", empty_resp.text)
        finally:
            client.close()

    # F11-T1-5
    def test_f11_t1_audit_center_no_js_filter_and_export(self) -> None:
        from library.models import AuditLog

        AuditLog.objects.create(
            actor=self.member,
            action="material.download",
            object_type="Material",
            object_id="F11NOJS-HIT",
            details={"note": "f11-nojs-only"},
        )
        AuditLog.objects.create(
            actor=self.member,
            action="material.upload",
            object_type="Material",
            object_id="F11NOJS-MISS",
            details={"note": "f11-nojs-other"},
        )

        scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "domcontentloaded" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/manage/audit/`, { waitUntil: "domcontentloaded" });
await page.selectOption("#audit-action", "material.download");
await page.fill("#audit-q", "f11-nojs-only");
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('.audit-filter-actions button[type="submit"]'),
]);

const html = await page.content();
if (!html.includes("F11NOJS-HIT") || html.includes("F11NOJS-MISS")) {
  throw new Error("No-JS audit filter failed to match expected subset");
}
const exportHref = await page.getAttribute('a[href*="export=csv"]', "href");
if (!exportHref || !exportHref.includes("export=csv")) {
  throw new Error(`Missing CSV export link: ${exportHref}`);
}
const csvResp = await ctx.request.get(`${payload.baseUrl}/manage/audit/${exportHref}`);
const csvText = await csvResp.text();
if (csvResp.status() !== 200 || !csvText.includes("F11NOJS-HIT") || csvText.includes("F11NOJS-MISS")) {
  throw new Error(`No-JS CSV export mismatch: status=${csvResp.status()}`);
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )

    # F11-T2-1
    def test_f11_t2_non_staff_and_anonymous_concealment(self) -> None:
        anon = self.server.make_client()
        try:
            for path in ("/manage/audit/", "/manage/audit/?export=csv"):
                resp = anon.get(path, allow_redirects=False)
                self.assertEqual(resp.status_code, 302)
                self.assertIn("/login/", resp.headers.get("Location", ""))
        finally:
            anon.close()

        for user in (self.member, self.manager):
            client = self.server.make_client()
            try:
                client.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
                for path in ("/manage/audit/", "/manage/audit/?export=csv"):
                    resp = client.get(path)
                    self.assertEqual(resp.status_code, 404, f"Expected 404 for {user.username} on {path}")
            finally:
                client.close()

    # F11-T2-2
    def test_f11_t2_csv_formula_injection_neutralized(self) -> None:
        from library.models import AuditLog

        payloads = ["=CMD()", "+1+1", "-2+3", "@SUM(A1)", "\tcmd", "\rcmd"]
        for idx, p in enumerate(payloads):
            AuditLog.objects.create(
                actor=self.staff,
                action="material.update",
                object_type="FormulaProbe",
                object_id=p,
                details={"idx": idx, "marker": "f11-formula-tag"},
            )

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get("/manage/audit/?q=f11-formula-tag&export=csv")
            self.assertEqual(resp.status_code, 200)
            rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
            obj_ids = [row[6] for row in rows[1:] if len(row) >= 7]
            self.assertEqual(len(obj_ids), len(payloads))
            for p in payloads:
                self.assertIn("'" + p, obj_ids, f"Missing formula-neutralized cell for {p!r} in {obj_ids}")
        finally:
            client.close()

    # F11-T2-3
    def test_f11_t2_no_sensitive_secrets_in_audit_ui_or_csv(self) -> None:
        from django.conf import settings

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            # Trigger user creation + password reset audit events
            client.post(
                "/manage/users/",
                data={"username": "f11_secret_probe", "archive_groups": [str(self.group.pk)]},
                allow_redirects=True,
            )
            html_resp = client.get("/manage/audit/")
            self.assertEqual(html_resp.status_code, 200)
            csv_resp = client.get("/manage/audit/?export=csv")
            self.assertEqual(csv_resp.status_code, 200)
            csv_text = csv_resp.content.decode("utf-8-sig")

            for secret_val in (DEFAULT_E2E_PASSWORD, settings.SECRET_KEY):
                self.assertNotIn(secret_val, html_resp.text)
                self.assertNotIn(secret_val, csv_text)
            for cookie_val in client.session.cookies.values():
                if len(cookie_val) >= 12:
                    self.assertNotIn(cookie_val, html_resp.text)
                    self.assertNotIn(cookie_val, csv_text)
        finally:
            client.close()

    # F11-T2-4
    def test_f11_t2_invalid_query_params_graceful(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for qs in (
                "actor=nonexistent_actor_999",
                "actor=999999999999999999",
                "action=not_a_real_action",
                "date_from=invalid-date&date_to=2026-02-31",
                "page=-99",
                "page=abc",
                "page=99999999999999999999",
            ):
                resp = client.get(f"/manage/audit/?{qs}")
                self.assertEqual(resp.status_code, 200, f"Unexpected status for {qs}")
        finally:
            client.close()

    # F11-T2-5
    def test_f11_t2_no_store_cache_headers_on_audit_center(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            html_resp = client.get("/manage/audit/")
            self.assertEqual(html_resp.status_code, 200)
            self.assertIn("no-store", html_resp.headers.get("Cache-Control", "").lower())

            csv_resp = client.get("/manage/audit/?export=csv")
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn("no-store", csv_resp.headers.get("Cache-Control", "").lower())
            self.assertEqual(csv_resp.headers.get("X-Content-Type-Options"), "nosniff")
        finally:
            client.close()


# ---------------------------------------------------------------------------
# F12: System Observability (10 tests)
# ---------------------------------------------------------------------------


class F12SystemObservabilityE2ETests(unittest.TestCase):
    """F12 (Tier 1 + Tier 2): /system/ Meilisearch drift/reindex, storage share, & guards."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True, meili_enabled=False, dev_sync_processing=True).start()
        cls.addClassCleanup(cls.server.stop)
        assert cls.server.db_path is not None and cls.server.temp_dir is not None
        cls._clean_db_path = cls.server.temp_dir / "clean_template.sqlite3"
        copy_sqlite_db(cls.server.db_path, cls._clean_db_path)
        cls.meili_httpd, cls.meili_state, cls.meili_url = _start_obs_mock_meili()
        cls.addClassCleanup(cls.meili_httpd.server_close)
        cls.addClassCleanup(cls.meili_httpd.shutdown)

    def setUp(self) -> None:
        super().setUp()
        from library.services import search as search_service

        _reset_isolated_server_state(self.server, self._clean_db_path)
        self.meili_state.reset()
        search_service._ENSURED_INDEX_KEYS.clear()

    # F12-T1-1
    def test_f12_t1_system_page_shows_meili_health_and_drift_stats(self) -> None:
        # 1) Disabled mode
        staff = SeedFactory.create_user(
            "f12_off_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get("/system/")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("未启用（使用数据库检索）", resp.text)
            self.assertIn("索引同步已关闭", resp.text)
        finally:
            client.close()

        # 2) Mocked healthy Meilisearch mode: drift -> reindex -> synced
        with override_settings(MEILI_ENABLED=True, MEILI_URL=self.meili_url, DEV_SYNC_FILE_PROCESSING=True):
            meili_staff = SeedFactory.create_user(
                "f12_meili_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
            )
            group = SeedFactory.create_group(
                "F12 索引健康组",
                members=[meili_staff],
                managers=[meili_staff],
                with_default_folder=True,
                created_by=meili_staff,
            )
            SeedFactory.create_material_with_version(
                title="F12 Doc 1", uploaded_by=meili_staff, groups=[group], file_name="d1.txt", file_bytes=b"d1"
            )
            SeedFactory.create_material_with_version(
                title="F12 Doc 2", uploaded_by=meili_staff, groups=[group], file_name="d2.txt", file_bytes=b"d2"
            )
            client = self.server.make_client()
            try:
                client.login("f12_meili_staff", DEFAULT_E2E_PASSWORD, expect_success=True)
                drift_resp = client.get("/system/")
                self.assertEqual(drift_resp.status_code, 200)
                self.assertIn("运行正常", drift_resp.text)
                self.assertIn("偏差 2 条", drift_resp.text)

                post_resp = client.post("/system/reindex/", allow_redirects=True)
                self.assertEqual(post_resp.status_code, 200)
                self.assertIn("已同步", post_resp.text)
                self.assertEqual(self.meili_state.stats(), (2, 2))
            finally:
                client.close()

    # F12-T1-2
    def test_f12_t1_system_page_shows_group_storage_share_and_orphan_estimate(self) -> None:
        from django.core.files.base import ContentFile

        from library.models import StoredFile

        assert self.server.media_root is not None
        staff = SeedFactory.create_user(
            "f12_store_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        group_a = SeedFactory.create_group(
            "F12 存储甲组", members=[staff], managers=[staff], with_default_folder=True, created_by=staff
        )
        group_b = SeedFactory.create_group(
            "F12 存储乙组", members=[staff], managers=[staff], with_default_folder=True, created_by=staff
        )
        SeedFactory.create_material_with_version(
            title="Group A Payload",
            uploaded_by=staff,
            groups=[group_a],
            file_name="a.bin",
            file_bytes=b"A" * 2048,
        )
        SeedFactory.create_material_with_version(
            title="Group B Payload",
            uploaded_by=staff,
            groups=[group_b],
            file_name="b.bin",
            file_bytes=b"B" * 1024,
        )
        orphan_bytes = b"O" * 512
        orphan_sha = hashlib.sha256(orphan_bytes).hexdigest()
        sf = StoredFile(sha256=orphan_sha, file_size=len(orphan_bytes), content_type="application/octet-stream")
        sf.file.save(orphan_sha, ContentFile(orphan_bytes), save=False)
        sf.save()
        orphan_prev = self.server.media_root / "previews" / "777" / "1" / "orph.pdf"
        orphan_prev.parent.mkdir(parents=True, exist_ok=True)
        orphan_prev.write_bytes(b"P" * 256)

        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get("/system/")
            self.assertEqual(resp.status_code, 200)
            self.assertIn('id="group-storage-table"', resp.text)
            self.assertIn("F12 存储甲组", resp.text)
            self.assertIn("F12 存储乙组", resp.text)
            self.assertIn("可清理冗余空间", resp.text)
            self.assertIn("失效文件记录", resp.text)
            self.assertIn("冗余预览文件", resp.text)
        finally:
            client.close()

    # F12-T1-3
    def test_f12_t1_staff_triggers_reindex_sync_post(self) -> None:
        with override_settings(MEILI_ENABLED=True, MEILI_URL=self.meili_url, DEV_SYNC_FILE_PROCESSING=True):
            staff = SeedFactory.create_user(
                "f12_reidx_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
            )
            group = SeedFactory.create_group(
                "F12 重建测试组", members=[staff], managers=[staff], with_default_folder=True, created_by=staff
            )
            SeedFactory.create_material_with_version(
                title="F12 Reindex Mat", uploaded_by=staff, groups=[group], file_name="r.txt", file_bytes=b"reindex"
            )
            client = self.server.make_client()
            try:
                client.login("f12_reidx_staff", DEFAULT_E2E_PASSWORD, expect_success=True)
                resp = client.post("/system/reindex/", allow_redirects=True)
                self.assertEqual(resp.status_code, 200)
                self.assertIn("已同步重建全文检索索引，共同步 1 条有效资料", resp.text)
                self.assertGreaterEqual(self.meili_state.reindex_calls, 1)

                audit_resp = client.get("/manage/audit/?action=system.search.reindex")
                self.assertEqual(audit_resp.status_code, 200)
                self.assertIn("system.search.reindex", audit_resp.text)
            finally:
                client.close()

    # F12-T1-4
    def test_f12_t1_system_diagnostics_exclude_soft_deleted_from_active_counts(self) -> None:
        from django.utils import timezone

        with override_settings(MEILI_ENABLED=True, MEILI_URL=self.meili_url, DEV_SYNC_FILE_PROCESSING=True):
            staff = SeedFactory.create_user(
                "f12_excl_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
            )
            group = SeedFactory.create_group(
                "F12 排除软删除组", members=[staff], managers=[staff], with_default_folder=True, created_by=staff
            )
            active_folder = SeedFactory.create_folder(group, "Active Folder", created_by=staff)
            deleted_folder = SeedFactory.create_folder(group, "Deleted Folder", created_by=staff)
            SeedFactory.create_material_with_version(
                title="Active 1",
                uploaded_by=staff,
                groups=[group],
                folder=active_folder,
                file_name="a1.txt",
                file_bytes=b"a1",
            )
            SeedFactory.create_material_with_version(
                title="Active 2",
                uploaded_by=staff,
                groups=[group],
                folder=active_folder,
                file_name="a2.txt",
                file_bytes=b"a2",
            )
            del_mat, _ = SeedFactory.create_material_with_version(
                title="Deleted Mat",
                uploaded_by=staff,
                groups=[group],
                folder=active_folder,
                file_name="d1.txt",
                file_bytes=b"d1",
            )
            del_mat.deleted_at = timezone.now()
            del_mat.deleted_by = staff
            del_mat.save(update_fields=["deleted_at", "deleted_by"])
            SeedFactory.create_material_with_version(
                title="In Deleted Folder",
                uploaded_by=staff,
                groups=[group],
                folder=deleted_folder,
                file_name="df.txt",
                file_bytes=b"df",
            )
            deleted_folder.deleted_at = timezone.now()
            deleted_folder.save(update_fields=["deleted_at"])

            client = self.server.make_client()
            try:
                client.login("f12_excl_staff", DEFAULT_E2E_PASSWORD, expect_success=True)
                resp = client.get("/system/")
                self.assertEqual(resp.status_code, 200)
                self.assertRegex(resp.text, r"活跃可检索资料\s*<strong[^>]*>2</strong>")
                self.assertIn("偏差 2 条", resp.text)
            finally:
                client.close()

    # F12-T1-5
    def test_f12_t1_system_no_js_reindex_and_recover_stale_forms(self) -> None:
        from django.utils import timezone

        from library.models import MaterialVersion

        with override_settings(MEILI_ENABLED=True, MEILI_URL=self.meili_url, DEV_SYNC_FILE_PROCESSING=True):
            staff = SeedFactory.create_user(
                "f12_nojs_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
            )
            group = SeedFactory.create_group(
                "F12 无JS运维组", members=[staff], managers=[staff], with_default_folder=True, created_by=staff
            )
            _, ver = SeedFactory.create_material_with_version(
                title="F12 Stale Processing Item",
                uploaded_by=staff,
                groups=[group],
                file_name="stale.txt",
                file_bytes=b"stale",
                status=MaterialVersion.Status.PROCESSING,
            )
            MaterialVersion.objects.filter(pk=ver.pk).update(updated_at=timezone.now() - timedelta(minutes=30))

            scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "domcontentloaded" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/system/`, { waitUntil: "domcontentloaded" });
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('form[action$="/system/recover-stale/"] button[type="submit"]'),
]);
const afterRecover = await page.content();
if (!afterRecover.includes("已自动重置 1 个超时任务")) {
  throw new Error("Expected recover-stale banner in no-JS mode");
}

await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('form[action$="/system/reindex/"] button[type="submit"]'),
]);
const afterReindex = await page.content();
if (!afterReindex.includes("已同步重建全文检索索引")) {
  throw new Error("Expected reindex banner in no-JS mode");
}
await ctx.close();
return { ok: true };
"""
            run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": self.server.base_url,
                    "username": "f12_nojs_staff",
                    "password": DEFAULT_E2E_PASSWORD,
                },
            )
            self.assertEqual(self.meili_state.stats(), (1, 1))

    # F12-T2-1
    def test_f12_t2_non_staff_returns_404_on_system_and_reindex(self) -> None:
        member = SeedFactory.create_user("f12_nonstaff", password=DEFAULT_E2E_PASSWORD)
        client = self.server.make_client()
        try:
            client.login(member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(client.get("/system/").status_code, 404)
            self.assertEqual(client.post("/system/reindex/").status_code, 404)
            self.assertEqual(client.post("/system/recover-stale/").status_code, 404)
        finally:
            client.close()

    # F12-T2-2
    def test_f12_t2_get_method_rejected_on_system_reindex(self) -> None:
        staff = SeedFactory.create_user(
            "f12_405_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(client.get("/system/reindex/").status_code, 405)
            self.assertEqual(client.get("/system/recover-stale/").status_code, 405)
        finally:
            client.close()

    # F12-T2-3
    def test_f12_t2_reindex_without_csrf_rejected(self) -> None:
        staff = SeedFactory.create_user(
            "f12_csrf_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.post("/system/reindex/", omit_csrf=True)
            self.assertEqual(resp.status_code, 403)
        finally:
            client.close()

    # F12-T2-4
    def test_f12_t2_reindex_when_meilisearch_disabled_or_unreachable(self) -> None:
        staff = SeedFactory.create_user(
            "f12_disabled_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.post("/system/reindex/", allow_redirects=True)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("全文搜索引擎当前已关闭", resp.text)
        finally:
            client.close()

        with override_settings(MEILI_ENABLED=True, MEILI_URL="http://127.0.0.1:1", DEV_SYNC_FILE_PROCESSING=True):
            SeedFactory.create_user("f12_down_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True)
            client = self.server.make_client()
            try:
                client.login("f12_down_staff", DEFAULT_E2E_PASSWORD, expect_success=True)
                status_resp = client.get("/system/")
                self.assertEqual(status_resp.status_code, 200)
                self.assertIn("连接异常（已切换至数据库检索）", status_resp.text)

                reindex_resp = client.post("/system/reindex/", allow_redirects=True)
                self.assertEqual(reindex_resp.status_code, 200)
                self.assertIn("同步重建全文索引失败，请检查 Meilisearch 服务状态。", reindex_resp.text)
                self.assertNotIn("ConnectionError", reindex_resp.text)
                self.assertNotIn("Traceback", reindex_resp.text)
            finally:
                client.close()

    # F12-T2-5
    def test_f12_t2_zero_groups_or_zero_orphans_system_page_renders(self) -> None:
        staff = SeedFactory.create_user(
            "f12_empty_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get("/system/")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("暂无项目组存储统计", resp.text)
            self.assertIn("0", resp.text)
        finally:
            client.close()


# ---------------------------------------------------------------------------
# F13: Large Table Pagination & Scale (10 tests)
# ---------------------------------------------------------------------------


class F13LargeTablePaginationAndScaleE2ETests(unittest.TestCase):
    """F13 (Tier 1 + Tier 2): /recycle-bin/ & /manage/* pagination, scoping, & 5,200+ scale."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.addClassCleanup(cls.server.stop)
        assert cls.server.db_path is not None and cls.server.temp_dir is not None
        cls._clean_db_path = cls.server.temp_dir / "clean_template.sqlite3"
        copy_sqlite_db(cls.server.db_path, cls._clean_db_path)

    def setUp(self) -> None:
        super().setUp()
        _reset_isolated_server_state(self.server, self._clean_db_path)

    def _seed_deleted_materials(self, *, count: int, user, group, folder, prefix: str = "F13DEL"):
        from django.utils import timezone

        from library.models import Material

        now = timezone.now()
        objs = [
            Material(
                title=f"{prefix}-{idx:04d} Soft Deleted Item",
                uploaded_by=user,
                folder=folder,
                deleted_at=now - timedelta(seconds=idx),
                deleted_by=user,
            )
            for idx in range(1, count + 1)
        ]
        created = Material.objects.bulk_create(objs, batch_size=500)
        through = Material.groups.through
        through.objects.bulk_create(
            [through(material_id=mat.pk, archivegroup_id=group.pk) for mat in created],
            batch_size=500,
        )
        return created

    # F13-T1-1
    def test_f13_t1_recycle_bin_server_pagination_and_select_all(self) -> None:
        staff = SeedFactory.create_user("f13_rb_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True)
        group = SeedFactory.create_group(
            "F13 回收站分组", members=[staff], managers=[staff], with_default_folder=True, created_by=staff
        )
        folder = SeedFactory.create_folder(group, "F13 回收站目录", created_by=staff)
        self._seed_deleted_materials(count=225, user=staff, group=group, folder=folder, prefix="F13RB")

        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            p1 = client.get("/recycle-bin/?type=materials&page=1")
            self.assertEqual(p1.status_code, 200)
            self.assertIn("第 1 / 5 页", p1.text)
            self.assertEqual(len(re.findall(r'name="materials"', p1.text)), 50)

            # Search finds an item that lives on page 5 when unfiltered
            q_resp = client.get("/recycle-bin/?type=materials&q=F13RB-0225")
            self.assertEqual(q_resp.status_code, 200)
            self.assertIn("F13RB-0225", q_resp.text)
        finally:
            client.close()

        # Playwright [data-select-page] selects strictly the 50 items on current page and restores them
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/recycle-bin/?type=materials`, { waitUntil: "networkidle" });
await page.check("[data-select-page]");
const counts = await page.evaluate(() => ({
  checked: document.querySelectorAll('input[name="materials"]:checked').length,
  totalRendered: document.querySelectorAll('input[name="materials"]').length,
  barText: document.querySelector("[data-selection-count]")?.textContent || "",
}));
if (counts.totalRendered !== 50 || counts.checked !== 50 || !counts.barText.includes("50")) {
  throw new Error(`Expected 50 selected on page 1, got ${JSON.stringify(counts)}`);
}

await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('#recycle-materials-form button[value="restore_materials"]'),
]);
const afterText = await page.textContent("body");
if (!afterText.includes("已批量恢复 50 份资料") || !afterText.includes("175")) {
  throw new Error("Expected 50 restored and 175 remaining in recycle bin");
}
await ctx.close();
return counts;
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )

    # F13-T1-2
    def test_f13_t1_manage_users_server_search_and_pagination(self) -> None:
        from django.contrib.auth import get_user_model
        from django.contrib.auth.hashers import make_password

        staff = SeedFactory.create_user("a_f13_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True)
        user_model = get_user_model()
        pw_hash = make_password(DEFAULT_E2E_PASSWORD)
        user_model.objects.bulk_create(
            [user_model(username=f"m_f13_user_{idx:03d}", password=pw_hash) for idx in range(1, 66)],
            batch_size=200,
        )

        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            p1 = client.get("/manage/users/")
            self.assertEqual(p1.status_code, 200)
            self.assertIn("第 1 / 2 页", p1.text)
            self.assertNotIn("m_f13_user_065", p1.text)

            search_hit = client.get("/manage/users/?q=m_f13_user_065")
            self.assertEqual(search_hit.status_code, 200)
            self.assertIn("m_f13_user_065", search_hit.text)

            search_multi = client.get("/manage/users/?q=m_f13_user_")
            self.assertEqual(search_multi.status_code, 200)
            self.assertIn("q=m_f13_user_&amp;page=2", search_multi.text)
        finally:
            client.close()

    # F13-T1-3
    def test_f13_t1_manage_groups_and_collections_server_search_pagination(self) -> None:
        from library.models import ArchiveGroup, MaterialCollection

        staff = SeedFactory.create_user("f13_gc_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True)
        groups = ArchiveGroup.objects.bulk_create(
            [ArchiveGroup(name=f"F13Grp-{idx:03d}") for idx in range(1, 66)],
            batch_size=200,
        )
        cols = MaterialCollection.objects.bulk_create(
            [MaterialCollection(name=f"F13Col-{idx:03d}", created_by=staff) for idx in range(1, 66)],
            batch_size=200,
        )
        through = MaterialCollection.groups.through
        through.objects.bulk_create(
            [through(materialcollection_id=col.pk, archivegroup_id=groups[0].pk) for col in cols],
            batch_size=200,
        )

        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            grp_p1 = client.get("/manage/groups/")
            self.assertEqual(grp_p1.status_code, 200)
            self.assertIn("第 1 / 2 页", grp_p1.text)
            self.assertNotIn("F13Grp-065", grp_p1.text)

            grp_q = client.get("/manage/groups/?q=F13Grp-065")
            self.assertEqual(grp_q.status_code, 200)
            self.assertIn("F13Grp-065", grp_q.text)

            grp_multi = client.get("/manage/groups/?q=F13Grp-")
            self.assertIn("q=F13Grp-&amp;page=2", grp_multi.text)

            col_p1 = client.get("/manage/collections/")
            self.assertEqual(col_p1.status_code, 200)
            self.assertIn("第 1 / 2 页", col_p1.text)
            self.assertNotIn("F13Col-065", col_p1.text)

            col_q = client.get("/manage/collections/?q=F13Col-065")
            self.assertEqual(col_q.status_code, 200)
            self.assertIn("F13Col-065", col_q.text)
        finally:
            client.close()

    # F13-T1-4
    def test_f13_t1_manage_categories_and_journals_server_search_pagination(self) -> None:
        from library.models import Journal, MaterialCategory

        staff = SeedFactory.create_user("f13_cj_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True)
        MaterialCategory.objects.bulk_create(
            [MaterialCategory(name=f"F13Cat-{idx:03d}") for idx in range(1, 66)],
            batch_size=200,
        )
        Journal.objects.bulk_create(
            [
                Journal(
                    name=f"F13Journal-{idx:03d}",
                    normalized_name=f"f13journal-{idx:03d}",
                    abbreviation=f"F13J{idx:03d}",
                )
                for idx in range(1, 66)
            ],
            batch_size=200,
        )

        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            cat_p1 = client.get("/manage/categories/")
            self.assertEqual(cat_p1.status_code, 200)
            self.assertIn("第 1 / 2 页", cat_p1.text)
            self.assertNotIn("F13Cat-065", cat_p1.text)

            cat_q = client.get("/manage/categories/?q=F13Cat-065")
            self.assertEqual(cat_q.status_code, 200)
            self.assertIn("F13Cat-065", cat_q.text)

            j_p1 = client.get("/manage/journals/")
            self.assertEqual(j_p1.status_code, 200)
            self.assertIn("第 1 / 2 页", j_p1.text)
            self.assertNotIn("F13Journal-065", j_p1.text)

            j_q = client.get("/manage/journals/?q=F13Journal-065")
            self.assertEqual(j_q.status_code, 200)
            self.assertIn("F13Journal-065", j_q.text)
        finally:
            client.close()

    # F13-T1-5
    def test_f13_t1_large_table_no_js_pagination_and_search(self) -> None:
        from django.contrib.auth import get_user_model
        from django.contrib.auth.hashers import make_password

        staff = SeedFactory.create_user(
            "f13_nojs_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        group = SeedFactory.create_group(
            "F13 NoJS 分组", members=[staff], managers=[staff], with_default_folder=True, created_by=staff
        )
        folder = SeedFactory.create_folder(group, "F13 NoJS 目录", created_by=staff)
        self._seed_deleted_materials(count=62, user=staff, group=group, folder=folder, prefix="F13NJ")
        user_model = get_user_model()
        pw_hash = make_password(DEFAULT_E2E_PASSWORD)
        user_model.objects.bulk_create(
            [user_model(username=f"f13nj_user_{idx:03d}", password=pw_hash) for idx in range(1, 62)],
            batch_size=200,
        )

        scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "domcontentloaded" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/recycle-bin/?type=materials`, { waitUntil: "domcontentloaded" });
await page.fill("#recycle-search", "F13NJ-");
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('.recycle-search-form button[type="submit"]'),
]);
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('nav.pagination a:has-text("下一页")'),
]);
const rbHtml = await page.content();
if (!rbHtml.includes("第 2 / 2 页")) {
  throw new Error("No-JS recycle-bin pagination failed");
}

await page.goto(`${payload.baseUrl}/manage/users/`, { waitUntil: "domcontentloaded" });
await page.fill("#filter-users", "f13nj_user_");
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('.table-filter-box button[type="submit"]'),
]);
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('nav.pagination a:has-text("下一页")'),
]);
const usrHtml = await page.content();
if (!usrHtml.includes("第 2 / 2 页") || !usrHtml.includes("f13nj_user_061")) {
  throw new Error("No-JS manage/users pagination failed");
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )

    # F13-T2-1
    def test_f13_t2_recycle_bin_batch_over_200_limit_no_silent_truncation(self) -> None:
        from library.models import Material

        staff = SeedFactory.create_user(
            "f13_200_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        group = SeedFactory.create_group(
            "F13 200上限组", members=[staff], managers=[staff], with_default_folder=True, created_by=staff
        )
        folder = SeedFactory.create_folder(group, "F13 200上限目录", created_by=staff)
        created = self._seed_deleted_materials(count=210, user=staff, group=group, folder=folder, prefix="F13LIM")
        over_ids = [str(mat.pk) for mat in created[:205]]

        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            rest_resp = client.post(
                "/recycle-bin/batch/",
                data={"operation": "restore_materials", "materials": over_ids},
                allow_redirects=True,
            )
            self.assertEqual(rest_resp.status_code, 200)
            self.assertIn("请选择 1–200 份待恢复资料", rest_resp.text)
            self.assertEqual(Material.objects.filter(deleted_at__isnull=False).count(), 210)

            purge_resp = client.post(
                "/recycle-bin/batch/",
                data={"operation": "purge_materials", "confirmed": "yes", "materials": over_ids},
                allow_redirects=True,
            )
            self.assertEqual(purge_resp.status_code, 200)
            self.assertIn("请选择 1–200 份待清理资料", purge_resp.text)
            self.assertEqual(Material.objects.filter(deleted_at__isnull=False).count(), 210)
        finally:
            client.close()

    # F13-T2-2
    def test_f13_t2_out_of_range_and_non_numeric_page_params(self) -> None:
        staff = SeedFactory.create_user(
            "f13_oob_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            routes = (
                "/recycle-bin/",
                "/manage/users/",
                "/manage/groups/",
                "/manage/collections/",
                "/manage/categories/",
                "/manage/journals/",
            )
            for route in routes:
                for page_val in ("0", "-5", "9999", "abc"):
                    resp = client.get(route, params={"page": page_val})
                    self.assertEqual(resp.status_code, 200, f"{route}?page={page_val} failed")
        finally:
            client.close()

    # F13-T2-3
    def test_f13_t2_collection_manager_scoped_pagination(self) -> None:
        from library.models import MaterialCollection

        staff = SeedFactory.create_user(
            "f13_mgr_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        col_mgr = SeedFactory.create_user("f13_col_mgr", password=DEFAULT_E2E_PASSWORD)
        group_a = SeedFactory.create_group("F13 Mgr Group A", members=[col_mgr], managers=[col_mgr])
        group_b = SeedFactory.create_group("F13 Mgr Group B", members=[staff], managers=[staff])

        cols_a = MaterialCollection.objects.bulk_create(
            [MaterialCollection(name=f"MgrACol-{idx:03d}", created_by=staff) for idx in range(1, 58)],
            batch_size=100,
        )
        cols_b = MaterialCollection.objects.bulk_create(
            [MaterialCollection(name=f"SecretBCol-{idx:03d}", created_by=staff) for idx in range(1, 8)],
            batch_size=100,
        )
        through = MaterialCollection.groups.through
        through.objects.bulk_create(
            [through(materialcollection_id=c.pk, archivegroup_id=group_a.pk) for c in cols_a]
            + [through(materialcollection_id=c.pk, archivegroup_id=group_b.pk) for c in cols_b],
            batch_size=100,
        )

        client = self.server.make_client()
        try:
            client.login(col_mgr.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            p1 = client.get("/manage/collections/")
            p2 = client.get("/manage/collections/?page=2")
            self.assertEqual(p1.status_code, 200)
            self.assertEqual(p2.status_code, 200)
            self.assertIn("第 1 / 2 页", p1.text)
            self.assertIn("MgrACol-057", p2.text)
            self.assertNotIn("SecretBCol-", p1.text)
            self.assertNotIn("SecretBCol-", p2.text)

            for restricted in ("/manage/users/", "/manage/groups/", "/manage/categories/", "/manage/journals/"):
                self.assertEqual(client.get(restricted).status_code, 404)
        finally:
            client.close()

    # F13-T2-4
    def test_f13_t2_empty_search_result_with_pagination_reset(self) -> None:
        staff = SeedFactory.create_user(
            "f13_empty_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        client = self.server.make_client()
        try:
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for route in (
                "/recycle-bin/",
                "/manage/users/",
                "/manage/groups/",
                "/manage/collections/",
                "/manage/categories/",
                "/manage/journals/",
            ):
                resp = client.get(route, params={"q": "nope_unmatched_f13_xyz", "page": "3"})
                self.assertEqual(resp.status_code, 200, f"Empty search failed on {route}")
                self.assertNotIn('aria-label="列表分页"', resp.text)
        finally:
            client.close()

    # F13-T2-5
    def test_f13_t2_5200_scale_or_high_row_count_response_and_sql_budget(self) -> None:
        from django.db import connection
        from django.test import Client as DjangoTestClient
        from django.test.utils import CaptureQueriesContext
        from django.utils import timezone

        from library.models import Journal, Material

        staff = SeedFactory.create_user(
            "f13_scale_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True
        )
        group = SeedFactory.create_group(
            "F13 5200 压测组", members=[staff], managers=[staff], with_default_folder=True, created_by=staff
        )
        folder = SeedFactory.create_folder(group, "F13 5200 目录", created_by=staff)
        now = timezone.now()

        active_objs = [
            Material(
                title=f"ScaleActive-{idx:05d}",
                uploaded_by=staff,
                folder=folder,
            )
            for idx in range(1, 5001)
        ]
        deleted_objs = [
            Material(
                title=f"ScaleDeleted-{idx:04d}",
                uploaded_by=staff,
                folder=folder,
                deleted_at=now - timedelta(seconds=idx),
                deleted_by=staff,
            )
            for idx in range(1, 251)
        ]
        created_all = Material.objects.bulk_create([*active_objs, *deleted_objs], batch_size=500)
        through = Material.groups.through
        through.objects.bulk_create(
            [through(material_id=mat.pk, archivegroup_id=group.pk) for mat in created_all],
            batch_size=500,
        )
        Journal.objects.bulk_create(
            [
                Journal(name=f"ScaleJournal-{idx:04d}", normalized_name=f"scalejournal-{idx:04d}")
                for idx in range(1, 161)
            ],
            batch_size=200,
        )

        # 1) HTTP wall-clock & bounded DOM row counts over LiveE2EServer
        http_client = self.server.make_client()
        try:
            http_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for path, max_cards in (("/", 20), ("/recycle-bin/", 50), ("/manage/journals/", 50)):
                t0 = time.monotonic()
                resp = http_client.get(path)
                elapsed = time.monotonic() - t0
                self.assertEqual(resp.status_code, 200, f"Scale GET {path} failed")
                self.assertLess(elapsed, 3.0, f"Scale GET {path} took {elapsed:.2f}s")
                if path == "/":
                    self.assertLessEqual(len(re.findall(r'class="material-card"', resp.text)), max_cards)
                elif path == "/recycle-bin/":
                    self.assertEqual(len(re.findall(r'name="materials"', resp.text)), max_cards)
                else:
                    self.assertEqual(len(re.findall(r"ScaleJournal-\d{4}", resp.text)), max_cards)
        finally:
            http_client.close()

        # 2) Bounded SQL query counts against the same 5,250+ row isolated DB
        dj_client = DjangoTestClient()
        dj_client.force_login(staff)
        for path in ("/", "/recycle-bin/", "/manage/journals/"):
            with CaptureQueriesContext(connection) as ctx:
                r = dj_client.get(path)
                self.assertEqual(r.status_code, 200)
            self.assertLessEqual(len(ctx), 30, f"Excessive SQL queries ({len(ctx)}) on {path}")


# ---------------------------------------------------------------------------
# F14: Upload Queue Batch & Chunking (10 tests)
# ---------------------------------------------------------------------------


class F14UploadQueueBatchAndChunkingE2ETests(unittest.TestCase):
    """F14 (Tier 1 + Tier 2): Batch metadata apply, chunking, telemetry, retry/cancel, & no-JS."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(
            isolated=True,
            extra_settings={
                "UPLOAD_CHUNK_MAX_FILES": 2,
                "MAX_UPLOAD_SIZE": 1024 * 1024,
            },
        ).start()
        cls.member = SeedFactory.create_user("f14_member", password=DEFAULT_E2E_PASSWORD)
        cls.group = SeedFactory.create_group(
            "F14 上传队列测试组",
            members=[cls.member],
            managers=[cls.member],
            with_default_folder=True,
            created_by=cls.member,
        )
        cls.cat_alpha = SeedFactory.create_category("F14 分类甲")
        cls.cat_beta = SeedFactory.create_category("F14 分类乙")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # F14-T1-1
    def test_f14_t1_batch_apply_category_tags_date_to_queued_rows(self) -> None:
        from library.models import Material

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles("#id_files", [
  { name: "f14_batch_1.txt", mimeType: "text/plain", buffer: Buffer.from("one") },
  { name: "f14_batch_2.txt", mimeType: "text/plain", buffer: Buffer.from("two") },
]);
await page.waitForSelector("#queue-batch-controls:not([hidden])");

// Custom override on row 0 title before batch apply
await page.fill('.file-metadata-row:nth-of-type(1) [data-file-field="title"]', "Custom Row 1 Title");
await page.selectOption("#batch-apply-category", String(payload.catAlphaId));
await page.fill("#batch-apply-tags", "batch_tag_x,batch_tag_y");
await page.fill("#batch-apply-date", "2026-05-15");
await page.click("#apply-batch-metadata");

const statusText = await page.textContent("#batch-metadata-status");
if (!statusText.includes("已将所选属性应用到 2 个待传文件")) {
  throw new Error(`Unexpected batch status: ${statusText}`);
}

// Verify row 0 custom title preserved, and manually override row 1 tags after batch apply
const row0Title = await page.inputValue('.file-metadata-row:nth-of-type(1) [data-file-field="title"]');
if (row0Title !== "Custom Row 1 Title") {
  throw new Error(`Row 0 custom title lost: ${row0Title}`);
}
await page.fill('.file-metadata-row:nth-of-type(2) [data-file-field="tags"]', "row2_override_tag");

await Promise.all([
  page.waitForURL("**/batches/**"),
  page.click("#upload-submit-btn"),
]);
await ctx.close();
return { url: page.url() };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
                "catAlphaId": self.cat_alpha.pk,
            },
        )
        m1 = Material.objects.get(title="Custom Row 1 Title")
        m2 = Material.objects.get(title="f14_batch_2")
        self.assertEqual(m1.category_id, self.cat_alpha.pk)
        self.assertEqual(m1.tags, "batch_tag_x,batch_tag_y")
        self.assertEqual(str(m1.document_date), "2026-05-15")
        self.assertEqual(m2.category_id, self.cat_alpha.pk)
        self.assertEqual(m2.tags, "row2_override_tag")
        self.assertEqual(str(m2.document_date), "2026-05-15")

    # F14-T1-2
    def test_f14_t1_chunked_upload_submits_multiple_batches_cleanly(self) -> None:
        from library.models import UploadBatch

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
const files = [1, 2, 3, 4, 5].map((n) => ({
  name: `f14_chunk_${n}.txt`,
  mimeType: "text/plain",
  buffer: Buffer.from(`chunk payload ${n}`),
}));
await page.setInputFiles("#id_files", files);

const warningText = await page.textContent("#queue-warnings");
if (!warningText.includes("3 个分片批次")) {
  throw new Error(`Expected 3-chunk threshold warning, got: ${warningText}`);
}

let postCount = 0;
await page.route("**/upload/", async (route) => {
  if (route.request().method() === "POST") {
    postCount += 1;
  }
  await route.continue();
});

await Promise.all([
  page.waitForURL("**/batches/**"),
  page.click("#upload-submit-btn"),
]);
const batchUrl = page.url();
const bodyText = await page.textContent("body");
await ctx.close();
return { postCount, batchUrl, hasFive: bodyText.includes("5") };
"""
        res = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertEqual(res["postCount"], 3)
        batch_id = int(res["batchUrl"].rstrip("/").split("/")[-1])
        batch = UploadBatch.objects.get(pk=batch_id)
        self.assertEqual(batch.items.count(), 5)

    # F14-T1-3
    def test_f14_t1_progress_shows_throughput_and_eta(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const cdp = await ctx.newCDPSession(page);
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
// Throttle upload throughput via CDP so xhr.upload.progress spans >500ms
await cdp.send("Network.enable");
await cdp.send("Network.emulateNetworkConditions", {
  offline: false,
  latency: 20,
  downloadThroughput: 200000,
  uploadThroughput: 80000,
});

const telemetry = [];
await page.exposeFunction("__pushUploadTelemetry", (speed, eta) => {
  telemetry.push({ speed, eta });
});
await page.evaluate(() => {
  const speedEl = document.getElementById("upload-speed");
  const etaEl = document.getElementById("upload-eta");
  const obs = new MutationObserver(() => {
    window.__pushUploadTelemetry(speedEl?.textContent || "", etaEl?.textContent || "");
  });
  if (speedEl) obs.observe(speedEl, { childList: true, characterData: true, subtree: true });
  if (etaEl) obs.observe(etaEl, { childList: true, characterData: true, subtree: true });
});

const bigBuf = Buffer.alloc(160 * 1024, 65);
await page.setInputFiles("#id_files", [
  { name: "f14_throttle.bin", mimeType: "application/octet-stream", buffer: bigBuf },
]);

await page.route("**/upload/**", async (route) => {
  if (route.request().method() === "POST") {
    await new Promise((r) => setTimeout(r, 150));
  }
  await route.continue();
});

await Promise.all([
  page.waitForURL("**/batches/**"),
  page.click("#upload-submit-btn"),
]);
await ctx.close();
const speeds = telemetry.map((t) => t.speed);
const etas = telemetry.map((t) => t.eta);
return { speeds, etas };
"""
        res = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertTrue(
            any(re.search(r"\d+(\.\d+)?\s*(B/s|KB/s|MB/s)", s) for s in res["speeds"]),
            f"Expected throughput (B/s|KB/s|MB/s) in telemetry, got: {res['speeds']}",
        )
        self.assertTrue(
            any("剩余约" in e for e in res["etas"]),
            f"Expected ETA ('剩余约 ...') in telemetry, got: {res['etas']}",
        )

    # F14-T1-4
    def test_f14_t1_disconnect_recovery_retains_unsent_items_and_retries(self) -> None:
        from library.models import UploadBatch

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
const files = [1, 2, 3, 4].map((n) => ({
  name: `f14_retry_${n}.txt`,
  mimeType: "text/plain",
  buffer: Buffer.from(`retry data ${n}`),
}));
await page.setInputFiles("#id_files", files);

let chunkPostIdx = 0;
await page.route("**/upload/", async (route) => {
  if (route.request().method() === "POST") {
    chunkPostIdx += 1;
    if (chunkPostIdx === 2) {
      await route.abort("internetdisconnected");
      return;
    }
  }
  await route.continue();
});

await page.click("#upload-submit-btn", { force: true });
await page.waitForSelector("#retry-failed-uploads:not([hidden])");

const midState = await page.evaluate(() => ({
  banner: document.querySelector("[data-upload-alert]")?.textContent || "",
  statuses: Array.from(document.querySelectorAll(".file-row-status")).map((el) => el.textContent),
  rowCount: document.querySelectorAll(".file-metadata-row").length,
}));
if (midState.rowCount !== 4 || !midState.banner.includes("网络异常导致上传中断")) {
  throw new Error(`Unexpected disconnect state: ${JSON.stringify(midState)}`);
}
if (midState.statuses[0] !== "已入库" || midState.statuses[2] !== "网络中断") {
  throw new Error(`Unexpected row statuses on disconnect: ${JSON.stringify(midState.statuses)}`);
}

await page.unroute("**/upload/");
await Promise.all([
  page.waitForURL("**/batches/**"),
  page.click("#retry-failed-uploads"),
]);
const batchUrl = page.url();
await ctx.close();
return { batchUrl };
"""
        res = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        batch_id = int(res["batchUrl"].rstrip("/").split("/")[-1])
        batch = UploadBatch.objects.get(pk=batch_id)
        self.assertEqual(batch.items.count(), 4)

    # F14-T1-5
    def test_f14_t1_no_js_upload_fallback_still_works(self) -> None:
        from library.models import UploadBatch

        scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "domcontentloaded" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "domcontentloaded" });
await page.setInputFiles("#id_files", [
  { name: "f14_nojs_1.txt", mimeType: "text/plain", buffer: Buffer.from("nojs 1") },
  { name: "f14_nojs_2.txt", mimeType: "text/plain", buffer: Buffer.from("nojs 2") },
]);
await Promise.all([
  page.waitForNavigation({ waitUntil: "domcontentloaded" }),
  page.click("#upload-submit-btn"),
]);
const batchUrl = page.url();
const bodyText = await page.textContent("body");
await ctx.close();
return { batchUrl, ok: bodyText.includes("f14_nojs_1.txt") && bodyText.includes("f14_nojs_2.txt") };
"""
        res = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertTrue(res["ok"])
        batch_id = int(res["batchUrl"].rstrip("/").split("/")[-1])
        self.assertEqual(UploadBatch.objects.get(pk=batch_id).items.count(), 2)

    # F14-T2-1
    def test_f14_t2_single_file_413_or_failure_does_not_abort_other_chunks(self) -> None:
        from library.models import UploadBatch

        with LiveE2EServer(
            isolated=True,
            extra_settings={"UPLOAD_CHUNK_MAX_FILES": 1, "MAX_UPLOAD_SIZE": 1024 * 1024},
        ) as srv:
            user = SeedFactory.create_user("f14_413_user", password=DEFAULT_E2E_PASSWORD)
            SeedFactory.create_group(
                "F14 413 测试组", members=[user], managers=[user], with_default_folder=True, created_by=user
            )

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles("#id_files", [
  { name: "f14_c1.txt", mimeType: "text/plain", buffer: Buffer.from("c1") },
  { name: "f14_c2.txt", mimeType: "text/plain", buffer: Buffer.from("c2") },
  { name: "f14_c3.txt", mimeType: "text/plain", buffer: Buffer.from("c3") },
]);
await page.fill('.file-metadata-row:nth-of-type(2) [data-file-field="tags"]', "keep_my_tag");

let idx = 0;
await page.route("**/upload/", async (route) => {
  if (route.request().method() === "POST") {
    idx += 1;
    if (idx === 2) {
      await route.fulfill({ status: 413, contentType: "text/plain", body: "Payload Too Large" });
      return;
    }
  }
  await route.continue();
});

await page.click("#upload-submit-btn", { force: true });
await page.waitForSelector("#retry-failed-uploads:not([hidden])");

const snap = await page.evaluate(() => ({
  banner: document.querySelector("[data-upload-alert]")?.textContent || "",
  statuses: Array.from(document.querySelectorAll(".file-row-status")).map((el) => el.textContent),
  row2Tag: document.querySelector('.file-metadata-row:nth-of-type(2) [data-file-field="tags"]')?.value || "",
}));
if (
  !snap.banner.includes("2 个成功，1 个失败") ||
  snap.statuses[0] !== "已入库" ||
  snap.statuses[1] !== "请求体过大" ||
  snap.statuses[2] !== "已入库" ||
  snap.row2Tag !== "keep_my_tag"
) {
  throw new Error(`Unexpected 413 partial resilience state: ${JSON.stringify(snap)}`);
}

await page.unroute("**/upload/");
await Promise.all([
  page.waitForURL("**/batches/**"),
  page.click("#retry-failed-uploads"),
]);
const batchUrl = page.url();
await ctx.close();
return { batchUrl };
"""
            res = run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "username": user.username,
                    "password": DEFAULT_E2E_PASSWORD,
                },
            )
            batch_id = int(res["batchUrl"].rstrip("/").split("/")[-1])
            self.assertEqual(UploadBatch.objects.get(pk=batch_id).items.count(), 3)

    # F14-T2-2
    def test_f14_t2_cancel_mid_chunked_upload_stops_remaining_chunks(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles("#id_files", [
  { name: "f14_cancel_1.txt", mimeType: "text/plain", buffer: Buffer.from("1") },
  { name: "f14_cancel_2.txt", mimeType: "text/plain", buffer: Buffer.from("2") },
  { name: "f14_cancel_3.txt", mimeType: "text/plain", buffer: Buffer.from("3") },
  { name: "f14_cancel_4.txt", mimeType: "text/plain", buffer: Buffer.from("4") },
]);

let postCount = 0;
let releaseChunk1;
const chunk1Entered = new Promise((resolve) => {
  page.__chunk1EnteredResolve = resolve;
});
await page.route("**/upload/", async (route) => {
  if (route.request().method() === "POST") {
    postCount += 1;
    page.__chunk1EnteredResolve();
    await new Promise((r) => {
      releaseChunk1 = r;
    });
  }
  await route.abort().catch(() => {});
});

await page.click("#upload-submit-btn", { force: true });
await chunk1Entered;
await page.waitForSelector("#cancel-upload:not([hidden])");
await page.click("#cancel-upload");
if (releaseChunk1) releaseChunk1();

await page.waitForSelector("[data-upload-alert]");
const state = await page.evaluate(() => ({
  banner: document.querySelector("[data-upload-alert]")?.textContent || "",
  rows: document.querySelectorAll(".file-metadata-row").length,
  statuses: Array.from(document.querySelectorAll(".file-row-status")).map((el) => el.textContent),
}));
if (postCount !== 1 || state.rows !== 4 || !state.banner.includes("上传已取消")) {
  throw new Error(`Cancel mid-chunk failed: postCount=${postCount} state=${JSON.stringify(state)}`);
}
await ctx.close();
return { postCount, rows: state.rows };
"""
        res = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertEqual(res["postCount"], 1)
        self.assertEqual(res["rows"], 4)

    # F14-T2-3
    def test_f14_t2_batch_apply_with_empty_queue_safe(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (e) => pageErrors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
const result = await page.evaluate(() => {
  const controls = document.getElementById("queue-batch-controls");
  const btn = document.getElementById("apply-batch-metadata");
  const tags = document.getElementById("batch-apply-tags");
  if (!controls || !controls.hidden) {
    throw new Error("Expected #queue-batch-controls to be hidden when queue is empty");
  }
  tags.value = "empty-queue-tag";
  btn.click();
  return {
    statusText: document.getElementById("batch-metadata-status")?.textContent || "",
  };
});

await page.click("#upload-submit-btn", { force: true });
const selErr = await page.textContent("#file-selection-error");
if (!selErr.includes("请选择至少一个文件")) {
  throw new Error(`Expected empty-queue submit error, got: ${selErr}`);
}
if (pageErrors.length) {
  throw new Error(`Unexpected pageerror: ${pageErrors.join("; ")}`);
}
await ctx.close();
return result;
"""
        res = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertIn("没有待上传文件", res["statusText"])

    # F14-T2-4
    def test_f14_t2_oversize_file_in_queue_blocked_before_chunk_submit(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
const maxAttr = await page.getAttribute("#upload-drop-zone", "data-max-file-size");
if (maxAttr !== "1") {
  throw new Error(`Expected data-max-file-size="1", got ${maxAttr}`);
}
await page.setInputFiles("#id_files", [
  { name: "f14_valid_small.txt", mimeType: "text/plain", buffer: Buffer.from("small valid") },
  { name: "f14_oversize.bin", mimeType: "application/octet-stream", buffer: Buffer.alloc(1150 * 1024, 90) },
]);

const errText = await page.textContent("#file-selection-error");
const rowCount = await page.locator(".file-metadata-row").count();
if (!errText.includes("超过 1 MB") || !errText.includes("f14_oversize.bin") || rowCount !== 1) {
  throw new Error(`Oversize guard failed: err=${errText}, rows=${rowCount}`);
}

await Promise.all([
  page.waitForURL("**/batches/**"),
  page.click("#upload-submit-btn"),
]);
await ctx.close();
return { errText, rowCount };
"""
        with override_settings(MAX_CHUNKED_FILE_SIZE=1024 * 1024):
            res = run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": self.server.base_url,
                    "username": self.member.username,
                    "password": DEFAULT_E2E_PASSWORD,
                },
            )
        self.assertEqual(res["rowCount"], 1)

    # F14-T2-5
    def test_f14_t2_eta_and_throughput_no_nan_infinity_on_zero_elapsed(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (e) => pageErrors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles("#id_files", [
  { name: "f14_zero.txt", mimeType: "text/plain", buffer: Buffer.alloc(0) },
]);

const warnText = await page.textContent("#queue-warnings");
if (!warnText.includes("检测到空文件（0 B）")) {
  throw new Error(`Expected 0 B warning, got: ${warnText}`);
}

const telemetryHistory = [];
await page.exposeFunction("__recordTelemetry", (speed, eta) => {
  telemetryHistory.push({ speed, eta });
});

await page.evaluate(() => {
  const speedEl = document.getElementById("upload-speed");
  const etaEl = document.getElementById("upload-eta");
  const obs = new MutationObserver(() => {
    window.__recordTelemetry(speedEl?.textContent || "", etaEl?.textContent || "");
  });
  if (speedEl) obs.observe(speedEl, { childList: true, characterData: true, subtree: true });
  if (etaEl) obs.observe(etaEl, { childList: true, characterData: true, subtree: true });
});

await Promise.all([
  page.waitForURL("**/batches/**"),
  page.click("#upload-submit-btn"),
]);

for (const sample of telemetryHistory) {
  if (/NaN|Infinity/i.test(sample.speed) || /NaN|Infinity/i.test(sample.eta)) {
    throw new Error(`Invalid NaN/Infinity telemetry observed: ${JSON.stringify(sample)}`);
  }
}
if (pageErrors.length) {
  throw new Error(`Unexpected pageerror: ${pageErrors.join("; ")}`);
}
await ctx.close();
return { samples: telemetryHistory.length };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
