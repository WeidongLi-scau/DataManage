from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter
import requests

from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialTextChunk,
    MaterialVersion,
    RecentMaterialAccess,
    UserAccountState,
)
from library.services.ocr import OCRResult
from library.services.search import get_hybrid_search_telemetry
from library.services.search import meili as meili_search
from library.services.tasks import process_version
from library.views._helpers import _enqueue_processing

REPO_ROOT = Path(__file__).resolve().parents[2]
VIEWER_MJS = REPO_ROOT / "library" / "static" / "library" / "vendor" / "pdfjs" / "teaminfo-pdf-viewer.mjs"
DETAIL_WORKSPACE_JS = REPO_ROOT / "library" / "static" / "library" / "js" / "detail-workspace.js"

User = get_user_model()


def _make_blank_pdf_bytes(num_pages: int = 2) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=300, height=400)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _run_node_esm(script: str, payload: dict | None = None) -> dict:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=json.dumps(payload or {}),
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node ESM failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    return json.loads(lines[-1]) if lines else {}


_ESM_CLOSE_READING_DRIVER = r"""
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const payload = JSON.parse(fs.readFileSync(0, "utf-8"));

class FakeClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  add(...tokens) { tokens.forEach((t) => { if (t) this.set.add(t); }); this._sync(); }
  remove(...tokens) { tokens.forEach((t) => this.set.delete(t)); this._sync(); }
  contains(t) { return this.set.has(t); }
  toggle(t, force) {
    if (force === undefined) {
      if (this.set.has(t)) { this.set.delete(t); this._sync(); return false; }
      this.set.add(t); this._sync(); return true;
    }
    if (force) this.set.add(t); else this.set.delete(t);
    this._sync();
    return Boolean(force);
  }
  _sync() { this.el._className = Array.from(this.set).join(" "); }
}

class FakeElement {
  constructor(tagName, ownerDocument) {
    this.tagName = String(tagName || "div").toUpperCase();
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.parentElement = null;
    this.attrs = {};
    this.listeners = new Map();
    this.classList = new FakeClassList(this);
    this._className = "";
    this._textContent = "";
    this._value = "";
    this.hidden = false;
    this.disabled = false;
    this.readOnly = false;
    this.open = false;
    this.tabIndex = 0;
    this.type = "";
    this.id = "";
    this.title = "";
    this.selectionStart = 0;
    this.selectionEnd = 0;
    this.dataset = new Proxy({}, {
      get: (_t, prop) => {
        const k = "data-" + String(prop).replace(/[A-Z]/g, (m) => "-" + m.toLowerCase());
        return this.attrs[k];
      },
      set: (_t, prop, val) => {
        const k = "data-" + String(prop).replace(/[A-Z]/g, (m) => "-" + m.toLowerCase());
        this.attrs[k] = String(val);
        return true;
      },
    });
  }
  set className(val) {
    this._className = String(val || "");
    this.classList.set = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get className() { return this._className; }
  set textContent(val) { this._textContent = String(val ?? ""); }
  get textContent() {
    if (this._textContent) return this._textContent;
    return this.children.map((c) => c.textContent).join("");
  }
  set value(val) { this._value = String(val ?? ""); }
  get value() { return this._value; }
  set href(val) { this.setAttribute("href", val); }
  get href() { return this.getAttribute("href") || ""; }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "class") this.className = String(v);
  }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  hasAttribute(k) { return k in this.attrs; }
  removeAttribute(k) { delete this.attrs[k]; }
  append(...nodes) {
    for (const node of nodes) {
      if (node == null) continue;
      if (typeof node === "string") {
        this._textContent += node;
      } else {
        node.parentElement = this;
        this.children.push(node);
      }
    }
  }
  prepend(...nodes) {
    const added = [];
    for (const node of nodes) {
      if (node == null || typeof node === "string") continue;
      node.parentElement = this;
      added.push(node);
    }
    this.children.unshift(...added);
  }
  after(...nodes) {
    if (!this.parentElement) return;
    const siblings = this.parentElement.children;
    const idx = siblings.indexOf(this);
    if (idx < 0) return;
    const added = [];
    for (const node of nodes) {
      if (node == null || typeof node === "string") continue;
      node.parentElement = this.parentElement;
      added.push(node);
    }
    siblings.splice(idx + 1, 0, ...added);
  }
  remove() {
    if (!this.parentElement) return;
    const idx = this.parentElement.children.indexOf(this);
    if (idx >= 0) this.parentElement.children.splice(idx, 1);
    this.parentElement = null;
  }
  scrollTo() {}
  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentElement;
    }
    return false;
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._textContent = "";
    this.append(...nodes);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const arr = this.listeners.get(type) || [];
    const idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  }
  dispatchEvent(event) {
    if (!event.target) event.target = this;
    event.defaultPrevented = false;
    event.preventDefault = () => { event.defaultPrevented = true; };
    event.stopPropagation = () => { event._stopped = true; };
    let cur = this;
    while (cur) {
      const fns = cur.listeners.get(event.type) || [];
      for (const fn of fns) fn(event);
      if (event._stopped || !event.bubbles) break;
      cur = cur.parentElement;
    }
    if (!event._stopped && event.bubbles) {
      const docFns = this.ownerDocument.listeners.get(event.type) || [];
      for (const fn of docFns) fn(event);
    }
    return !event.defaultPrevented;
  }
  click() {
    this.dispatchEvent({ type: "click", bubbles: true, cancelable: true });
  }
  focus() { this.ownerDocument.activeElement = this; }
  scrollIntoView() {}
  getContext() {
    return {
      setTransform() {}, clearRect() {}, save() {}, restore() {}, transform() {},
      beginPath() {}, rect() {}, fillRect() {}, strokeRect() {}, fill() {}, stroke() {},
    };
  }
  getBoundingClientRect() { return { width: 800, height: 1000, top: 0, left: 0, right: 800, bottom: 1000 }; }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur.matches(sel)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  matches(sel) {
    if (sel === "dialog" || sel === "#quick-preview-dialog") {
      return this.tagName === "DIALOG" || this.id === "quick-preview-dialog";
    }
    if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
    if (sel.startsWith("#")) return this.id === sel.slice(1);
    const m = /^\[([^\]]+)\]$/.exec(sel);
    if (m) return this.hasAttribute(m[1]);
    return this.tagName === sel.toUpperCase();
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (ch.matches(sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
}

class FakeHTMLAnchorElement extends FakeElement {}
class FakeHTMLButtonElement extends FakeElement {}
class FakeHTMLInputElement extends FakeElement {}

class FakeDocument {
  constructor() {
    this.listeners = new Map();
    this.body = new FakeElement("body", this);
    this.documentElement = this.body;
    this.activeElement = null;
    this.adoptedStyleSheets = [];
    this.readyState = "loading";
  }
  createElement(tag) {
    const lower = String(tag).toLowerCase();
    if (lower === "a") return new FakeHTMLAnchorElement("a", this);
    if (lower === "button") return new FakeHTMLButtonElement("button", this);
    if (lower === "input") return new FakeHTMLInputElement("input", this);
    return new FakeElement(lower, this);
  }
  getElementById(id) {
    return this.body.querySelector(`#${id}`);
  }
  querySelector(sel) { return this.body.querySelector(sel); }
  querySelectorAll(sel) { return this.body.querySelectorAll(sel); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
}

const doc = new FakeDocument();
globalThis.document = doc;
globalThis.HTMLAnchorElement = FakeHTMLAnchorElement;
globalThis.HTMLButtonElement = FakeHTMLButtonElement;
globalThis.HTMLInputElement = FakeHTMLInputElement;
globalThis.HTMLElement = FakeElement;
globalThis.Element = FakeElement;
globalThis.CSS = { escape: (s) => String(s) };
globalThis.CSSStyleSheet = class {
  constructor() { this.cssRules = []; }
  insertRule(rule, idx = 0) { this.cssRules.splice(idx, 0, { cssText: rule }); return idx; }
  deleteRule(idx) { this.cssRules.splice(idx, 1); }
};
globalThis.requestAnimationFrame = (cb) => setTimeout(cb, 0);
globalThis.CustomEvent = class {
  constructor(type, init = {}) {
    this.type = type;
    this.bubbles = Boolean(init.bubbles);
    this.cancelable = Boolean(init.cancelable);
    this.detail = init.detail;
  }
};
globalThis.Event = class {
  constructor(type, init = {}) {
    this.type = type;
    this.bubbles = Boolean(init.bubbles);
  }
};
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.IntersectionObserver = class { observe() {} disconnect() {} };
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.Document = FakeDocument;
Object.defineProperty(globalThis, "navigator", {
  value: { clipboard: { writeText: async () => {} } },
  configurable: true,
});
globalThis.fetch = async () => ({ ok: true, json: async () => ({ matches: [] }) });

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "ti-pdfjs-p4-"));
const pdfModPath = path.join(tmpDir, "fake-pdf.mjs");
const workerModPath = path.join(tmpDir, "fake-worker.mjs");
fs.writeFileSync(workerModPath, "export default {};\n");
fs.writeFileSync(pdfModPath, `
export const GlobalWorkerOptions = { workerPort: null, workerSrc: "" };
export class PDFWorker { destroy() {} }
export const Util = {
  transform(m1, m2) {
    return [m1[0] * m2[0], 0, 0, m1[3] * m2[3], m1[4] + m2[4], m1[5] - m2[5]];
  },
};
export function getDocument() {
  return {
    promise: Promise.resolve({
      numPages: 3,
      getPage: async (pageNum) => ({
        pageNumber: pageNum,
        getViewport: ({ scale = 1 }) => ({
          width: 600 * scale,
          height: 800 * scale,
          scale,
          rotation: 0,
          transform: [scale, 0, 0, -scale, 0, 800 * scale],
        }),
        getTextContent: async () => ({
          items: [
            { str: "Transformer attention mechanism on page " + pageNum + ".", transform: [1,0,0,1,10,200], width: 300, height: 12 },
            { str: "Secondary calibration note.", transform: [1,0,0,1,10,170], width: 200, height: 12 },
          ],
        }),
        render: () => ({ promise: Promise.resolve() }),
      }),
      getOutline: async () => [],
      destroy: async () => {},
    }),
  };
}
`);

globalThis.Worker = class { constructor() {} terminate() {} };
globalThis.window = {
  location: { href: "http://localhost/materials/42/", origin: "http://localhost", pathname: "/materials/42/", search: "", hash: "" },
  history: { replaceState() {} },
  matchMedia: () => ({ matches: false }),
  devicePixelRatio: 1,
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  TeamInfoCore: { announce() {}, copyText: async () => true },
  addEventListener() {},
  removeEventListener() {},
};

const capturedEvents = [];
doc.addEventListener("teaminfo:pdf-annotate-request", (ev) => capturedEvents.push({ type: ev.type, detail: ev.detail }));
doc.addEventListener("teaminfo:pdf-ann-filter-page", (ev) => capturedEvents.push({ type: ev.type, detail: ev.detail }));

if (!payload.isFragment) {
  const secAnn = doc.createElement("section");
  secAnn.id = "annotations-section";
  doc.body.append(secAnn);
  const loc = doc.createElement("input");
  loc.id = "ann-location-input";
  const body = doc.createElement("textarea");
  body.id = "ann-body-input";
  secAnn.append(loc, body);
}

const root = doc.createElement("div");
root.setAttribute("data-pdf-viewer", "");
root.setAttribute("data-pdf-url", "/materials/42/preview/content/");
root.setAttribute("data-pdfjs-url", pathToFileURL(pdfModPath).href);
root.setAttribute("data-worker-url", pathToFileURL(workerModPath).href);
root.setAttribute("data-material-id", "42");
root.setAttribute("data-version-id", "101");
root.setAttribute("data-detail-url", "/materials/42/");
root.setAttribute("data-can-annotate", "1");
root.setAttribute("data-annotation-pages", JSON.stringify({ "1": 2, "2": 1 }));
if (payload.isFragment) root.setAttribute("data-is-fragment", "1");
doc.body.append(root);

const mod = await import(pathToFileURL(payload.viewerPath).href);
await mod.mountPdfViewer(root);
await new Promise((r) => setTimeout(r, 30));

const annBadge = root.querySelector("[data-pdf-ann-badge]");
const annBadgeTag = annBadge ? annBadge.tagName : null;
const annBadgeHref = annBadge ? annBadge.getAttribute("href") : null;
const annBadgeText = annBadge ? annBadge.textContent : "";

if (annBadge && annBadge.tagName === "BUTTON") {
  annBadge.click();
}

const textToggle = root.querySelector("[data-pdf-text-toggle]");
if (textToggle) textToggle.click();
await new Promise((r) => setTimeout(r, 30));

const textBody = root.querySelector("[data-pdf-text-body]");
const quoteBtn = root.querySelector("[data-pdf-text-quote]");
let quoteBtnText = quoteBtn ? quoteBtn.textContent : "";

if (textBody && quoteBtn) {
  textBody.selectionStart = 0;
  textBody.selectionEnd = "Transformer attention mechanism".length;
  quoteBtn.click();
}

const locVal = doc.getElementById("ann-location-input")?.value || "";
const bodyVal = doc.getElementById("ann-body-input")?.value || "";

fs.rmSync(tmpDir, { recursive: true, force: true });
console.log(JSON.stringify({
  annBadgeTag,
  annBadgeHref,
  annBadgeText,
  quoteBtnText,
  capturedEvents,
  locVal,
  bodyVal,
}));
"""


class PdfReextractAndOcrTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = ArchiveGroup.objects.create(name="P4 OCR Group")
        cls.folder = Folder.objects.create(name="Papers", group=cls.group)

        cls.editor = User.objects.create_user(username="p4_editor", password="Password123!")
        cls.viewer = User.objects.create_user(username="p4_viewer", password="Password123!")
        cls.sec_admin = User.objects.create_user(username="p4_secadmin", password="Password123!")
        cls.ops_admin = User.objects.create_user(username="p4_opsadmin", password="Password123!")
        cls.outsider = User.objects.create_user(username="p4_outsider", password="Password123!")
        cls.manager = User.objects.create_user(username="p4_manager", password="Password123!")
        cls.staff = User.objects.create_user(username="p4_staff", password="Password123!", is_staff=True)

        GroupMembership.objects.create(user=cls.editor, group=cls.group, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(user=cls.viewer, group=cls.group, role=GroupMembership.Role.VIEWER)
        GroupMembership.objects.create(user=cls.manager, group=cls.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=cls.sec_admin, group=cls.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=cls.ops_admin, group=cls.group, role=GroupMembership.Role.MANAGER)

        UserAccountState.objects.update_or_create(
            user=cls.sec_admin,
            defaults={"security_role": UserAccountState.SecurityRole.AUDITOR, "must_change_password": False},
        )
        UserAccountState.objects.update_or_create(
            user=cls.ops_admin,
            defaults={"security_role": UserAccountState.SecurityRole.OPS_ADMIN, "must_change_password": False},
        )

    def _create_pdf_material(
        self,
        *,
        title: str = "Scanned PDF",
        status: str = MaterialVersion.Status.READY,
        extracted_text: str = "",
        extraction_meta: dict | None = None,
        is_locked: bool = False,
        num_pages: int = 2,
    ) -> tuple[Material, MaterialVersion]:
        mat = Material.objects.create(
            title=title,
            folder=self.folder,
            uploaded_by=self.editor,
            is_locked=is_locked,
        )
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile(
                "scan.pdf", _make_blank_pdf_bytes(num_pages), content_type="application/pdf"
            ),
            original_name="scan.pdf",
            extension=".pdf",
            file_size=512,
            status=status,
            extracted_text=extracted_text,
            extraction_meta=extraction_meta or {},
            created_by=self.editor,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    @override_settings(DEV_SYNC_FILE_PROCESSING=True, OCR_ENABLED=True, OCR_BACKEND="auto", MEILI_ENABLED=False)
    def test_process_version_force_ocr_bypasses_ready_donor_and_regenerates_page_chunks(self):
        mat, ver = self._create_pdf_material(
            status=MaterialVersion.Status.READY,
            extracted_text="Already ready minimal text",
            extraction_meta={"ocr_applied": False, "ocr_status": "skipped_sufficient_text", "page_count": 2},
            num_pages=2,
        )

        # Normal process_version(force=False) exits early on READY with sha256
        ver.sha256 = "abc123"
        ver.save(update_fields=["sha256"])
        with mock.patch("library.services.tasks.run_ocr") as mock_ocr:
            res = process_version(ver.pk, force=False, force_ocr=False)
            self.assertEqual(res, MaterialVersion.Status.READY)
            mock_ocr.assert_not_called()

        # Now force_ocr=True runs OCR on all pages [1, 2] even if existing text was non-empty
        fake_ocr = OCRResult(
            pages=[(1, "Page one OCR extracted text"), (2, "Page two OCR extracted text")],
            combined_text="Page one OCR extracted text\n\f\nPage two OCR extracted text",
            backend_used="rapidocr",
            ocr_applied=True,
            page_count=2,
            avg_chars_per_page=27.0,
            status="ok",
            attempted_pages=2,
            succeeded_pages=2,
        )
        with mock.patch("library.services.tasks.run_ocr", return_value=fake_ocr) as mock_ocr:
            res = process_version(ver.pk, force=True, force_ocr=True)
            self.assertEqual(res, MaterialVersion.Status.READY)
            mock_ocr.assert_called_once()
            self.assertEqual(mock_ocr.call_args.kwargs.get("page_numbers"), [1, 2])

        ver.refresh_from_db()
        self.assertIn("Page one OCR extracted text", ver.extracted_text)
        self.assertIn("Page two OCR extracted text", ver.extracted_text)
        self.assertTrue(ver.extraction_meta.get("ocr_applied"))
        self.assertTrue(ver.extraction_meta.get("force_ocr"))

        chunks = list(
            MaterialTextChunk.objects.filter(version=ver, page_number__isnull=False)
            .order_by("page_number", "seq")
            .values_list("page_number", "content")
        )
        self.assertEqual([c[0] for c in chunks], [1, 2])
        self.assertIn("Page one OCR extracted text", chunks[0][1])
        self.assertIn("Page two OCR extracted text", chunks[1][1])

    def test_enqueue_processing_propagates_force_and_force_ocr_sync_and_rq(self):
        mat, ver = self._create_pdf_material(status=MaterialVersion.Status.FAILED)

        with override_settings(DEV_SYNC_FILE_PROCESSING=True):
            with mock.patch("library.services.tasks.process_version") as mock_proc:
                _enqueue_processing(ver.pk, force=True, force_ocr=True)
                mock_proc.assert_called_once_with(ver.pk, force=True, force_ocr=True)

            with mock.patch("library.services.tasks.process_version") as mock_proc:
                _enqueue_processing(ver.pk)
                mock_proc.assert_called_once_with(ver.pk)

        fake_queue = mock.MagicMock()
        fake_queue.count = 0
        with override_settings(
            DEV_SYNC_FILE_PROCESSING=False, RQ_QUEUES={"default": {}, "ocr": {}}, RQ_MAX_QUEUE_DEPTH=500
        ):
            with mock.patch("django_rq.get_queue", return_value=fake_queue) as mock_get_q:
                _enqueue_processing(ver.pk, force=True, force_ocr=True)
                mock_get_q.assert_any_call("ocr")
                fake_queue.enqueue.assert_called_once()
                enq_args = fake_queue.enqueue.call_args
                self.assertEqual(enq_args.args[0], "library.tasks.process_version")
                self.assertEqual(enq_args.args[1], ver.pk)
                self.assertTrue(enq_args.kwargs.get("force"))
                self.assertTrue(enq_args.kwargs.get("force_ocr"))

    @override_settings(DEV_SYNC_FILE_PROCESSING=True, OCR_ENABLED=True, MEILI_ENABLED=False)
    def test_reextract_endpoint_ready_and_failed_pdfs_with_audit_and_guards(self):
        mat_ready, ver_ready = self._create_pdf_material(
            title="Empty Ready PDF",
            status=MaterialVersion.Status.READY,
            extracted_text="",
            extraction_meta={"ocr_applied": False, "page_count": 2, "avg_chars_per_page": 0},
        )
        mat_failed, ver_failed = self._create_pdf_material(
            title="Failed PDF",
            status=MaterialVersion.Status.FAILED,
            extracted_text="",
        )
        mat_locked, _ = self._create_pdf_material(title="Locked PDF", is_locked=True)

        # Non-PDF rejected
        mat_txt = Material.objects.create(title="Text Note", folder=self.folder, uploaded_by=self.editor)
        mat_txt.groups.add(self.group)
        ver_txt = MaterialVersion.objects.create(
            material=mat_txt,
            version_number=1,
            original_file=SimpleUploadedFile("note.txt", b"hello", content_type="text/plain"),
            original_name="note.txt",
            extension=".txt",
            file_size=5,
            status=MaterialVersion.Status.READY,
            extracted_text="hello",
            created_by=self.editor,
        )
        mat_txt.current_version = ver_txt
        mat_txt.save(update_fields=["current_version"])

        # Outsider gets 404
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.post(reverse("reextract_material", args=[mat_ready.pk])).status_code, 404)

        # Viewer gets 403
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.post(reverse("reextract_material", args=[mat_ready.pk])).status_code, 403)

        # Security Admin (SoD restricted) gets 403
        self.client.force_login(self.sec_admin)
        self.assertEqual(self.client.post(reverse("reextract_material", args=[mat_ready.pk])).status_code, 403)

        # Locked material blocks editor (403)
        self.client.force_login(self.editor)
        self.assertEqual(self.client.post(reverse("reextract_material", args=[mat_locked.pk])).status_code, 403)

        # Non-PDF returns 400 JSON
        resp_txt = self.client.post(
            reverse("reextract_material", args=[mat_txt.pk]),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(resp_txt.status_code, 400)

        # Stale expected_updated_at returns 409
        resp_409 = self.client.post(
            reverse("reextract_material", args=[mat_ready.pk]),
            data={"expected_updated_at": "123456789"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(resp_409.status_code, 409)
        self.assertTrue(resp_409.json()["conflict"])

        # Ready empty PDF succeeds and passes force=True, force_ocr=True
        with mock.patch("library.views._helpers._enqueue_processing") as mock_enq:
            with self.captureOnCommitCallbacks(execute=True):
                resp_ok = self.client.post(
                    reverse("reextract_material", args=[mat_ready.pk]),
                    HTTP_ACCEPT="application/json",
                )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertTrue(resp_ok.json()["force_ocr"])
        mock_enq.assert_called_once_with(ver_ready.pk, force=True, force_ocr=True)
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.editor,
                action="material.processing.reextract",
                object_id=str(mat_ready.pk),
            ).exists()
        )

        # Failed PDF also succeeds
        with mock.patch("library.views._helpers._enqueue_processing") as mock_enq:
            with self.captureOnCommitCallbacks(execute=True):
                resp_fail = self.client.post(reverse("reextract_material", args=[mat_failed.pk]))
        self.assertEqual(resp_fail.status_code, 302)
        mock_enq.assert_called_once_with(ver_failed.pk, force=True, force_ocr=True)

        # RQ backpressure returns 503
        with override_settings(DEV_SYNC_FILE_PROCESSING=False, RQ_MAX_QUEUE_DEPTH=10):
            with mock.patch("library.views.materials.mutations._rq_queue_depth", return_value=10):
                resp_503 = self.client.post(
                    reverse("reextract_material", args=[mat_ready.pk]),
                    HTTP_ACCEPT="application/json",
                )
                self.assertEqual(resp_503.status_code, 503)

        # ops_admin SoD blocked (403); low-text READY PDF & missing-chunk READY PDF both succeed
        self.client.force_login(self.ops_admin)
        self.assertEqual(self.client.post(reverse("reextract_material", args=[mat_ready.pk])).status_code, 403)

        mat_low_text, ver_low_text = self._create_pdf_material(
            title="Low Text Ready PDF",
            status=MaterialVersion.Status.READY,
            extracted_text="hi",
            extraction_meta={"ocr_applied": False, "page_count": 2, "avg_chars_per_page": 1.0},
        )
        if not MaterialTextChunk.objects.filter(version=ver_low_text).exists():
            MaterialTextChunk.objects.create(version=ver_low_text, seq=0, page_number=1, content="hi")

        mat_no_chunks, ver_no_chunks = self._create_pdf_material(
            title="Missing Chunks Ready PDF",
            status=MaterialVersion.Status.READY,
            extracted_text="Substantial native text " * 20,
            extraction_meta={"ocr_applied": False, "page_count": 2, "avg_chars_per_page": 240.0},
        )
        MaterialTextChunk.objects.filter(version=ver_no_chunks).delete()

        self.client.force_login(self.editor)
        for target_mat, target_ver in ((mat_low_text, ver_low_text), (mat_no_chunks, ver_no_chunks)):
            with mock.patch("library.views._helpers._enqueue_processing") as mock_enq:
                with self.captureOnCommitCallbacks(execute=True):
                    r_ok = self.client.post(
                        reverse("reextract_material", args=[target_mat.pk]),
                        HTTP_ACCEPT="application/json",
                    )
            self.assertEqual(r_ok.status_code, 200)
            mock_enq.assert_called_once_with(target_ver.pk, force=True, force_ocr=True)

        # Locked folder blocks non-manager editor (403) while manager succeeds (200)
        locked_folder = Folder.objects.create(name="Locked P4 Folder", group=self.group, is_locked=True)
        mat_fld_locked, ver_fld_locked = self._create_pdf_material(
            title="Folder Locked PDF", status=MaterialVersion.Status.READY
        )
        mat_fld_locked.folder = locked_folder
        mat_fld_locked.save(update_fields=["folder"])
        self.assertEqual(self.client.post(reverse("reextract_material", args=[mat_fld_locked.pk])).status_code, 403)

        self.client.force_login(self.manager)
        with mock.patch("library.views._helpers._enqueue_processing") as mock_enq:
            with self.captureOnCommitCallbacks(execute=True):
                r_mgr_locked = self.client.post(
                    reverse("reextract_material", args=[mat_fld_locked.pk]),
                    HTTP_ACCEPT="application/json",
                )
        self.assertEqual(r_mgr_locked.status_code, 200)
        mock_enq.assert_called_once_with(ver_fld_locked.pk, force=True, force_ocr=True)

    def test_detail_extraction_summary_variants_and_sql_budget(self):
        self.client.force_login(self.editor)

        # 1. 未提取 (also verify SQL budget <= 22 under staff baseline matching benchmark_scale)
        mat_empty, _ = self._create_pdf_material(
            title="Empty PDF",
            extracted_text="",
            extraction_meta={"ocr_applied": False, "page_count": 3, "avg_chars_per_page": 0},
        )
        self.client.force_login(self.staff)
        with CaptureQueriesContext(connection) as ctx:
            resp_staff = self.client.get(reverse("material_detail", args=[mat_empty.pk]))
        self.assertEqual(resp_staff.status_code, 200)
        self.assertLessEqual(len(ctx), 22)

        self.client.force_login(self.editor)
        resp_empty = self.client.get(reverse("material_detail", args=[mat_empty.pk]))
        self.assertEqual(resp_empty.status_code, 200)
        self.assertEqual(resp_empty.context["extraction_summary"]["source_label"], "未提取")
        self.assertFalse(resp_empty.context["has_page_chunks"])
        self.assertContains(resp_empty, "文本来源：未提取")
        self.assertContains(resp_empty, reverse("reextract_material", args=[mat_empty.pk]))

        # 2. 原生文本 + OCR 补充
        mat_mixed, ver_mixed = self._create_pdf_material(
            title="Mixed PDF",
            extracted_text="Page 1 native\fPage 2 OCR",
            extraction_meta={
                "ocr_applied": True,
                "page_count": 2,
                "ocr_attempted_pages": 1,
                "ocr_succeeded_pages": 1,
                "ocr_failed_page_count": 0,
                "avg_chars_per_page": 11.5,
            },
        )
        if not MaterialTextChunk.objects.filter(version=ver_mixed).exists():
            MaterialTextChunk.objects.create(version=ver_mixed, seq=0, page_number=1, content="Page 1 native")
        resp_mixed = self.client.get(reverse("material_detail", args=[mat_mixed.pk]))
        self.assertEqual(resp_mixed.context["extraction_summary"]["source_label"], "原生文本 + OCR 补充")
        self.assertTrue(resp_mixed.context["has_page_chunks"])
        self.assertContains(resp_mixed, "OCR 1/1 页")
        self.assertContains(resp_mixed, "分页检索：已建立")

        # 3. OCR 识别
        mat_ocr, _ = self._create_pdf_material(
            title="Full OCR PDF",
            extracted_text="All OCR text",
            extraction_meta={
                "ocr_applied": True,
                "force_ocr": True,
                "page_count": 2,
                "ocr_attempted_pages": 2,
                "ocr_succeeded_pages": 1,
                "ocr_failed_page_count": 1,
            },
        )
        resp_ocr = self.client.get(reverse("material_detail", args=[mat_ocr.pk]))
        self.assertEqual(resp_ocr.context["extraction_summary"]["source_label"], "OCR 识别")
        self.assertContains(resp_ocr, "失败 1 页")

        # 3b. 原生文本 (with missing page chunks -> 分页检索：未建立) + empty state reextract form
        mat_native, _ = self._create_pdf_material(
            title="Native No Chunks PDF",
            extracted_text="Pure native extracted text content",
            extraction_meta={"ocr_applied": False, "page_count": 2, "avg_chars_per_page": 17.0},
        )
        resp_native = self.client.get(reverse("material_detail", args=[mat_native.pk]))
        self.assertEqual(resp_native.context["extraction_summary"]["source_label"], "原生文本")
        self.assertFalse(resp_native.context["has_page_chunks"])
        self.assertContains(resp_native, "文本来源：原生文本")
        self.assertContains(resp_native, "分页检索：未建立")
        self.assertContains(resp_empty, "暂无已提取全文")
        self.assertContains(resp_empty, "data-reextract-form")

        # 4. Viewer should NOT see re-extract button
        self.client.force_login(self.viewer)
        resp_viewer = self.client.get(reverse("material_detail", args=[mat_empty.pk]))
        self.assertFalse(resp_viewer.context["can_reextract"])
        self.assertNotContains(resp_viewer, "data-reextract-form")

    def test_detail_renders_location_hint_and_page_filter_badge_for_annotations(self):
        mat, ver = self._create_pdf_material(title="Annotated PDF", extracted_text="Page 1 text")
        MaterialAnnotation.objects.create(
            material=mat,
            version_number=1,
            author=self.editor,
            location_hint="第 1 页",
            body="Check formula 2",
        )
        self.client.force_login(self.editor)
        resp = self.client.get(reverse("material_detail", args=[mat.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'data-location-hint="第 1 页"')
        self.assertContains(resp, "data-ann-page-filter-badge")


class PdfCloseReadingAndRecentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = ArchiveGroup.objects.create(name="P4 Close Reading")
        cls.folder = Folder.objects.create(name="Reading", group=cls.group)
        cls.user = User.objects.create_user(username="p4_reader", password="Password123!")
        GroupMembership.objects.create(user=cls.user, group=cls.group, role=GroupMembership.Role.EDITOR)

    def test_pdf_viewer_quote_to_annotation_and_ann_badge_button_vs_link(self):
        # Detail-page mode: annBadge is a <button> dispatching filter event; quote button captures selection
        detail_res = _run_node_esm(
            _ESM_CLOSE_READING_DRIVER,
            {"viewerPath": str(VIEWER_MJS), "isFragment": False},
        )
        self.assertEqual(detail_res["annBadgeTag"], "BUTTON")
        self.assertIn("本页批注", detail_res["annBadgeText"])
        self.assertEqual(detail_res["quoteBtnText"], "引用为本页批注")
        event_types = [e["type"] for e in detail_res["capturedEvents"]]
        self.assertIn("teaminfo:pdf-ann-filter-page", event_types)
        self.assertIn("teaminfo:pdf-annotate-request", event_types)
        req_ev = [e for e in detail_res["capturedEvents"] if e["type"] == "teaminfo:pdf-annotate-request"][0]
        self.assertEqual(req_ev["detail"]["page"], 1)
        self.assertEqual(req_ev["detail"]["quote"], "Transformer attention mechanism")
        self.assertEqual(detail_res["locVal"], "第 1 页")
        self.assertTrue(detail_res["bodyVal"].startswith("> Transformer attention mechanism"))

        # Fragment / Quick Preview mode: annBadge stays <a> pointing to detailUrl?page=#sec-annotations
        frag_res = _run_node_esm(
            _ESM_CLOSE_READING_DRIVER,
            {"viewerPath": str(VIEWER_MJS), "isFragment": True},
        )
        self.assertEqual(frag_res["annBadgeTag"], "A")
        self.assertIn("/materials/42/?page=1#sec-annotations", frag_res["annBadgeHref"] or "")

    def test_detail_workspace_js_csp_hygiene_and_filter_wiring(self):
        src = DETAIL_WORKSPACE_JS.read_text(encoding="utf-8")
        no_comments = re.sub(r"/\*[\s\S]*?\*/", "", src)
        no_comments = re.sub(r"//.*", "", no_comments)
        self.assertIsNone(re.search(r"\.style\b", no_comments))
        self.assertNotIn("cssText", no_comments)
        self.assertIn("teaminfo:pdf-ann-filter-page", src)
        self.assertIn("data-ann-page-filter-badge", src)
        self.assertIn("activeAnnPageFilter = null", src)
        self.assertIn("event.detail?.quote", src)

    def test_workspace_recent_resume_parity_and_sql_budget(self):
        mat_pdf = Material.objects.create(title="Resume PDF Paper", folder=self.folder, uploaded_by=self.user)
        mat_pdf.groups.add(self.group)
        ver_pdf = MaterialVersion.objects.create(
            material=mat_pdf,
            version_number=1,
            original_file=SimpleUploadedFile("paper.pdf", _make_blank_pdf_bytes(4), content_type="application/pdf"),
            original_name="paper.pdf",
            extension=".pdf",
            file_size=512,
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        mat_pdf.current_version = ver_pdf
        mat_pdf.save(update_fields=["current_version"])

        mat_txt = Material.objects.create(title="Resume TXT", folder=self.folder, uploaded_by=self.user)
        mat_txt.groups.add(self.group)
        ver_txt = MaterialVersion.objects.create(
            material=mat_txt,
            version_number=1,
            original_file=SimpleUploadedFile("readme.txt", b"hello", content_type="text/plain"),
            original_name="readme.txt",
            extension=".txt",
            file_size=5,
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        mat_txt.current_version = ver_txt
        mat_txt.save(update_fields=["current_version"])

        now = timezone.now()
        RecentMaterialAccess.objects.create(
            user=self.user,
            material=mat_pdf,
            last_page=6,
            last_version_id=ver_pdf.pk,
            progress_updated_at=now,
        )
        RecentMaterialAccess.objects.create(
            user=self.user,
            material=mat_txt,
            last_page=3,
            last_version_id=ver_txt.pk,
            progress_updated_at=now,
        )

        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse("workspace_recent"))
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(ctx), 15)
        self.assertContains(resp, "读至第 6 页 · 续读")
        self.assertRegex(resp.content.decode(), rf"/materials/{mat_pdf.pk}/\?origin=[\w.:-]+&amp;page=6#sec-preview")
        self.assertContains(resp, "workbench-resume-badge")
        self.assertContains(resp, "library/js/workbench.js")
        self.assertNotContains(resp, "读至第 3 页 · 续读")

        # ACL scoping: unauthorized / inaccessible recent access is hidden
        other_grp = ArchiveGroup.objects.create(name="P4 Hidden Recent Group")
        other_mat = Material.objects.create(title="Hidden Recent PDF", uploaded_by=self.user)
        other_mat.groups.add(other_grp)
        RecentMaterialAccess.objects.create(
            user=self.user,
            material=other_mat,
            last_page=9,
            progress_updated_at=now,
        )
        resp_acl = self.client.get(reverse("workspace_recent"))
        self.assertEqual(resp_acl.status_code, 200)
        self.assertNotContains(resp_acl, "Hidden Recent PDF")
        self.assertNotContains(resp_acl, "读至第 9 页 · 续读")


class SearchTransparencyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = ArchiveGroup.objects.create(name="P4 Search Group")
        cls.folder = Folder.objects.create(name="Docs", group=cls.group)
        cls.user = User.objects.create_user(username="p4_searcher", password="Password123!")
        GroupMembership.objects.create(user=cls.user, group=cls.group, role=GroupMembership.Role.VIEWER)
        cls.mat = Material.objects.create(
            title="Robotics Grasping Survey",
            description="Benchmarking robotic manipulation.",
            folder=cls.folder,
            uploaded_by=cls.user,
        )
        cls.mat.groups.add(cls.group)

    def setUp(self):
        cache.clear()
        meili_search.reset_meili_circuit()

    def test_default_keyword_search_shows_no_pill_and_hybrid_or_fallback_shows_pill(self):
        self.client.force_login(self.user)

        # 1. Default DB search (MEILI_ENABLED=False) -> no pill
        with override_settings(MEILI_ENABLED=False):
            resp_db = self.client.get(reverse("home"), {"q": "Robotics"})
            self.assertEqual(resp_db.status_code, 200)
            self.assertNotContains(resp_db, "data-search-mode-pill")

        # 2. Normal Meilisearch lexical search (hybrid_reranked=False) -> no pill
        meili_ok_resp = mock.MagicMock()
        meili_ok_resp.status_code = 200
        meili_ok_resp.raise_for_status.return_value = None
        meili_ok_resp.json.return_value = {
            "hits": [{"id": self.mat.pk}],
            "totalHits": 1,
        }
        with override_settings(MEILI_ENABLED=True, HYBRID_SEARCH_ENABLED=False):
            with mock.patch("library.services.search.lexical._meili_post", return_value=meili_ok_resp):
                resp_meili = self.client.get(reverse("home"), {"q": "Robotics"})
                self.assertEqual(resp_meili.status_code, 200)
                self.assertEqual(resp_meili.context["search_meta"]["backend"], "meilisearch")
                self.assertFalse(resp_meili.context["search_meta"]["hybrid_reranked"])
                self.assertNotContains(resp_meili, "data-search-mode-pill")

        # 3. Hybrid semantic reranking -> hybrid pill visible
        with override_settings(MEILI_ENABLED=True, HYBRID_SEARCH_ENABLED=True):
            with mock.patch(
                "library.services.search.lexical.build_hybrid_search_params",
                return_value={"vector": [0.1, 0.2], "hybrid": {"embedder": "default", "semanticRatio": 0.5}},
            ):
                with mock.patch("library.services.search.lexical._meili_post", return_value=meili_ok_resp):
                    resp_hybrid = self.client.get(reverse("home"), {"q": "Robotics"})
                    self.assertEqual(resp_hybrid.status_code, 200)
                    self.assertTrue(resp_hybrid.context["search_meta"]["hybrid_reranked"])
                    self.assertContains(resp_hybrid, 'data-search-mode-pill="hybrid"')
                    self.assertContains(resp_hybrid, "语义增强检索")

        # 4. Meilisearch circuit open fallback -> fallback pill visible
        with override_settings(MEILI_ENABLED=True, MEILI_CB_FAILURE_THRESHOLD=1, MEILI_CB_OPEN_SECONDS=60):
            meili_search.record_meili_failure("timeout")
            with mock.patch(
                "library.services.search.lexical._meili_post",
                side_effect=meili_search.MeiliCircuitOpenError("circuit open"),
            ):
                resp_fb = self.client.get(reverse("home"), {"q": "Robotics"})
                self.assertEqual(resp_fb.status_code, 200)
                self.assertEqual(resp_fb.context["search_meta"]["backend"], "postgres_fallback")
                self.assertTrue(resp_fb.context["search_meta"]["circuit_open"])
                self.assertContains(resp_fb, 'data-search-mode-pill="fallback"')
                self.assertContains(resp_fb, "已降级至数据库检索")

    def test_get_hybrid_search_telemetry_helper(self):
        with override_settings(MEILI_ENABLED=False, HYBRID_SEARCH_ENABLED=False):
            tele = get_hybrid_search_telemetry(include_index_stats=True)
            self.assertFalse(tele["semantic_enabled"])
            self.assertIn("embedding_circuit", tele)
            self.assertIn("meili_circuit", tele)
            self.assertIn("index_stats", tele)

        # When MEILI_ENABLED=True, stats endpoint returns document counts and degrades cleanly on error
        ok_stats = mock.MagicMock()
        ok_stats.status_code = 200
        ok_stats.raise_for_status.return_value = None
        ok_stats.json.return_value = {"numberOfDocuments": 120, "numberOfEmbeddings": 80}
        with override_settings(MEILI_ENABLED=True, MEILI_URL="http://127.0.0.1:7700", HYBRID_SEARCH_ENABLED=True):
            with mock.patch("library.services.search.meili.requests.get", return_value=ok_stats):
                tele_ok = get_hybrid_search_telemetry(include_index_stats=True)
            self.assertTrue(tele_ok["index_stats"]["stats_available"])
            self.assertEqual(tele_ok["index_stats"]["number_of_documents"], 120)

            with mock.patch(
                "library.services.search.meili.requests.get",
                side_effect=requests.exceptions.ConnectionError("unreachable"),
            ):
                tele_err = get_hybrid_search_telemetry(include_index_stats=True)
            self.assertFalse(tele_err["index_stats"]["stats_available"])

        # Verify /home/ stays within <= 20 SQL budget
        self.client.force_login(self.user)
        with override_settings(MEILI_ENABLED=False):
            with CaptureQueriesContext(connection) as home_ctx:
                r_home = self.client.get(reverse("home"), {"q": "Robotics"})
        self.assertEqual(r_home.status_code, 200)
        self.assertLessEqual(len(home_ctx), 20)
