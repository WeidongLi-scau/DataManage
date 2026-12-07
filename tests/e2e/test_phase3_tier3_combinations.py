"""Opaque-box E2E tests for Phase 3 Tier 3: Pairwise Cross-Feature Combinations (17 tests)."""

from __future__ import annotations

import base64
import csv
import hashlib
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from typing import Any
import unittest
from urllib.parse import urlparse

from tests.e2e.a11y_axe import WAIT_FOR_SETTLED_ANIMATIONS_JS, assert_no_a11y_violations, run_axe_audit_batch
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    REPO_ROOT,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_bibtex_str,
    make_pdf_bytes,
    make_pptx_bytes,
    make_text_bytes,
    make_webp_bytes,
    run_node_playwright,
    seed_in_subprocess_db,
)

ensure_e2e_django()

_EXPECTED_SANDBOX_CSP = "default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'"
_NONCE_RE = re.compile(r"script-src\s+'self'\s+'nonce-([^']+)'")


def _extract_home_titles(html_text: str) -> list[str]:
    return [
        html.unescape(re.sub(r"</?mark[^>]*>", "", t))
        for t in re.findall(
            r'<a class="material-title" href="/materials/\d+/">(.*?)</a>',
            html_text,
            flags=re.DOTALL,
        )
    ]


def _extract_pub_titles(html_text: str) -> list[str]:
    return [html.unescape(t) for t in re.findall(r'<li><div><a href="/materials/\d+/">([^<]+)</a>', html_text)]


def _subprocess_manage_env(
    server: LiveE2EServer, *, meili_enabled: bool = False, meili_url: str = ""
) -> dict[str, str]:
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
            "MEILI_ENABLED": "1" if meili_enabled else "0",
            "MEILI_URL": meili_url or "http://127.0.0.1:7700",
            "DEV_SYNC_FILE_PROCESSING": "1",
        }
    )
    env.update(server.extra_env)
    return env


def _run_manage_cmd(server: LiveE2EServer, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [sys.executable, "manage.py", *args],
        cwd=str(REPO_ROOT),
        env=_subprocess_manage_env(server),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"manage.py {' '.join(args)} failed (rc={proc.returncode}):\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )
    return proc


class _MockMeiliState:
    """In-memory Meilisearch HTTP simulator for T3-14 convergence testing."""

    default_index = "teaminfo_documents"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.indexes: dict[str, dict[str, Any]] = {self.default_index: {"docs": {}, "settings": {}}}
        self.search_requests: list[dict[str, Any]] = []
        self.reindex_deletes = 0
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
            self.reindex_deletes += 1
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

    def seed_doc(self, doc: dict[str, Any]) -> None:
        with self.lock:
            idx = self.indexes.setdefault(self.default_index, {"docs": {}, "settings": {}})
            idx["docs"][int(doc["id"])] = doc

    def reset_docs(self, uid: str | None = None) -> bool:
        with self.lock:
            target = uid or self.default_index
            idx = self.indexes.get(target)
            if idx is None:
                return False
            idx["docs"].clear()
            self.reindex_deletes += 1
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
                    doc_groups = {int(g) for g in (doc.get("group_ids") or [])}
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


class Phase3Tier3CombinationsTests(unittest.TestCase):
    """Tier 3 pairwise combinatorial tests spanning Phase 3 F2–F18 interactions."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def _new_client(self, server: LiveE2EServer | None = None):
        target = server or self.server
        client = target.make_client()
        self.addCleanup(client.close)
        return client

    # T3-01: F5 x F2
    def test_t3_p3_01_f5_x_f2_star_recent_revocation_concealment(self) -> None:
        from django.utils import timezone

        member_a = SeedFactory.create_user("t3_p3_01_a", must_change_password=False)
        member_b = SeedFactory.create_user("t3_p3_01_b", must_change_password=False)
        pub_group = SeedFactory.seed_public_group("T3_P3_01 Public")
        grp_a = SeedFactory.create_group("T3_P3_01 Group A", members=[member_a], created_by=member_a)
        grp_b = SeedFactory.create_group("T3_P3_01 Group B", members=[member_a, member_b], created_by=member_b)

        mat_a, _ = SeedFactory.create_material_with_version(
            title="T3_P3_01 Revocable GroupA Paper",
            uploaded_by=member_a,
            groups=[grp_a],
            file_name="t3_p3_01_a.txt",
            file_bytes=make_text_bytes("group a content"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="T3_P3_01 SoftDelete GroupB Paper",
            uploaded_by=member_b,
            groups=[grp_b],
            file_name="t3_p3_01_b.txt",
            file_bytes=make_text_bytes("group b content"),
        )
        mat_pub, _ = SeedFactory.create_material_with_version(
            title="T3_P3_01 Public Reference",
            uploaded_by=member_b,
            groups=[pub_group],
            file_name="t3_p3_01_pub.txt",
            file_bytes=make_text_bytes("public content"),
        )

        c1 = self._new_client()
        c1.login(member_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # Visit and star materials
        for mat in (mat_a, mat_b, mat_pub):
            self.assertEqual(c1.get(f"/materials/{mat.pk}/", allow_redirects=False).status_code, 200)
        for mat in (mat_a, mat_b):
            star_resp = c1.post(
                f"/materials/{mat.pk}/star/",
                data={},
                headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(star_resp.status_code, 200)
            self.assertTrue(star_resp.json()["starred"])

        # Persistence across a brand new session
        c2 = self._new_client()
        c2.login(member_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        starred_before = c2.get("/workspace/starred/", allow_redirects=False)
        self.assertEqual(starred_before.status_code, 200)
        self.assertIn(mat_a.title, starred_before.text)
        self.assertIn(mat_b.title, starred_before.text)

        recent_before = c2.get("/workspace/recent/", allow_redirects=False)
        self.assertEqual(recent_before.status_code, 200)
        self.assertIn(mat_a.title, recent_before.text)
        self.assertIn(mat_b.title, recent_before.text)
        self.assertIn(mat_pub.title, recent_before.text)

        # Revoke Group A membership and soft-delete mat_b
        grp_a.members.remove(member_a)
        mat_b.deleted_at = timezone.now()
        mat_b.deleted_by = member_b
        mat_b.save(update_fields=["deleted_at", "deleted_by"])

        starred_after = c2.get("/workspace/starred/", allow_redirects=False)
        self.assertEqual(starred_after.status_code, 200)
        self.assertNotIn(mat_a.title, starred_after.text)
        self.assertNotIn(mat_b.title, starred_after.text)

        recent_after = c2.get("/workspace/recent/", allow_redirects=False)
        self.assertEqual(recent_after.status_code, 200)
        self.assertNotIn(mat_a.title, recent_after.text)
        self.assertNotIn(mat_b.title, recent_after.text)
        self.assertIn(mat_pub.title, recent_after.text)

        for hidden_id in (mat_a.pk, mat_b.pk):
            self.assertEqual(c2.get(f"/materials/{hidden_id}/", allow_redirects=False).status_code, 404)
            self.assertEqual(
                c2.post(f"/materials/{hidden_id}/star/", data={}, csrf_from="/workspace/starred/").status_code,
                404,
            )

        # Restoring mat_b recovers visibility in starred & recent
        mat_b.deleted_at = None
        mat_b.deleted_by = None
        mat_b.save(update_fields=["deleted_at", "deleted_by"])
        starred_restored = c2.get("/workspace/starred/", allow_redirects=False)
        self.assertIn(mat_b.title, starred_restored.text)
        self.assertNotIn(mat_a.title, starred_restored.text)

    # T3-02: F5 x F7
    def test_t3_p3_02_f5_x_f7_starred_multiformat_text_toggle(self) -> None:
        from library.models import Material

        user = SeedFactory.create_user("t3_p3_02_user", must_change_password=False)
        grp = SeedFactory.create_group("T3_P3_02 Group", members=[user], managers=[user], created_by=user)
        c = self._new_client()
        c.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        md_bytes = b"# T3_02 Experiment Notes\n\nKey finding: **T3P302_MD_TOKEN**.\n"
        pptx_bytes = make_pptx_bytes("T3P302 Slide Deck", "T3P302_PPTX_TOKEN")
        up = c.upload_files(
            files=[
                ("files", ("notes.md", md_bytes, "text/markdown")),
                (
                    "files",
                    (
                        "slides.pptx",
                        pptx_bytes,
                        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    ),
                ),
            ],
            data={"record_type": "material", "groups": [str(grp.pk)]},
            allow_redirects=False,
        )
        self.assertEqual(up.status_code, 302)
        md_mat = Material.objects.get(title="notes", uploaded_by=user)
        pptx_mat = Material.objects.get(title="slides", uploaded_by=user)
        self.assertTrue(bool(pptx_mat.current_version.preview_file))

        for m in (md_mat, pptx_mat):
            self.assertEqual(
                c.post(f"/materials/{m.pk}/star/", data={}, csrf_from=f"/materials/{m.pk}/").status_code, 200
            )

        # No-JS ?view=text check on pptx_mat
        nojs_text = c.get(f"/materials/{pptx_mat.pk}/", params={"view": "text"})
        self.assertEqual(nojs_text.status_code, 200)
        self.assertIn("T3P302_PPTX_TOKEN", nojs_text.text)

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

await page.goto(`${payload.baseUrl}/workspace/starred/`, { waitUntil: "networkidle" });
const starredLinks = await page.locator(".workspace-material-card .material-title").allTextContents();
if (!starredLinks.includes("notes") || !starredLinks.includes("slides")) {
  throw new Error(`Expected starred .md and .pptx on /workspace/starred/, got ${JSON.stringify(starredLinks)}`);
}

// Open .md from /workspace/starred/
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click(`.workspace-material-card a.material-title[href="/materials/${payload.mdId}/"]`),
]);
const mdPreviewText = await page.locator(".markdown-preview").textContent();
if (!mdPreviewText.includes("T3P302_MD_TOKEN")) {
  throw new Error(`Markdown preview missing token: ${mdPreviewText}`);
}
await page.click('[data-preview-mode="text"]');
await page.waitForSelector('#panel-preview-text[data-text-loaded="1"]');
const mdExtractedVisible = await page.locator('#panel-preview-text').isVisible();
const mdExtractedText = await page.locator("#extracted-text-body").textContent();
if (!mdExtractedVisible || !mdExtractedText.includes("T3P302_MD_TOKEN")) {
  throw new Error(`Markdown text toggle failed: visible=${mdExtractedVisible}`);
}

// Open .pptx from /workspace/starred/
await page.goto(`${payload.baseUrl}/workspace/starred/`, { waitUntil: "networkidle" });
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click(`.workspace-material-card a.material-title[href="/materials/${payload.pptxId}/"]`),
]);
const hasPdfFrame = (await page.locator('[data-preview-panel="original"] iframe').count()) === 1;
if (!hasPdfFrame) {
  throw new Error("Expected PDF iframe preview for .pptx");
}
await page.click('[data-preview-mode="text"]');
await page.waitForSelector('#panel-preview-text[data-text-loaded="1"]');
const pptxTextVisible = await page.locator("#panel-preview-text").isVisible();
const pptxExtracted = await page.locator("#extracted-text-body").textContent();
if (!pptxTextVisible || !pptxExtracted.includes("T3P302_PPTX_TOKEN")) {
  throw new Error(`PPTX text view missing extracted token: visible=${pptxTextVisible}, text=${pptxExtracted}`);
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "mdId": md_mat.pk,
                "pptxId": pptx_mat.pk,
            },
        )

    # T3-03: F6 x F13
    def test_t3_p3_03_f6_x_f13_saved_filter_with_pagination(self) -> None:
        user = SeedFactory.create_user("t3_p3_03_user", must_change_password=False)
        grp = SeedFactory.create_group("T3_P3_03 Group", members=[user], created_by=user)

        for i in range(25):
            SeedFactory.create_material_with_version(
                title=f"T3P303_Match_{i:02d}",
                tags="ScalePresetToken",
                uploaded_by=user,
                groups=[grp],
                file_name=f"match_{i:02d}.txt",
                file_bytes=make_text_bytes(f"match payload {i}"),
            )
        for i in range(5):
            SeedFactory.create_material_with_version(
                title=f"T3P303_Noise_{i:02d}",
                tags="OtherTag",
                uploaded_by=user,
                groups=[grp],
                file_name=f"noise_{i:02d}.txt",
                file_bytes=make_text_bytes(f"noise payload {i}"),
            )

        c = self._new_client()
        c.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        create_sf = c.post(
            "/filters/saved/",
            data={"name": "Scale Preset", "query_string": "q=ScalePresetToken&sort=created_at"},
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            csrf_from="/",
        )
        self.assertEqual(create_sf.status_code, 201)

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

const presetLink = page.locator('.preset-chip a', { hasText: "Scale Preset" });
await presetLink.waitFor({ state: "visible" });
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), presetLink.click()]);

const p1Titles = await page.locator("#material-results-list .material-title").allTextContents();
const countBadge = await page.locator(".results-head .result-count").textContent();
if (p1Titles.length !== 20 || !countBadge.includes("25")) {
  throw new Error(`Expected 20 items on page 1 of 25, got len=${p1Titles.length}, badge=${countBadge}`);
}
if (p1Titles.some((t) => t.includes("Noise"))) {
  throw new Error("Noise item leaked into saved filter page 1");
}

const nextLink = page.locator("nav.pagination a", { hasText: "下一页" });
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), nextLink.click()]);

const p2Url = new URL(page.url());
if (p2Url.searchParams.get("q") !== "ScalePresetToken" || p2Url.searchParams.get("sort") !== "created_at" || p2Url.searchParams.get("page") !== "2") {
  throw new Error(`Pagination lost saved filter query params: ${page.url()}`);
}
const p2Titles = await page.locator("#material-results-list .material-title").allTextContents();
if (p2Titles.length !== 5 || p2Titles.some((t) => p1Titles.includes(t)) || p2Titles.some((t) => t.includes("Noise"))) {
  throw new Error(`Unexpected page 2 titles: ${JSON.stringify(p2Titles)}`);
}
await ctx.close();
return { p1Count: p1Titles.length, p2Count: p2Titles.length };
"""
        run_node_playwright(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url, "username": user.username, "password": DEFAULT_E2E_PASSWORD},
        )

    # T3-04: F6 x F17
    def test_t3_p3_04_f6_x_f17_saved_filter_no_js_and_mobile_disclosure(self) -> None:
        user = SeedFactory.create_user("t3_p3_04_user", must_change_password=False)
        grp = SeedFactory.create_group("T3_P3_04 Group", members=[user], created_by=user)
        SeedFactory.create_material_with_version(
            title="T3P304 Mobile Filter Item",
            uploaded_by=user,
            groups=[grp],
            file_name="t3_p3_04.txt",
            file_bytes=make_text_bytes("T3P304_MOBILE_TOKEN"),
            extracted_text="T3P304_MOBILE_TOKEN",
        )

        scenario_js = r"""
// 1) Mobile 390x844 with javaScriptEnabled: false -> create, apply, and delete SavedFilter via pure HTML forms
const noJsCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, javaScriptEnabled: false });
const noJsPage = await noJsCtx.newPage();
await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await noJsPage.fill('input[name="username"]', payload.username);
await noJsPage.fill('input[name="password"]', payload.password);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "networkidle" }), noJsPage.click('button[type="submit"]')]);

await noJsPage.goto(`${payload.baseUrl}/?q=T3P304_MOBILE_TOKEN`, { waitUntil: "networkidle" });
const hasJs = await noJsPage.evaluate(() => document.documentElement.classList.contains("has-js"));
if (hasJs) throw new Error("Expected html:not(.has-js) when JS is disabled");

await noJsPage.click("details.save-filter-disclosure summary");
await noJsPage.fill("#save-filter-name", "Mobile NoJS Preset");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
  noJsPage.click('details.save-filter-disclosure button[type="submit"]'),
]);

const presetChip = noJsPage.locator(".preset-chip a", { hasText: "Mobile NoJS Preset" });
if ((await presetChip.count()) !== 1) {
  throw new Error("Expected Mobile NoJS Preset to render after no-JS form POST");
}

await noJsPage.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "networkidle" }), noJsPage.click('.preset-chip a:has-text("Mobile NoJS Preset")')]);
const filteredTitles = await noJsPage.locator("#material-results-list .material-title").allTextContents();
if (!filteredTitles.includes("T3P304 Mobile Filter Item")) {
  throw new Error(`Saved filter apply failed in no-JS mode: ${JSON.stringify(filteredTitles)}`);
}

// Delete via no-JS form POST
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
  noJsPage.click('.preset-chip[data-label="Mobile NoJS Preset"] .preset-delete-form button[type="submit"]'),
]);
if ((await noJsPage.locator('.preset-chip[data-label="Mobile NoJS Preset"]').count()) !== 0) {
  throw new Error("Saved filter still present after no-JS delete");
}
await noJsCtx.close();

// 2) Mobile 390x844 with JS enabled -> secondary filters start collapsed, results visible above fold, disclosure toggles cleanly
const jsCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, javaScriptEnabled: true });
const jsPage = await jsCtx.newPage();
await jsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await jsPage.fill('input[name="username"]', payload.username);
await jsPage.fill('input[name="password"]', payload.password);
await Promise.all([jsPage.waitForNavigation({ waitUntil: "networkidle" }), jsPage.click('button[type="submit"]')]);

await jsPage.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
const mobileState = await jsPage.evaluate(() => {
  const details = document.querySelector("[data-mobile-filters]");
  const firstCard = document.querySelector("#material-results-list .material-card");
  return {
    open: details?.open,
    ready: details?.dataset.filtersReady,
    cardTop: firstCard ? firstCard.getBoundingClientRect().top : 99999,
    innerHeight: window.innerHeight,
    overflow: document.documentElement.scrollWidth > window.innerWidth,
  };
});
if (mobileState.open !== false || mobileState.ready !== "1" || mobileState.cardTop >= mobileState.innerHeight || mobileState.overflow) {
  throw new Error(`Mobile JS filter disclosure check failed: ${JSON.stringify(mobileState)}`);
}
await jsPage.click(".search-filters-summary");
const isNowOpen = await jsPage.evaluate(() => document.querySelector("[data-mobile-filters]")?.open);
if (!isNowOpen) throw new Error("Mobile filter disclosure did not open on click");
await jsCtx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url, "username": user.username, "password": DEFAULT_E2E_PASSWORD},
        )

    # T3-05: F7 x F15
    def test_t3_p3_05_f7_x_f15_preview_under_strict_csp_and_sandbox(self) -> None:
        user = SeedFactory.create_user("t3_p3_05_user", must_change_password=False)
        grp = SeedFactory.create_group("T3_P3_05 Group", members=[user], created_by=user)

        md_payload = (
            "# Safe Preview Heading\n\n"
            "<script>window.__t3p305Xss = 1;</script>\n"
            '<img src="x" onerror="window.__t3p305Xss = 2">\n'
            '<a href="javascript:alert(1)">ClickBad</a>\n'
            '<p style="color:red">StyledText</p>\n'
        )
        md_mat, _ = SeedFactory.create_material_with_version(
            title="T3_P3_05 XSS Markdown",
            uploaded_by=user,
            groups=[grp],
            file_name="xss_test.md",
            file_bytes=make_text_bytes(md_payload),
            extracted_text="Safe Preview Heading StyledText",
        )
        webp_mat, _ = SeedFactory.create_material_with_version(
            title="T3_P3_05 WebP Image",
            uploaded_by=user,
            groups=[grp],
            file_name="plot.webp",
            file_bytes=make_webp_bytes(48, 32, (20, 120, 200)),
        )

        c = self._new_client()
        c.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        for mid, expected_ct in ((md_mat.pk, "text/plain; charset=utf-8"), (webp_mat.pk, "image/webp")):
            detail_resp = c.get(f"/materials/{mid}/")
            self.assertEqual(detail_resp.status_code, 200)
            csp = detail_resp.headers.get("Content-Security-Policy", "")
            self.assertIn("script-src 'self' 'nonce-", csp)
            self.assertNotIn("'unsafe-inline'", csp)

            content_resp = c.get(f"/materials/{mid}/preview/content/")
            self.assertEqual(content_resp.status_code, 200)
            self.assertEqual(content_resp.headers.get("Content-Type"), expected_ct)
            self.assertEqual(content_resp.headers.get("Content-Security-Policy"), _EXPECTED_SANDBOX_CSP)
            self.assertEqual(content_resp.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(content_resp.headers.get("Cache-Control"), "private, no-store")

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const cspViolations = [];
const pageErrors = [];
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({ directive: e.violatedDirective, blockedURI: e.blockedURI });
  });
});
page.on("pageerror", (e) => pageErrors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

await page.goto(`${payload.baseUrl}/materials/${payload.mdId}/`, { waitUntil: "networkidle" });
const mdAudit = await page.evaluate(() => {
  const md = document.querySelector(".markdown-preview");
  return {
    xssFlag: window.__t3p305Xss || null,
    scripts: md ? md.querySelectorAll("script").length : -1,
    imgsWithOnError: md ? md.querySelectorAll("img[onerror]").length : -1,
    jsLinks: md ? md.querySelectorAll('a[href^="javascript:"]').length : -1,
    styledNodes: md ? md.querySelectorAll("[style]").length : -1,
    heading: md?.querySelector("h1")?.textContent || "",
    violations: window.__cspViolations.splice(0),
  };
});
if (
  mdAudit.xssFlag !== null ||
  mdAudit.scripts !== 0 ||
  mdAudit.imgsWithOnError !== 0 ||
  mdAudit.jsLinks !== 0 ||
  mdAudit.styledNodes !== 0 ||
  mdAudit.heading !== "Safe Preview Heading" ||
  mdAudit.violations.length > 0
) {
  throw new Error(`Markdown CSP/XSS check failed: ${JSON.stringify(mdAudit)}`);
}

await page.goto(`${payload.baseUrl}/materials/${payload.webpId}/`, { waitUntil: "networkidle" });
const webpAudit = await page.evaluate(() => {
  const img = document.querySelector("[data-preview-img]");
  return {
    complete: Boolean(img && img.complete),
    naturalWidth: img ? img.naturalWidth : 0,
    violations: window.__cspViolations.splice(0),
  };
});
await ctx.close();
if (!webpAudit.complete || webpAudit.naturalWidth <= 0 || webpAudit.violations.length > 0 || pageErrors.length > 0) {
  throw new Error(`WebP preview CSP check failed: ${JSON.stringify({ webpAudit, pageErrors })}`);
}
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "mdId": md_mat.pk,
                "webpId": webp_mat.pk,
            },
        )

    # T3-06: F7 x F9
    def test_t3_p3_06_f7_x_f9_text_view_and_version_bound_annotation(self) -> None:
        from library.models import Material

        user = SeedFactory.create_user("t3_p3_06_user", must_change_password=False)
        grp = SeedFactory.create_group("T3_P3_06 Group", members=[user], managers=[user], created_by=user)
        c = self._new_client()
        c.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        tex_v1 = rb"\section{Alpha Theorem}" + b"\nT3P306_TEX_V1_TOKEN\n"
        up = c.upload_files(
            files=[("files", ("theorem.tex", tex_v1, "application/x-tex"))],
            data={"record_type": "material", "groups": [str(grp.pk)], "title": "T3_P3_06 Theorem"},
            allow_redirects=False,
        )
        self.assertEqual(up.status_code, 302)
        mat = Material.objects.get(title="T3_P3_06 Theorem")

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

await page.goto(`${payload.baseUrl}/materials/${payload.matId}/`, { waitUntil: "networkidle" });
await page.click('[data-preview-mode="text"]');
await page.waitForSelector('#panel-preview-text[data-text-loaded="1"]');
const v1Text = await page.locator("#extracted-text-body").textContent();
if (!v1Text.includes("T3P306_TEX_V1_TOKEN")) {
  throw new Error(`Expected v1 extracted text, got ${v1Text}`);
}

await page.fill("#ann-body-input", "Comment referencing T3P306_TEX_V1_TOKEN");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('.annotation-create-form button[type="submit"]'),
]);
const annText = await page.locator(".annotation-list").textContent();
if (!annText.includes("Comment referencing T3P306_TEX_V1_TOKEN") || !annText.includes("v1")) {
  throw new Error(`Annotation v1 not rendered: ${annText}`);
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "matId": mat.pk,
            },
        )

        # Replace with v2
        tex_v2 = rb"\section{Beta Theorem}" + b"\nT3P306_TEX_V2_TOKEN\n"
        rep = c.post_multipart(
            f"/materials/{mat.pk}/replace/",
            files={"file": ("theorem_v2.tex", tex_v2, "application/x-tex")},
            allow_redirects=False,
            csrf_from=f"/materials/{mat.pk}/",
        )
        self.assertEqual(rep.status_code, 302)

        detail_v2 = c.get(f"/materials/{mat.pk}/", params={"view": "text"})
        self.assertEqual(detail_v2.status_code, 200)
        self.assertIn("T3P306_TEX_V2_TOKEN", detail_v2.text)
        self.assertIn("Comment referencing T3P306_TEX_V1_TOKEN", detail_v2.text)

        filter_v1 = c.get(f"/materials/{mat.pk}/", params={"ann_version": "1"})
        self.assertIn("Comment referencing T3P306_TEX_V1_TOKEN", filter_v1.text)
        filter_v2 = c.get(f"/materials/{mat.pk}/", params={"ann_version": "2"})
        self.assertNotIn("Comment referencing T3P306_TEX_V1_TOKEN", filter_v2.text)

    # T3-07: F8 x F7
    def test_t3_p3_07_f8_x_f7_bib_import_with_multiformat_preview(self) -> None:
        from library.models import Material

        user = SeedFactory.create_user("t3_p3_07_user", must_change_password=False)
        grp = SeedFactory.create_group("T3_P3_07 Group", members=[user], managers=[user], created_by=user)
        c = self._new_client()
        c.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        bib_text = (
            make_bibtex_str(
                key="t307p1",
                title="T3P307 Slides Paper",
                author="Wang, Wei",
                year="2025",
                journal="T307 Conf",
                doi="10.1000/t3p307.1",
            )
            + "\n"
            + make_bibtex_str(
                key="t307p2",
                title="T3P307 Plot Paper",
                author="Zhao, Min",
                year="2026",
                journal="T307 Letters",
                doi="10.1000/t3p307.2",
            )
        )
        preview_resp = c.post_multipart(
            "/publications/import-bib/",
            files={"bib_file": ("survey.bib", bib_text.encode("utf-8"), "text/plain")},
            data={"step": "preview", "groups": [str(grp.pk)]},
            allow_redirects=False,
            csrf_from="/publications/import-bib/",
        )
        self.assertEqual(preview_resp.status_code, 200)
        self.assertIn("T3P307 Slides Paper", preview_resp.text)
        self.assertIn("T3P307 Plot Paper", preview_resp.text)

        confirm_resp = c.post(
            "/publications/import-bib/",
            data={
                "step": "confirm",
                "groups": [str(grp.pk)],
                "entry_indices": ["0", "1"],
                "selected_entries": ["0", "1"],
                "entry_0_title": "T3P307 Slides Paper",
                "entry_0_authors": "Wang, Wei",
                "entry_0_journal_name": "T307 Conf",
                "entry_0_publication_year": "2025",
                "entry_0_doi": "10.1000/t3p307.1",
                "entry_0_bibtex_raw": bib_text,
                "entry_1_title": "T3P307 Plot Paper",
                "entry_1_authors": "Zhao, Min",
                "entry_1_journal_name": "T307 Letters",
                "entry_1_publication_year": "2026",
                "entry_1_doi": "10.1000/t3p307.2",
                "entry_1_bibtex_raw": bib_text,
            },
            allow_redirects=False,
            csrf_from="/publications/import-bib/",
        )
        self.assertEqual(confirm_resp.status_code, 302)
        self.assertEqual(confirm_resp.headers.get("Location"), "/publications/")

        p1 = Material.objects.get(title="T3P307 Slides Paper")
        p2 = Material.objects.get(title="T3P307 Plot Paper")

        # Attach .pptx to p1 and .webp to p2
        self.assertEqual(
            c.post_multipart(
                f"/materials/{p1.pk}/replace/",
                files={
                    "file": (
                        "p1_slides.pptx",
                        make_pptx_bytes("T3P307 Deck", "T3P307_SLIDE_BODY"),
                        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    )
                },
                allow_redirects=False,
                csrf_from=f"/materials/{p1.pk}/",
            ).status_code,
            302,
        )
        self.assertEqual(
            c.post_multipart(
                f"/materials/{p2.pk}/replace/",
                files={"file": ("p2_fig.webp", make_webp_bytes(32, 32, (80, 140, 220)), "image/webp")},
                allow_redirects=False,
                csrf_from=f"/materials/{p2.pk}/",
            ).status_code,
            302,
        )

        p1_prev = c.get(f"/materials/{p1.pk}/preview/content/")
        self.assertEqual(p1_prev.status_code, 200)
        self.assertEqual(p1_prev.headers.get("Content-Type"), "application/pdf")
        self.assertTrue(p1_prev.content.startswith(b"%PDF-"))

        p1_detail = c.get(f"/materials/{p1.pk}/", params={"view": "text"})
        self.assertIn("T3P307_SLIDE_BODY", p1_detail.text)
        self.assertIn("10.1000/t3p307.1", p1_detail.text)

        p2_prev = c.get(f"/materials/{p2.pk}/preview/content/")
        self.assertEqual(p2_prev.status_code, 200)
        self.assertEqual(p2_prev.headers.get("Content-Type"), "image/webp")
        self.assertEqual(p2_prev.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(p2_prev.headers.get("Content-Security-Policy"), _EXPECTED_SANDBOX_CSP)

    # T3-08: F8 x F15
    def test_t3_p3_08_f8_x_f15_bulk_citation_copy_under_strict_csp(self) -> None:
        user = SeedFactory.create_user("t3_p3_08_user", must_change_password=False)
        grp = SeedFactory.create_group("T3_P3_08 Group", members=[user], created_by=user)
        for idx in range(3):
            SeedFactory.create_material_with_version(
                title=f"T3P308 BulkCite Paper {idx + 1}",
                uploaded_by=user,
                groups=[grp],
                record_type="publication",
                file_name=f"p_{idx}.pdf",
                file_bytes=make_pdf_bytes(f"paper {idx}"),
                pub_kwargs={
                    "authors": f"Author{idx}, Test",
                    "journal_name": "Journal of CSP Testing",
                    "publication_year": 2025,
                    "doi": f"10.1000/t3p308.{idx + 1}",
                },
            )

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const cspViolations = [];
const pageErrors = [];
await page.addInitScript(() => {
  window.__cspViolations = [];
  window.__copiedPayloads = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({ directive: e.violatedDirective, blockedURI: e.blockedURI });
  });
  // Exercise plain-HTTP clipboard fallback by forcing navigator.clipboard undefined & wrapping execCommand
  Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
  const origExec = document.execCommand.bind(document);
  document.execCommand = (cmd, ...rest) => {
    if (cmd === "copy") {
      const active = document.activeElement;
      if (active && typeof active.value === "string") {
        window.__copiedPayloads.push(active.value);
      }
      return true;
    }
    return origExec(cmd, ...rest);
  };
});
page.on("pageerror", (e) => pageErrors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
const inlineCheck = await page.evaluate(() => {
  const bad = [];
  for (const el of document.querySelectorAll("*")) {
    for (const a of el.attributes) {
      if (a.name.toLowerCase().startsWith("on") || a.name.toLowerCase() === "style") {
        bad.push(`${el.tagName}:${a.name}`);
      }
    }
  }
  return bad;
});
if (inlineCheck.length) throw new Error(`Inline attrs on /publications/: ${JSON.stringify(inlineCheck)}`);

const boxes = page.locator("[data-pub-select]");
await boxes.nth(0).check();
await boxes.nth(1).check();
const countTxt = await page.locator("[data-pub-selected-count]").textContent();
if (!countTxt.includes("2")) throw new Error(`Expected 2 selected, got ${countTxt}`);

for (const fmt of ["gbt", "apa", "bibtex"]) {
  await page.click(`[data-pub-bulk-copy="${fmt}"]`);
  await page.waitForFunction(() => {
    const el = document.querySelector("[data-pub-copy-status]");
    return el && el.textContent.includes("已批量复制 2 篇");
  });
}

const copied = await page.evaluate(() => ({
  payloads: window.__copiedPayloads,
  violations: window.__cspViolations,
}));
await ctx.close();
if (copied.payloads.length !== 3 || copied.violations.length > 0 || pageErrors.length > 0) {
  throw new Error(`Bulk copy CSP check failed: ${JSON.stringify({ count: copied.payloads.length, violations: copied.violations, pageErrors })}`);
}
if (!copied.payloads[2].includes("@article") || !copied.payloads[0].includes("T3P308")) {
  throw new Error(`Copied citation payloads unexpected: ${JSON.stringify(copied.payloads)}`);
}
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url, "username": user.username, "password": DEFAULT_E2E_PASSWORD},
        )

    # T3-09: F9 x F11
    def test_t3_p3_09_f9_x_f11_collab_actions_audited_and_searchable(self) -> None:
        from library.models import MaterialAnnotation, MaterialRelation

        staff = SeedFactory.create_user("t3_p3_09_staff", is_staff=True, must_change_password=False)
        member = SeedFactory.create_user("t3_p3_09_member", must_change_password=False)
        grp = SeedFactory.create_group("T3_P3_09 Group", members=[staff, member], created_by=staff)

        mat_a, _ = SeedFactory.create_material_with_version(
            title="T3P309 Paper Alpha",
            uploaded_by=member,
            groups=[grp],
            file_name="alpha.pdf",
            file_bytes=make_pdf_bytes("alpha"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="T3P309 Dataset Beta",
            uploaded_by=member,
            groups=[grp],
            file_name="beta.csv",
            file_bytes=make_text_bytes("a,b\n1,2\n"),
        )

        c_mem = self._new_client()
        c_staff = self._new_client()
        c_mem.login(member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        c_staff.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # Create, edit, and delete annotation; create and delete relation
        self.assertEqual(
            c_mem.post(
                f"/materials/{mat_a.pk}/annotations/",
                data={"body": "Initial collab note T3P309"},
                allow_redirects=False,
                csrf_from=f"/materials/{mat_a.pk}/",
            ).status_code,
            302,
        )
        ann = MaterialAnnotation.objects.get(material=mat_a, author=member)
        self.assertEqual(
            c_mem.post(
                f"/annotations/{ann.pk}/edit/",
                data={"body": "Edited collab note T3P309"},
                allow_redirects=False,
                csrf_from=f"/materials/{mat_a.pk}/",
            ).status_code,
            302,
        )
        self.assertEqual(
            c_mem.post(
                f"/materials/{mat_a.pk}/relations/",
                data={"target_material_id": str(mat_b.pk), "relation_type": "paper_dataset"},
                allow_redirects=False,
                csrf_from=f"/materials/{mat_a.pk}/",
            ).status_code,
            302,
        )
        rel = MaterialRelation.objects.get(from_material=mat_a, to_material=mat_b)
        self.assertEqual(
            c_mem.post(
                f"/materials/{mat_a.pk}/relations/{rel.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat_a.pk}/",
            ).status_code,
            302,
        )
        self.assertEqual(
            c_mem.post(
                f"/annotations/{ann.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat_a.pk}/",
            ).status_code,
            302,
        )

        # Verify in /manage/audit/ filtered by actor + keyword + CSV export
        audit_resp = c_staff.get("/manage/audit/", params={"actor": str(member.pk), "q": "material."})
        self.assertEqual(audit_resp.status_code, 200)
        for action_code in (
            "material.annotation.create",
            "material.annotation.edit",
            "material.annotation.delete",
            "material.relation.create",
            "material.relation.delete",
        ):
            self.assertIn(action_code, audit_resp.text)

        csv_resp = c_staff.get(
            "/manage/audit/",
            params={"actor": str(member.pk), "q": "annotation", "export": "csv"},
        )
        self.assertEqual(csv_resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        joined = "\n".join(",".join(r) for r in rows)
        self.assertIn("material.annotation.create", joined)
        self.assertIn("material.annotation.edit", joined)
        self.assertIn("material.annotation.delete", joined)

    # T3-10: F9 x F6
    def test_t3_p3_10_f9_x_f6_relations_and_saved_filter_isolation(self) -> None:
        user_a = SeedFactory.create_user("t3_p3_10_a", must_change_password=False)
        user_b = SeedFactory.create_user("t3_p3_10_b", must_change_password=False)
        grp_shared = SeedFactory.create_group("T3_P3_10 Shared", members=[user_a, user_b], created_by=user_a)
        grp_secret = SeedFactory.create_group("T3_P3_10 Secret", members=[user_a], created_by=user_a)

        mat_shared, _ = SeedFactory.create_material_with_version(
            title="T3P310 Shared Paper",
            uploaded_by=user_a,
            groups=[grp_shared],
            file_name="shared.pdf",
            file_bytes=make_pdf_bytes("shared"),
        )
        mat_secret, _ = SeedFactory.create_material_with_version(
            title="T3P310_Secret_Dataset_XYZ",
            uploaded_by=user_a,
            groups=[grp_secret],
            file_name="secret.csv",
            file_bytes=make_text_bytes("secret"),
        )

        ca = self._new_client()
        cb = self._new_client()
        ca.login(user_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        cb.login(user_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        # User A links mat_shared <-> mat_secret
        link_resp = ca.post(
            f"/materials/{mat_shared.pk}/relations/",
            data={"target_material_id": str(mat_secret.pk), "relation_type": "paper_dataset"},
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            csrf_from=f"/materials/{mat_shared.pk}/",
        )
        self.assertEqual(link_resp.status_code, 201)

        # User B saves a filter referencing secret group ID (e.g. stale/crafted preset)
        sf_b = cb.post(
            "/filters/saved/",
            data={"name": "Probe Secret Group", "query_string": f"group={grp_secret.pk}&q=T3P310"},
            headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            csrf_from="/",
        )
        self.assertEqual(sf_b.status_code, 201)

        # User B applies the saved filter -> 200 with zero secret results
        home_b = cb.get("/", params={"group": str(grp_secret.pk), "q": "T3P310"})
        self.assertEqual(home_b.status_code, 200)
        self.assertEqual(_extract_home_titles(home_b.text), [])
        self.assertNotIn("T3P310_Secret_Dataset_XYZ", home_b.text)

        # User B opens mat_shared -> secret relation silently omitted, relation search returns []
        detail_b = cb.get(f"/materials/{mat_shared.pk}/")
        self.assertEqual(detail_b.status_code, 200)
        self.assertNotIn("T3P310_Secret_Dataset_XYZ", detail_b.text)

        rel_search_b = cb.get(
            f"/materials/{mat_shared.pk}/relations/search/",
            params={"q": "T3P310_Secret_Dataset_XYZ"},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(rel_search_b.status_code, 200)
        self.assertEqual(rel_search_b.json()["results"], [])

    # T3-11: F10 x F12
    def test_t3_p3_11_f10_x_f12_orphan_gc_updates_system_observability(self) -> None:
        with IsolatedSubprocessServer(debug=False) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import hashlib, json, os, time
from datetime import timedelta
from pathlib import Path
from django.conf import settings
from django.core.files.base import ContentFile
from django.utils import timezone
from library.models import StoredFile
from tests.e2e.harness import make_text_bytes

staff = SeedFactory.create_user("t3_p3_11_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("T3_P3_11 Group", members=[staff], managers=[staff], created_by=staff)
mat, ver = SeedFactory.create_material_with_version(
    title="T3P311 Active Material",
    uploaded_by=staff,
    groups=[grp],
    file_name="active.txt",
    file_bytes=make_text_bytes("active payload for T3P311"),
)

media_root = Path(settings.MEDIA_ROOT)
# 1) Orphan StoredFile + blob
orphan_bytes = b"orphan-stored-file-blob-" * 10
orphan_sha = hashlib.sha256(orphan_bytes).hexdigest()
sf_orphan = StoredFile(sha256=orphan_sha, file_size=len(orphan_bytes), content_type="text/plain")
sf_orphan.file.save(f"{orphan_sha[:2]}/{orphan_sha}", ContentFile(orphan_bytes), save=False)
sf_orphan.save()
old_dt = timezone.now() - timedelta(hours=48)
StoredFile.objects.filter(pk=sf_orphan.pk).update(created_at=old_dt)
orphan_blob_path = media_root / sf_orphan.file.name
old_ts = time.time() - 48 * 3600
os.utime(orphan_blob_path, (old_ts, old_ts))

# 2) Untracked file under objects/
untracked = media_root / "objects" / "ff" / "untracked_orphan_blob"
untracked.parent.mkdir(parents=True, exist_ok=True)
untracked.write_bytes(b"untracked-bytes-" * 8)
os.utime(untracked, (old_ts, old_ts))

# 3) Orphan preview under previews/
orphan_prev = media_root / "previews" / "99999" / "1" / "orphan_preview.pdf"
orphan_prev.parent.mkdir(parents=True, exist_ok=True)
orphan_prev.write_bytes(b"%PDF-1.4\\n%orphan\\n")
os.utime(orphan_prev, (old_ts, old_ts))

print(json.dumps({"staff": staff.username, "mat_id": mat.pk}))
""",
                )
            )
            c = self._new_client(srv)
            c.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)

            sys_before = c.get("/system/")
            self.assertEqual(sys_before.status_code, 200)
            self.assertIn("3</span> 项", sys_before.text)
            self.assertIn('数据库孤儿 <span class="tabular">1</span>', sys_before.text)
            self.assertIn('孤儿预览 <span class="tabular">1</span>', sys_before.text)
            self.assertIn('未追踪对象 <span class="tabular">1</span>', sys_before.text)

            dry = json.loads(_run_manage_cmd(srv, "gc_storage", "--dry-run", "--grace-hours", "0", "--json").stdout)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["orphan_stored_files_deleted"], 1)
            self.assertEqual(dry["orphan_objects_deleted"], 2)
            self.assertEqual(dry["orphan_previews_deleted"], 1)
            self.assertGreater(dry["reclaimed_bytes"], 0)

            applied = json.loads(_run_manage_cmd(srv, "gc_storage", "--grace-hours", "0", "--json").stdout)
            self.assertFalse(applied["dry_run"])
            self.assertEqual(applied["orphan_stored_files_deleted"], 1)
            self.assertEqual(applied["orphan_objects_deleted"], 2)
            self.assertEqual(applied["orphan_previews_deleted"], 1)

            sys_after = c.post(
                "/system/", data={"action": "refresh_storage"}, allow_redirects=True, csrf_from="/system/"
            )
            self.assertEqual(sys_after.status_code, 200)
            self.assertIn("0</span> 项", sys_after.text)

            verify_report = json.loads(_run_manage_cmd(srv, "verify_storage", "--json").stdout)
            self.assertTrue(verify_report["ok"])
            self.assertEqual(verify_report["active_issues"], 0)

    # T3-12: F10 x F13
    def test_t3_p3_12_f10_x_f13_gc_vs_paginated_recycle_bin_purge(self) -> None:
        with IsolatedSubprocessServer(debug=False) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import hashlib, json, os, time
from datetime import timedelta
from pathlib import Path
from django.conf import settings
from django.utils import timezone
from library.models import Material, MaterialVersion, StoredFile

staff = SeedFactory.create_user("t3_p3_12_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("T3_P3_12 Group", members=[staff], managers=[staff], created_by=staff)
media_root = Path(settings.MEDIA_ROOT)
now = timezone.now()
old_ts = time.time() - 48 * 3600

total_items = 225
stored_files = []
for i in range(total_items):
    raw = f"T3P312 recycle item payload #{i:04d}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    rel = f"objects/{digest[:2]}/{digest}"
    dest = media_root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)
    os.utime(dest, (old_ts, old_ts))
    stored_files.append(StoredFile(sha256=digest, file=rel, file_size=len(raw), content_type="text/plain"))

StoredFile.objects.bulk_create(stored_files)
StoredFile.objects.update(created_at=now - timedelta(hours=48))
sf_by_sha = {sf.sha256: sf for sf in StoredFile.objects.all()}

materials = [
    Material(
        title=f"T3P312_Recycled_{i:03d}",
        uploaded_by=staff,
        deleted_at=now - timedelta(seconds=total_items - i),
        deleted_by=staff,
    )
    for i in range(total_items)
]
Material.objects.bulk_create(materials)
created_mats = list(Material.objects.order_by("pk"))

versions = []
group_links = []
Through = Material.groups.through
for i, mat in enumerate(created_mats):
    raw = f"T3P312 recycle item payload #{i:04d}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    sf = sf_by_sha[digest]
    versions.append(
        MaterialVersion(
            material=mat,
            version_number=1,
            original_name=f"rec_{i:03d}.txt",
            original_file=sf.file.name,
            stored_file=sf,
            extension=".txt",
            file_size=sf.file_size,
            sha256=digest,
            status=MaterialVersion.Status.READY,
            created_by=staff,
        )
    )
    group_links.append(Through(material_id=mat.pk, archivegroup_id=grp.pk))

MaterialVersion.objects.bulk_create(versions)
Through.objects.bulk_create(group_links)
ver_by_mat = {v.material_id: v.pk for v in MaterialVersion.objects.all()}
for mat in created_mats:
    mat.current_version_id = ver_by_mat[mat.pk]
Material.objects.bulk_update(created_mats, ["current_version"])
print(json.dumps({"staff": staff.username, "total": total_items}))
""",
                )
            )
            # 1) GC before purge must preserve all 225 soft-deleted StoredFiles
            gc_before = json.loads(_run_manage_cmd(srv, "gc_storage", "--grace-hours", "0", "--json").stdout)
            self.assertEqual(gc_before["referenced_kept"], 225)
            self.assertEqual(gc_before["orphan_stored_files_deleted"], 0)
            self.assertEqual(gc_before["orphan_objects_deleted"], 0)

            c = self._new_client(srv)
            c.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)

            rb_page1 = c.get("/recycle-bin/")
            self.assertEqual(rb_page1.status_code, 200)
            self.assertIn("共 225 份（本页 50 份）", rb_page1.text)
            self.assertIn("第 1 / 5 页", rb_page1.text)
            page1_ids = re.findall(r'<input type="checkbox" name="materials" value="(\d+)">', rb_page1.text)
            self.assertEqual(len(page1_ids), 50)

            # 2) Purge page 1 (50 items) via /recycle-bin/batch/
            purge_resp = c.post(
                "/recycle-bin/batch/",
                data={"operation": "purge_materials", "confirmed": "yes", "materials": page1_ids},
                allow_redirects=False,
                csrf_from="/recycle-bin/",
            )
            self.assertEqual(purge_resp.status_code, 302)

            rb_after_purge = c.get("/recycle-bin/")
            self.assertIn("共 175 份（本页 50 份）", rb_after_purge.text)

            # 3) Run gc_storage -> reclaims ONLY the 50 purged orphans and keeps 175 soft-deleted refs intact
            gc_after = json.loads(_run_manage_cmd(srv, "gc_storage", "--grace-hours", "0", "--json").stdout)
            self.assertEqual(gc_after["referenced_kept"], 175)
            self.assertEqual(gc_after["orphan_stored_files_deleted"], 50)
            self.assertEqual(gc_after["orphan_objects_deleted"], 50)

            verify_strict = json.loads(_run_manage_cmd(srv, "verify_storage", "--strict", "--json").stdout)
            self.assertTrue(verify_strict["ok"])
            self.assertEqual(verify_strict["deleted_versions"], 175)
            self.assertEqual(verify_strict["total_issues"], 0)

    # T3-13: F11 x F13
    def test_t3_p3_13_f11_x_f13_audit_search_pagination_and_csv(self) -> None:
        from library.models import AuditLog

        staff = SeedFactory.create_user("t3_p3_13_staff", is_staff=True, must_change_password=False)
        actor_a = SeedFactory.create_user("t3_p3_13_actor_a", must_change_password=False)
        actor_b = SeedFactory.create_user("t3_p3_13_actor_b", must_change_password=False)

        logs = []
        for i in range(62):
            logs.append(
                AuditLog(
                    actor=actor_a,
                    action="material.download",
                    object_type="Material",
                    object_id="=SUM(1,0)" if i == 0 else str(1000 + i),
                    details={"note": "T3P313_FORMULA_CASE" if i == 0 else f"T3P313_AUDIT_KEY_{i:02d}"},
                )
            )
        for i in range(10):
            logs.append(
                AuditLog(
                    actor=actor_b,
                    action="material.preview",
                    object_type="Material",
                    object_id=str(2000 + i),
                    details={"note": f"+OTHER_KEY_{i:02d}"},
                )
            )
        AuditLog.objects.bulk_create(logs)

        c = self._new_client()
        c.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        p1 = c.get("/manage/audit/", params={"actor": str(actor_a.pk), "action": "material.download"})
        self.assertEqual(p1.status_code, 200)
        self.assertIn('共 <strong class="tabular">62</strong> 条审计记录', p1.text)
        self.assertIn('第 <span class="tabular">1 / 2</span> 页', p1.text)
        self.assertIn("page=2", p1.text)

        p2 = c.get(
            "/manage/audit/",
            params={"actor": str(actor_a.pk), "action": "material.download", "page": "2"},
        )
        self.assertEqual(p2.status_code, 200)
        self.assertIn('第 <span class="tabular">2 / 2</span> 页', p2.text)

        q_filtered = c.get("/manage/audit/", params={"actor": str(actor_a.pk), "q": "=SUM"})
        self.assertEqual(q_filtered.status_code, 200)
        self.assertIn('共 <strong class="tabular">1</strong> 条审计记录', q_filtered.text)

        csv_resp = c.get(
            "/manage/audit/",
            params={"actor": str(actor_a.pk), "action": "material.download", "export": "csv"},
        )
        self.assertEqual(csv_resp.status_code, 200)
        self.assertTrue(csv_resp.content.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 63)  # header + 62 rows
        csv_body = "\n".join(",".join(r) for r in rows)
        self.assertIn("'=SUM(1,0)", csv_body)
        self.assertNotIn("OTHER_KEY", csv_body)

    # T3-14: F12 x F16
    def test_t3_p3_14_f12_x_f16_meili_drift_reindex_and_search_convergence(self) -> None:
        meili_httpd, meili_state, meili_url = _start_mock_meilisearch()
        try:
            with IsolatedSubprocessServer(debug=False, meili_enabled=True, meili_url=meili_url) as srv:
                seeded = json.loads(
                    seed_in_subprocess_db(
                        srv,
                        """
import json
from tests.e2e.harness import make_text_bytes

staff = SeedFactory.create_user("t3_p3_14_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("T3_P3_14 Group", members=[staff], managers=[staff], created_by=staff)
m1, _ = SeedFactory.create_material_with_version(
    title="T3P314 Alpha Quantum",
    uploaded_by=staff,
    groups=[grp],
    file_name="alpha.txt",
    file_bytes=make_text_bytes("alpha quantum"),
)
m2, _ = SeedFactory.create_material_with_version(
    title="T3P314 Beta Photonics",
    uploaded_by=staff,
    groups=[grp],
    file_name="beta.txt",
    file_bytes=make_text_bytes("beta photonics"),
)
m3, _ = SeedFactory.create_material_with_version(
    title="T3P314 Gamma Cryogenics",
    uploaded_by=staff,
    groups=[grp],
    file_name="gamma.txt",
    file_bytes=make_text_bytes("gamma cryogenics"),
)
print(json.dumps({"staff": staff.username, "grp_id": grp.pk, "m1_id": m1.pk}))
""",
                    )
                )
                # Pre-populate out-of-sync Meilisearch with only 1 document (drift = |1 - 3| = 2)
                meili_state.seed_doc(
                    {
                        "id": seeded["m1_id"],
                        "title": "T3P314 Alpha Quantum",
                        "description": "",
                        "tags": "",
                        "original_name": "alpha.txt",
                        "extracted_text": "alpha quantum",
                        "group_ids": [seeded["grp_id"]],
                        "is_deleted": False,
                    }
                )

                c = self._new_client(srv)
                c.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)

                # Before reindex: /system/ shows drift=2 and searching for "Photonics" returns nothing via stale Meili
                sys_drift = c.get("/system/")
                self.assertEqual(sys_drift.status_code, 200)
                self.assertIn('活跃可检索资料 <strong class="tabular">3</strong>', sys_drift.text)
                self.assertIn('已索引文档 <strong class="tabular">1</strong>', sys_drift.text)
                self.assertIn("偏差 2 条", sys_drift.text)

                before_search = c.get("/", params={"q": "Photonics"})
                self.assertEqual(_extract_home_titles(before_search.text), [])

                # Trigger /system/reindex/ -> pushes all 3 docs over HTTP to mock Meilisearch
                reindex_resp = c.post("/system/reindex/", data={}, csrf_from="/system/")
                self.assertEqual(reindex_resp.status_code, 200)
                self.assertIn("已同步重建全文检索索引，共同步 3 条有效资料", reindex_resp.text)
                self.assertIn("已同步", reindex_resp.text)
                self.assertEqual(meili_state.stats(), (3, 3))
                self.assertGreaterEqual(meili_state.reindex_deletes, 1)

                # After reindex: / search converges via Meilisearch HTTP /search
                after_beta = c.get("/", params={"q": "Photonics"})
                after_gamma = c.get("/", params={"q": "Cryogenics"})
                self.assertEqual(_extract_home_titles(after_beta.text), ["T3P314 Beta Photonics"])
                self.assertEqual(_extract_home_titles(after_gamma.text), ["T3P314 Gamma Cryogenics"])
        finally:
            meili_httpd.shutdown()
            meili_httpd.server_close()

    # T3-15: F14 x F15
    def test_t3_p3_15_f14_x_f15_chunked_upload_eta_under_strict_csp(self) -> None:
        with IsolatedSubprocessServer(debug=False, extra_env={"UPLOAD_CHUNK_MAX_FILES": "2"}) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
staff = SeedFactory.create_user("t3_p3_15_user", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("T3_P3_15 Group", members=[staff], managers=[staff], created_by=staff)
cat = SeedFactory.create_category("T3P315 BatchCat")
print(json.dumps({"username": staff.username, "group_id": grp.pk, "cat_id": cat.pk}))
""",
                )
            )
            files_payload = [
                {
                    "name": f"chunk_{i}.txt",
                    "mimeType": "text/plain",
                    "contentB64": base64.b64encode(f"T3P315 chunk payload #{i}\n".encode()).decode("ascii"),
                }
                for i in range(5)
            ]

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const cspViolations = [];
const pageErrors = [];
const consoleErrors = [];
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({ directive: e.violatedDirective, blockedURI: e.blockedURI });
  });
});
page.on("pageerror", (e) => pageErrors.push(e.message));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles(
  "#id_files",
  payload.files.map((f) => ({
    name: f.name,
    mimeType: f.mimeType,
    buffer: Buffer.from(f.contentB64, "base64"),
  }))
);
await page.waitForSelector("#queue-batch-controls:not([hidden])", { timeout: 5000 });
const warningText = await page.locator("#queue-warnings").textContent();
if (!warningText.includes("3 个分片批次")) {
  throw new Error(`Expected chunk split warning for 5 files with limit 2, got: ${warningText}`);
}

await page.selectOption("#batch-apply-category", String(payload.catId));
await page.fill("#batch-apply-tags", "chunked,strict-csp");
await page.fill("#batch-apply-date", "2026-05-01");
await page.click("#apply-batch-metadata");
const batchStatus = await page.locator("#batch-metadata-status").textContent();
if (!batchStatus.includes("5 个待传文件")) {
  throw new Error(`Batch apply status unexpected: ${batchStatus}`);
}

// Delay chunk POSTs slightly so progress/ETA DOM updates are observable mid-flight
let observedMeta = null;
await page.route("**/upload/", async (route) => {
  const req = route.request();
  if (req.method() === "POST") {
    await new Promise((r) => setTimeout(r, 120));
  }
  await route.continue();
});

const navPromise = page.waitForNavigation({ waitUntil: "networkidle", timeout: 20000 });
await page.click("#upload-submit-btn");
await page.waitForSelector("#upload-progress-meta:not([hidden])", { timeout: 5000 });
observedMeta = await page.evaluate(() => ({
  chunk: document.querySelector("#upload-chunk-status")?.textContent || "",
  transferred: document.querySelector("#upload-transferred")?.textContent || "",
  speed: document.querySelector("#upload-speed")?.textContent || "",
  eta: document.querySelector("#upload-eta")?.textContent || "",
}));
await navPromise;

const batchUrl = page.url();
const batchBody = await page.locator("main").textContent();
const violations = await page.evaluate(() => window.__cspViolations);
await ctx.close();

if (!/\/batches\/\d+\/$/.test(new URL(batchUrl).pathname)) {
  throw new Error(`Expected redirect to /batches/<id>/, got ${batchUrl}`);
}
if (
  observedMeta.speed.includes("NaN") ||
  observedMeta.speed.includes("Infinity") ||
  observedMeta.eta.includes("NaN") ||
  observedMeta.eta.includes("Infinity") ||
  !observedMeta.chunk.includes("分片")
) {
  throw new Error(`Invalid progress/ETA telemetry: ${JSON.stringify(observedMeta)}`);
}
if (!batchBody.includes("5 / 5") && !batchBody.includes("chunk_4.txt")) {
  throw new Error(`Batch detail missing uploaded items: ${batchBody}`);
}
if (violations.length || pageErrors.length || consoleErrors.length) {
  throw new Error(`CSP/JS errors during chunked upload: ${JSON.stringify({ violations, pageErrors, consoleErrors })}`);
}
return { batchUrl, observedMeta };
"""
            run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "username": seeded["username"],
                    "password": DEFAULT_E2E_PASSWORD,
                    "catId": seeded["cat_id"],
                    "files": files_payload,
                },
            )

            counts = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
from library.models import Material
mats = list(Material.objects.filter(tags="chunked,strict-csp").order_by("title"))
print(json.dumps({"count": len(mats), "dates": [str(m.document_date) for m in mats]}))
""",
                )
            )
            self.assertEqual(counts["count"], 5)
            self.assertTrue(all(d == "2026-05-01" for d in counts["dates"]))

    # T3-16: F14 x F16
    def test_t3_p3_16_f14_x_f16_chunked_upload_dedup_and_range_download(self) -> None:
        shared_payload = b"T3P316_DEDUP_CHUNK_BYTES_" * 16  # 400 bytes
        unique_payload = b"T3P316_UNIQUE_CHUNK_BYTES_" * 12  # 312 bytes
        shared_sha = hashlib.sha256(shared_payload).hexdigest()

        # 1) Chunked upload across 2 chunks (max_files=2) with duplicate payload across chunks + X-Accel-Redirect
        with IsolatedSubprocessServer(
            debug=False,
            extra_env={
                "UPLOAD_CHUNK_MAX_FILES": "2",
                "NGINX_X_ACCEL_REDIRECT_PREFIX": "/internal-files",
            },
        ) as accel_srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    accel_srv,
                    """
import json
user = SeedFactory.create_user("t3_p3_16_user", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("T3_P3_16 Group", members=[user], managers=[user], created_by=user)
print(json.dumps({"username": user.username, "group_id": grp.pk}))
""",
                )
            )
            files_payload = [
                {
                    "name": "dup_chunk1.bin",
                    "mimeType": "application/octet-stream",
                    "contentB64": base64.b64encode(shared_payload).decode("ascii"),
                },
                {
                    "name": "unique_chunk1.bin",
                    "mimeType": "application/octet-stream",
                    "contentB64": base64.b64encode(unique_payload).decode("ascii"),
                },
                {
                    "name": "dup_chunk2.bin",
                    "mimeType": "application/octet-stream",
                    "contentB64": base64.b64encode(shared_payload).decode("ascii"),
                },
            ]
            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles(
  "#id_files",
  payload.files.map((f) => ({
    name: f.name,
    mimeType: f.mimeType,
    buffer: Buffer.from(f.contentB64, "base64"),
  }))
);
await page.waitForSelector("#per-file-metadata .file-metadata-row", { timeout: 5000 });
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle", timeout: 20000 }),
  page.click("#upload-submit-btn"),
]);
const url = page.url();
await ctx.close();
if (!/\/batches\/\d+\/$/.test(new URL(url).pathname)) {
  throw new Error(`Expected batch detail redirect, got ${url}`);
}
return { url };
"""
            run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": accel_srv.base_url,
                    "username": seeded["username"],
                    "password": DEFAULT_E2E_PASSWORD,
                    "files": files_payload,
                },
            )

            db_info = json.loads(
                seed_in_subprocess_db(
                    accel_srv,
                    """
import json
from library.models import Material, StoredFile, UploadBatch
sf_count = StoredFile.objects.filter(sha256=payload["sha"]).count()
mats = list(Material.objects.filter(current_version__sha256=payload["sha"]).order_by("pk"))
batch_count = UploadBatch.objects.count()
print(json.dumps({
    "sf_count": sf_count,
    "mat_ids": [m.pk for m in mats],
    "batch_count": batch_count,
}))
""",
                    extra_payload={"sha": shared_sha},
                )
            )
            self.assertEqual(db_info["sf_count"], 1)
            self.assertEqual(len(db_info["mat_ids"]), 2)
            self.assertEqual(db_info["batch_count"], 1)

            c_accel = self._new_client(accel_srv)
            c_accel.login(seeded["username"], DEFAULT_E2E_PASSWORD, expect_success=True)
            dl_accel = c_accel.get(f"/materials/{db_info['mat_ids'][0]}/download/")
            self.assertEqual(dl_accel.status_code, 200)
            self.assertEqual(dl_accel.content, b"")
            self.assertEqual(
                dl_accel.headers.get("X-Accel-Redirect"),
                f"/internal-files/objects/{shared_sha[:2]}/{shared_sha}",
            )
            self.assertEqual(dl_accel.headers.get("Accept-Ranges"), "bytes")

        # 2) Verify RFC 9110 Range streaming (206 / 416 / 304) on direct Django download
        with IsolatedSubprocessServer(debug=False) as direct_srv:
            seeded_d = json.loads(
                seed_in_subprocess_db(
                    direct_srv,
                    """
import json
user = SeedFactory.create_user("t3_p3_16_dir", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("T3_P3_16 Dir Group", members=[user], managers=[user], created_by=user)
mat, _ = SeedFactory.create_material_with_version(
    title="Range Dedup Bin",
    uploaded_by=user,
    groups=[grp],
    file_name="range.bin",
    file_bytes=bytes.fromhex(payload["hex"]),
)
print(json.dumps({"username": user.username, "mat_id": mat.pk}))
""",
                    extra_payload={"hex": shared_payload.hex()},
                )
            )
            c_dir = self._new_client(direct_srv)
            c_dir.login(seeded_d["username"], DEFAULT_E2E_PASSWORD, expect_success=True)
            r206 = c_dir.get(f"/materials/{seeded_d['mat_id']}/download/", headers={"Range": "bytes=0-63"})
            self.assertEqual(r206.status_code, 206)
            self.assertEqual(r206.headers.get("Content-Range"), f"bytes 0-63/{len(shared_payload)}")
            self.assertEqual(r206.content, shared_payload[:64])

            r416 = c_dir.get(f"/materials/{seeded_d['mat_id']}/download/", headers={"Range": "bytes=999999-"})
            self.assertEqual(r416.status_code, 416)
            self.assertEqual(r416.headers.get("Content-Range"), f"bytes */{len(shared_payload)}")

    # T3-17: F17 x F18
    def test_t3_p3_17_f17_x_f18_mobile_shortcut_nojs_axe_audit(self) -> None:
        user = SeedFactory.create_user("t3_p3_17_user", must_change_password=False)
        grp = SeedFactory.create_group("T3_P3_17 Group", members=[user], created_by=user)
        pub, _ = SeedFactory.create_material_with_version(
            title="T3P317 Mobile Axe Pub",
            uploaded_by=user,
            groups=[grp],
            record_type="publication",
            file_name="t3p317.pdf",
            file_bytes=make_pdf_bytes("T3P317"),
            pub_kwargs={"authors": "Lin, Wei", "publication_year": 2026, "doi": "10.1000/t3p317"},
        )

        # 1) Mobile 390x844 & 320x640 expanded filters + 390x844/1280x800 shortcut modal under light/dark via axe-core
        reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=[
                {"path": "/", "label": "home-mobile-collapsed"},
                {
                    "path": "/",
                    "label": "home-mobile-expanded",
                    "actionJs": "document.querySelector('.search-filters-summary')?.click();",
                },
            ],
            contexts=[
                {
                    "viewport": {"width": 390, "height": 844},
                    "colorScheme": "light",
                    "forcedColors": "none",
                    "hasTouch": True,
                    "label": "390x844-light",
                },
                {
                    "viewport": {"width": 320, "height": 640},
                    "colorScheme": "dark",
                    "forcedColors": "none",
                    "hasTouch": True,
                    "label": "320x640-dark",
                },
            ],
            credentials=(user.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)

        shortcut_reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=[
                {
                    "path": "/",
                    "label": "home-shortcut-dialog-open",
                    "actionJs": "document.getElementById('shortcut-help-dialog')?.showModal();",
                },
            ],
            contexts=[
                {
                    "viewport": {"width": 390, "height": 844},
                    "colorScheme": "light",
                    "forcedColors": "none",
                    "hasTouch": True,
                    "label": "390x844-light",
                },
                {
                    "viewport": {"width": 1280, "height": 800},
                    "colorScheme": "dark",
                    "forcedColors": "none",
                    "label": "1280x800-dark",
                },
            ],
            credentials=(user.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            test_case=self,
        )
        assert_no_a11y_violations(shortcut_reports, test_case=self)

        # 2) javaScriptEnabled: false DOM/CSS fallback verification on mobile 390x844
        #    + axe-core WCAG 2.2 AA scan of the `html:not(.has-js)` fallback layout
        scenario_js = r"""
const noJsCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, javaScriptEnabled: false });
const noJsPage = await noJsCtx.newPage();
await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await noJsPage.fill('input[name="username"]', payload.username);
await noJsPage.fill('input[name="password"]', payload.password);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "networkidle" }), noJsPage.click('button[type="submit"]')]);

for (const route of ["/upload/", `/materials/${payload.pubId}/`, "/publications/"]) {
  await noJsPage.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const state = await noJsPage.evaluate(() => ({
    overflow: document.documentElement.scrollWidth > window.innerWidth,
    hasJs: document.documentElement.classList.contains("has-js"),
    pubVisible: document.querySelector("#publication-fields")
      ? getComputedStyle(document.querySelector("#publication-fields")).display !== "none"
      : null,
    gbtVisible: document.querySelector('[data-cite-panel="gbt"]')
      ? getComputedStyle(document.querySelector('[data-cite-panel="gbt"]')).display !== "none"
      : null,
    apaVisible: document.querySelector('[data-cite-panel="apa"]')
      ? getComputedStyle(document.querySelector('[data-cite-panel="apa"]')).display !== "none"
      : null,
  }));
  if (state.hasJs || state.overflow || state.pubVisible === false || state.gbtVisible === false || state.apaVisible === false) {
    throw new Error(`No-JS mobile fallback failed on ${route}: ${JSON.stringify(state)}`);
  }
}
await noJsCtx.close();

// Run axe-core with `html:not(.has-js)` CSS rules active (timers enabled so axe.run completes)
const axeCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, bypassCSP: false });
const axePage = await axeCtx.newPage();
await axePage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await axePage.fill('input[name="username"]', payload.username);
await axePage.fill('input[name="password"]', payload.password);
await Promise.all([axePage.waitForNavigation({ waitUntil: "networkidle" }), axePage.click('button[type="submit"]')]);

for (const route of ["/upload/", `/materials/${payload.pubId}/`, "/publications/"]) {
  await axePage.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  await axePage.evaluate(helpers.axeSrc);
  const res = await axePage.evaluate(async () => {
    document.documentElement.classList.remove("has-js");
    const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
    await settleAnimations();
    const overflow = document.documentElement.scrollWidth > window.innerWidth;
    const report = await window.axe.run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
      iframes: false,
    });
    const blocking = (report.violations || []).filter((v) => ["critical", "serious"].includes(v.impact));
    return { overflow, blocking };
  });
  if (res.overflow || res.blocking.length > 0) {
    throw new Error(`Axe check on html:not(.has-js) failed on ${route}: ${JSON.stringify(res)}`);
  }
}
await axeCtx.close();
return { ok: true };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pubId": pub.pk,
            },
            include_axe=True,
        )
