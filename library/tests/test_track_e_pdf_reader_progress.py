from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Material,
    MaterialVersion,
    PersonalAccessToken,
    RecentMaterialAccess,
    UserAccountState,
)
from library.views.reading_progress import (
    ReadingProgressValidationError,
    _progress_timestamp_ms,
    get_reading_progress_preview_attrs,
    normalize_reading_progress_scale,
    parse_reading_progress_page,
    resolve_reading_progress_version,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
VIEWER_MJS = REPO_ROOT / "library" / "static" / "library" / "vendor" / "pdfjs" / "teaminfo-pdf-viewer.mjs"
WORKBENCH_JS = REPO_ROOT / "library" / "static" / "library" / "js" / "workbench.js"

User = get_user_model()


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


_ESM_VIEWER_DRIVER = r"""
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

const canvasOps = [];
let activeFocus = null;

class FakeContext2D {
  constructor(canvas) { this.canvas = canvas; this.fillStyle = ""; this.strokeStyle = ""; this.lineWidth = 1; }
  setTransform() {}
  clearRect() {}
  save() {}
  restore() {}
  transform() {}
  fillRect(x, y, w, h) {
    canvasOps.push({ op: "fillRect", canvas: this.canvas.attributes["data-pdf-overlay-canvas"] !== undefined ? "overlay" : "main", x, y, w, h, fillStyle: this.fillStyle });
  }
  strokeRect(x, y, w, h) {
    canvasOps.push({ op: "strokeRect", x, y, w, h });
  }
}

class FakeElement {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.id = "";
    this.type = "";
    this.value = "";
    this.href = "";
    this.title = "";
    this.min = "";
    this.max = "";
    this.maxLength = 0;
    this.autocomplete = "";
    this.placeholder = "";
    this.readOnly = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.tabIndex = 0;
    this.width = 0;
    this.height = 0;
    this.clientWidth = 800;
    this.clientHeight = 600;
    this.offsetTop = 0;
    this.scrollTop = 0;
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    this.parentNode = null;
    this.listeners = {};
    this.classList = new FakeClassList(this);
    this._className = "";
    this._textContent = "";
    this._ctx = null;
  }
  get className() { return this._className; }
  set className(v) {
    this._className = String(v || "");
    this.classList.set = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get parentElement() { return this.parentNode && this.parentNode.tagName ? this.parentNode : null; }
  get isConnected() {
    let cur = this;
    while (cur) {
      if (cur._isRoot) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  get textContent() {
    if (this.children.length === 0) return this._textContent;
    return this._textContent + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) { this._textContent = String(v ?? ""); this.children = []; }
  getContext() {
    if (!this._ctx) this._ctx = new FakeContext2D(this);
    return this._ctx;
  }
  getBoundingClientRect() {
    const pMatch = /^(\d+)$/.exec(this.attributes["data-pdf-page-slot"] || "");
    const idx = pMatch ? Number(pMatch[1]) : 1;
    return { left: 0, top: (idx - 1) * 900, right: 800, bottom: idx * 900 - 20, width: 800, height: 880 };
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "class") this.className = String(v);
    if (k === "hidden") this.hidden = true;
    if (k === "href") this.href = String(v);
    if (k.startsWith("data-")) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = String(v);
    }
  }
  getAttribute(k) {
    if (k === "href") return this.attributes.href ?? this.href ?? null;
    return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null;
  }
  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k); }
  removeAttribute(k) { delete this.attributes[k]; }
  append(...nodes) {
    for (const n of nodes) {
      if (!n) continue;
      if (n._isFragment) { this.append(...n.children); continue; }
      n.parentNode = this;
      this.children.push(n);
    }
  }
  prepend(...nodes) {
    const flat = [];
    for (const n of nodes) {
      if (!n) continue;
      if (n._isFragment) flat.push(...n.children);
      else flat.push(n);
    }
    flat.forEach((n) => { n.parentNode = this; });
    this.children.unshift(...flat);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  after(...nodes) {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    const flat = [];
    for (const n of nodes) {
      if (n?._isFragment) flat.push(...n.children);
      else if (n) flat.push(n);
    }
    flat.forEach((n) => { n.parentNode = this.parentNode; });
    this.parentNode.children.splice(idx + 1, 0, ...flat);
  }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  removeEventListener(ev, fn) {
    if (!this.listeners[ev]) return;
    this.listeners[ev] = this.listeners[ev].filter((f) => f !== fn);
  }
  dispatchEvent(ev) {
    if (!ev.target) ev.target = this;
    ev.currentTarget = this;
    let cancelled = false;
    ev.preventDefault = () => { cancelled = true; ev.defaultPrevented = true; };
    ev.stopPropagation = () => {};
    let cur = this;
    while (cur) {
      for (const fn of (cur.listeners[ev.type] || [])) fn(ev);
      if (!ev.bubbles) break;
      cur = cur.parentNode;
    }
    return !cancelled;
  }
  click() { this.dispatchEvent({ type: "click", bubbles: true }); }
  focus() { activeFocus = this; }
  scrollIntoView() {}
  matches(sel) {
    if (sel.startsWith("[") && sel.endsWith("]")) {
      const inner = sel.slice(1, -1);
      const eq = inner.indexOf("=");
      if (eq === -1) return this.hasAttribute(inner);
      const k = inner.slice(0, eq);
      const val = inner.slice(eq + 1).replace(/^["']|["']$/g, "");
      return this.getAttribute(k) === val;
    }
    if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
    if (sel.startsWith("#")) return this.id === sel.slice(1);
    return this.tagName === sel.toUpperCase();
  }
  _matchAny(sel) {
    return sel.split(",").some((part) => {
      const s = part.trim();
      if (!s) return false;
      if (s === "dialog") return this.tagName === "DIALOG";
      return this.matches(s);
    });
  }
  closest(sel) {
    let cur = this;
    while (cur && cur.tagName) {
      if (cur._matchAny(sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n) => {
      for (const c of n.children || []) {
        if (c._matchAny(sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  contains(node) {
    let cur = node;
    while (cur) { if (cur === this) return true; cur = cur.parentNode; }
    return false;
  }
}

class FakeAnchorElement extends FakeElement {
  constructor() { super("a"); }
}
class FakeInputElement extends FakeElement {
  constructor() { super("input"); }
}

const docListeners = {};
const winListeners = {};
const storeMap = new Map(Object.entries(payload.initialStorage || {}));
const fetchCalls = [];
const cancelledTasks = [];
const workerCreations = [];
const observerInstances = [];
const copiedTexts = [];

const doc = new FakeElement("document");
doc._isRoot = true;
const body = new FakeElement("body");
doc.body = body;
doc.documentElement = new FakeElement("html");
doc.adoptedStyleSheets = [];
doc.append(body);
doc.readyState = "complete";

globalThis.Element = FakeElement;
globalThis.HTMLElement = FakeElement;
globalThis.Document = FakeElement;
globalThis.HTMLAnchorElement = FakeAnchorElement;
globalThis.HTMLInputElement = FakeInputElement;
globalThis.CSS = { escape: (s) => String(s) };
globalThis.CSSStyleSheet = class {
  constructor() { this.cssRules = []; }
  insertRule(rule, idx) { this.cssRules.splice(idx, 0, { cssText: rule }); return idx; }
  deleteRule(idx) { this.cssRules.splice(idx, 1); }
};
globalThis.CustomEvent = class {
  constructor(type, opts = {}) { this.type = type; this.detail = opts.detail; this.bubbles = Boolean(opts.bubbles); this.cancelable = Boolean(opts.cancelable); }
};
globalThis.Event = class {
  constructor(type, opts = {}) { this.type = type; this.bubbles = Boolean(opts.bubbles); }
};
globalThis.IntersectionObserver = class {
  constructor(cb, opts) { this.cb = cb; this.opts = opts; this.observed = []; observerInstances.push(this); }
  observe(el) { this.observed.push(el); }
  disconnect() {}
};
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.Worker = class {
  constructor(url, opts) { workerCreations.push({ url: String(url), opts }); }
  terminate() {}
};
globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };
globalThis.cancelAnimationFrame = () => {};
Object.defineProperty(globalThis, "navigator", {
  value: {
    clipboard: {
      writeText: async (txt) => { copiedTexts.push(txt); },
    },
  },
  configurable: true,
});

globalThis.document = Object.assign(doc, {
  get activeElement() { return activeFocus; },
  createElement(tag) {
    if (tag.toLowerCase() === "a") return new FakeAnchorElement();
    if (tag.toLowerCase() === "input") return new FakeInputElement();
    return new FakeElement(tag);
  },
  createDocumentFragment() {
    const f = new FakeElement("fragment");
    f._isFragment = true;
    return f;
  },
  getElementById(id) { return body.querySelector("#" + id); },
  querySelector(sel) { return body.querySelector(sel); },
  querySelectorAll(sel) { return body.querySelectorAll(sel); },
  addEventListener(ev, fn) { (docListeners[ev] ||= []).push(fn); },
  removeEventListener(ev, fn) { docListeners[ev] = (docListeners[ev] || []).filter((f) => f !== fn); },
  dispatchEvent(ev) {
    for (const fn of (docListeners[ev.type] || [])) fn(ev);
    return true;
  },
  contains(node) { return body.contains(node); },
});

const localStorageProxy = {
  get length() { return storeMap.size; },
  key(i) { return Array.from(storeMap.keys())[i] ?? null; },
  getItem(k) { return storeMap.has(k) ? storeMap.get(k) : null; },
  setItem(k, v) { storeMap.set(String(k), String(v)); },
  removeItem(k) { storeMap.delete(k); },
};

globalThis.window = {
  location: { origin: "https://teaminfo.local", pathname: "/materials/42/", search: "", hash: "" },
  history: { replaceState(_s, _t, url) { globalThis.window.location.hash = String(url).includes("#") ? "#" + String(url).split("#")[1] : ""; } },
  localStorage: localStorageProxy,
  devicePixelRatio: 1,
  innerWidth: 1280,
  innerHeight: 800,
  TeamInfoCore: {
    getCsrfToken: () => "csrf-123",
    announce: () => {},
  },
  addEventListener(ev, fn) { (winListeners[ev] ||= []).push(fn); },
  removeEventListener(ev, fn) { winListeners[ev] = (winListeners[ev] || []).filter((f) => f !== fn); },
};
globalThis.localStorage = localStorageProxy;
globalThis.fetch = async (url, opts = {}) => {
  fetchCalls.push({ url: String(url), method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null, keepalive: Boolean(opts.keepalive) });
  if (String(url).includes("page-matches")) {
    return {
      ok: true,
      json: async () => ({ matches: payload.pageMatches || [{ page_number: 2, snippet: "attention mechanism" }] }),
    };
  }
  return { ok: true, json: async () => ({ ok: true }) };
};

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "pdf-vm-"));
const mockPdfjsPath = path.join(tmpDir, "pdfjs-mock.mjs");
const numPages = payload.numPages ?? 8;
const itemCount = payload.textItemCount ?? 3;

fs.writeFileSync(mockPdfjsPath, `
export const GlobalWorkerOptions = { workerSrc: "" };
export class PDFWorker { destroy() {} }
export const Util = {
  transform(m1, m2) {
    return [m1[0] * m2[0], 0, 0, m1[3] * m2[3], m1[4] + m2[4], m1[5] - m2[5]];
  }
};
export function getDocument() {
  const docObj = {
    numPages: ${numPages},
    async getOutline() { return []; },
    async destroy() {},
    async getPage(pageNum) {
      return {
        pageNumber: pageNum,
        getViewport({ scale = 1, rotation = 0 }) {
          const rot90 = rotation === 90 || rotation === 270;
          return {
            width: (rot90 ? 800 : 600) * scale,
            height: (rot90 ? 600 : 800) * scale,
            scale,
            rotation,
            transform: [scale, 0, 0, -scale, 0, (rot90 ? 600 : 800) * scale],
          };
        },
        render() {
          const task = {
            promise: Promise.resolve(),
            cancel() { globalThis.__cancelledTasks?.push(pageNum); },
          };
          return task;
        },
        async getTextContent() {
          const items = [];
          for (let i = 0; i < ${itemCount}; i += 1) {
            items.push({ str: "attention transformer match " + i, transform: [12, 0, 0, 12, 50, 700 - i * 20], width: 140, height: 12 });
          }
          return { items };
        },
      };
    },
  };
  return { promise: Promise.resolve(docObj), destroy() {} };
}
`);
globalThis.__cancelledTasks = cancelledTasks;

try {
  const root = new FakeElement("div");
  root.setAttribute("data-pdf-viewer", "");
  root.dataset.pdfUrl = "/materials/42/preview/content/";
  root.dataset.pdfjsUrl = pathToFileURL(mockPdfjsPath).href;
  root.dataset.workerUrl = "/static/library/vendor/pdfjs/pdf.worker.min.mjs";
  root.dataset.cmapsUrl = "/static/library/vendor/pdfjs/cmaps/";
  root.dataset.materialId = "42";
  root.dataset.versionId = String(payload.versionId ?? "101");
  root.dataset.detailUrl = "/materials/42/";
  root.dataset.progressUrl = payload.progressUrl ?? "/materials/42/reading-progress/";
  root.dataset.pageMatchesUrl = "/materials/42/preview/page-matches/";
  if (payload.previewIsShare) root.dataset.previewIsShare = "1";
  if (payload.isFragment) root.dataset.isFragment = "1";
  if (payload.initialQuery) root.dataset.initialQuery = payload.initialQuery;
  if (payload.initialLastPage) root.dataset.initialLastPage = String(payload.initialLastPage);
  if (payload.initialLastVersionId) root.dataset.initialLastVersionId = String(payload.initialLastVersionId);
  if (payload.initialProgressTs) root.dataset.initialProgressTs = String(payload.initialProgressTs);
  if (payload.annotationPages) root.dataset.annotationPages = JSON.stringify(payload.annotationPages);

  if (payload.withSecAnnotations) {
    const sec = new FakeElement("section");
    sec.id = "sec-annotations";
    body.append(sec);
  }
  const viewerMod = await import(pathToFileURL(payload.viewerPath).href);
  body.append(root);
  const instance = viewerMod.mountPdfViewer(root);
  await new Promise((r) => setTimeout(r, 80));

  const out = {
    workerOpts: workerCreations,
    initialPage: Number(root.querySelector("[data-pdf-page-input]")?.value || 0),
    annBadgeExists: Boolean(root.querySelector("[data-pdf-ann-badge]")),
    annBadgeHidden: Boolean(root.querySelector("[data-pdf-ann-badge]")?.hidden),
    annBadgeText: root.querySelector("[data-pdf-ann-badge]")?.textContent || "",
    annBadgeHref: root.querySelector("[data-pdf-ann-badge]")?.getAttribute("href") || "",
    highlightRectCount: canvasOps.filter((o) => o.op === "fillRect" && o.canvas === "overlay").length,
  };

  // Text drawer: open, check populated text, copy, Escape focus restore
  const textToggle = root.querySelector("[data-pdf-text-toggle]");
  const textDrawer = root.querySelector("[data-pdf-text-drawer]");
  const textBody = root.querySelector("[data-pdf-text-body]");
  const textCopy = root.querySelector("[data-pdf-text-copy]");
  textToggle.click();
  await new Promise((r) => setTimeout(r, 40));
  out.textDrawerOpenAfterClick = !textDrawer.hidden;
  out.textBodyHasMatch = textBody.value.includes("attention transformer");
  textCopy.click();
  await new Promise((r) => setTimeout(r, 20));
  out.copiedCount = copiedTexts.length;
  textDrawer.dispatchEvent({ type: "keydown", key: "Escape", bubbles: true });
  out.textDrawerClosedOnEsc = textDrawer.hidden;
  out.focusRestoredToTextToggle = activeFocus === textToggle;

  // Rotation CW / CCW
  root.querySelector("[data-pdf-rotate-cw]").click();
  await new Promise((r) => setTimeout(r, 20));
  root.querySelector("[data-pdf-rotate-ccw]").click();
  await new Promise((r) => setTimeout(r, 20));

  // Thumbnail sidebar + jump + aria-current
  const thumbsToggle = root.querySelector("[data-pdf-thumbs-toggle]");
  thumbsToggle.click();
  await new Promise((r) => setTimeout(r, 30));
  const thumb3 = root.querySelector('[data-pdf-thumb-page="3"]');
  thumb3?.click();
  await new Promise((r) => setTimeout(r, 30));
  out.thumb3AriaCurrentAfterJump = thumb3?.getAttribute("aria-current") || "";
  out.pageAfterThumbJump = Number(root.querySelector("[data-pdf-page-input]")?.value || 0);

  // Continuous scroll virtualization & canvas release
  const scrollBtn = root.querySelector("[data-pdf-scroll-mode-toggle]");
  scrollBtn.click();
  await new Promise((r) => setTimeout(r, 40));
  const slots = root.querySelectorAll("[data-pdf-page-slot]");
  out.slotCount = slots.length;
  // Simulate IntersectionObserver observing page 7 visible -> page 1 canvas released (width=0)
  const slotIO = observerInstances.find((o) => o.observed.some((el) => el.hasAttribute("data-pdf-page-slot")));
  if (slotIO && slots[6] && slots[0]) {
    slotIO.cb([
      { target: slots[0], isIntersecting: false },
      { target: slots[2], isIntersecting: false },
      { target: slots[6], isIntersecting: true },
    ]);
    await new Promise((r) => setTimeout(r, 40));
  }
  const slot1Canvas = root.querySelector('[data-pdf-page-canvas="1"]');
  const slot7Canvas = root.querySelector('[data-pdf-page-canvas="7"]');
  out.slot1ReleasedWidth = slot1Canvas ? slot1Canvas.width : -1;
  out.slot7RenderedWidth = slot7Canvas ? slot7Canvas.width : -1;

  // Pagehide sync check
  for (const fn of (winListeners.pagehide || [])) fn({});
  await new Promise((r) => setTimeout(r, 20));

  instance.cleanup();
  out.storageKeys = Array.from(storeMap.keys());
  out.progressPosts = fetchCalls.filter((c) => c.method === "POST");
  console.log(JSON.stringify(out));
} finally {
  fs.rmSync(tmpDir, { recursive: true, force: true });
}
"""


class PdfViewerTrackENodeTests(TestCase):
    def test_viewer_source_has_no_inline_style_and_uses_module_worker(self):
        src = VIEWER_MJS.read_text(encoding="utf-8")
        # Strip block and line comments before asserting zero `.style` property accesses
        no_comments = re.sub(r"/\*[\s\S]*?\*/", "", src)
        no_comments = re.sub(r"//.*", "", no_comments)
        self.assertIsNone(re.search(r"\.style\b", no_comments))
        self.assertIn('new Worker(workerModuleUrl, { type: "module" })', src)

    def test_overlay_highlights_text_drawer_rotation_thumbs_continuous_and_lru(self):
        initial_storage = {
            f"teaminfo:pdf-pos:m9000:v{idx}": json.dumps({"page": 2, "ts": 1000 + idx}) for idx in range(105)
        }
        res = _run_node_esm(
            _ESM_VIEWER_DRIVER,
            {
                "viewerPath": str(VIEWER_MJS),
                "initialQuery": "attention",
                "textItemCount": 250,
                "numPages": 8,
                "versionId": "101",
                "initialLastPage": "4",
                "initialLastVersionId": "101",
                "initialProgressTs": "9999999999",
                "isFragment": True,
                "annotationPages": {"2": 3, "3": 1},
                "initialStorage": initial_storage,
            },
        )
        self.assertEqual(res["workerOpts"][0]["opts"]["type"], "module")
        # 250 items matching 'attention', capped at MAX_HIGHLIGHT_RECTS = 200
        self.assertEqual(res["highlightRectCount"], 200)
        self.assertTrue(res["textDrawerOpenAfterClick"])
        self.assertTrue(res["textBodyHasMatch"])
        self.assertEqual(res["copiedCount"], 1)
        self.assertTrue(res["textDrawerClosedOnEsc"])
        self.assertTrue(res["focusRestoredToTextToggle"])
        self.assertEqual(res["thumb3AriaCurrentAfterJump"], "true")
        self.assertEqual(res["pageAfterThumbJump"], 3)
        # Annotation badge active on page 2 initially, and fragment mode points to detail URL with ?page=
        self.assertFalse(res["annBadgeHidden"])
        self.assertIn("本页批注", res["annBadgeText"])
        self.assertIn("/materials/42/?page=2#sec-annotations", res["annBadgeHref"])
        # Continuous scroll virtualization: distant slot 1 released, slot 7 rendered
        self.assertEqual(res["slotCount"], 8)
        self.assertEqual(res["slot1ReleasedWidth"], 0)
        self.assertGreater(res["slot7RenderedWidth"], 0)
        # 100-key LRU cap enforced
        pos_keys = [k for k in res["storageKeys"] if k.startswith("teaminfo:pdf-pos:")]
        self.assertLessEqual(len(pos_keys), 100)
        self.assertIn("teaminfo:pdf-pos:m42:v101", pos_keys)
        self.assertNotIn("teaminfo:pdf-pos:m9000:v0", pos_keys)
        # Progress synced to server
        self.assertTrue(len(res["progressPosts"]) >= 1)

    def test_preview_is_share_suppresses_storage_posts_and_annotations(self):
        res = _run_node_esm(
            _ESM_VIEWER_DRIVER,
            {
                "viewerPath": str(VIEWER_MJS),
                "previewIsShare": True,
                "versionId": "101",
                "annotationPages": {"1": 5},
                "initialLastPage": "5",
                "initialLastVersionId": "101",
                "numPages": 6,
            },
        )
        self.assertEqual(res["initialPage"], 1)
        self.assertFalse(res["annBadgeExists"])
        self.assertEqual(res["storageKeys"], [])
        self.assertEqual(res["progressPosts"], [])

    def test_version_mismatch_and_page_bounds_clamping(self):
        mismatch = _run_node_esm(
            _ESM_VIEWER_DRIVER,
            {
                "viewerPath": str(VIEWER_MJS),
                "versionId": "202",
                "initialLastVersionId": "101",
                "initialLastPage": "4",
                "numPages": 5,
            },
        )
        self.assertEqual(mismatch["initialPage"], 1)

        clamped = _run_node_esm(
            _ESM_VIEWER_DRIVER,
            {
                "viewerPath": str(VIEWER_MJS),
                "versionId": "202",
                "initialLastVersionId": "202",
                "initialLastPage": "999",
                "initialProgressTs": "9999999999",
                "numPages": 5,
            },
        )
        self.assertEqual(clamped["initialPage"], 5)

    def test_workbench_js_syncs_newer_local_page_and_preserves_non_pdf(self):
        script = r"""
const fs = require("node:fs");
const vm = require("node:vm");

const jsSrc = fs.readFileSync(process.argv[1], "utf-8");

function FakeAnchor(href) {
  this.href = href;
}
FakeAnchor.prototype.getAttribute = function (k) { return k === "href" ? this.href : null; };
FakeAnchor.prototype.setAttribute = function (k, v) { if (k === "href") this.href = String(v); };

function makeBadge({ matId, verId, isPdf, page, ts, href }) {
  const link = new FakeAnchor(href);
  const badge = {
    hidden: Number(page || 0) <= 1 || !isPdf,
    textContent: isPdf && Number(page) > 1 ? `读至第 ${page} 页 · 续读` : "",
    dataset: {
      resumeMaterialId: String(matId),
      resumeVersionId: String(verId),
      resumeIsPdf: isPdf ? "1" : "0",
      resumePage: String(page || ""),
      resumeTs: String(ts || 0),
    },
    closest() {
      return { querySelector: (s) => (s === "a[data-resume-link]" ? link : null) };
    },
    link,
  };
  return badge;
}

const newerBadge = makeBadge({ matId: 11, verId: 101, isPdf: true, page: 2, ts: 2000, href: "/materials/11/?page=2#sec-preview" });
const zeroServerBadge = makeBadge({ matId: 12, verId: 102, isPdf: true, page: "", ts: 0, href: "/materials/12/" });
const staleLocalBadge = makeBadge({ matId: 13, verId: 103, isPdf: true, page: 7, ts: 5000, href: "/materials/13/?page=7#sec-preview" });
const nonPdfBadge = makeBadge({ matId: 14, verId: 104, isPdf: false, page: "", ts: 0, href: "/materials/14/" });

const store = new Map([
  ["teaminfo:pdf-pos:m11:v101", JSON.stringify({ page: 9, ts: 3000 })],
  ["teaminfo:pdf-pos:m12:v102", JSON.stringify({ page: 4, ts: 1200 })],
  ["teaminfo:pdf-pos:m13:v103", JSON.stringify({ page: 3, ts: 1000 })],
  ["teaminfo:pdf-pos:m14:v104", JSON.stringify({ page: 6, ts: 9000 })],
]);

const ctx = {
  HTMLAnchorElement: FakeAnchor,
  document: {
    readyState: "complete",
    querySelectorAll: () => [newerBadge, zeroServerBadge, staleLocalBadge, nonPdfBadge],
    addEventListener: () => {},
  },
  window: {
    location: { origin: "https://teaminfo.local" },
    localStorage: { getItem: (k) => store.get(k) ?? null },
  },
  URL,
};
vm.runInNewContext(jsSrc, ctx);
console.log(JSON.stringify({
  newerText: newerBadge.textContent,
  newerHref: newerBadge.link.href,
  newerHidden: newerBadge.hidden,
  zeroText: zeroServerBadge.textContent,
  zeroHref: zeroServerBadge.link.href,
  staleText: staleLocalBadge.textContent,
  staleHref: staleLocalBadge.link.href,
  nonPdfHidden: nonPdfBadge.hidden,
  nonPdfHref: nonPdfBadge.link.href,
}));
"""
        proc = subprocess.run(
            ["node", "-e", script, str(WORKBENCH_JS)],
            text=True,
            capture_output=True,
            cwd=str(REPO_ROOT),
            timeout=15,
            check=True,
        )
        res = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(res["newerText"], "读至第 9 页 · 续读")
        self.assertEqual(res["newerHref"], "/materials/11/?page=9#sec-preview")
        self.assertFalse(res["newerHidden"])
        self.assertEqual(res["zeroText"], "读至第 4 页 · 续读")
        self.assertEqual(res["zeroHref"], "/materials/12/?page=4#sec-preview")
        self.assertEqual(res["staleText"], "读至第 7 页 · 续读")
        self.assertEqual(res["staleHref"], "/materials/13/?page=7#sec-preview")
        self.assertTrue(res["nonPdfHidden"])
        self.assertEqual(res["nonPdfHref"], "/materials/14/")


@override_settings(MEILI_ENABLED=False)
class ReadingProgressWebAndApiTests(TestCase):
    def setUp(self):
        self.member = User.objects.create_user(username="reader_a", password="pw")
        self.outsider = User.objects.create_user(username="reader_b", password="pw")
        self.ops = User.objects.create_user(username="ops_r", password="pw", is_staff=True)
        self.auditor = User.objects.create_user(username="aud_r", password="pw", is_staff=True)
        UserAccountState.objects.create(
            user=self.member,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.STANDARD,
        )
        UserAccountState.objects.create(
            user=self.outsider,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.STANDARD,
        )
        UserAccountState.objects.create(
            user=self.ops,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
        )
        UserAccountState.objects.create(
            user=self.auditor,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.AUDITOR,
        )

        self.grp_a = ArchiveGroup.objects.create(name="Lab A", is_active=True, is_public=False)
        self.grp_b = ArchiveGroup.objects.create(name="Lab B", is_active=True, is_public=False)
        GroupMembership.objects.create(user=self.member, group=self.grp_a, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.outsider, group=self.grp_b, role=GroupMembership.Role.CONTRIBUTOR)
        self.grp_a.members.add(self.member)
        self.grp_b.members.add(self.outsider)
        self.folder_a = Folder.objects.create(group=self.grp_a, name="Root A", created_by=self.member)
        self.folder_b = Folder.objects.create(group=self.grp_b, name="Root B", created_by=self.outsider)

        self.mat_a = Material.objects.create(
            title="PDF Paper A",
            folder=self.folder_a,
            uploaded_by=self.member,
        )
        self.mat_a.groups.add(self.grp_a)
        self.ver_a1 = MaterialVersion.objects.create(
            material=self.mat_a,
            version_number=1,
            original_file=SimpleUploadedFile("a1.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"),
            original_name="a1.pdf",
            extension=".pdf",
            file_size=50,
            sha256="a" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.member,
            content_type="application/pdf",
        )
        self.mat_a.current_version = self.ver_a1
        self.mat_a.save(update_fields=["current_version"])

        self.mat_b = Material.objects.create(
            title="PDF Paper B",
            folder=self.folder_b,
            uploaded_by=self.outsider,
        )
        self.mat_b.groups.add(self.grp_b)
        self.ver_b1 = MaterialVersion.objects.create(
            material=self.mat_b,
            version_number=1,
            original_file=SimpleUploadedFile("b1.pdf", b"%PDF-1.4\n"),
            original_name="b1.pdf",
            extension=".pdf",
            file_size=9,
            sha256="b" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.outsider,
            content_type="application/pdf",
        )
        self.mat_b.current_version = self.ver_b1
        self.mat_b.save(update_fields=["current_version"])

        self.web_url = reverse("material_reading_progress", kwargs={"material_id": self.mat_a.pk})
        self.api_url = reverse("agent_api:material_reading_progress", kwargs={"material_id": self.mat_a.pk})

    def test_web_roundtrip_validation_and_recent_record_non_clobber(self):
        self.client.force_login(self.member)
        resp = self.client.post(
            self.web_url,
            data=json.dumps({"page": 12, "scale": "1.25", "version_id": self.ver_a1.pk}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["last_page"], 12)
        self.assertEqual(body["last_scale"], "1.25")
        self.assertEqual(body["last_version_id"], self.ver_a1.pk)
        self.assertTrue(body["version_matches"])

        # RecentMaterialAccess.record() must NOT clobber last_page / last_scale / last_version
        RecentMaterialAccess.record(self.member, self.mat_a)
        entry = RecentMaterialAccess.objects.get(user=self.member, material=self.mat_a)
        self.assertEqual(entry.last_page, 12)
        self.assertEqual(entry.last_scale, "1.25")
        self.assertEqual(entry.last_version_id, self.ver_a1.pk)
        self.assertIsNotNone(entry.progress_updated_at)

        # Clamping & named scale acceptance
        resp2 = self.client.post(
            self.web_url,
            data=json.dumps({"page": 3, "scale": 9.9, "version_id": self.ver_a1.pk}),
            content_type="application/json",
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json()["last_scale"], "4")

        # Invalid page / scale / foreign version / null byte
        for bad_payload, expected_status in [
            ({"page": 0}, 400),
            ({"page": 50001}, 400),
            ({"page": "abc"}, 400),
            ({"page": 2, "scale": "bad-scale"}, 400),
            ({"page": 2, "version_id": self.ver_b1.pk}, 404),
            ({"page": 2, "version_id": 9999999}, 404),
        ]:
            bad_resp = self.client.post(self.web_url, data=json.dumps(bad_payload), content_type="application/json")
            self.assertEqual(bad_resp.status_code, expected_status, f"payload={bad_payload}")

        nul_resp = self.client.post(self.web_url, data='{"page":1}\x00', content_type="application/json")
        self.assertEqual(nul_resp.status_code, 400)

    def test_acl_concealment_and_pat_scope_isolation(self):
        # Non-member, ops_admin, auditor all get 404 (not 403/200)
        for user in (self.outsider, self.ops, self.auditor):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.web_url).status_code, 404)
            self.assertEqual(
                self.client.post(
                    self.web_url, data=json.dumps({"page": 2}), content_type="application/json"
                ).status_code,
                404,
            )

        # PAT scope enforcement & group restriction
        _, raw_read = PersonalAccessToken.create_token(
            user=self.member, name="ro", scopes=["read"], expires_at=timezone.now() + timezone.timedelta(days=1)
        )
        _, raw_write_b = PersonalAccessToken.create_token(
            user=self.member,
            name="wb",
            scopes=["read", "write"],
            allowed_groups=[self.grp_b],
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        _, raw_write_a = PersonalAccessToken.create_token(
            user=self.member,
            name="wa",
            scopes=["read", "write"],
            allowed_groups=[self.grp_a],
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )

        self.client.logout()
        r_get = self.client.get(self.api_url, HTTP_AUTHORIZATION=f"Bearer {raw_read}")
        self.assertEqual(r_get.status_code, 200)
        r_post_ro = self.client.post(
            self.api_url,
            data=json.dumps({"page": 5}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {raw_read}",
        )
        self.assertEqual(r_post_ro.status_code, 403)

        r_wrong_grp = self.client.post(
            self.api_url,
            data=json.dumps({"page": 5}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {raw_write_b}",
        )
        self.assertEqual(r_wrong_grp.status_code, 404)

        r_ok = self.client.post(
            self.api_url,
            data=json.dumps({"page": 5, "scale": "page-width", "version_id": self.ver_a1.pk}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {raw_write_a}",
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["last_page"], 5)

    def test_version_mismatch_reset_and_workbench_ssr_badge(self):
        self.client.force_login(self.member)
        self.client.post(
            self.web_url,
            data=json.dumps({"page": 6, "scale": "auto", "version_id": self.ver_a1.pk}),
            content_type="application/json",
        )
        wb_resp = self.client.get(reverse("workbench"))
        self.assertEqual(wb_resp.status_code, 200)
        self.assertContains(wb_resp, "读至第 6 页 · 续读")
        self.assertContains(wb_resp, "?page=6#sec-preview")

        # Upgrade current_version to v2 -> reading progress must not blindly resume v1 page
        ver_a2 = MaterialVersion.objects.create(
            material=self.mat_a,
            version_number=2,
            original_file=SimpleUploadedFile("a2.pdf", b"%PDF-1.4\n%v2\n"),
            original_name="a2.pdf",
            extension=".pdf",
            file_size=13,
            sha256="c" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.member,
            content_type="application/pdf",
        )
        self.mat_a.current_version = ver_a2
        self.mat_a.save(update_fields=["current_version"])

        attrs = get_reading_progress_preview_attrs(self.member, self.mat_a, ver_a2)
        self.assertIsNone(attrs["initial_last_page"])
        self.assertEqual(attrs["initial_last_version_id"], self.ver_a1.pk)

        get_resp = self.client.get(self.web_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertFalse(get_resp.json()["version_matches"])

        wb_after = self.client.get(reverse("workbench"))
        self.assertNotContains(wb_after, "读至第 6 页 · 续读")

    def test_reading_progress_edge_payloads_form_post_and_annotations_attrs(self):
        from library.models import MaterialAnnotation

        self.client.force_login(self.member)
        # Form-encoded POST
        r_form = self.client.post(
            self.web_url,
            {"page": "4", "scale": "1.5", "version_id": str(self.ver_a1.pk)},
        )
        self.assertEqual(r_form.status_code, 200)
        self.assertEqual(r_form.json()["last_page"], 4)
        self.assertEqual(r_form.json()["last_scale"], "1.5")

        # Invalid payloads (non-UTF-8, non-JSON, JSON array, booleans, negative values)
        self.assertEqual(
            self.client.post(self.web_url, data=b"\xff\xfe", content_type="application/json").status_code, 400
        )
        self.assertEqual(self.client.post(self.web_url, data="{bad", content_type="application/json").status_code, 400)
        self.assertEqual(
            self.client.post(self.web_url, data="[1, 2]", content_type="application/json").status_code, 400
        )
        for bad in (
            {"page": True},
            {"page": 2, "scale": True},
            {"page": 2, "scale": -1},
            {"page": 2, "scale": ""},
            {"page": 2, "version_id": True},
            {"page": 2, "version_id": -5},
            {"page": 2, "version_id": "abc"},
        ):
            r = self.client.post(self.web_url, data=json.dumps(bad), content_type="application/json")
            expected = 200 if bad.get("scale") == "" else 400
            self.assertEqual(r.status_code, expected, f"bad={bad}")

        # Annotation page counts included in preview attrs (both DB query & preloaded paths + ORM recent_entry)
        ann_p4 = MaterialAnnotation.objects.create(
            material=self.mat_a,
            author=self.member,
            body="p4",
            location_hint="第 4 页",
            version=self.ver_a1,
            version_number=1,
        )
        ann_reply = MaterialAnnotation.objects.create(
            material=self.mat_a,
            author=self.member,
            parent=ann_p4,
            body="reply",
            location_hint="第 4 页",
        )
        ann_other = MaterialAnnotation.objects.create(
            material=self.mat_a,
            author=self.member,
            body="other",
            location_hint="第 9 页",
            version_number=99,
        )
        attrs = get_reading_progress_preview_attrs(self.member, self.mat_a, self.ver_a1)
        self.assertEqual(json.loads(attrs["annotation_page_counts_json"]).get("4"), 1)
        orm_entry = RecentMaterialAccess.objects.get(user=self.member, material=self.mat_a)
        preloaded_attrs = get_reading_progress_preview_attrs(
            self.member,
            self.mat_a,
            self.ver_a1,
            recent_entry=orm_entry,
            preloaded_annotations=[ann_p4, ann_reply, ann_other],
        )
        self.assertEqual(preloaded_attrs["initial_last_page"], 2)
        self.assertEqual(json.loads(preloaded_attrs["annotation_page_counts_json"]).get("4"), 1)

        # API GET 404 on inaccessible + POST malformed JSON 400
        _, raw_pat = PersonalAccessToken.create_token(user=self.member, name="rp-edge", scopes=["read", "write"])
        auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}
        self.assertEqual(
            self.client.get(
                reverse("agent_api:material_reading_progress", kwargs={"material_id": self.mat_b.pk}), **auth
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(self.api_url, data="{bad", content_type="application/json", **auth).status_code, 400
        )
        self.assertEqual(
            self.client.post(
                self.api_url, data=json.dumps({"page": 0}), content_type="application/json", **auth
            ).status_code,
            400,
        )

        # Validation helpers negative branches
        self.assertEqual(_progress_timestamp_ms(None), 0)
        for bad_page in (True, [], 50_001, "abc"):
            with self.assertRaises(ReadingProgressValidationError):
                parse_reading_progress_page(bad_page)
        for bad_scale in (True, -1.0, float("nan"), 123, "bad-scale"):
            if isinstance(bad_scale, int) and not isinstance(bad_scale, bool):
                # 123 is valid int scale clamped to "4"
                self.assertEqual(normalize_reading_progress_scale(bad_scale), "4")
                continue
            with self.assertRaises(ReadingProgressValidationError):
                normalize_reading_progress_scale(bad_scale)
        self.assertEqual(
            normalize_reading_progress_scale(["list"]) if False else normalize_reading_progress_scale("  "), ""
        )
        for bad_vid in (True, 0, "abc", []):
            with self.assertRaises(ReadingProgressValidationError):
                resolve_reading_progress_version(self.mat_a, bad_vid)
        with self.assertRaises(ReadingProgressValidationError):
            resolve_reading_progress_version(self.mat_a, self.ver_b1.pk)
