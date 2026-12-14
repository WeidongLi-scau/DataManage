"""Opaque-box E2E tests for Phase 3 F15 (Strict CSP & Security Headers) & F16 (Production Topology)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import socket
import subprocess
import threading
import time
from typing import Any
import unittest
from urllib.parse import urlparse

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    REPO_ROOT,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_jpeg_bytes,
    make_pdf_bytes,
    make_text_bytes,
    make_webp_bytes,
    run_node_playwright,
    seed_in_subprocess_db,
)

ensure_e2e_django()

# Optional URLConf exported for IsolatedSubprocessServer(debug=False) HTTP 500 verification.
try:
    from django.urls import path as _django_path

    import config.urls as _config_urls

    def _e2e_raise_500(request):
        raise RuntimeError("Intentional opaque-box E2E 500 trigger")

    urlpatterns = list(_config_urls.urlpatterns) + [
        _django_path("__e2e_trigger_500__/", _e2e_raise_500, name="e2e_trigger_500"),
    ]
    handler500 = _config_urls.handler500
except Exception:  # pragma: no cover - defensive fallback
    urlpatterns = []


_EXPECTED_PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=()"
_EXPECTED_SANDBOX_CSP = "default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'"
_NONCE_RE = re.compile(r"script-src\s+'self'\s+'nonce-([^']+)'")


class _InlineAttrAndNonceParser(HTMLParser):
    """Inspect rendered HTML for inline `on*=` / `style=` attributes and inline scripts."""

    def __init__(self) -> None:
        super().__init__()
        self.inline_events: list[tuple[str, str]] = []
        self.inline_styles: list[str] = []
        self.script_nonces: list[str] = []
        self.unnonced_inline_scripts: list[str] = []
        self._in_script = False
        self._script_has_src = False
        self._script_type = ""
        self._script_nonce = ""
        self._script_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map: dict[str, str] = {}
        for k, v in attrs:
            kl = k.lower()
            attr_map[kl] = v or ""
            if kl.startswith("on"):
                self.inline_events.append((tag_l, kl))
            if kl == "style":
                self.inline_styles.append(tag_l)
        if tag_l == "script":
            self._in_script = True
            self._script_has_src = "src" in attr_map
            self._script_type = attr_map.get("type", "").strip().lower()
            self._script_nonce = attr_map.get("nonce", "")
            self._script_buf = []
            if not self._script_has_src and self._script_nonce:
                self.script_nonces.append(self._script_nonce)

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            body = "".join(self._script_buf).strip()
            if not self._script_has_src and body and self._script_type != "application/json" and not self._script_nonce:
                self.unnonced_inline_scripts.append(body[:80])
            self._in_script = False


def _parse_csp_directives(header_val: str) -> dict[str, str]:
    directives: dict[str, str] = {}
    for part in header_val.split(";"):
        piece = part.strip()
        if not piece:
            continue
        if " " in piece:
            name, rest = piece.split(" ", 1)
            directives[name.lower()] = rest.strip()
        else:
            directives[piece.lower()] = ""
    return directives


def _assert_security_headers(test_case: unittest.TestCase, headers: Any, *, context: str = "") -> None:
    prefix = f"[{context}] " if context else ""
    test_case.assertEqual(headers.get("Referrer-Policy"), "same-origin", f"{prefix}Referrer-Policy mismatch")
    test_case.assertEqual(
        headers.get("Permissions-Policy"),
        _EXPECTED_PERMISSIONS_POLICY,
        f"{prefix}Permissions-Policy mismatch",
    )
    test_case.assertEqual(
        headers.get("Cross-Origin-Opener-Policy"),
        "same-origin",
        f"{prefix}Cross-Origin-Opener-Policy mismatch",
    )
    test_case.assertEqual(
        headers.get("X-Content-Type-Options"),
        "nosniff",
        f"{prefix}X-Content-Type-Options mismatch",
    )
    test_case.assertEqual(headers.get("X-Frame-Options"), "SAMEORIGIN", f"{prefix}X-Frame-Options mismatch")


class _MockMeiliState:
    """In-memory Meilisearch HTTP simulator supporting CJK + English tokenization & filtering."""

    default_index = "teaminfo_documents"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.indexes: dict[str, dict[str, Any]] = {self.default_index: {"docs": {}, "settings": {}}}
        self.search_requests: list[dict[str, Any]] = []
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

    @property
    def settings(self) -> dict[str, Any]:
        return self.indexes.setdefault(self.default_index, {"docs": {}, "settings": {}})["settings"]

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
                doc_id = int(item["id"])
                idx["docs"][doc_id] = item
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

    def search(self, payload: dict[str, Any], uid: str | None = None) -> dict[str, Any]:
        with self.lock:
            self.search_requests.append(payload)
            target = uid or self.default_index
            docs = self.indexes.get(target, {}).get("docs", {})
            q = str(payload.get("q") or "").strip().casefold()
            flt = str(payload.get("filter") or "")
            limit = int(payload.get("limit") or 50)

            allowed_groups: set[int] | None = None
            m_groups = re.search(r"group_ids\s+IN\s+\[([^\]]*)\]", flt)
            if m_groups:
                raw_ids = [x.strip() for x in m_groups.group(1).split(",") if x.strip()]
                allowed_groups = {int(x) for x in raw_ids}
            require_not_deleted = "is_deleted = false" in flt

            hits: list[dict[str, Any]] = []
            for doc in docs.values():
                if require_not_deleted and doc.get("is_deleted"):
                    continue
                if allowed_groups is not None:
                    doc_groups = set(int(g) for g in (doc.get("group_ids") or []))
                    if not (doc_groups & allowed_groups):
                        continue
                if q:
                    haystack = " ".join(
                        str(doc.get(field) or "")
                        for field in (
                            "title",
                            "description",
                            "tags",
                            "original_name",
                            "extracted_text",
                            "authors",
                            "journal_name",
                        )
                    ).casefold()
                    tokens = [t for t in re.split(r"\s+", q) if t]
                    if not all(tok in haystack for tok in tokens):
                        continue
                hits.append({"id": doc["id"]})

            return {
                "hits": hits[:limit] if limit > 0 else [],
                "estimatedTotalHits": len(hits),
            }


def _start_mock_meilisearch() -> tuple[ThreadingHTTPServer, _MockMeiliState, str]:
    state = _MockMeiliState()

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
                    self._send_json(200, state.search(body, uid))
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


class _FakeRedisBackpressureServer:
    """Minimal RESP TCP server simulating Redis queue depth for RQ backpressure tests."""

    def __init__(self, queue_depth: int) -> None:
        self.queue_depth = queue_depth
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.url = f"redis://127.0.0.1:{self.port}/0"
        self.stop_event = threading.Event()
        self.commands: list[str] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self.sock.settimeout(0.2)
        while not self.stop_event.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(2.0)
            while not self.stop_event.is_set():
                try:
                    data = conn.recv(4096)
                except OSError:
                    break
                if not data:
                    break
                upper = data.upper()
                self.commands.append(upper.decode("latin-1", errors="ignore"))
                if b"LLEN" in upper:
                    conn.sendall(f":{self.queue_depth}\r\n".encode("ascii"))
                elif b"PING" in upper:
                    conn.sendall(b"+PONG\r\n")
                elif b"SMEMBERS" in upper:
                    conn.sendall(b"*0\r\n")
                elif b"HELLO" in upper:
                    conn.sendall(b"-ERR unknown command\r\n")
                else:
                    conn.sendall(b"+OK\r\n")

    def stop(self) -> None:
        self.stop_event.set()
        try:
            self.sock.close()
        except OSError:
            pass


class F15StrictCspAndHeadersE2ETests(unittest.TestCase):
    """F15 (Tier 1 + Tier 2): Strict per-request nonce CSP, header alignment, & zero inline attrs."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "f15_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        cls.member = SeedFactory.create_user(
            "f15_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="华",
            last_name="李",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "F15 安全合规研究组",
            members=[cls.staff, cls.member],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "CSP 验证目录", created_by=cls.staff)
        cls.category = SeedFactory.create_category("安全报告")
        cls.journal = SeedFactory.create_journal("IEEE Security & Privacy", abbreviation="S&P")

        cls.pdf_mat, _ = SeedFactory.create_material_with_version(
            title="F15 CSP Benchmark PDF",
            description="PDF material for strict CSP and header parity checks.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            category=cls.category,
            record_type="publication",
            file_name="f15_paper.pdf",
            file_bytes=make_pdf_bytes("F15 CSP Benchmark PDF"),
            extracted_text="Strict CSP and security header verification text.",
            pub_kwargs={
                "authors": "Zhang, Ming",
                "journal": cls.journal,
                "journal_name": cls.journal.name,
                "publication_year": 2026,
                "doi": "10.1109/SP.2026.15001",
            },
        )
        cls.md_mat, _ = SeedFactory.create_material_with_version(
            title="F15 Markdown XSS Guard Sample",
            description="Markdown with sanitized headings.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="f15_notes.md",
            file_bytes=make_text_bytes("# Safe Heading\n\n<script>window.__previewXss=1;</script>\n\nPlain body."),
            extracted_text="Safe Heading Plain body.",
        )
        cls.webp_mat, _ = SeedFactory.create_material_with_version(
            title="F15 WebP Plot",
            description="WebP image preview fixture.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="f15_plot.webp",
            file_bytes=make_webp_bytes(),
        )
        cls.jpg_mat, _ = SeedFactory.create_material_with_version(
            title="F15 JPEG Plot",
            description="JPEG image preview fixture.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="f15_plot.jpg",
            file_bytes=make_jpeg_bytes(),
        )
        cls.deleted_mat, _ = SeedFactory.create_material_with_version(
            title="F15 Recycled Item",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="f15_deleted.txt",
            file_bytes=make_text_bytes("recycled payload"),
        )
        from django.utils import timezone

        cls.deleted_mat.deleted_at = timezone.now()
        cls.deleted_mat.deleted_by = cls.staff
        cls.deleted_mat.save(update_fields=["deleted_at", "deleted_by"])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def _core_authenticated_routes(self) -> list[str]:
        return [
            "/",
            "/workspace/starred/",
            "/workspace/recent/",
            "/filters/saved/",
            "/projects/",
            f"/projects/{self.group.pk}/files/",
            f"/projects/{self.group.pk}/files/{self.folder.pk}/",
            "/publications/",
            "/publications/import-bib/",
            "/upload/",
            f"/materials/{self.pdf_mat.pk}/",
            f"/materials/{self.pdf_mat.pk}/edit/",
            f"/materials/{self.md_mat.pk}/",
            f"/materials/{self.webp_mat.pk}/",
            "/recycle-bin/",
            "/system/",
            "/manage/",
            "/manage/users/",
            "/manage/audit/",
            "/account/",
        ]

    # F15-T1-1
    def test_f15_t1_csp_header_with_per_request_nonce_no_unsafe_inline(self) -> None:
        client = self.server.make_client()
        seen_nonces: set[str] = set()
        try:
            anon_resp = client.get("/login/")
            self.assertEqual(anon_resp.status_code, 200)
            for route, resp in [("/login/", anon_resp)]:
                csp = resp.headers.get("Content-Security-Policy", "")
                directives = _parse_csp_directives(csp)
                self.assertEqual(directives.get("default-src"), "'self'", route)
                self.assertEqual(directives.get("object-src"), "'none'", route)
                self.assertEqual(directives.get("base-uri"), "'none'", route)
                self.assertEqual(directives.get("frame-ancestors"), "'self'", route)
                self.assertEqual(directives.get("form-action"), "'self'", route)
                self.assertNotIn("'unsafe-inline'", directives.get("script-src", ""), route)
                self.assertNotIn("'unsafe-inline'", directives.get("style-src", ""), route)
                match = _NONCE_RE.search(csp)
                self.assertIsNotNone(match, f"Missing script nonce in CSP on {route}: {csp}")
                seen_nonces.add(match.group(1))

            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for route in self._core_authenticated_routes():
                resp = client.get(route)
                self.assertEqual(resp.status_code, 200, f"Route {route} returned {resp.status_code}")
                csp = resp.headers.get("Content-Security-Policy", "")
                directives = _parse_csp_directives(csp)
                self.assertEqual(directives.get("default-src"), "'self'", route)
                self.assertEqual(directives.get("object-src"), "'none'", route)
                self.assertEqual(directives.get("base-uri"), "'none'", route)
                self.assertEqual(directives.get("frame-ancestors"), "'self'", route)
                self.assertEqual(directives.get("form-action"), "'self'", route)
                self.assertEqual(directives.get("style-src"), "'self'", route)
                self.assertNotIn("'unsafe-inline'", csp, route)
                match = _NONCE_RE.search(csp)
                self.assertIsNotNone(match, f"Missing script nonce in CSP on {route}: {csp}")
                nonce = match.group(1)
                self.assertNotIn(nonce, seen_nonces, f"Reused CSP nonce on {route}")
                seen_nonces.add(nonce)
        finally:
            client.close()

    # F15-T1-2
    def test_f15_t1_security_headers_present_on_all_pages(self) -> None:
        client = self.server.make_client()
        try:
            login_resp = client.get("/login/")
            self.assertEqual(login_resp.status_code, 200)
            _assert_security_headers(self, login_resp.headers, context="GET /login/")

            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for route in self._core_authenticated_routes():
                resp = client.get(route)
                self.assertEqual(resp.status_code, 200, f"Unexpected status on {route}")
                _assert_security_headers(self, resp.headers, context=f"GET {route}")
        finally:
            client.close()

    # F15-T1-3
    def test_f15_t1_zero_inline_onclick_and_style_attributes_across_routes(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for route in ["/login/", *self._core_authenticated_routes()]:
                if route == "/login/":
                    anon_client = self.server.make_client()
                    try:
                        resp = anon_client.get(route)
                    finally:
                        anon_client.close()
                else:
                    resp = client.get(route)
                self.assertEqual(resp.status_code, 200, f"Unexpected status on {route}")
                parser = _InlineAttrAndNonceParser()
                parser.feed(resp.text)
                parser.close()
                self.assertEqual(parser.inline_events, [], f"Inline on*= event attrs found on {route}")
                self.assertEqual(parser.inline_styles, [], f"Inline style= attrs found on {route}")
                self.assertEqual(
                    parser.unnonced_inline_scripts,
                    [],
                    f"Un-nonced inline <script> found on {route}",
                )
                header_match = _NONCE_RE.search(resp.headers.get("Content-Security-Policy", ""))
                self.assertIsNotNone(header_match)
                self.assertIn(header_match.group(1), parser.script_nonces, f"HTML nonce mismatch on {route}")
        finally:
            client.close()

        # Also verify dynamically rendered DOM in Chromium (after JS executes) has zero on*= or style= attrs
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
for (const route of payload.routes) {
  await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const domAudit = await page.evaluate(() => {
    const inlineEvents = [];
    const inlineStyles = [];
    for (const el of document.querySelectorAll("*")) {
      for (const attr of el.attributes) {
        const name = attr.name.toLowerCase();
        if (name.startsWith("on")) inlineEvents.push(`${el.tagName}:${name}`);
        if (name === "style") inlineStyles.push(`${el.tagName}#${el.id || ""}.${el.className || ""}`);
      }
    }
    return { inlineEvents, inlineStyles };
  });
  if (domAudit.inlineEvents.length || domAudit.inlineStyles.length) {
    throw new Error(`Inline DOM attributes on ${route}: ${JSON.stringify(domAudit)}`);
  }
}
await ctx.close();
return { checked: payload.routes.length };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "routes": [
                    "/",
                    f"/projects/{self.group.pk}/files/",
                    f"/materials/{self.pdf_mat.pk}/",
                    "/recycle-bin/",
                    "/system/",
                    "/upload/",
                    "/manage/audit/",
                ],
            },
        )

    # F15-T1-4
    def test_f15_t1_zero_csp_violations_in_chromium_across_all_workflows(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const cspViolations = [];
const pageErrors = [];
const consoleErrors = [];

await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({
      directive: e.violatedDirective,
      blockedURI: e.blockedURI,
      sample: e.sample || "",
      location: location.pathname,
    });
  });
});
page.on("pageerror", (e) => pageErrors.push(`${page.url()}: ${e.message}`));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(`${page.url()}: ${msg.text()}`);
});

const collectCsp = async (step) => {
  const list = await page.evaluate(() => {
    const out = (window.__cspViolations || []).slice();
    window.__cspViolations = [];
    return out;
  });
  for (const item of list) cspViolations.push({ step, ...item });
};

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await collectCsp("login-get");
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);
await collectCsp("login-post");

// Theme switch + command palette + shortcut dialog
await page.click('#workspace-topbar [data-theme-set="dark"]');
await page.waitForFunction(() => document.documentElement.dataset.theme === "dark", null, { timeout: 5000 });
await page.click('#workspace-topbar [data-theme-set="light"]');
await page.click(".cmd-trigger[data-open-command-palette]");
await page.waitForSelector("#command-palette[open]", { timeout: 5000 });
await page.keyboard.press("Escape");
await page.focus("a.button.primary");
await page.keyboard.press("?");
await page.waitForSelector("#shortcut-help-dialog[open]", { timeout: 5000 });
await page.keyboard.press("Escape");
await collectCsp("home-interactions");

// Directory dialog
await page.goto(`${payload.baseUrl}/projects/${payload.groupId}/files/`, { waitUntil: "networkidle" });
await page.click('[data-modal-open="new-folder-dialog"]');
await page.waitForSelector("#new-folder-dialog[open]", { timeout: 5000 });
await page.keyboard.press("Escape");
await collectCsp("directory-dialog");

// Upload page
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await collectCsp("upload");

// Detail pages (.md, .pdf, .webp)
for (const matId of [payload.mdId, payload.pdfId, payload.webpId]) {
  await page.goto(`${payload.baseUrl}/materials/${matId}/`, { waitUntil: "networkidle" });
  const textTab = page.locator('[data-preview-mode="text"]');
  if (await textTab.count()) {
    await textTab.click();
    await page.waitForSelector('#panel-preview-text[data-text-loaded="1"]');
  }
  await collectCsp(`detail-${matId}`);
}

// System status + Audit + Recycle bin
for (const r of ["/system/", "/manage/audit/", "/recycle-bin/"]) {
  await page.goto(`${payload.baseUrl}${r}`, { waitUntil: "networkidle" });
  await collectCsp(r);
}

await ctx.close();
if (cspViolations.length || pageErrors.length || consoleErrors.length) {
  throw new Error(
    `CSP/Console/Page errors: csp=${JSON.stringify(cspViolations)}, page=${JSON.stringify(pageErrors)}, console=${JSON.stringify(consoleErrors)}`
  );
}
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "groupId": self.group.pk,
                "mdId": self.md_mat.pk,
                "pdfId": self.pdf_mat.pk,
                "webpId": self.webp_mat.pk,
            },
        )

    # F15-T1-5
    def test_f15_t1_error_pages_404_500_csp_and_style_compliant(self) -> None:
        with IsolatedSubprocessServer(
            debug=False,
            extra_env={"TEAMINFO_SUB_ROOT_URLCONF": __name__},
        ) as prod_srv:
            client = prod_srv.make_client()
            try:
                r404 = client.get("/nonexistent-csp-404-route/")
                self.assertEqual(r404.status_code, 404)
                self.assertIn('id="error-404-title"', r404.text)
                _assert_security_headers(self, r404.headers, context="404")
                csp_404 = r404.headers.get("Content-Security-Policy", "")
                self.assertIn("script-src 'self' 'nonce-", csp_404)
                self.assertIn("style-src 'self'", csp_404)
                self.assertNotIn("'unsafe-inline'", csp_404)

                r500 = client.get("/__e2e_trigger_500__/")
                self.assertEqual(r500.status_code, 500)
                self.assertIn('id="error-500-title"', r500.text)
                _assert_security_headers(self, r500.headers, context="500")
                csp_500 = r500.headers.get("Content-Security-Policy", "")
                self.assertIn("script-src 'self' 'nonce-", csp_500)
                self.assertIn("style-src 'self' 'nonce-", csp_500)
                self.assertNotIn("'unsafe-inline'", csp_500)
            finally:
                client.close()

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const cspViolations = [];
const pageErrors = [];
const consoleErrors = [];

await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({
      directive: e.violatedDirective,
      blockedURI: e.blockedURI,
    });
  });
});
page.on("pageerror", (e) => pageErrors.push(e.message));
page.on("console", (msg) => {
  if (msg.type() === "error") {
    const txt = msg.text();
    // Browser logs generic "Failed to load resource: the server responded with a status of 404/500"
    if (!txt.includes("status of 404") && !txt.includes("status of 500")) {
      consoleErrors.push(txt);
    }
  }
});

const resp404 = await page.goto(`${payload.baseUrl}/nonexistent-csp-404-route/`, { waitUntil: "networkidle" });
const check404 = await page.evaluate(() => ({
  title: document.querySelector("#error-404-title")?.textContent?.trim() || "",
  panelBg: getComputedStyle(document.querySelector(".error-state-panel")).backgroundColor,
  violations: window.__cspViolations.splice(0),
}));
if (resp404.status() !== 404 || !check404.title || check404.violations.length) {
  throw new Error(`404 Chromium CSP/style check failed: status=${resp404.status()}, data=${JSON.stringify(check404)}`);
}

const resp500 = await page.goto(`${payload.baseUrl}/__e2e_trigger_500__/`, { waitUntil: "networkidle" });
const check500 = await page.evaluate(() => ({
  title: document.querySelector("#error-500-title")?.textContent?.trim() || "",
  panelBg: getComputedStyle(document.querySelector(".panel")).backgroundColor,
  btnBg: getComputedStyle(document.querySelector(".panel .button")).backgroundColor,
  violations: window.__cspViolations.splice(0),
}));
await ctx.close();
if (
  resp500.status() !== 500 ||
  !check500.title ||
  check500.panelBg === "rgba(0, 0, 0, 0)" ||
  check500.btnBg === "rgba(0, 0, 0, 0)" ||
  check500.violations.length ||
  pageErrors.length ||
  consoleErrors.length
) {
  throw new Error(
    `500 Chromium CSP/style check failed: status=${resp500.status()}, data=${JSON.stringify(check500)}, ` +
    `pageErrors=${JSON.stringify(pageErrors)}, consoleErrors=${JSON.stringify(consoleErrors)}`
  );
}
return { check404, check500 };
"""
            run_node_playwright(self, scenario_js, {"baseUrl": prod_srv.base_url})

    # F15-T2-1
    def test_f15_t2_injected_inline_script_blocked_by_csp(self) -> None:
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
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });

const res = await page.evaluate(async () => {
  const violations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    violations.push({
      directive: e.violatedDirective,
      effectiveDirective: e.effectiveDirective,
      blockedURI: e.blockedURI,
    });
  });

  const s = document.createElement("script");
  s.textContent = "window.__cspInlineScriptRan = true;";
  document.body.appendChild(s);

  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = "Injected";
  btn.setAttribute("onclick", "window.__cspOnclickRan = true;");
  document.body.appendChild(btn);
  btn.click();

  await new Promise((r) => setTimeout(r, 100));
  return {
    scriptRan: Boolean(window.__cspInlineScriptRan),
    onclickRan: Boolean(window.__cspOnclickRan),
    violations,
  };
});
await ctx.close();
if (res.scriptRan || res.onclickRan || res.violations.length < 2) {
  throw new Error(`CSP failed to block injected inline script/onclick: ${JSON.stringify(res)}`);
}
return res;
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

    # F15-T2-2
    def test_f15_t2_preview_content_sandbox_csp_blocks_script_execution(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for mat_id, expected_ctype in [
                (self.md_mat.pk, "text/plain"),
                (self.pdf_mat.pk, "application/pdf"),
                (self.webp_mat.pk, "image/webp"),
                (self.jpg_mat.pk, "image/jpeg"),
            ]:
                resp = client.get(f"/materials/{mat_id}/preview/content/")
                self.assertEqual(resp.status_code, 200)
                self.assertIn(expected_ctype, resp.headers.get("Content-Type", ""))
                self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(resp.headers.get("Cache-Control"), "private, no-store")
                csp = resp.headers.get("Content-Security-Policy", "")
                self.assertIn("default-src 'none'", csp)
                self.assertIn("frame-ancestors 'self'", csp)
                self.assertIn("object-src 'none'", csp)
                self.assertIn("base-uri 'none'", csp)
        finally:
            client.close()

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
await page.goto(`${payload.baseUrl}/materials/${payload.mdId}/preview/content/`, { waitUntil: "networkidle" });
const previewRes = await page.evaluate(() => ({
  xssExecuted: Boolean(window.__previewXss),
  contentType: document.contentType,
  text: document.body.innerText,
}));
await ctx.close();
if (previewRes.xssExecuted || previewRes.contentType !== "text/plain" || !previewRes.text.includes("Safe Heading")) {
  throw new Error(`Preview content sandbox check failed: ${JSON.stringify(previewRes)}`);
}
return previewRes;
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "mdId": self.md_mat.pk,
            },
        )

    # F15-T2-3
    def test_f15_t2_external_cdn_requests_zero_on_all_pages(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const baseOrigin = new URL(payload.baseUrl).origin;
const external = [];
page.on("request", (req) => {
  const u = req.url();
  if (!helpers.isAllowedOrigin(u, baseOrigin)) {
    external.push(u);
  }
});

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);
for (const route of payload.routes) {
  await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
}
await ctx.close();
if (external.length) {
  throw new Error(`External CDN/network requests detected: ${JSON.stringify(external)}`);
}
return { checkedRoutes: payload.routes.length };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "routes": self._core_authenticated_routes(),
            },
        )

    # F15-T2-4
    def test_f15_t2_csp_nonce_never_reused_across_requests_or_users(self) -> None:
        c_staff = self.server.make_client()
        c_member = self.server.make_client()
        try:
            c_staff.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            c_member.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            r1 = c_staff.get("/")
            r2 = c_staff.get("/")
            r3 = c_member.get("/")
            nonces = []
            for label, resp in [("staff-1", r1), ("staff-2", r2), ("member-1", r3)]:
                self.assertEqual(resp.status_code, 200)
                csp = resp.headers.get("Content-Security-Policy", "")
                m = _NONCE_RE.search(csp)
                self.assertIsNotNone(m, f"Missing nonce in {label}")
                nonce = m.group(1)
                parser = _InlineAttrAndNonceParser()
                parser.feed(resp.text)
                parser.close()
                self.assertIn(nonce, parser.script_nonces, f"HTML script nonce mismatch in {label}")
                nonces.append(nonce)
            self.assertEqual(len(set(nonces)), 3, f"Duplicate nonces across consecutive/user requests: {nonces}")
            stale_nonce = nonces[0]
        finally:
            c_staff.close()
            c_member.close()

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
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
const staleRes = await page.evaluate(async (staleNonce) => {
  const violations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    violations.push(e.violatedDirective);
  });
  const s = document.createElement("script");
  s.setAttribute("nonce", staleNonce);
  s.textContent = "window.__staleNonceExecuted = true;";
  document.body.appendChild(s);
  await new Promise((r) => setTimeout(r, 100));
  return { executed: Boolean(window.__staleNonceExecuted), violations };
}, payload.staleNonce);
await ctx.close();
if (staleRes.executed || staleRes.violations.length === 0) {
  throw new Error(`Stale nonce was not blocked: ${JSON.stringify(staleRes)}`);
}
return staleRes;
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "staleNonce": stale_nonce,
            },
        )

    # F15-T2-5
    def test_f15_t2_nginx_x_accel_redirect_and_django_header_parity(self) -> None:
        # 1) Direct Django preview/download headers
        direct_client = self.server.make_client()
        try:
            direct_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            direct_dl = direct_client.get(f"/materials/{self.pdf_mat.pk}/download/")
            direct_prev = direct_client.get(f"/materials/{self.pdf_mat.pk}/preview/content/")
            self.assertEqual(direct_dl.status_code, 200)
            self.assertEqual(direct_prev.status_code, 200)
            _assert_security_headers(self, direct_dl.headers, context="Direct download")
            _assert_security_headers(self, direct_prev.headers, context="Direct preview")
            self.assertEqual(direct_prev.headers.get("Content-Security-Policy"), _EXPECTED_SANDBOX_CSP)
        finally:
            direct_client.close()

        # 2) X-Accel-Redirect headers under IsolatedSubprocessServer
        with IsolatedSubprocessServer(
            debug=False,
            extra_env={"NGINX_X_ACCEL_REDIRECT_PREFIX": "/internal-files"},
        ) as accel_srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    accel_srv,
                    """
import json
from tests.e2e.harness import make_pdf_bytes
staff = SeedFactory.create_user("f15_accel_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("F15 Accel Group", members=[staff], managers=[staff], with_default_folder=True, created_by=staff)
mat, _ = SeedFactory.create_material_with_version(
    title="Accel Parity PDF",
    uploaded_by=staff,
    groups=[grp],
    file_name="accel_parity.pdf",
    file_bytes=make_pdf_bytes("Accel Parity PDF"),
)
print(json.dumps({"username": staff.username, "mat_id": mat.pk}))
""",
                )
            )
            c = accel_srv.make_client()
            try:
                c.login(seeded["username"], DEFAULT_E2E_PASSWORD, expect_success=True)
                accel_dl = c.get(f"/materials/{seeded['mat_id']}/download/")
                accel_prev = c.get(f"/materials/{seeded['mat_id']}/preview/content/")
                self.assertEqual(accel_dl.status_code, 200)
                self.assertEqual(accel_prev.status_code, 200)
                self.assertTrue(accel_dl.headers.get("X-Accel-Redirect", "").startswith("/internal-files/"))
                self.assertTrue(accel_prev.headers.get("X-Accel-Redirect", "").startswith("/internal-files/"))
                _assert_security_headers(self, accel_dl.headers, context="Accel download")
                _assert_security_headers(self, accel_prev.headers, context="Accel preview")
                self.assertEqual(accel_dl.headers.get("Cache-Control"), "private, no-store")
                self.assertEqual(accel_prev.headers.get("Cache-Control"), "private, no-store")
                self.assertEqual(accel_prev.headers.get("Content-Security-Policy"), _EXPECTED_SANDBOX_CSP)
            finally:
                c.close()

        # 3) Verify deploy/nginx.conf directive parity (expanding /etc/nginx/snippets/*.conf)
        raw_nginx_conf = (REPO_ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
        snippets_dir = REPO_ROOT / "deploy" / "snippets"
        nginx_conf = re.sub(
            r"include\s+/etc/nginx/snippets/([A-Za-z0-9_.-]+\.conf)\s*;",
            lambda m: (snippets_dir / m.group(1)).read_text(encoding="utf-8"),
            raw_nginx_conf,
        )
        internal_block = re.search(r"location\s+/internal-files/\s*\{([^}]+)\}", nginx_conf, re.S)
        self.assertIsNotNone(internal_block, "Missing location /internal-files/ in deploy/nginx.conf")
        internal_text = internal_block.group(1)
        self.assertIn("internal;", internal_text)
        self.assertIn("alias /app/data/files/;", internal_text)
        self.assertIn(_EXPECTED_SANDBOX_CSP, internal_text)
        for directive in (
            'X-Content-Type-Options "nosniff"',
            'X-Frame-Options "SAMEORIGIN"',
            'Referrer-Policy "same-origin"',
            f'Permissions-Policy "{_EXPECTED_PERMISSIONS_POLICY}"',
            'Cross-Origin-Opener-Policy "same-origin"',
        ):
            self.assertIn(directive, internal_text)
            self.assertIn(directive, nginx_conf)


class F16ProductionTopologyE2ETests(unittest.TestCase):
    """F16 (Tier 1 + Tier 2): Concurrency locks, 409 conflicts, RQ, Meilisearch fallback, & Nginx edge."""

    # F16-T1-1
    def test_f16_t1_pg_select_for_update_concurrent_folder_and_material_ops(self) -> None:
        with IsolatedSubprocessServer(debug=False) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
from tests.e2e.harness import make_text_bytes
staff = SeedFactory.create_user("f16_lock_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
member = SeedFactory.create_user("f16_lock_member", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
grp = SeedFactory.create_group("F16 Lock Group", members=[staff, member], managers=[staff], with_default_folder=True, created_by=staff)
folder = SeedFactory.create_folder(grp, "Lock Root", created_by=staff)
mat, _ = SeedFactory.create_material_with_version(
    title="Concurrent Lock Material",
    uploaded_by=staff,
    groups=[grp],
    folder=folder,
    file_name="lock_v1.txt",
    file_bytes=make_text_bytes("v1 lock content"),
)
print(json.dumps({"staff": staff.username, "member": member.username, "group_id": grp.pk, "folder_id": folder.pk, "mat_id": mat.pk}))
""",
                )
            )
            # Verify select_for_update(of=("self",)) + select_related("folder") query executes cleanly
            db_check = seed_in_subprocess_db(
                srv,
                """
from django.db import transaction
from library.models import Material
with transaction.atomic():
    locked = Material.objects.select_for_update(of=("self",)).select_related("folder").get(pk=payload["mat_id"])
    print(locked.title)
""",
                extra_payload={"mat_id": seeded["mat_id"]},
            )
            self.assertEqual(db_check, "Concurrent Lock Material")

            # Run concurrent HTTP replace_material and folder_create operations from 4 threads
            def _do_replace(idx: int) -> int:
                c = srv.make_client()
                try:
                    c.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)
                    resp = c.post_multipart(
                        f"/materials/{seeded['mat_id']}/replace/",
                        files=[("file", (f"lock_v{idx}.txt", make_text_bytes(f"version {idx}"), "text/plain"))],
                        allow_redirects=False,
                    )
                    return resp.status_code
                finally:
                    c.close()

            def _do_mkdir(idx: int) -> int:
                c = srv.make_client()
                try:
                    c.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)
                    resp = c.post(
                        f"/projects/{seeded['group_id']}/folders/{seeded['folder_id']}/new/",
                        data={"name": f"Subfolder-{idx}", "description": ""},
                        allow_redirects=False,
                    )
                    return resp.status_code
                finally:
                    c.close()

            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(_do_replace, i) for i in range(2, 5)] + [
                    pool.submit(_do_mkdir, i) for i in range(1, 4)
                ]
                statuses = [f.result() for f in futs]

            for st in statuses:
                self.assertEqual(st, 302, f"Expected clean 302 under concurrent ops, got {statuses}")

            counts = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
from library.models import Folder, Material
m = Material.objects.get(pk=payload["mat_id"])
print(json.dumps({
    "version_count": m.versions.count(),
    "subfolder_count": Folder.objects.filter(parent_id=payload["folder_id"]).count(),
}))
""",
                    extra_payload={"mat_id": seeded["mat_id"], "folder_id": seeded["folder_id"]},
                )
            )
            self.assertEqual(counts["version_count"], 4)
            self.assertEqual(counts["subfolder_count"], 3)

    # F16-T1-2
    def test_f16_t1_optimistic_concurrency_409_conflict_and_force_overwrite(self) -> None:
        with IsolatedSubprocessServer(debug=False) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
from tests.e2e.harness import make_text_bytes
u1 = SeedFactory.create_user("f16_ed1", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
u2 = SeedFactory.create_user("f16_ed2", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("F16 Conflict Group", members=[u1, u2], managers=[u1, u2], with_default_folder=True, created_by=u1)
folder = SeedFactory.create_folder(grp, "Conflict Folder", created_by=u1)
mat, _ = SeedFactory.create_material_with_version(
    title="Initial Title",
    uploaded_by=u1,
    groups=[grp],
    folder=folder,
    file_name="conflict.txt",
    file_bytes=make_text_bytes("conflict"),
)
print(json.dumps({"u1": u1.username, "u2": u2.username, "group_id": grp.pk, "folder_id": folder.pk, "mat_id": mat.pk}))
""",
                )
            )
            c1 = srv.make_client()
            c2 = srv.make_client()
            try:
                c1.login(seeded["u1"], DEFAULT_E2E_PASSWORD, expect_success=True)
                c2.login(seeded["u2"], DEFAULT_E2E_PASSWORD, expect_success=True)

                edit_url = f"/materials/{seeded['mat_id']}/edit/"
                g1 = c1.get(edit_url)
                g2 = c2.get(edit_url)
                token1 = re.search(r'name="expected_updated_at"\s+value="([^"]+)"', g1.text).group(1)
                token2 = re.search(r'name="expected_updated_at"\s+value="([^"]+)"', g2.text).group(1)
                self.assertEqual(token1, token2)

                # Editor 1 saves first -> 302
                time.sleep(0.01)
                r1 = c1.post(
                    edit_url,
                    data={
                        "title": "Editor 1 Saved",
                        "description": "",
                        "tags": "",
                        "groups": [str(seeded["group_id"])],
                        "record_type": "material",
                        "expected_updated_at": token1,
                    },
                    allow_redirects=False,
                )
                self.assertEqual(r1.status_code, 302)

                # Editor 2 submits stale token -> HTTP 409 + conflict banner
                r2_conflict = c2.post(
                    edit_url,
                    data={
                        "title": "Editor 2 Stale",
                        "description": "",
                        "tags": "",
                        "groups": [str(seeded["group_id"])],
                        "record_type": "material",
                        "expected_updated_at": token2,
                    },
                    allow_redirects=False,
                )
                self.assertEqual(r2_conflict.status_code, 409)
                self.assertIn("conflict-banner", r2_conflict.text)
                self.assertIn("检测到并发编辑冲突", r2_conflict.text)
                self.assertIn("Editor 1 Saved", r2_conflict.text)

                # Editor 2 confirms force overwrite -> 302
                r2_force = c2.post(
                    edit_url,
                    data={
                        "title": "Editor 2 Forced",
                        "description": "",
                        "tags": "",
                        "groups": [str(seeded["group_id"])],
                        "record_type": "material",
                        "expected_updated_at": token2,
                        "force_overwrite": "1",
                    },
                    allow_redirects=False,
                )
                self.assertEqual(r2_force.status_code, 302)
                detail_resp = c1.get(f"/materials/{seeded['mat_id']}/")
                self.assertIn("Editor 2 Forced", detail_resp.text)

                # Folder rename 409 conflict + force_overwrite=1
                rename_url = f"/projects/{seeded['group_id']}/folders/{seeded['folder_id']}/rename/"
                fg1 = c1.get(rename_url)
                fg2 = c2.get(rename_url)
                ft1 = re.search(r'name="expected_updated_at"\s+value="([^"]+)"', fg1.text).group(1)
                ft2 = re.search(r'name="expected_updated_at"\s+value="([^"]+)"', fg2.text).group(1)

                time.sleep(0.01)
                fr1 = c1.post(
                    rename_url,
                    data={"name": "Folder By E1", "description": "", "expected_updated_at": ft1},
                    allow_redirects=False,
                )
                self.assertEqual(fr1.status_code, 302)

                fr2_conflict = c2.post(
                    rename_url,
                    data={"name": "Folder Stale E2", "description": "", "expected_updated_at": ft2},
                    allow_redirects=False,
                )
                self.assertEqual(fr2_conflict.status_code, 409)
                self.assertIn("conflict-banner", fr2_conflict.text)

                fr2_force = c2.post(
                    rename_url,
                    data={
                        "name": "Folder Forced E2",
                        "description": "",
                        "expected_updated_at": ft2,
                        "force_overwrite": "1",
                    },
                    allow_redirects=False,
                )
                self.assertEqual(fr2_force.status_code, 302)
            finally:
                c1.close()
                c2.close()

    # F16-T1-3
    def test_f16_t1_rq_async_worker_processes_upload_and_recovers_stale(self) -> None:
        with IsolatedSubprocessServer(debug=False, dev_sync_processing=False) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
from datetime import timedelta
from django.core.files.base import ContentFile
from django.utils import timezone
from library.models import Material, MaterialVersion, StoredFile, UploadBatch, UploadBatchItem

staff = SeedFactory.create_user("f16_rq_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("F16 RQ Group", members=[staff], managers=[staff], with_default_folder=True, created_by=staff)

# Seed a pending version for worker process_version verification
pending_mat, pending_ver = SeedFactory.create_material_with_version(
    title="Pending Worker Material",
    uploaded_by=staff,
    groups=[grp],
    file_name="worker_sample.txt",
    file_bytes=b"Async worker extracted verification text.",
    status=MaterialVersion.Status.PENDING,
)

# Seed a stale processing version + UploadBatchItem for /system/recover-stale/
stale_mat, stale_ver = SeedFactory.create_material_with_version(
    title="Stale Processing Sample",
    uploaded_by=staff,
    groups=[grp],
    file_name="stale_sample.txt",
    file_bytes=b"stale bytes",
    status=MaterialVersion.Status.PROCESSING,
)
MaterialVersion.objects.filter(pk=stale_ver.pk).update(updated_at=timezone.now() - timedelta(minutes=60))
batch = UploadBatch.objects.create(created_by=staff, title="Stale Batch")
batch_item = UploadBatchItem.objects.create(
    batch=batch,
    material=stale_mat,
    original_name="stale_sample.txt",
    status=MaterialVersion.Status.PROCESSING,
)
print(json.dumps({
    "staff": staff.username,
    "group_id": grp.pk,
    "pending_ver_id": pending_ver.pk,
    "pending_mat_id": pending_mat.pk,
    "stale_ver_id": stale_ver.pk,
    "batch_item_id": batch_item.pk,
}))
""",
                )
            )
            # Run worker task process_version on pending version
            worker_out = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
from library.models import MaterialVersion
from library.services.tasks import process_version
process_version(payload["pending_ver_id"])
v = MaterialVersion.objects.get(pk=payload["pending_ver_id"])
print(json.dumps({"status": v.status, "extracted": v.extracted_text}))
""",
                    extra_payload={"pending_ver_id": seeded["pending_ver_id"]},
                )
            )
            self.assertEqual(worker_out["status"], "ready")
            self.assertIn("Async worker extracted verification text.", worker_out["extracted"])

            c = srv.make_client()
            try:
                c.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)
                sys_before = c.get("/system/")
                self.assertEqual(sys_before.status_code, 200)
                self.assertIn("后台异步队列模式", sys_before.text)

                # Recover stale tasks via /system/recover-stale/
                rec1 = c.post("/system/recover-stale/", data={})
                self.assertEqual(rec1.status_code, 200)
                self.assertIn("已自动重置 1 个超时任务", rec1.text)

                stale_state = json.loads(
                    seed_in_subprocess_db(
                        srv,
                        """
import json
from library.models import MaterialVersion, UploadBatchItem
v = MaterialVersion.objects.get(pk=payload["stale_ver_id"])
bi = UploadBatchItem.objects.get(pk=payload["batch_item_id"])
print(json.dumps({"v_status": v.status, "v_err": v.error_message, "bi_status": bi.status}))
""",
                        extra_payload={
                            "stale_ver_id": seeded["stale_ver_id"],
                            "batch_item_id": seeded["batch_item_id"],
                        },
                    )
                )
                self.assertEqual(stale_state["v_status"], "failed")
                self.assertIn("后台处理超时", stale_state["v_err"])
                self.assertEqual(stale_state["bi_status"], "failed")

                rec2 = c.post("/system/recover-stale/", data={})
                self.assertEqual(rec2.status_code, 200)
                self.assertIn("当前没有超时停滞的处理任务", rec2.text)
            finally:
                c.close()

    # F16-T1-4
    def test_f16_t1_meilisearch_cjk_tokenization_and_outage_db_fallback(self) -> None:
        meili_httpd, meili_state, meili_url = _start_mock_meilisearch()
        try:
            with IsolatedSubprocessServer(
                debug=False,
                meili_enabled=True,
                meili_url=meili_url,
            ) as srv:
                seeded = json.loads(
                    seed_in_subprocess_db(
                        srv,
                        """
import json
from tests.e2e.harness import make_text_bytes
staff = SeedFactory.create_user("f16_meili_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
member = SeedFactory.create_user("f16_meili_member", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
grp_a = SeedFactory.create_group("F16 Meili Public-A", members=[staff, member], managers=[staff], created_by=staff)
grp_b = SeedFactory.create_group("F16 Meili Secret-B", members=[staff], managers=[staff], created_by=staff)

cjk_mat, _ = SeedFactory.create_material_with_version(
    title="基于钙钛矿太阳能电池的量子效率研究",
    description="中英文混合分词检索实验",
    tags="钙钛矿,量子效率",
    uploaded_by=staff,
    groups=[grp_a],
    file_name="cjk_perovskite.txt",
    file_bytes=make_text_bytes("cjk"),
    extracted_text="钙钛矿材料光电转换效率分析",
)
en_mat, _ = SeedFactory.create_material_with_version(
    title="Perovskite Solar Cell Characterization",
    description="English benchmark dataset",
    tags="perovskite,solar",
    uploaded_by=staff,
    groups=[grp_a],
    file_name="en_perovskite.txt",
    file_bytes=make_text_bytes("en"),
    extracted_text="Perovskite tandem measurements",
)
secret_mat, _ = SeedFactory.create_material_with_version(
    title="钙钛矿机密配方未授权记录",
    description="不可跨组泄露",
    tags="钙钛矿",
    uploaded_by=staff,
    groups=[grp_b],
    file_name="secret.txt",
    file_bytes=make_text_bytes("secret"),
    extracted_text="钙钛矿机密配方",
)
print(json.dumps({
    "staff": staff.username,
    "member": member.username,
    "cjk_title": cjk_mat.title,
    "en_title": en_mat.title,
    "secret_title": secret_mat.title,
}))
""",
                    )
                )
                c_staff = srv.make_client()
                c_member = srv.make_client()
                try:
                    c_staff.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)
                    c_member.login(seeded["member"], DEFAULT_E2E_PASSWORD, expect_success=True)

                    # Trigger /system/reindex/ to populate mock Meilisearch
                    reindex_resp = c_staff.post("/system/reindex/", data={})
                    self.assertEqual(reindex_resp.status_code, 200)
                    self.assertIn("已同步重建全文检索索引，共同步 3 条有效资料", reindex_resp.text)
                    self.assertIn("运行正常", reindex_resp.text)
                    self.assertEqual(meili_state.stats(), (3, 3))
                    self.assertEqual(meili_state.settings["localizedAttributes"][0]["locales"], ["cmn", "eng"])

                    # Search CJK & English via Meilisearch without leaking group B
                    for query, expected_title in [
                        ("钙钛矿", seeded["cjk_title"]),
                        ("Perovskite", seeded["en_title"]),
                    ]:
                        resp = c_member.get("/", params={"q": query})
                        self.assertEqual(resp.status_code, 200)
                        plain = re.sub(r"</?mark[^>]*>", "", resp.text)
                        self.assertIn(expected_title, plain)
                        self.assertNotIn(seeded["secret_title"], plain)
                    self.assertGreaterEqual(len(meili_state.search_requests), 2)

                    # Real TCP outage: stop mock Meilisearch and verify DB fallback + /system/ status
                    meili_httpd.shutdown()
                    meili_httpd.server_close()

                    health_resp = c_member.get("/health/")
                    self.assertEqual(health_resp.status_code, 200)

                    fallback_resp = c_member.get("/", params={"q": "钙钛矿"})
                    self.assertEqual(fallback_resp.status_code, 200)
                    fallback_plain = re.sub(r"</?mark[^>]*>", "", fallback_resp.text)
                    self.assertIn(seeded["cjk_title"], fallback_plain)
                    self.assertNotIn(seeded["secret_title"], fallback_plain)

                    sys_outage = c_staff.get("/system/")
                    self.assertEqual(sys_outage.status_code, 200)
                    self.assertIn("连接异常（已切换至数据库检索）", sys_outage.text)
                finally:
                    c_staff.close()
                    c_member.close()
        finally:
            try:
                meili_httpd.shutdown()
                meili_httpd.server_close()
            except Exception:
                pass

    # F16-T1-5
    def test_f16_t1_nginx_x_accel_redirect_and_range_streaming(self) -> None:
        payload_bytes = b"0123456789ABCDEF" * 16  # 256 bytes

        # 1) X-Accel-Redirect mode
        with IsolatedSubprocessServer(
            debug=False,
            extra_env={"NGINX_X_ACCEL_REDIRECT_PREFIX": "/internal-files"},
        ) as accel_srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    accel_srv,
                    """
import json
from tests.e2e.harness import make_pdf_bytes
staff = SeedFactory.create_user("f16_accel_user", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("F16 Accel Group", members=[staff], managers=[staff], created_by=staff)
bin_mat, _ = SeedFactory.create_material_with_version(
    title="Accel Binary Sample",
    uploaded_by=staff,
    groups=[grp],
    file_name="accel_sample.bin",
    file_bytes=bytes.fromhex(payload["hex"]),
)
pdf_mat, _ = SeedFactory.create_material_with_version(
    title="Accel PDF Sample",
    uploaded_by=staff,
    groups=[grp],
    file_name="accel_sample.pdf",
    file_bytes=make_pdf_bytes("Accel PDF"),
)
print(json.dumps({"user": staff.username, "bin_id": bin_mat.pk, "pdf_id": pdf_mat.pk}))
""",
                    extra_payload={"hex": payload_bytes.hex()},
                )
            )
            c = accel_srv.make_client()
            try:
                c.login(seeded["user"], DEFAULT_E2E_PASSWORD, expect_success=True)
                dl = c.get(f"/materials/{seeded['bin_id']}/download/")
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(dl.content, b"")
                self.assertTrue(dl.headers.get("X-Accel-Redirect", "").startswith("/internal-files/objects/"))
                self.assertEqual(dl.headers.get("Accept-Ranges"), "bytes")
                etag = dl.headers.get("ETag")
                self.assertTrue(bool(etag))

                r304 = c.get(f"/materials/{seeded['bin_id']}/download/", headers={"If-None-Match": etag})
                self.assertEqual(r304.status_code, 304)

                prev = c.get(f"/materials/{seeded['pdf_id']}/preview/content/")
                self.assertEqual(prev.status_code, 200)
                self.assertEqual(prev.content, b"")
                self.assertTrue(prev.headers.get("X-Accel-Redirect", "").startswith("/internal-files/objects/"))
                self.assertEqual(prev.headers.get("Content-Security-Policy"), _EXPECTED_SANDBOX_CSP)
            finally:
                c.close()

        # 2) Direct Django Range streaming (200 / 206 / 304 / 416)
        with IsolatedSubprocessServer(debug=False) as range_srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    range_srv,
                    """
import json
staff = SeedFactory.create_user("f16_range_user", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("F16 Range Group", members=[staff], managers=[staff], created_by=staff)
mat, _ = SeedFactory.create_material_with_version(
    title="Range Stream Sample",
    uploaded_by=staff,
    groups=[grp],
    file_name="range_sample.bin",
    file_bytes=bytes.fromhex(payload["hex"]),
)
print(json.dumps({"user": staff.username, "mat_id": mat.pk}))
""",
                    extra_payload={"hex": payload_bytes.hex()},
                )
            )
            c = range_srv.make_client()
            try:
                c.login(seeded["user"], DEFAULT_E2E_PASSWORD, expect_success=True)
                full = c.get(f"/materials/{seeded['mat_id']}/download/")
                self.assertEqual(full.status_code, 200)
                self.assertEqual(full.content, payload_bytes)
                etag = full.headers["ETag"]

                r206 = c.get(f"/materials/{seeded['mat_id']}/download/", headers={"Range": "bytes=0-127"})
                self.assertEqual(r206.status_code, 206)
                self.assertEqual(r206.headers.get("Content-Range"), "bytes 0-127/256")
                self.assertEqual(r206.content, payload_bytes[:128])

                r_suffix = c.get(f"/materials/{seeded['mat_id']}/download/", headers={"Range": "bytes=-16"})
                self.assertEqual(r_suffix.status_code, 206)
                self.assertEqual(r_suffix.headers.get("Content-Range"), "bytes 240-255/256")
                self.assertEqual(r_suffix.content, payload_bytes[-16:])

                r304 = c.get(f"/materials/{seeded['mat_id']}/download/", headers={"If-None-Match": etag})
                self.assertEqual(r304.status_code, 304)

                r416 = c.get(f"/materials/{seeded['mat_id']}/download/", headers={"Range": "bytes=999999-"})
                self.assertEqual(r416.status_code, 416)
                self.assertEqual(r416.headers.get("Content-Range"), "bytes */256")
            finally:
                c.close()

    # F16-T2-1
    def test_f16_t2_x_accel_redirect_path_traversal_blocked(self) -> None:
        with IsolatedSubprocessServer(
            debug=False,
            extra_env={"NGINX_X_ACCEL_REDIRECT_PREFIX": "/internal-files"},
        ) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import hashlib, json
from pathlib import Path
from django.conf import settings
from library.models import Material, MaterialVersion, StoredFile
from tests.e2e.harness import make_pdf_bytes

staff = SeedFactory.create_user("f16_trav_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("F16 Trav Group", members=[staff], managers=[staff], created_by=staff)

# Create real secret file in MEDIA_ROOT so traversal resolution would succeed on disk if not blocked
pdf_bytes = make_pdf_bytes("Traversal Guard")
secret_target = Path(settings.MEDIA_ROOT) / "secret.pdf"
secret_target.parent.mkdir(parents=True, exist_ok=True)
secret_target.write_bytes(pdf_bytes)
(Path(settings.MEDIA_ROOT) / "objects").mkdir(parents=True, exist_ok=True)

mat_ids = []
for idx, unsafe_name in enumerate(["objects/../secret.pdf", r"objects\\..\\secret.pdf"]):
    digest = hashlib.sha256(f"{unsafe_name}-{idx}".encode()).hexdigest()
    sf = StoredFile.objects.create(sha256=digest, file_size=len(pdf_bytes), content_type="application/pdf")
    StoredFile.objects.filter(pk=sf.pk).update(file=unsafe_name)
    mat = Material.objects.create(title=f"Traversal {idx}", uploaded_by=staff)
    mat.groups.add(grp)
    ver = MaterialVersion.objects.create(
        material=mat,
        version_number=1,
        original_file=unsafe_name,
        stored_file=sf,
        original_name=f"trav_{idx}.pdf",
        extension=".pdf",
        content_type="application/pdf",
        file_size=len(pdf_bytes),
        sha256=digest,
        status=MaterialVersion.Status.READY,
        created_by=staff,
    )
    mat.current_version = ver
    mat.save(update_fields=["current_version"])
    mat_ids.append(mat.pk)

print(json.dumps({"user": staff.username, "mat_ids": mat_ids}))
""",
                )
            )
            c = srv.make_client()
            try:
                c.login(seeded["user"], DEFAULT_E2E_PASSWORD, expect_success=True)
                for mat_id in seeded["mat_ids"]:
                    dl = c.get(f"/materials/{mat_id}/download/", allow_redirects=False)
                    self.assertNotIn("X-Accel-Redirect", dl.headers)
                    prev = c.get(f"/materials/{mat_id}/preview/content/", allow_redirects=False)
                    self.assertNotIn("X-Accel-Redirect", prev.headers)
            finally:
                c.close()

    # F16-T2-2
    def test_f16_t2_invalid_and_unsatisfiable_range_headers_416(self) -> None:
        with IsolatedSubprocessServer(debug=False) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
from tests.e2e.harness import make_pdf_bytes
staff = SeedFactory.create_user("f16_416_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("F16 416 Group", members=[staff], managers=[staff], created_by=staff)
pdf_bytes = make_pdf_bytes("Range 416 PDF")
mat, _ = SeedFactory.create_material_with_version(
    title="Range 416 Sample",
    uploaded_by=staff,
    groups=[grp],
    file_name="range416.pdf",
    file_bytes=pdf_bytes,
)
print(json.dumps({"user": staff.username, "mat_id": mat.pk, "size": len(pdf_bytes)}))
""",
                )
            )
            c = srv.make_client()
            try:
                c.login(seeded["user"], DEFAULT_E2E_PASSWORD, expect_success=True)
                expected_cr = f"bytes */{seeded['size']}"
                for bad_range in ("bytes=999999999-", "bytes=abc-def", "bytes=50-10", "bytes=-0", "bytes=-"):
                    dl = c.get(f"/materials/{seeded['mat_id']}/download/", headers={"Range": bad_range})
                    self.assertEqual(dl.status_code, 416, f"Download Range {bad_range!r}")
                    self.assertEqual(dl.headers.get("Content-Range"), expected_cr)
                    self.assertEqual(dl.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(dl.headers.get("Cache-Control"), "private, no-store")

                    prev = c.get(f"/materials/{seeded['mat_id']}/preview/content/", headers={"Range": bad_range})
                    self.assertEqual(prev.status_code, 416, f"Preview Range {bad_range!r}")
                    self.assertEqual(prev.headers.get("Content-Range"), expected_cr)
                    self.assertEqual(prev.headers.get("Content-Security-Policy"), _EXPECTED_SANDBOX_CSP)
            finally:
                c.close()

    # F16-T2-3
    def test_f16_t2_rq_queue_depth_backpressure_limit(self) -> None:
        fake_redis = _FakeRedisBackpressureServer(queue_depth=5)
        try:
            with IsolatedSubprocessServer(
                debug=False,
                dev_sync_processing=False,
                extra_env={
                    "REDIS_URL": fake_redis.url,
                    "RQ_MAX_QUEUE_DEPTH": "3",
                },
            ) as srv:
                seeded = json.loads(
                    seed_in_subprocess_db(
                        srv,
                        """
import json
staff = SeedFactory.create_user("f16_bp_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("F16 Backpressure Group", members=[staff], managers=[staff], with_default_folder=True, created_by=staff)
print(json.dumps({"user": staff.username, "group_id": grp.pk}))
""",
                    )
                )
                c = srv.make_client()
                try:
                    c.login(seeded["user"], DEFAULT_E2E_PASSWORD, expect_success=True)
                    upload_resp = c.upload_files(
                        files=[("files", ("backpressure.txt", b"Backpressure payload", "text/plain"))],
                        data={
                            "title": "Backpressure Material",
                            "description": "Tests RQ_MAX_QUEUE_DEPTH backpressure",
                            "tags": "rq,backpressure",
                            "groups": [str(seeded["group_id"])],
                            "record_type": "material",
                        },
                        allow_redirects=False,
                    )
                    self.assertEqual(upload_resp.status_code, 302)

                    state = json.loads(
                        seed_in_subprocess_db(
                            srv,
                            """
import json
from library.models import Material
m = Material.objects.get(title="Backpressure Material")
v = m.current_version
print(json.dumps({"mat_id": m.pk, "status": v.status, "error": v.error_message}))
""",
                        )
                    )
                    self.assertEqual(state["status"], "failed")
                    self.assertIn("后台处理队列繁忙", state["error"])

                    detail = c.get(f"/materials/{state['mat_id']}/")
                    self.assertEqual(detail.status_code, 200)
                    self.assertIn("后台处理队列繁忙", detail.text)
                    self.assertIn("下载原件", detail.text)
                    self.assertTrue(any("LLEN" in cmd for cmd in fake_redis.commands))
                finally:
                    c.close()
        finally:
            fake_redis.stop()

    # F16-T2-4
    def test_f16_t2_nginx_direct_internal_files_access_returns_404(self) -> None:
        # 1) Verify Nginx configuration blocks direct client requests to /internal-files/ via `internal;`
        nginx_conf = (REPO_ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
        internal_block = re.search(r"location\s+/internal-files/\s*\{([^}]+)\}", nginx_conf, re.S)
        self.assertIsNotNone(internal_block)
        self.assertIn("internal;", internal_block.group(1))
        self.assertIn("alias /app/data/files/;", internal_block.group(1))

        # 2) Verify Django itself returns 404 on direct /internal-files/ requests even when accel prefix is enabled
        with IsolatedSubprocessServer(
            debug=False,
            extra_env={"NGINX_X_ACCEL_REDIRECT_PREFIX": "/internal-files"},
        ) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
staff = SeedFactory.create_user("f16_int_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("F16 Internal Group", members=[staff], managers=[staff], created_by=staff)
mat, ver = SeedFactory.create_material_with_version(
    title="Internal Protected File",
    uploaded_by=staff,
    groups=[grp],
    file_name="protected.txt",
    file_bytes=b"protected-bytes",
)
print(json.dumps({"user": staff.username, "relpath": ver.stored_file.file.name}))
""",
                )
            )
            c = srv.make_client()
            try:
                anon_resp = c.get(f"/internal-files/{seeded['relpath']}")
                self.assertEqual(anon_resp.status_code, 404)
                c.login(seeded["user"], DEFAULT_E2E_PASSWORD, expect_success=True)
                auth_resp = c.get(f"/internal-files/{seeded['relpath']}")
                self.assertEqual(auth_resp.status_code, 404)
            finally:
                c.close()

    # F16-T2-5
    def test_f16_t2_nginx_auth_rate_limit_429_and_client_max_body(self) -> None:
        # 1) Verify deploy/nginx.conf rate limit (429) & client_max_body_size (1050m)
        nginx_conf = (REPO_ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
        self.assertIn("map $request_method $limit_post_key", nginx_conf)
        self.assertIn("limit_req_zone $limit_post_key zone=login_limit:10m rate=10r/m;", nginx_conf)
        self.assertIn("limit_req_zone $limit_post_key zone=account_limit:10m rate=10r/m;", nginx_conf)
        self.assertIn("error_page 429 @rate_limited;", nginx_conf)
        self.assertIn("limit_req_status 429;", nginx_conf)
        self.assertIn("client_max_body_size 1050m;", nginx_conf)
        self.assertIn("limit_req zone=login_limit burst=5 nodelay;", nginx_conf)

        # 2) Verify scripts/verify_topology.sh --help exits 0 cleanly
        help_proc = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "verify_topology.sh"), "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("Usage: scripts/verify_topology.sh", help_proc.stdout)

        # 3) Verify live Django /login/ throttle 429 and upload body limit without crashing
        with IsolatedSubprocessServer(
            debug=False,
            login_throttle_limit=3,
            max_batch_upload_size=64,
        ) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
SeedFactory.create_user("f16_throttle_user", password=DEFAULT_E2E_PASSWORD, is_staff=False, must_change_password=False)
up_user = SeedFactory.create_user("f16_upload_user", password=DEFAULT_E2E_PASSWORD, is_staff=False, must_change_password=False)
grp = SeedFactory.create_group("F16 Body Limit Group", members=[up_user], with_default_folder=True, created_by=up_user)
print(json.dumps({"group_id": grp.pk}))
""",
                )
            )
            c = srv.make_client()
            c_up = srv.make_client()
            try:
                for _ in range(3):
                    bad = c.login("f16_throttle_user", "Wrong-Password-!999", expect_success=False)
                    self.assertEqual(bad.status_code, 200)
                throttled = c.login("f16_throttle_user", "Wrong-Password-!999", expect_success=False)
                self.assertEqual(throttled.status_code, 429)
                self.assertIn("登录尝试过于频繁", throttled.text)

                c_up.login("f16_upload_user", DEFAULT_E2E_PASSWORD, expect_success=True)
                oversize = c_up.upload_files(
                    files=[("files", ("over_limit_64b.txt", b"A" * 128, "text/plain"))],
                    data={
                        "groups": [str(seeded["group_id"])],
                        "record_type": "material",
                    },
                )
                self.assertEqual(oversize.status_code, 200)
                self.assertIn("超过 64 B 上限", oversize.text)

                # Server remains healthy after 429 and upload rejection
                health = c.get("/health/")
                self.assertEqual(health.status_code, 200)
            finally:
                c.close()
                c_up.close()
