"""Opaque-box E2E tests for Phase 3 Tier 4: Real-World Multi-Feature Workflows (9 workflows)."""

from __future__ import annotations

import base64
import csv
from datetime import timedelta
import hashlib
import html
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
import tempfile
import threading
import time
from typing import Any
import unittest
from urllib.parse import urlparse

from tests.e2e.a11y_axe import assert_no_a11y_violations, run_axe_audit_batch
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


def _extract_home_titles(html_text: str) -> list[str]:
    return [
        html.unescape(re.sub(r"</?mark[^>]*>", "", t))
        for t in re.findall(
            r'<a class="material-title" href="/materials/\d+/">(.*?)</a>',
            html_text,
            flags=re.DOTALL,
        )
    ]


def _subprocess_manage_env(server: LiveE2EServer) -> dict[str, str]:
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
        }
    )
    env.update(server.extra_env)
    return env


def _run_manage_cmd(server: LiveE2EServer, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [sys.executable, "manage.py", *args],
        cwd=str(REPO_ROOT),
        env=_subprocess_manage_env(server),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"manage.py {' '.join(args)} failed (rc={proc.returncode}):\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )
    return proc


class _MockMeiliState:
    """Minimal Meilisearch simulator for W9 full-topology verification."""

    default_index = "teaminfo_documents"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.indexes: dict[str, dict[str, Any]] = {self.default_index: {"docs": {}, "settings": {}}}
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
                    if not ({int(g) for g in (doc.get("group_ids") or [])} & allowed_groups):
                        continue
                if q:
                    haystack = " ".join(
                        str(doc.get(f) or "")
                        for f in ("title", "description", "tags", "original_name", "extracted_text", "authors")
                    ).casefold()
                    tokens = [t for t in re.split(r"\s+", q) if t]
                    if not all(tok in haystack for tok in tokens):
                        continue
                hits.append({"id": doc["id"]})
            return {"hits": hits[:limit] if limit > 0 else [], "estimatedTotalHits": len(hits)}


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
                    state.upsert_docs(body if isinstance(body, list) else [body], uid)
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
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, state, f"http://127.0.0.1:{port}"


class Phase3Tier4WorkloadsTests(unittest.TestCase):
    """Tier 4 realistic multi-feature, multi-role research team journeys."""

    def _make_client(self, server: LiveE2EServer):
        client = server.make_client()
        self.addCleanup(client.close)
        return client

    # W1
    def test_t4_p3_01_researcher_workspace_star_recent_saved_filter(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            researcher = SeedFactory.create_user("w1_researcher", must_change_password=False)
            peer = SeedFactory.create_user("w1_peer", must_change_password=False)
            grp = SeedFactory.create_group("W1 Photonics Lab", members=[researcher, peer], created_by=researcher)

            paper1, _ = SeedFactory.create_material_with_version(
                title="W1 Quantum Optics Survey",
                tags="W1Wave,optics",
                uploaded_by=researcher,
                groups=[grp],
                record_type="publication",
                file_name="w1_survey.pdf",
                file_bytes=make_pdf_bytes("W1 Quantum Optics Survey"),
                pub_kwargs={"authors": "Chen, Bo", "publication_year": 2025, "doi": "10.1000/w1.1"},
            )
            paper2, _ = SeedFactory.create_material_with_version(
                title="W1 Legacy Baseline Note",
                tags="W1Wave,legacy",
                uploaded_by=peer,
                groups=[grp],
                file_name="w1_legacy.txt",
                file_bytes=make_text_bytes("W1 Legacy Baseline Note"),
            )

            scenario_js = r"""
// Context A (Device 1): Search -> save server-synced filter -> star both papers
const ctxA = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const pageA = await ctxA.newPage();
await pageA.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await pageA.fill('input[name="username"]', payload.username);
await pageA.fill('input[name="password"]', payload.password);
await Promise.all([pageA.waitForNavigation({ waitUntil: "networkidle" }), pageA.click('button[type="submit"]')]);

await pageA.goto(`${payload.baseUrl}/?q=W1Wave`, { waitUntil: "networkidle" });
await pageA.click("[data-save-preset]");
await pageA.waitForSelector("#save-filter-name");
await Promise.all([
  pageA.waitForResponse((r) => r.url().includes("/filters/saved/") && r.request().method() === "POST"),
  pageA.click('.save-filter-form button[type="submit"]'),
]);

for (const matId of [payload.p1Id, payload.p2Id]) {
  await pageA.goto(`${payload.baseUrl}/materials/${matId}/`, { waitUntil: "networkidle" });
  await Promise.all([
    pageA.waitForResponse((r) => r.url().includes(`/materials/${matId}/star/`) && r.status() === 200),
    pageA.click("[data-star-toggle]"),
  ]);
}
await ctxA.close();

// Context B (Device 2, clean localStorage): verify synced SavedFilter, starred list, recent list, then unstar legacy item
const ctxB = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const pageB = await ctxB.newPage();
await pageB.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await pageB.fill('input[name="username"]', payload.username);
await pageB.fill('input[name="password"]', payload.password);
await Promise.all([pageB.waitForNavigation({ waitUntil: "networkidle" }), pageB.click('button[type="submit"]')]);

const chip = pageB.locator(".preset-chip a");
await chip.first().waitFor({ state: "visible" });
await Promise.all([pageB.waitForNavigation({ waitUntil: "networkidle" }), chip.first().click()]);
const homeTitles = await pageB.locator("#material-results-list .material-title").allTextContents();
if (!homeTitles.includes("W1 Quantum Optics Survey") || !homeTitles.includes("W1 Legacy Baseline Note")) {
  throw new Error(`Device B saved filter apply failed: ${JSON.stringify(homeTitles)}`);
}

await pageB.goto(`${payload.baseUrl}/workspace/starred/`, { waitUntil: "networkidle" });
const starredBefore = await pageB.locator(".workspace-material-card .material-title").allTextContents();
if (starredBefore.length !== 2) {
  throw new Error(`Expected 2 starred materials on Device B, got ${JSON.stringify(starredBefore)}`);
}

// Unstar legacy item from /workspace/starred/
await Promise.all([
  pageB.waitForNavigation({ waitUntil: "networkidle" }),
  pageB.click(`.workspace-material-card:has-text("W1 Legacy Baseline Note") form[action="/materials/${payload.p2Id}/star/"] button`),
]);
const starredAfter = await pageB.locator(".workspace-material-card .material-title").allTextContents();
if (starredAfter.length !== 1 || starredAfter[0] !== "W1 Quantum Optics Survey") {
  throw new Error(`Unstar on Device B failed: ${JSON.stringify(starredAfter)}`);
}

// Check /workspace/recent/ personal & team tabs
await pageB.goto(`${payload.baseUrl}/workspace/recent/?tab=personal`, { waitUntil: "networkidle" });
const personalRecent = await pageB.locator("main").textContent();
await pageB.goto(`${payload.baseUrl}/workspace/recent/?tab=team`, { waitUntil: "networkidle" });
const teamRecent = await pageB.locator("main").textContent();
await ctxB.close();

if (!personalRecent.includes("W1 Quantum Optics Survey") || !teamRecent.includes("W1 Legacy Baseline Note")) {
  throw new Error("Recent workspace tabs missing expected activity");
}
return { ok: true };
"""
            run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "username": researcher.username,
                    "password": DEFAULT_E2E_PASSWORD,
                    "p1Id": paper1.pk,
                    "p2Id": paper2.pk,
                },
            )

    # W2
    def test_t4_p3_02_multi_format_dataset_paper_code_review_cycle(self) -> None:
        from library.models import Material

        with LiveE2EServer(isolated=True) as srv:
            lead = SeedFactory.create_user("w2_lead", must_change_password=False)
            reviewer = SeedFactory.create_user("w2_reviewer", must_change_password=False)
            grp = SeedFactory.create_group("W2 Review Lab", members=[lead, reviewer], managers=[lead], created_by=lead)

            c_lead = self._make_client(srv)
            c_lead.login(lead.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            up = c_lead.upload_files(
                files=[
                    ("files", ("README.md", b"# W2 Experiment\n\n**W2_README_TOKEN**\n", "text/markdown")),
                    ("files", ("metrics.csv", b"epoch,loss\n1,0.42\n2,0.18\n", "text/csv")),
                    ("files", ("plot.webp", make_webp_bytes(40, 30, (30, 140, 90)), "image/webp")),
                    ("files", ("train.py", b"def train():\n    return 'W2_PY_TOKEN'\n", "text/x-python")),
                    (
                        "files",
                        (
                            "slides.pptx",
                            make_pptx_bytes("W2 Deck", "W2_PPTX_TOKEN"),
                            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                        ),
                    ),
                ],
                data={"record_type": "material", "groups": [str(grp.pk)]},
                allow_redirects=False,
            )
            self.assertEqual(up.status_code, 302)

            md_mat = Material.objects.get(title="README", uploaded_by=lead)
            csv_mat = Material.objects.get(title="metrics", uploaded_by=lead)
            webp_mat = Material.objects.get(title="plot", uploaded_by=lead)
            py_mat = Material.objects.get(title="train", uploaded_by=lead)
            pptx_mat = Material.objects.get(title="slides", uploaded_by=lead)

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.reviewer);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

// Verify .csv, .webp, .py, .pptx previews
await page.goto(`${payload.baseUrl}/materials/${payload.csvId}/`, { waitUntil: "networkidle" });
if ((await page.locator(".csv-preview-table td", { hasText: "0.42" }).count()) === 0) {
  throw new Error("CSV preview table missing cell 0.42");
}
await page.goto(`${payload.baseUrl}/materials/${payload.webpId}/`, { waitUntil: "networkidle" });
const imgLoaded = await page.evaluate(() => {
  const img = document.querySelector("[data-preview-img]");
  return Boolean(img && img.complete && img.naturalWidth > 0);
});
if (!imgLoaded) throw new Error("WebP preview failed to load");

await page.goto(`${payload.baseUrl}/materials/${payload.pyId}/`, { waitUntil: "networkidle" });
const pyCode = await page.locator(".code-preview").textContent();
if (!pyCode.includes("W2_PY_TOKEN")) throw new Error("Python preview missing token");

await page.goto(`${payload.baseUrl}/materials/${payload.pptxId}/`, { waitUntil: "networkidle" });
if ((await page.locator('[data-preview-panel="original"] iframe').count()) !== 1) {
  throw new Error("PPTX PDF preview iframe missing");
}

// On .md: toggle original <-> text, drag resizer and verify persistence across reload, post v1 annotation
await page.goto(`${payload.baseUrl}/materials/${payload.mdId}/`, { waitUntil: "networkidle" });
await page.click('[data-preview-mode="text"]');
await page.waitForSelector('#panel-preview-text[data-text-loaded="1"]');
const mdExtracted = await page.locator("#extracted-text-body").textContent();
if (!mdExtracted.includes("W2_README_TOKEN")) throw new Error("Markdown extracted text missing");
await page.click('[data-preview-mode="original"]');

const resizer = page.locator("[data-detail-resizer]");
const rBox = await resizer.boundingBox();
if (!rBox) throw new Error("Detail resizer boundingBox missing at 1280x800");
await page.mouse.move(rBox.x + rBox.width / 2, rBox.y + rBox.height / 2);
await page.mouse.down();
await page.mouse.move(rBox.x - 70, rBox.y + rBox.height / 2, { steps: 5 });
await page.mouse.up();
const draggedVal = await resizer.getAttribute("aria-valuenow");
const storedVal = await page.evaluate(() => localStorage.getItem("teaminfo:detail-inspector-width"));
if (!storedVal || storedVal !== draggedVal || Number(draggedVal) <= 344) {
  throw new Error(`Resizer drag did not persist wider width: dragged=${draggedVal}, stored=${storedVal}`);
}
await page.reload({ waitUntil: "networkidle" });
const reloadedVal = await page.locator("[data-detail-resizer]").getAttribute("aria-valuenow");
if (reloadedVal !== draggedVal) {
  throw new Error(`Resizer width did not persist across reload: ${reloadedVal} != ${draggedVal}`);
}

await page.fill("#ann-body-input", "W2 Review Note for v1");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('.annotation-create-form button[type="submit"]'),
]);
await ctx.close();
return { ok: true };
"""
            run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "reviewer": reviewer.username,
                    "password": DEFAULT_E2E_PASSWORD,
                    "mdId": md_mat.pk,
                    "csvId": csv_mat.pk,
                    "webpId": webp_mat.pk,
                    "pyId": py_mat.pk,
                    "pptxId": pptx_mat.pk,
                },
            )

            # Lead uploads v2 of README.md, reviewer posts v2 annotation and checks v1 vs v2 history
            self.assertEqual(
                c_lead.post_multipart(
                    f"/materials/{md_mat.pk}/replace/",
                    files={
                        "file": ("README_v2.md", b"# W2 Experiment v2\n\n**W2_README_V2_TOKEN**\n", "text/markdown")
                    },
                    allow_redirects=False,
                    csrf_from=f"/materials/{md_mat.pk}/",
                ).status_code,
                302,
            )
            c_rev = self._make_client(srv)
            c_rev.login(reviewer.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(
                c_rev.post(
                    f"/materials/{md_mat.pk}/annotations/",
                    data={"body": "W2 Review Note for v2"},
                    allow_redirects=False,
                    csrf_from=f"/materials/{md_mat.pk}/",
                ).status_code,
                302,
            )
            v1_only = c_rev.get(f"/materials/{md_mat.pk}/", params={"ann_version": "1"}).text
            v2_only = c_rev.get(f"/materials/{md_mat.pk}/", params={"ann_version": "2"}).text
            self.assertIn("W2 Review Note for v1", v1_only)
            self.assertNotIn("W2 Review Note for v2", v1_only)
            self.assertIn("W2 Review Note for v2", v2_only)
            self.assertNotIn("W2 Review Note for v1", v2_only)

    # W3
    def test_t4_p3_03_literature_survey_bib_import_relations_and_export(self) -> None:
        from library.models import Material

        with LiveE2EServer(isolated=True) as srv:
            researcher = SeedFactory.create_user("w3_researcher", must_change_password=False)
            grp = SeedFactory.create_group("W3 Survey Group", members=[researcher], created_by=researcher)

            SeedFactory.create_material_with_version(
                title="W3 Existing Reference Paper",
                uploaded_by=researcher,
                groups=[grp],
                record_type="publication",
                file_name="w3_existing.pdf",
                file_bytes=make_pdf_bytes("existing"),
                pub_kwargs={
                    "authors": "Li, Lei",
                    "journal_name": "Nature Photonics",
                    "publication_year": 2024,
                    "doi": "10.1000/survey.dup",
                },
            )
            dataset, _ = SeedFactory.create_material_with_version(
                title="W3 Benchmark Dataset",
                uploaded_by=researcher,
                groups=[grp],
                file_name="w3_data.csv",
                file_bytes=make_text_bytes("x,y\n1,2\n"),
            )
            code_mat, _ = SeedFactory.create_material_with_version(
                title="W3 Eval Script",
                uploaded_by=researcher,
                groups=[grp],
                file_name="w3_eval.py",
                file_bytes=make_text_bytes("print('ok')\n"),
            )

            bib_entries = [
                make_bibtex_str(
                    key="dup2024",
                    title="W3 Duplicate DOI Entry",
                    author="Li, Lei",
                    year="2024",
                    journal="Nature Photonics",
                    doi="10.1000/survey.dup",
                ),
                *[
                    make_bibtex_str(
                        key=f"w3new{i}",
                        title=f"W3 Imported Survey Paper {i}",
                        author=f"Author{i}, Alice",
                        year="2025" if i % 2 == 0 else "2026",
                        journal="IEEE Trans Survey",
                        doi=f"10.1000/w3.new.{i}",
                    )
                    for i in range(1, 5)
                ],
            ]
            bib_b64 = base64.b64encode("\n".join(bib_entries).encode("utf-8")).decode("ascii")

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.addInitScript(() => {
  window.__copiedText = "";
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: async (t) => { window.__copiedText = t; } },
    configurable: true,
  });
});

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

// 1) Batch .bib upload -> preview with 1 duplicate warning -> confirm import 4 new papers
await page.goto(`${payload.baseUrl}/publications/import-bib/`, { waitUntil: "networkidle" });
await page.setInputFiles("#bib-file-input", {
  name: "survey5.bib",
  mimeType: "text/plain",
  buffer: Buffer.from(payload.bibB64, "base64"),
});
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('main form button[type="submit"]'),
]);

const dupRows = await page.locator("tr.bib-row-duplicate").count();
const checkedCount = await page.locator('input[name="selected_entries"]:checked').count();
const dupAlertText = await page.locator("tr.bib-row-duplicate").textContent();
if (dupRows !== 1 || checkedCount !== 4 || !dupAlertText.includes("DOI")) {
  throw new Error(`Expected 1 duplicate row & 4 checked, got dupRows=${dupRows}, checked=${checkedCount}`);
}

await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]:has-text("确认导入勾选文献")'),
]);

// 2) Inspect /publications/ overview strip and multi-select bulk copy GB/T 7714 & APA
const stripText = await page.locator(".pub-overview-strip").textContent();
if (!stripText.includes("2025") || !stripText.includes("IEEE Trans Survey")) {
  throw new Error(`Overview strip missing expected summary: ${stripText}`);
}
const boxes = page.locator("[data-pub-select]");
await boxes.nth(0).check();
await boxes.nth(1).check();
await page.click('[data-pub-bulk-copy="gbt"]');
await page.waitForFunction(() => document.querySelector("[data-pub-copy-status]")?.textContent.includes("GB/T 7714"));
const gbtCopied = await page.evaluate(() => window.__copiedText);
await page.click('[data-pub-bulk-copy="apa"]');
await page.waitForFunction(() => document.querySelector("[data-pub-copy-status]")?.textContent.includes("APA"));
const apaCopied = await page.evaluate(() => window.__copiedText);
if (!gbtCopied || !apaCopied || gbtCopied === apaCopied) {
  throw new Error("Bulk copy did not produce distinct GB/T 7714 and APA outputs");
}

// 3) Link imported paper <-> dataset and paper <-> code via relation autocomplete
const firstPubHref = await page.locator('.pub-list > li a[href^="/materials/"]').first().getAttribute("href");
await page.goto(`${payload.baseUrl}${firstPubHref}`, { waitUntil: "networkidle" });

for (const rel of [
  { query: "W3 Benchmark Dataset", relType: "paper_dataset", expectedTitle: "W3 Benchmark Dataset" },
  { query: "W3 Eval Script", relType: "paper_code", expectedTitle: "W3 Eval Script" },
]) {
  await page.selectOption("#rel-type-select", rel.relType);
  await page.fill("[data-relation-search]", rel.query);
  const opt = page.locator(".relation-suggest-btn", { hasText: rel.expectedTitle });
  await opt.waitFor({ state: "visible", timeout: 5000 });
  await opt.click();
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('.relation-add-form button[type="submit"]'),
  ]);
}
const relText = await page.locator("[data-relation-list]").textContent();
await ctx.close();

if (!relText.includes("W3 Benchmark Dataset") || !relText.includes("W3 Eval Script")) {
  throw new Error(`Expected linked dataset and code in relation list: ${relText}`);
}
return { firstPubHref };
"""
            res = run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "username": researcher.username,
                    "password": DEFAULT_E2E_PASSWORD,
                    "bibB64": bib_b64,
                },
            )
            # Verify bidirectional reverse links on dataset & code detail pages
            imported_pub = Material.objects.get(pk=int(re.search(r"/materials/(\d+)/", res["firstPubHref"]).group(1)))
            c = self._make_client(srv)
            c.login(researcher.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertIn(imported_pub.title, c.get(f"/materials/{dataset.pk}/").text)
            self.assertIn(imported_pub.title, c.get(f"/materials/{code_mat.pk}/").text)

    # W4
    def test_t4_p3_04_confidentiality_revocation_across_collab_features(self) -> None:
        from django.utils import timezone

        with LiveE2EServer(isolated=True) as srv:
            staff = SeedFactory.create_user("w4_staff", is_staff=True, must_change_password=False)
            user_u = SeedFactory.create_user("w4_user_u", must_change_password=False)
            grp_a = SeedFactory.create_group("W4 Confidential A", members=[staff, user_u], created_by=staff)
            grp_b = SeedFactory.create_group("W4 Shared B", members=[staff, user_u], created_by=staff)

            mat_a1, _ = SeedFactory.create_material_with_version(
                title="W4_SecretAlpha_Paper",
                uploaded_by=staff,
                groups=[grp_a],
                record_type="publication",
                file_name="w4_a1.pdf",
                file_bytes=make_pdf_bytes("secret a1"),
                pub_kwargs={"authors": "SecretAuthor", "publication_year": 2025, "doi": "10.1000/w4.secret.a1"},
            )
            mat_a2, _ = SeedFactory.create_material_with_version(
                title="W4_SecretAlpha_Dataset",
                uploaded_by=staff,
                groups=[grp_a],
                file_name="w4_a2.csv",
                file_bytes=make_text_bytes("a,b\n1,2\n"),
            )
            mat_b1, _ = SeedFactory.create_material_with_version(
                title="W4_SharedBeta_Doc",
                uploaded_by=user_u,
                groups=[grp_b],
                file_name="w4_b1.txt",
                file_bytes=make_text_bytes("shared beta doc"),
            )

            cu = self._make_client(srv)
            cs = self._make_client(srv)
            cu.login(user_u.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            cs.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Before revocation: User U stars A1 & B1, views A1 & B1, saves filter on Group A, links B1 <-> A1 & B1 <-> A2
            for m in (mat_a1, mat_b1):
                self.assertEqual(cu.get(f"/materials/{m.pk}/").status_code, 200)
                self.assertEqual(
                    cu.post(f"/materials/{m.pk}/star/", data={}, csrf_from=f"/materials/{m.pk}/").status_code, 200
                )
            self.assertEqual(
                cu.post(
                    "/filters/saved/",
                    data={"name": "W4 Group A Filter", "query_string": f"group={grp_a.pk}&q=W4_SecretAlpha"},
                    headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
                    csrf_from="/",
                ).status_code,
                201,
            )
            for target in (mat_a1, mat_a2):
                self.assertEqual(
                    cu.post(
                        f"/materials/{mat_b1.pk}/relations/",
                        data={"target_material_id": str(target.pk), "relation_type": "related"},
                        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
                        csrf_from=f"/materials/{mat_b1.pk}/",
                    ).status_code,
                    201,
                )

            # Revoke Group A membership and soft-delete A2
            grp_a.members.remove(user_u)
            mat_a2.deleted_at = timezone.now()
            mat_a2.deleted_by = staff
            mat_a2.save(update_fields=["deleted_at", "deleted_by"])

            # Verify complete concealment for User U
            starred_html = cu.get("/workspace/starred/").text
            self.assertIn("W4_SharedBeta_Doc", starred_html)
            self.assertNotIn("W4_SecretAlpha_Paper", starred_html)

            recent_html = cu.get("/workspace/recent/").text
            self.assertIn("W4_SharedBeta_Doc", recent_html)
            self.assertNotIn("W4_SecretAlpha_Paper", recent_html)

            b1_detail = cu.get(f"/materials/{mat_b1.pk}/").text
            self.assertNotIn("W4_SecretAlpha_Paper", b1_detail)
            self.assertNotIn("W4_SecretAlpha_Dataset", b1_detail)

            rel_search = cu.get(
                f"/materials/{mat_b1.pk}/relations/search/",
                params={"q": "W4_SecretAlpha"},
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            )
            self.assertEqual(rel_search.status_code, 200)
            self.assertEqual(rel_search.json()["results"], [])

            saved_probe = cu.get("/", params={"group": str(grp_a.pk), "q": "W4_SecretAlpha"})
            self.assertEqual(saved_probe.status_code, 200)
            self.assertEqual(_extract_home_titles(saved_probe.text), [])

            # .bib duplicate check must NOT leak Group A's secret DOI/title
            dup_bib = make_bibtex_str(
                key="probe_secret",
                title="W4_SecretAlpha_Paper",
                author="Probe",
                year="2025",
                journal="Unknown",
                doi="10.1000/w4.secret.a1",
            )
            bib_preview = cu.post(
                "/publications/import-bib/",
                data={"step": "preview", "bibtex_text": dup_bib, "groups": [str(grp_b.pk)]},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(bib_preview.status_code, 200)
            self.assertNotIn("bib-row-duplicate", bib_preview.text)
            self.assertIn("未发现重复", bib_preview.text)

            # Non-staff User U receives 404 on /manage/audit/, while Staff S observes U's collab audit trail
            self.assertEqual(cu.get("/manage/audit/", allow_redirects=False).status_code, 404)
            staff_audit = cs.get("/manage/audit/", params={"actor": str(user_u.pk)})
            self.assertEqual(staff_audit.status_code, 200)
            self.assertIn("material.star", staff_audit.text)
            self.assertIn("material.relation.create", staff_audit.text)

    # W5
    def test_t4_p3_05_large_scale_admin_governance_and_audit_investigation(self) -> None:
        from django.contrib.auth import get_user_model
        from django.utils import timezone

        from library.models import (
            ArchiveGroup,
            AuditLog,
            Journal,
            Material,
            MaterialCategory,
            MaterialCollection,
            UserAccountState,
        )

        with LiveE2EServer(isolated=True) as srv:
            staff = SeedFactory.create_user("w5_staff", is_staff=True, must_change_password=False)
            user_model = get_user_model()
            now = timezone.now()

            # Bulk seed >60 users, groups, collections, categories, journals, audit logs, and >220 deleted materials
            users = [user_model(username=f"w5_u_{i:03d}") for i in range(60)]
            for u in users:
                u.set_unusable_password()
            user_model.objects.bulk_create(users)
            created_users = list(user_model.objects.filter(username__startswith="w5_u_").order_by("username"))
            UserAccountState.objects.bulk_create(
                [UserAccountState(user=u, must_change_password=False) for u in created_users]
            )
            target_user = created_users[-1]  # falls on page 2

            ArchiveGroup.objects.bulk_create([ArchiveGroup(name=f"W5_Group_{i:03d}") for i in range(60)])
            MaterialCollection.objects.bulk_create(
                [MaterialCollection(name=f"W5_Col_{i:03d}", created_by=staff) for i in range(60)]
            )
            MaterialCategory.objects.bulk_create([MaterialCategory(name=f"W5_Cat_{i:03d}") for i in range(60)])
            Journal.objects.bulk_create(
                [Journal(name=f"W5_Journal_{i:03d}", normalized_name=f"w5_journal_{i:03d}") for i in range(60)]
            )

            AuditLog.objects.bulk_create(
                [
                    AuditLog(
                        actor=target_user,
                        action="material.download",
                        object_type="Material",
                        object_id="=SUM(1,1)" if i == 0 else str(i),
                        details={"note": f"w5_audit_item_{i:02d}"},
                    )
                    for i in range(60)
                ]
            )
            Material.objects.bulk_create(
                [
                    Material(
                        title=f"W5_Deleted_{i:03d}",
                        uploaded_by=target_user,
                        deleted_at=now - timedelta(seconds=i),
                        deleted_by=staff,
                    )
                    for i in range(225)
                ]
            )

            cs = self._make_client(srv)
            cs.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Verify server-side search + page 2 pagination across all 5 /manage/* tables
            checks = [
                ("/manage/users/", "w5_u_059", "w5_u_000"),
                ("/manage/groups/", "W5_Group_059", "W5_Group_000"),
                ("/manage/collections/", "W5_Col_059", "W5_Col_000"),
                ("/manage/categories/", "W5_Cat_059", "W5_Cat_000"),
                ("/manage/journals/", "W5_Journal_059", "W5_Journal_000"),
            ]
            for route, p2_token, p1_token in checks:
                page2 = cs.get(route, params={"page": "2"})
                self.assertEqual(page2.status_code, 200, route)
                self.assertIn(p2_token, page2.text)
                self.assertNotIn(p1_token, page2.text)
                searched = cs.get(route, params={"q": p2_token})
                self.assertEqual(searched.status_code, 200, route)
                self.assertIn(p2_token, searched.text)

            # Recycle bin >220 items: page 1 has 50 items, batch restore page 1 cleanly
            rb_p1 = cs.get("/recycle-bin/")
            self.assertEqual(rb_p1.status_code, 200)
            self.assertIn("共 225 份（本页 50 份）", rb_p1.text)
            p1_ids = re.findall(r'<input type="checkbox" name="materials" value="(\d+)">', rb_p1.text)
            self.assertEqual(len(p1_ids), 50)
            self.assertEqual(
                cs.post(
                    "/recycle-bin/batch/",
                    data={"operation": "restore_materials", "materials": p1_ids},
                    allow_redirects=False,
                    csrf_from="/recycle-bin/",
                ).status_code,
                302,
            )
            self.assertIn("共 175 份（本页 50 份）", cs.get("/recycle-bin/").text)

            # Audit investigation: actor + action + date range + page 2 + formula-safe CSV export
            today = timezone.localdate(now).isoformat()
            audit_p2 = cs.get(
                "/manage/audit/",
                params={
                    "actor": str(target_user.pk),
                    "action": "material.download",
                    "date_from": today,
                    "date_to": today,
                    "page": "2",
                },
            )
            self.assertEqual(audit_p2.status_code, 200)
            self.assertIn('第 <span class="tabular">2 / 2</span> 页', audit_p2.text)

            csv_resp = cs.get(
                "/manage/audit/",
                params={"actor": str(target_user.pk), "action": "material.download", "export": "csv"},
            )
            self.assertEqual(csv_resp.status_code, 200)
            self.assertTrue(csv_resp.content.startswith(b"\xef\xbb\xbf"))
            rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
            self.assertEqual(len(rows), 61)
            self.assertIn("'=SUM(1,1)", "\n".join(",".join(r) for r in rows))

    # W6
    def test_t4_p3_06_storage_lifecycle_backup_gc_and_observability(self) -> None:
        backup_dir = tempfile.mkdtemp(prefix="teaminfo-e2e-w6-backup-")
        self.addCleanup(shutil.rmtree, backup_dir, True)

        active_bytes = b"W6 active corpus payload " * 12
        active_sha = hashlib.sha256(active_bytes).hexdigest()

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

staff = SeedFactory.create_user("w6_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("W6 Storage Lab", members=[staff], managers=[staff], created_by=staff)
mat, _ = SeedFactory.create_material_with_version(
    title="W6 Active Corpus",
    uploaded_by=staff,
    groups=[grp],
    file_name="w6_active.bin",
    file_bytes=bytes.fromhex(payload["hex"]),
)

# Seed an orphan StoredFile + blob + orphan preview
orphan_bytes = b"W6 orphan bytes " * 8
orphan_sha = hashlib.sha256(orphan_bytes).hexdigest()
sf_orphan = StoredFile(sha256=orphan_sha, file_size=len(orphan_bytes), content_type="application/octet-stream")
sf_orphan.file.save(f"{orphan_sha[:2]}/{orphan_sha}", ContentFile(orphan_bytes), save=False)
sf_orphan.save()
old_dt = timezone.now() - timedelta(hours=36)
StoredFile.objects.filter(pk=sf_orphan.pk).update(created_at=old_dt)
old_ts = time.time() - 36 * 3600
os.utime(Path(settings.MEDIA_ROOT) / sf_orphan.file.name, (old_ts, old_ts))

orphan_prev = Path(settings.MEDIA_ROOT) / "previews" / "88888" / "1" / "stale.pdf"
orphan_prev.parent.mkdir(parents=True, exist_ok=True)
orphan_prev.write_bytes(b"%PDF-1.4\\n%w6\\n")
os.utime(orphan_prev, (old_ts, old_ts))

print(json.dumps({"staff": staff.username, "group_id": grp.pk, "mat_id": mat.pk}))
""",
                    extra_payload={"hex": active_bytes.hex()},
                )
            )

            c = self._make_client(srv)
            c.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)

            # 1) Upload, replace, soft-delete + purge one material, then inspect /system/
            temp_up = c.upload_files(
                files=[("files", ("w6_temp.txt", b"W6 temporary v1 bytes", "text/plain"))],
                data={
                    "record_type": "material",
                    "groups": [str(seeded["group_id"])],
                    "title": "W6 Temp Purge Target",
                },
                allow_redirects=False,
            )
            self.assertEqual(temp_up.status_code, 302)
            temp_id = json.loads(
                seed_in_subprocess_db(
                    srv,
                    "import json; from library.models import Material; print(json.dumps(Material.objects.get(title='W6 Temp Purge Target').pk))",
                )
            )
            self.assertEqual(
                c.post_multipart(
                    f"/materials/{temp_id}/replace/",
                    files={"file": ("w6_temp_v2.txt", b"W6 temporary v2 bytes", "text/plain")},
                    allow_redirects=False,
                    csrf_from=f"/materials/{temp_id}/",
                ).status_code,
                302,
            )
            self.assertEqual(
                c.post(
                    f"/materials/{temp_id}/delete/",
                    data={},
                    allow_redirects=False,
                    csrf_from=f"/materials/{temp_id}/",
                ).status_code,
                302,
            )
            self.assertEqual(
                c.post(
                    "/recycle-bin/batch/",
                    data={"operation": "purge_materials", "confirmed": "yes", "materials": [str(temp_id)]},
                    allow_redirects=False,
                    csrf_from="/recycle-bin/",
                ).status_code,
                302,
            )

            sys_before = c.get("/system/")
            self.assertEqual(sys_before.status_code, 200)
            self.assertIn("group-storage-table", sys_before.text)
            self.assertIn("W6 Storage Lab", sys_before.text)
            # 1 seeded orphan StoredFile + 2 orphan StoredFiles from purged temp_id v1/v2 + 1 orphan preview = 4
            self.assertIn("4</span> 项", sys_before.text)

            reindex_resp = c.post("/system/reindex/", data={}, csrf_from="/system/")
            self.assertEqual(reindex_resp.status_code, 200)
            self.assertIn("MEILI_ENABLED=0", reindex_resp.text)

            # 2) gc_storage --dry-run -> gc_storage -> verify_storage
            gc_dry = json.loads(_run_manage_cmd(srv, "gc_storage", "--dry-run", "--grace-hours", "0", "--json").stdout)
            self.assertEqual(gc_dry["orphan_stored_files_deleted"], 3)
            self.assertEqual(gc_dry["orphan_previews_deleted"], 1)

            gc_run = json.loads(_run_manage_cmd(srv, "gc_storage", "--grace-hours", "0", "--json").stdout)
            self.assertEqual(gc_run["orphan_stored_files_deleted"], 3)
            self.assertEqual(gc_run["orphan_previews_deleted"], 1)

            verify = json.loads(_run_manage_cmd(srv, "verify_storage", "--json").stdout)
            self.assertTrue(verify["ok"])
            self.assertEqual(verify["active_issues"], 0)

            sys_after = c.post(
                "/system/", data={"action": "refresh_storage"}, allow_redirects=True, csrf_from="/system/"
            )
            self.assertEqual(sys_after.status_code, 200)
            self.assertIn("0</span> 项", sys_after.text)

            # 3) scripts/backup.sh + scripts/restore-check.sh roundtrip
            backup_proc = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "scripts" / "backup.sh"),
                    "--mode",
                    "sqlite",
                    "--data-root",
                    str(srv.data_root),
                    "--sqlite-path",
                    str(srv.db_path),
                    "--output-dir",
                    backup_dir,
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                backup_proc.returncode, 0, f"backup.sh failed:\n{backup_proc.stdout}\n{backup_proc.stderr}"
            )
            archives = sorted(Path(backup_dir).glob("teaminfo-backup-sqlite-*.tar.gz"))
            self.assertEqual(len(archives), 1)

            restore_proc = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "scripts" / "restore-check.sh"),
                    "--archive",
                    str(archives[0]),
                    "--mode",
                    "sqlite",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                restore_proc.returncode,
                0,
                f"restore-check.sh failed:\n{restore_proc.stdout}\n{restore_proc.stderr}",
            )
            self.assertIn("Restore check PASSED", restore_proc.stdout)

            # 4) Remaining active material remains downloadable with exact SHA-256
            dl = c.get(f"/materials/{seeded['mat_id']}/download/")
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(hashlib.sha256(dl.content).hexdigest(), active_sha)

    # W7
    def test_t4_p3_07_chunked_large_queue_upload_with_transient_failure(self) -> None:
        with IsolatedSubprocessServer(debug=False, extra_env={"UPLOAD_CHUNK_MAX_FILES": "2"}) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
user = SeedFactory.create_user("w7_researcher", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("W7 Queue Group", members=[user], managers=[user], created_by=user)
folder = SeedFactory.create_folder(grp, "W7_Target_Dir", created_by=user)
cat = SeedFactory.create_category("W7 Experiment Data")
print(json.dumps({"username": user.username, "group_id": grp.pk, "folder_id": folder.pk, "cat_id": cat.pk}))
""",
                )
            )
            files_payload = [
                {
                    "name": f"w7_file_{i}.txt",
                    "mimeType": "text/plain",
                    "contentB64": base64.b64encode(f"W7 queue content #{i}\n".encode()).decode("ascii"),
                }
                for i in range(4)
            ]

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.selectOption("#upload-folder", String(payload.folderId));
await page.setInputFiles(
  "#id_files",
  payload.files.map((f) => ({
    name: f.name,
    mimeType: f.mimeType,
    buffer: Buffer.from(f.contentB64, "base64"),
  }))
);
await page.waitForSelector("#queue-batch-controls:not([hidden])", { timeout: 5000 });
await page.selectOption("#batch-apply-category", String(payload.catId));
await page.fill("#batch-apply-tags", "w7-recovered,batch");
await page.fill("#batch-apply-date", "2026-06-15");
await page.click("#apply-batch-metadata");

// Abort the 2nd POST /upload/ request once to simulate transient network failure on chunk 2
let postCount = 0;
await page.route("**/upload/", async (route) => {
  if (route.request().method() === "POST") {
    postCount += 1;
    if (postCount === 2) {
      await route.abort("failed");
      return;
    }
  }
  await route.continue();
});

await page.click("#upload-submit-btn");
await page.waitForSelector("#retry-failed-uploads:not([hidden])", { timeout: 10000 });

const midStatuses = await page.locator("#per-file-metadata .file-row-status").allTextContents();
const doneCount = midStatuses.filter((s) => s.includes("已入库")).length;
const failedCount = midStatuses.filter((s) => s.includes("网络中断")).length;
if (doneCount !== 2 || failedCount !== 2) {
  throw new Error(`Expected 2 done + 2 network-failed before retry, got ${JSON.stringify(midStatuses)}`);
}

// Recover network & retry failed chunk -> completes into same UploadBatch and navigates to /batches/<id>/
await page.unroute("**/upload/");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle", timeout: 20000 }),
  page.click("#retry-failed-uploads"),
]);

const finalUrl = page.url();
const batchText = await page.locator("main").textContent();
await ctx.close();
if (!/\/batches\/\d+\/$/.test(new URL(finalUrl).pathname)) {
  throw new Error(`Expected redirect to /batches/<id>/ after retry, got ${finalUrl}`);
}
return { finalUrl, batchText };
"""
            res = run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "username": seeded["username"],
                    "password": DEFAULT_E2E_PASSWORD,
                    "folderId": seeded["folder_id"],
                    "catId": seeded["cat_id"],
                    "files": files_payload,
                },
            )
            self.assertIn("w7_file_3.txt", res["batchText"])

            db_check = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
from library.models import Material, UploadBatch
mats = list(Material.objects.filter(folder_id=payload["folder_id"], deleted_at__isnull=True).order_by("title"))
print(json.dumps({
    "count": len(mats),
    "batches": UploadBatch.objects.count(),
    "tags": [m.tags for m in mats],
    "dates": [str(m.document_date) for m in mats],
    "cats": [m.category_id for m in mats],
}))
""",
                    extra_payload={"folder_id": seeded["folder_id"]},
                )
            )
            self.assertEqual(db_check["count"], 4)
            self.assertEqual(db_check["batches"], 1)
            self.assertTrue(all(t == "w7-recovered,batch" for t in db_check["tags"]))
            self.assertTrue(all(d == "2026-06-15" for d in db_check["dates"]))
            self.assertTrue(all(cid == seeded["cat_id"] for cid in db_check["cats"]))

    # W8
    def test_t4_p3_08_zero_js_and_mobile_field_researcher_journey(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            researcher = SeedFactory.create_user("w8_field_user", must_change_password=False)
            grp = SeedFactory.create_group("W8 Field Lab", members=[researcher], created_by=researcher)
            SeedFactory.create_material_with_version(
                title="W8 Preseeded Field Note",
                uploaded_by=researcher,
                groups=[grp],
                file_name="w8_note.txt",
                file_bytes=make_text_bytes("W8FieldSearchToken"),
                extracted_text="W8FieldSearchToken",
            )
            pdf_b64 = base64.b64encode(make_pdf_bytes("W8 Field Publication PDF")).decode("ascii")

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, javaScriptEnabled: false });
const page = await ctx.newPage();

// 1) Login on 390x844 mobile without JS
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

// 2) Home: verify html:not(.has-js), mobile filter disclosure works, search query works, no overflow
const homeState = await page.evaluate(() => ({
  hasJs: document.documentElement.classList.contains("has-js"),
  overflow: document.documentElement.scrollWidth > window.innerWidth,
}));
if (homeState.hasJs || homeState.overflow) {
  throw new Error(`No-JS mobile home failed: ${JSON.stringify(homeState)}`);
}
await page.fill("#search-query", "W8FieldSearchToken");
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('.search-box button[type="submit"]')]);
const searchTitles = await page.locator("#material-results-list .material-title").allTextContents();
if (!searchTitles.includes("W8 Preseeded Field Note")) {
  throw new Error(`No-JS search failed: ${JSON.stringify(searchTitles)}`);
}

// 3) Upload publication without JS: #publication-fields must be visible immediately
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
const pubVisible = await page.locator("#publication-fields").isVisible();
if (!pubVisible) throw new Error("#publication-fields hidden in no-JS mode");

await page.selectOption("#id_record_type", "publication");
await page.fill("#id_title", "W8 Mobile NoJS Paper");
const grpBox = page.locator('input[name="groups"]').first();
if (!(await grpBox.isChecked())) await grpBox.check();
await page.fill("#id_authors", "Wang, Ning");
await page.fill("#id_publication_year", "2026");
await page.fill("#id_journal_name", "Mobile Field Journal");
await page.fill("#id_doi", "10.1000/w8.nojs.2026");
await page.setInputFiles("#id_files", {
  name: "w8_pub.pdf",
  mimeType: "application/pdf",
  buffer: Buffer.from(payload.pdfB64, "base64"),
});
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click("#upload-submit-btn")]);

// Follow batch -> detail page
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('main a[href^="/materials/"]'),
]);
const detailUrl = page.url();

// 4) Inspect all 3 citation panels visible without JS
const citeVisibility = await page.evaluate(() => ({
  bibtex: getComputedStyle(document.querySelector('[data-cite-panel="bibtex"]')).display !== "none",
  gbt: getComputedStyle(document.querySelector('[data-cite-panel="gbt"]')).display !== "none",
  apa: getComputedStyle(document.querySelector('[data-cite-panel="apa"]')).display !== "none",
  overflow: document.documentElement.scrollWidth > window.innerWidth,
}));
if (!citeVisibility.bibtex || !citeVisibility.gbt || !citeVisibility.apa || citeVisibility.overflow) {
  throw new Error(`No-JS citations/overflow failed: ${JSON.stringify(citeVisibility)}`);
}

// 5) Post annotation via standard POST + toggle star via standard POST -> check /workspace/starred/
await page.fill("#ann-body-input", "W8 NoJS Mobile Annotation");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('.annotation-create-form button[type="submit"]'),
]);
const annRendered = await page.locator(".annotation-list").textContent();
if (!annRendered.includes("W8 NoJS Mobile Annotation")) {
  throw new Error("No-JS annotation failed to persist");
}

await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('[data-star-form] button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/workspace/starred/`, { waitUntil: "networkidle" });
const starredText = await page.locator("main").textContent();
const starredOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
await ctx.close();
if (!starredText.includes("W8 Mobile NoJS Paper") || starredOverflow) {
  throw new Error(`No-JS starred page failed: overflow=${starredOverflow}`);
}
return { detailUrl };
"""
            run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "username": researcher.username,
                    "password": DEFAULT_E2E_PASSWORD,
                    "pdfB64": pdf_b64,
                },
            )

    # W9
    def test_t4_p3_09_full_production_topology_csp_and_a11y_audit(self) -> None:
        meili_httpd, meili_state, meili_url = _start_mock_meilisearch()
        try:
            with IsolatedSubprocessServer(debug=False, meili_enabled=True, meili_url=meili_url) as srv:
                sample_bytes = b"W9_TOPOLOGY_RANGE_BYTES_" * 16  # 384 bytes
                seeded = json.loads(
                    seed_in_subprocess_db(
                        srv,
                        """
import json
from tests.e2e.harness import make_pdf_bytes

staff = SeedFactory.create_user("w9_staff", password=DEFAULT_E2E_PASSWORD, is_staff=True, is_superuser=True, must_change_password=False)
grp = SeedFactory.create_group("W9 Prod Topology", members=[staff], managers=[staff], created_by=staff)
pub, _ = SeedFactory.create_material_with_version(
    title="W9 Topology Benchmark Paper",
    uploaded_by=staff,
    groups=[grp],
    record_type="publication",
    file_name="w9_paper.pdf",
    file_bytes=make_pdf_bytes("W9 Topology Benchmark PDF"),
    extracted_text="W9TopologyToken full production verification",
    pub_kwargs={"authors": "Zhang, Wei", "publication_year": 2026, "doi": "10.1000/w9.2026"},
)
bin_mat, _ = SeedFactory.create_material_with_version(
    title="W9 Range Payload",
    uploaded_by=staff,
    groups=[grp],
    file_name="w9_range.bin",
    file_bytes=bytes.fromhex(payload["hex"]),
)
print(json.dumps({"staff": staff.username, "group_id": grp.pk, "pub_id": pub.pk, "bin_id": bin_mat.pk}))
""",
                        extra_payload={"hex": sample_bytes.hex()},
                    )
                )

                c1 = self._make_client(srv)
                c2 = self._make_client(srv)
                c1.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)
                c2.login(seeded["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)

                # 1) /system/reindex/ + Meilisearch convergence
                reindex_resp = c1.post("/system/reindex/", data={}, csrf_from="/system/")
                self.assertEqual(reindex_resp.status_code, 200)
                self.assertEqual(meili_state.stats(), (2, 2))
                search_resp = c1.get("/", params={"q": "W9TopologyToken"})
                self.assertIn("W9 Topology Benchmark Paper", re.sub(r"</?mark[^>]*>", "", search_resp.text))

                # 2) HTTP 409 optimistic concurrency conflict + force_overwrite=1
                edit_url = f"/materials/{seeded['pub_id']}/edit/"
                tok1 = re.search(r'name="expected_updated_at"\s+value="([^"]+)"', c1.get(edit_url).text).group(1)
                tok2 = re.search(r'name="expected_updated_at"\s+value="([^"]+)"', c2.get(edit_url).text).group(1)
                time.sleep(0.01)
                self.assertEqual(
                    c1.post(
                        edit_url,
                        data={
                            "record_type": "publication",
                            "title": "W9 Topology Benchmark Paper",
                            "groups": [str(seeded["group_id"])],
                            "authors": "Zhang, Wei",
                            "publication_year": "2026",
                            "doi": "10.1000/w9.2026",
                            "expected_updated_at": tok1,
                        },
                        allow_redirects=False,
                    ).status_code,
                    302,
                )
                r409 = c2.post(
                    edit_url,
                    data={
                        "record_type": "publication",
                        "title": "W9 Stale Edit",
                        "groups": [str(seeded["group_id"])],
                        "authors": "Zhang, Wei",
                        "publication_year": "2026",
                        "doi": "10.1000/w9.2026",
                        "expected_updated_at": tok2,
                    },
                    allow_redirects=False,
                )
                self.assertEqual(r409.status_code, 409)
                self.assertIn("conflict-banner", r409.text)

                # 3) RFC 9110 Range download (206 / 416) + strict CSP headers
                r206 = c1.get(f"/materials/{seeded['bin_id']}/download/", headers={"Range": "bytes=0-63"})
                self.assertEqual(r206.status_code, 206)
                self.assertEqual(r206.content, sample_bytes[:64])
                self.assertEqual(r206.headers.get("X-Content-Type-Options"), "nosniff")
                r416 = c1.get(f"/materials/{seeded['bin_id']}/download/", headers={"Range": "bytes=999999-"})
                self.assertEqual(r416.status_code, 416)

                # 4) Chromium strict CSP + ? shortcut modal + theme toggle (0 violations, 0 external requests)
                scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const cspViolations = [];
const pageErrors = [];
const externalReqs = [];
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({ directive: e.violatedDirective, blockedURI: e.blockedURI });
  });
});
page.on("pageerror", (e) => pageErrors.push(e.message));
const baseOrigin = new URL(payload.baseUrl).origin;
page.on("request", (req) => {
  if (!helpers.isAllowedOrigin(req.url(), baseOrigin)) externalReqs.push(req.url());
});

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

await page.focus("a.button.primary");
await page.keyboard.press("?");
await page.waitForSelector("#shortcut-help-dialog[open]", { timeout: 5000 });
await page.keyboard.press("Escape");

await page.click('#workspace-topbar [data-theme-set="dark"]');
await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
await page.click('#workspace-topbar [data-theme-set="light"]');
await page.waitForFunction(() => document.documentElement.dataset.theme === "light");

const violations = await page.evaluate(() => window.__cspViolations);
await ctx.close();
if (violations.length || pageErrors.length || externalReqs.length) {
  throw new Error(`W9 strict CSP/network error: ${JSON.stringify({ violations, pageErrors, externalReqs })}`);
}
return { ok: true };
"""
                run_node_playwright(
                    self,
                    scenario_js,
                    {
                        "baseUrl": srv.base_url,
                        "username": seeded["staff"],
                        "password": DEFAULT_E2E_PASSWORD,
                    },
                )

                # 5) axe-core WCAG 2.2 AA audit across light, dark, and forced-colors under DEBUG=0 strict CSP
                routes = [
                    "/",
                    "/workspace/starred/",
                    "/publications/",
                    f"/materials/{seeded['pub_id']}/",
                    "/system/",
                    "/manage/audit/",
                ]
                reports = run_axe_audit_batch(
                    base_url=srv.base_url,
                    routes=routes,
                    contexts=[
                        {
                            "viewport": {"width": 1280, "height": 800},
                            "colorScheme": "light",
                            "forcedColors": "none",
                            "label": "1280x800-light",
                        },
                        {
                            "viewport": {"width": 1280, "height": 800},
                            "colorScheme": "dark",
                            "forcedColors": "none",
                            "label": "1280x800-dark",
                        },
                        {
                            "viewport": {"width": 390, "height": 844},
                            "colorScheme": "light",
                            "forcedColors": "active",
                            "hasTouch": True,
                            "label": "390x844-forced-colors",
                        },
                    ],
                    credentials=(seeded["staff"], DEFAULT_E2E_PASSWORD),
                    bypass_csp=False,
                    test_case=self,
                )
                assert_no_a11y_violations(reports, test_case=self)

            # 6) Verify X-Accel-Redirect header emission with NGINX_X_ACCEL_REDIRECT_PREFIX under DEBUG=0
            with IsolatedSubprocessServer(
                debug=False,
                extra_env={"NGINX_X_ACCEL_REDIRECT_PREFIX": "/internal-files"},
            ) as accel_srv:
                seeded_a = json.loads(
                    seed_in_subprocess_db(
                        accel_srv,
                        """
import json
staff = SeedFactory.create_user("w9_accel", password=DEFAULT_E2E_PASSWORD, is_staff=True, must_change_password=False)
grp = SeedFactory.create_group("W9 Accel Group", members=[staff], managers=[staff], created_by=staff)
mat, _ = SeedFactory.create_material_with_version(
    title="W9 Accel File",
    uploaded_by=staff,
    groups=[grp],
    file_name="w9.bin",
    file_bytes=b"W9 accel bytes",
)
print(json.dumps({"staff": staff.username, "mat_id": mat.pk}))
""",
                    )
                )
                ca = self._make_client(accel_srv)
                ca.login(seeded_a["staff"], DEFAULT_E2E_PASSWORD, expect_success=True)
                dl_accel = ca.get(f"/materials/{seeded_a['mat_id']}/download/")
                self.assertEqual(dl_accel.status_code, 200)
                self.assertEqual(dl_accel.content, b"")
                self.assertTrue(dl_accel.headers.get("X-Accel-Redirect", "").startswith("/internal-files/objects/"))
                self.assertEqual(dl_accel.headers.get("Referrer-Policy"), "same-origin")
                self.assertEqual(dl_accel.headers.get("X-Content-Type-Options"), "nosniff")
        finally:
            meili_httpd.shutdown()
            meili_httpd.server_close()
