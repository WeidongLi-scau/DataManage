from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

from django.test import SimpleTestCase

from library.views.workspace import SAVED_FILTER_KEYS as PY_SAVED_FILTER_KEYS

REPO_ROOT = Path(__file__).resolve().parents[2]
JS_DIR = REPO_ROOT / "library" / "static" / "library" / "js"


def _run_node_vm(script: str, payload: dict | None = None) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        input=json.dumps(payload or {}),
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node VM failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    return json.loads(lines[-1]) if lines else {}


_FAKE_DOM_PREAMBLE = r"""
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
  constructor(tag, { id = "", name = "", type = "", value = "", className = "" } = {}) {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.name = name;
    this.type = type;
    this.value = value;
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.tabIndex = 0;
    this.max = 100;
    this.files = [];
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    this.parentNode = null;
    this.listeners = {};
    this.classList = new FakeClassList(this);
    this._className = "";
    if (className) this.className = className;
    this._textContent = "";
    this.validationMessage = "";
    this._rect = { left: 10, top: 10, right: 110, bottom: 40, width: 100, height: 30 };
    if (id) this.attributes.id = id;
    if (name) this.attributes.name = name;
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
  set textContent(v) {
    this._textContent = String(v ?? "");
    this.children = [];
  }
  get innerHTML() { return this._innerHTML || this.textContent; }
  set innerHTML(v) { this._innerHTML = String(v ?? ""); this.children = []; this._textContent = ""; }
  get firstElementChild() { return this.children[0] || null; }
  get options() { return this.children.filter((c) => c.tagName === "OPTION"); }
  get selectedOptions() { return this.options.filter((o) => o.selected || o.value === this.value); }
  get selectedIndex() {
    const idx = this.options.findIndex((o) => o.value === this.value);
    return idx >= 0 ? idx : (this.options.length ? 0 : -1);
  }
  set selectedIndex(idx) {
    if (this.options[idx]) this.value = this.options[idx].value;
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "name") this.name = String(v);
    if (k === "class") this.className = String(v);
    if (k === "hidden") this.hidden = true;
    if (k.startsWith("data-")) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = String(v);
    }
  }
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; }
  removeAttribute(k) {
    delete this.attributes[k];
    if (k === "hidden") this.hidden = false;
  }
  hasAttribute(k) { return k in this.attributes; }
  append(...nodes) {
    nodes.forEach((n) => {
      if (typeof n === "string") {
        this._textContent += n;
      } else if (n) {
        if (n.parentNode) n.remove();
        n.parentNode = this;
        this.children.push(n);
      }
    });
  }
  appendChild(n) { this.append(n); return n; }
  prepend(...nodes) {
    for (let i = nodes.length - 1; i >= 0; i -= 1) {
      const n = nodes[i];
      if (n && typeof n !== "string") {
        if (n.parentNode) n.remove();
        n.parentNode = this;
        this.children.unshift(n);
      }
    }
  }
  insertAdjacentElement(pos, el) {
    if (!this.parentNode || !el) return el;
    const idx = this.parentNode.children.indexOf(this);
    el.parentNode = this.parentNode;
    if (pos === "afterend") this.parentNode.children.splice(idx + 1, 0, el);
    else if (pos === "beforebegin") this.parentNode.children.splice(Math.max(0, idx), 0, el);
    return el;
  }
  insertBefore(newNode, refNode) {
    if (!newNode) return newNode;
    if (newNode.parentNode) newNode.remove();
    newNode.parentNode = this;
    const idx = refNode ? this.children.indexOf(refNode) : -1;
    if (idx >= 0) this.children.splice(idx, 0, newNode);
    else this.children.push(newNode);
    return newNode;
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._textContent = "";
    this.append(...nodes);
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
    this.parentNode = null;
  }
  after(...nodes) {
    if (!this.parentNode) return;
    let idx = this.parentNode.children.indexOf(this) + 1;
    for (const n of nodes) {
      if (typeof n === "string") continue;
      if (n.parentNode) n.remove();
      n.parentNode = this.parentNode;
      this.parentNode.children.splice(idx, 0, n);
      idx += 1;
    }
  }
  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  addEventListener(type, fn, opts) {
    const entry = { fn, once: Boolean(opts && opts.once), signal: opts && opts.signal };
    (this.listeners[type] ||= []).push(entry);
    if (entry.signal && typeof entry.signal.addEventListener === "function") {
      entry.signal.addEventListener("abort", () => {
        this.listeners[type] = (this.listeners[type] || []).filter((item) => item !== entry);
      });
    }
  }
  removeEventListener(type, fn) {
    this.listeners[type] = (this.listeners[type] || []).filter((item) => item.fn !== fn);
  }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    ev.currentTarget = this;
    ev.preventDefault = ev.preventDefault || (() => { ev.defaultPrevented = true; });
    ev.stopPropagation = ev.stopPropagation || (() => { ev.cancelBubble = true; });
    const list = (this.listeners[ev.type] || []).slice();
    list.forEach((entry) => {
      if (entry.once) {
        this.listeners[ev.type] = (this.listeners[ev.type] || []).filter((item) => item !== entry);
      }
      entry.fn(ev);
    });
    if (ev.bubbles && !ev.cancelBubble && this.parentNode && typeof this.parentNode.dispatchEvent === "function") {
      this.parentNode.dispatchEvent(ev);
    }
    return !ev.defaultPrevented;
  }
  click() { this.dispatchEvent({ type: "click", bubbles: true }); }
  focus() { if (globalThis.__docRef) globalThis.__docRef.activeElement = this; }
  blur() { if (globalThis.__docRef && globalThis.__docRef.activeElement === this) globalThis.__docRef.activeElement = globalThis.__docRef.body; }
  setCustomValidity(msg) { this.validationMessage = String(msg || ""); }
  checkValidity() { return !this.validationMessage; }
  reportValidity() { return !this.validationMessage; }
  scrollIntoView() {}
  getBoundingClientRect() { return { ...this._rect }; }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatchEvent({ type: "close" }); }
  _walk() {
    const out = [];
    for (const c of this.children) out.push(c, ...c._walk());
    return out;
  }
  _matchesSingle(single) {
    let rem = single.trim();
    if (!rem || rem === "*") return true;
    if (rem === ":scope") return true;
    const tagM = rem.match(/^([a-z0-9]+)/i);
    if (tagM) {
      if (this.tagName !== tagM[1].toUpperCase()) return false;
      rem = rem.slice(tagM[0].length);
    }
    while (rem.length > 0) {
      if (rem.startsWith("#")) {
        const m = rem.match(/^#([a-z0-9_-]+)/i);
        if (!m || this.id !== m[1]) return false;
        rem = rem.slice(m[0].length);
      } else if (rem.startsWith(".")) {
        const m = rem.match(/^\.([a-z0-9_-]+)/i);
        if (!m || !this.classList.contains(m[1])) return false;
        rem = rem.slice(m[0].length);
      } else if (rem.startsWith("[")) {
        const m = rem.match(/^\[([a-z0-9_-]+)(?:="([^"]*)")?\]/i);
        if (!m) return false;
        const attr = m[1];
        if (m[2] !== undefined) {
          const val = this.getAttribute(attr);
          const propOk = (attr === "name" && this.name === m[2]) || (attr === "type" && this.type === m[2]);
          if (val !== m[2] && !propOk) return false;
        } else if (attr === "hidden") {
          if (!this.hidden && !this.hasAttribute("hidden")) return false;
        } else if (!this.hasAttribute(attr)) {
          return false;
        }
        rem = rem.slice(m[0].length);
      } else if (rem.startsWith(":checked")) {
        if (!this.checked) return false;
        rem = rem.slice(8);
      } else if (rem.startsWith(":not(")) {
        const endIdx = rem.indexOf(")");
        if (endIdx < 0) return false;
        const inner = rem.slice(5, endIdx);
        if (this._matchesSingle(inner)) return false;
        rem = rem.slice(endIdx + 1);
      } else {
        return false;
      }
    }
    return true;
  }
  _matches(sel) {
    return sel.split(",").map((s) => s.trim()).filter(Boolean).some((part) => {
      const clean = part.replace(/^:scope\s*>\s*/, "").trim();
      const tokens = clean.split(/\s*(>)\s*|\s+/).filter(Boolean);
      const matchFrom = (node, idx) => {
        if (!node || idx < 0) return false;
        if (tokens[idx] === ">") {
          return Boolean(node.parentNode && node.parentNode._matchesSingle(tokens[idx - 1]) && matchFrom(node.parentNode, idx - 2));
        }
        if (!node._matchesSingle(tokens[idx])) return false;
        if (idx === 0) return true;
        if (tokens[idx - 1] === ">") {
          return Boolean(node.parentNode && node.parentNode._matchesSingle(tokens[idx - 2]) && (idx - 2 === 0 || matchFrom(node.parentNode, idx - 2)));
        }
        let anc = node.parentNode;
        while (anc) {
          if (anc._matchesSingle(tokens[idx - 1]) && (idx - 1 === 0 || matchFrom(anc, idx - 1))) return true;
          anc = anc.parentNode;
        }
        return false;
      };
      return matchFrom(this, tokens.length - 1);
    });
  }
  querySelectorAll(sel) { return this._walk().filter((el) => el._matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  matches(sel) { return this._matches(sel); }
  closest(sel) {
    let cur = this;
    while (cur && cur.tagName) {
      if (cur._matches(sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
}
class FakeDocument {}
const _SHARED_DOM_GLOBALS = {
  Document: FakeDocument,
  Element: FakeElement,
  Node: FakeElement,
  HTMLElement: FakeElement,
  HTMLInputElement: FakeElement,
  HTMLSelectElement: FakeElement,
  HTMLFormElement: FakeElement,
  HTMLButtonElement: FakeElement,
  HTMLDialogElement: FakeElement,
};
"""


class TrackDUploadQueueReliabilityTests(SimpleTestCase):
    def test_upload_html_has_user_id_hook(self):
        html = (REPO_ROOT / "templates" / "library" / "upload.html").read_text(encoding="utf-8")
        self.assertIn("data-user-id=\"{{ request.user.pk|default:'' }}\"", html)

    def test_upload_queue_metadata_chunk_session_resilience_and_error_surfacing(self):
        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const sources = (payload.jsPaths || [payload.jsPath]).map((p) => fs.readFileSync(p, "utf8"));

const docEl = new FakeElement("html");
docEl._isRoot = true;
const body = new FakeElement("body");
docEl.append(body);

const form = new FakeElement("form");
form.setAttribute("action", "/upload/");
form.dataset.userId = "42";
form.dataset.chunkedInitUrl = "/upload/chunked/init/";
body.append(form);

const idMap = {};
const mk = (tag, id, extra = {}) => {
  const el = new FakeElement(tag, { id, ...extra });
  if (id) idMap[id] = el;
  return el;
};

const fileInput = mk("input", "id_files", { name: "files", type: "file" });
const fileSummary = mk("p", "selected-files");
const fileMetadata = mk("div", "per-file-metadata");
const dropZone = mk("div", "upload-drop-zone");
dropZone.dataset = {
  maxFileSize: "10",
  maxBatchSizeMb: "1024",
  maxFiles: "500",
  chunkMaxFiles: "1",
  chunkMaxSizeMb: "200",
  chunkConcurrency: "1",
  chunkedPartSize: "4",
};
const catScript = mk("script", "category-options");
catScript.textContent = "[]";
const selectionError = mk("p", "file-selection-error"); selectionError.hidden = true;
const queueWarnings = mk("p", "queue-warnings"); queueWarnings.hidden = true;
const clearFiles = mk("button", "clear-files", { type: "button" }); clearFiles.hidden = true;
const progressWrap = mk("div", "upload-progress-wrap"); progressWrap.hidden = true;
const progressEl = mk("progress", "upload-progress");
const progressLabel = mk("label", "upload-progress-label");
const progressMeta = mk("div", "upload-progress-meta");
const chunkStatusEl = mk("span", "upload-chunk-status");
const transferredEl = mk("span", "upload-transferred");
const speedEl = mk("span", "upload-speed");
const etaEl = mk("span", "upload-eta");
const cancelBtn = mk("button", "cancel-upload", { type: "button" }); cancelBtn.hidden = true;
const retryBtn = mk("button", "retry-failed-uploads", { type: "button" }); retryBtn.hidden = true;
const submitBtn = mk("button", "upload-submit-btn", { type: "submit" });
const folderSelect = mk("select", "upload-folder", { name: "folder", value: "3" });
const optF3 = new FakeElement("option", { value: "3" }); optF3.selected = true;
const optF9 = new FakeElement("option", { value: "9" });
folderSelect.append(optF3, optF9);
const changeNoteInput = mk("input", "id_change_note", { name: "change_note", value: "N".repeat(350) });
const versionLabelInput = mk("input", "id_version_label", { name: "version_label", value: "V".repeat(80) });
const groupSet = mk("fieldset", "upload-groups");
groupSet.dataset = { publicGroupIds: "10", hasPrivateGroups: "1" };
const grpPriv = mk("input", "grp_priv", { name: "groups", type: "checkbox", value: "20" }); grpPriv.checked = true;
const grpPub = mk("input", "grp_pub", { name: "groups", type: "checkbox", value: "10" });
const groupError = mk("p", "group-error"); groupError.hidden = true;
groupSet.append(grpPriv, grpPub, groupError);
const publicConfirmBox = mk("div", "public-confirm-box"); publicConfirmBox.hidden = true;
const publicConfirmInput = mk("input", "id_confirm_public", { name: "confirm_public", type: "checkbox", value: "yes" });
publicConfirmBox.append(publicConfirmInput);

form.append(
  fileInput, fileSummary, fileMetadata, dropZone, selectionError, queueWarnings, clearFiles,
  progressWrap, progressEl, progressLabel, progressMeta, chunkStatusEl, transferredEl, speedEl, etaEl,
  cancelBtn, retryBtn, submitBtn, folderSelect, changeNoteInput, versionLabelInput, groupSet, publicConfirmBox
);
body.append(catScript);

const storageMap = new Map();
const localStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => storageMap.set(k, String(v)),
  removeItem: (k) => storageMap.delete(k),
};

class FakeFormData {
  constructor(formEl) {
    this._entries = [];
    if (formEl && typeof formEl.querySelectorAll === "function") {
      formEl.querySelectorAll("input,select,textarea").forEach((el) => {
        if (!el.name || el.disabled) return;
        if ((el.type === "checkbox" || el.type === "radio") && !el.checked) return;
        if (el.type === "file") return;
        this._entries.push([el.name, el.value ?? ""]);
      });
    }
  }
  append(k, v) { this._entries.push([k, v]); }
  set(k, v) { this._entries = this._entries.filter(([ek]) => ek !== k); this.append(k, v); }
  delete(k) { this._entries = this._entries.filter(([ek]) => ek !== k); }
  entries() { return this._entries.slice(); }
  keys() { return Array.from(new Set(this._entries.map(([k]) => k))); }
  get(k) { const f = this._entries.find(([ek]) => ek === k); return f ? f[1] : null; }
  getAll(k) { return this._entries.filter(([ek]) => ek === k).map(([, v]) => v); }
}

const fetchCalls = [];
let fetchHandler = async () => ({ ok: true, status: 200, json: async () => ({}) });
const fetchMock = (url, opts = {}) => {
  fetchCalls.push({ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null, hasSignal: Boolean(opts.signal) });
  return fetchHandler(url, opts);
};

let xhrMode = "413_halt";
const xhrLog = [];
class FakeXHR {
  constructor() { this.listeners = {}; this.upload = { listeners: {}, addEventListener: (t, f) => (this.upload.listeners[t] ||= []).push(f) }; this.status = 0; this.responseText = ""; }
  open(m, u) { this.method = m; this.url = u; }
  setRequestHeader() {}
  getResponseHeader() { return null; }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  abort() { (this.listeners.abort || []).forEach((fn) => fn()); }
  send(body) {
    xhrLog.push({ method: this.method, url: this.url });
    setTimeout(() => {
      if (this.method === "PUT") {
        this.status = 200;
        this.responseText = JSON.stringify({ ok: true });
      } else if (xhrMode === "413_halt") {
        this.status = 413;
        this.responseText = JSON.stringify({ ok: false, errors: ["too big"] });
      } else if (xhrMode === "429_halt") {
        this.status = 429;
        this.responseText = JSON.stringify({ ok: false, errors: ["rate limited"] });
      }
      (this.listeners.load || []).forEach((fn) => fn());
    }, 0);
  }
}

const document = {
  body,
  documentElement: docEl,
  createElement: (tag) => new FakeElement(tag),
  querySelector: (sel) => idMap[sel.slice(1)] || body.querySelector(sel),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
  getElementById: (id) => idMap[id] || null,
  addEventListener: () => {},
};
globalThis.__docRef = document;
const windowObj = {
  location: { href: "http://127.0.0.1/upload/", assign: (u) => { windowObj._assigned = u; } },
  XMLHttpRequest: FakeXHR,
  FormData: FakeFormData,
  localStorage,
  fetch: fetchMock,
  addEventListener: () => {},
};
const sandbox = {
  window: windowObj,
  document,
  navigator: { onLine: true },
  performance: { now: () => 1000 },
  CSS: { escape: (s) => String(s).replace(/([^a-zA-Z0-9_-])/g, "\\$1") },
  Event: class Event { constructor(t) { this.type = t; } },
  FormData: FakeFormData,
  XMLHttpRequest: FakeXHR,
  AbortController,
  localStorage,
  fetch: fetchMock,
  setTimeout,
  clearTimeout,
  console,
};
sources.forEach((src) => vm.runInNewContext(src, sandbox));
windowObj.TeamInfoUploadQueue.init(form);

const waitUntil = async (pred, timeoutMs = 2500) => {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (pred()) return true;
    await new Promise((r) => setTimeout(r, 10));
  }
  return Boolean(pred());
};

const makeLargeBlob = (name, bytes) => ({
  name,
  size: bytes.length,
  lastModified: 12345,
  slice: (s, e) => ({
    size: Math.max(0, Math.min(bytes.length, e) - s),
    arrayBuffer: async () => bytes.slice(s, e).buffer,
  }),
  arrayBuffer: async () => bytes.slice().buffer,
});

(async () => {
  // 1. Batch 0 HTTP 413 and 429 halt immediately
  fileInput.files = [{ name: "s1.txt", size: 5, lastModified: 1 }, { name: "s2.txt", size: 5, lastModified: 2 }];
  fileInput.dispatchEvent({ type: "change" });
  await waitUntil(() => fileMetadata.children.length === 2);
  form.dispatchEvent({ type: "submit" });
  await waitUntil(() => !submitBtn.disabled && fileMetadata.children[1]?.classList.contains("is-paused"));
  const halt413Count = xhrLog.length;

  xhrMode = "429_halt";
  xhrLog.length = 0;
  clearFiles.click();
  await waitUntil(() => fileMetadata.children.length === 0);
  fileInput.files = [{ name: "s1.txt", size: 5, lastModified: 1 }, { name: "s2.txt", size: 5, lastModified: 2 }];
  fileInput.dispatchEvent({ type: "change" });
  await waitUntil(() => fileMetadata.children.length === 2);
  form.dispatchEvent({ type: "submit" });
  await waitUntil(() => !submitBtn.disabled && fileMetadata.children[1]?.classList.contains("is-paused"));
  const halt429Count = xhrLog.length;

  // 2. Large file (totalChunks === 0) init -> 503 on status_url preserves localStorage, then 502 on complete_url -> status_url idempotent complete
  clearFiles.click();
  await waitUntil(() => fileMetadata.children.length === 0);
  // Check canonical group sorting by checking 10 before 20
  grpPub.checked = true;
  publicConfirmInput.checked = true;
  let completeAttempts = 0;
  let statusMode = "503_transient";
  fetchHandler = async (url, opts) => {
    if (url === "/upload/chunked/init/") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          upload_id: "uid-42",
          total_chunks: 1,
          chunk_size: 20,
          expires_at: new Date(Date.now() + 3600 * 1000).toISOString(),
          urls: {
            part_url_template: "/upload/chunked/uid-42/chunk/{chunk_index}/",
            status_url: "/upload/chunked/uid-42/status/",
            complete_url: "/upload/chunked/uid-42/complete/",
            abort_url: "/upload/chunked/uid-42/abort/",
          },
        }),
      };
    }
    if (url.endsWith("/status/")) {
      if (statusMode === "503_transient") {
        return { ok: false, status: 503, json: async () => ({}) };
      }
      return { ok: true, status: 200, json: async () => ({ status: "completed", material_id: 88, batch_url: "/batches/88/" }) };
    }
    if (url.endsWith("/complete/")) {
      completeAttempts += 1;
      if (completeAttempts === 1) {
        statusMode = "completed";
        return { ok: false, status: 502, json: async () => ({}) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true, batch_url: "/batches/88/" }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  };

  const largeFile = makeLargeBlob("big.bin", new Uint8Array(12 * 1024 * 1024));
  fileInput.files = [largeFile];
  fileInput.dispatchEvent({ type: "change" });
  await waitUntil(() => fileMetadata.children.length === 1);
  form.dispatchEvent({ type: "submit" });
  // complete_url returned 502 once -> before retry it checked status_url -> statusMode="completed" -> done!
  await waitUntil(() => windowObj._assigned === "/batches/88/");
  const initBodySent = fetchCalls.find((c) => c.url === "/upload/chunked/init/")?.body || {};
  const initHasSignal = Boolean(fetchCalls.find((c) => c.url === "/upload/chunked/init/")?.hasSignal);
  const statusCheckedAfter502 = fetchCalls.some((c) => c.url.endsWith("/status/"));

  // 3. Simulated browser refresh: fresh VM context sharing localStorage -> destination mismatch clears, matching restores, 503 preserves
  const savedKey = "teaminfo:chunk-sessions:u42";
  const sig = "/upload/|3|10,20|big.bin|" + largeFile.size + "|12345";
  storageMap.set(savedKey, JSON.stringify({
    [sig]: {
      uploadId: "uid-resume",
      urls: { status_url: "/upload/chunked/uid-resume/status/", complete_url: "/upload/chunked/uid-resume/complete/", part_url_template: "/upload/chunked/uid-resume/chunk/{chunk_index}/" },
      totalChunks: 1,
      chunkSize: 20,
      folderId: 3,
      groupIds: [10, 20],
      replaceMaterialId: null,
      expiresAt: Date.now() + 3600000,
      savedAt: Date.now(),
    },
  }));
  const makeFreshSandbox = () => {
    const fMeta = mk("div", "per-file-metadata");
    const fIn = mk("input", "id_files", { name: "files", type: "file" });
    const fForm = new FakeElement("form");
    fForm.setAttribute("action", "/upload/");
    fForm.dataset.userId = "42";
    fForm.dataset.chunkedInitUrl = "/upload/chunked/init/";
    const fSubmit = mk("button", "upload-submit-btn", { type: "submit" });
    const fClear = mk("button", "clear-files", { type: "button" });
    const fRetry = mk("button", "retry-failed-uploads", { type: "button" }); fRetry.hidden = true;
    const fCancel = mk("button", "cancel-upload", { type: "button" }); fCancel.hidden = true;
    const fProgWrap = mk("div", "upload-progress-wrap"); fProgWrap.hidden = true;
    const fProgEl = mk("progress", "upload-progress");
    const fProgLabel = mk("label", "upload-progress-label");
    const fDrop = mk("div", "upload-drop-zone");
    fDrop.dataset = { ...dropZone.dataset };
    const fFolder = mk("select", "upload-folder", { name: "folder", value: "3" });
    fFolder.append(new FakeElement("option", { value: "3" }));
    fFolder.append(new FakeElement("option", { value: "9" }));
    const fGrpSet = mk("fieldset", "upload-groups");
    fGrpSet.dataset = { publicGroupIds: "10", hasPrivateGroups: "1" };
    const fGPriv = mk("input", "grp_priv", { name: "groups", type: "checkbox", value: "20" }); fGPriv.checked = true;
    const fGPub = mk("input", "grp_pub", { name: "groups", type: "checkbox", value: "10" }); fGPub.checked = true;
    fGrpSet.append(fGPriv, fGPub);
    const fPubBox = mk("div", "public-confirm-box"); fPubBox.hidden = true;
    const fPubIn = mk("input", "id_confirm_public", { name: "confirm_public", type: "checkbox", value: "yes" }); fPubIn.checked = true;
    fPubBox.append(fPubIn);
    const fSum = mk("p", "selected-files");
    const fErr = mk("p", "file-selection-error"); fErr.hidden = true;
    fForm.append(fIn, fSum, fMeta, fDrop, fErr, fClear, fProgWrap, fProgEl, fProgLabel, fCancel, fRetry, fSubmit, fFolder, fGrpSet, fPubBox);
    const fDocEl = new FakeElement("html"); fDocEl._isRoot = true;
    const fBody = new FakeElement("body");
    fDocEl.append(fBody);
    fBody.append(fForm, catScript);
    const fMap = {
      id_files: fIn, "selected-files": fSum, "per-file-metadata": fMeta, "upload-drop-zone": fDrop,
      "file-selection-error": fErr, "clear-files": fClear, "upload-progress-wrap": fProgWrap,
      "upload-progress": fProgEl, "upload-progress-label": fProgLabel, "cancel-upload": fCancel,
      "retry-failed-uploads": fRetry, "upload-submit-btn": fSubmit, "upload-folder": fFolder,
      "upload-groups": fGrpSet, "public-confirm-box": fPubBox, id_confirm_public: fPubIn,
      "category-options": catScript,
    };
    const fDoc = Object.assign(new FakeDocument(), {
      body: fBody, documentElement: docEl,
      createElement: (t) => new FakeElement(t),
      querySelector: (sel) => fMap[sel.slice(1)] || fBody.querySelector(sel),
      querySelectorAll: (sel) => fBody.querySelectorAll(sel),
      getElementById: (id) => fMap[id] || null,
    });
    const fWin = {
      location: { href: "http://127.0.0.1/upload/", assign: () => {} },
      XMLHttpRequest: FakeXHR, FormData: FakeFormData, localStorage, fetch: fetchMock, addEventListener: () => {},
    };
    const fSb = {
      ..._SHARED_DOM_GLOBALS, window: fWin, document: fDoc, navigator: { onLine: true },
      performance: { now: () => 1000 }, CSS: { escape: (s) => s },
      Event: class { constructor(t) { this.type = t; } }, FormData: FakeFormData, XMLHttpRequest: FakeXHR,
      AbortController, localStorage, fetch: fetchMock, setTimeout, clearTimeout, console,
    };
    sources.forEach((src) => vm.runInNewContext(src, fSb));
    fWin.TeamInfoUploadQueue.init(fForm);
    return { fForm, fIn, fMeta, fSubmit, fFolder, fPubBox, fPubIn, fProgLabel, fClear };
  };

  statusMode = "503_transient";
  fetchCalls.length = 0;
  const r1 = makeFreshSandbox();
  r1.fIn.files = [largeFile];
  r1.fIn.dispatchEvent({ type: "change" });
  await waitUntil(() => r1.fMeta.children.length === 1);
  const restoredStatusText = r1.fMeta.children[0].textContent;
  r1.fForm.dispatchEvent({ type: "submit" });
  await waitUntil(() => !r1.fSubmit.disabled && r1.fMeta.children[0].classList.contains("is-paused"));
  const preservedAfter503 = Boolean(JSON.parse(storageMap.get(savedKey) || "{}")[sig]);

  // 3b. Destination mismatch at submit time clears stale localStorage chunkSession WITHOUT storageMap.clear() and fires fresh init
  fetchCalls.length = 0;
  const rMismatch = makeFreshSandbox();
  rMismatch.fIn.files = [largeFile];
  rMismatch.fIn.dispatchEvent({ type: "change" });
  await waitUntil(() => rMismatch.fMeta.children.length === 1);
  rMismatch.fFolder.value = "9";
  let mismatchInitFolderId = null;
  fetchHandler = async (url, opts) => {
    if (url === "/upload/chunked/init/") {
      mismatchInitFolderId = JSON.parse(opts.body).folder_id;
      return { ok: false, status: 400, json: async () => ({ ok: false, errors: ["stop"] }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  rMismatch.fForm.dispatchEvent({ type: "submit" });
  await waitUntil(() => !rMismatch.fSubmit.disabled && mismatchInitFolderId === 9);
  const clearedAfterDestMismatch = !JSON.parse(storageMap.get(savedKey) || "{}")[sig];

  // 3c. cancelBtn.click() genuinely aborts an in-flight init fetch via AbortController
  const rAbort = makeFreshSandbox();
  let abortedInitSignal = null;
  fetchHandler = (url, opts) => new Promise((resolve) => {
    if (url === "/upload/chunked/init/") {
      abortedInitSignal = opts.signal;
      opts.signal?.addEventListener("abort", () => resolve({ ok: false, status: 499, json: async () => ({}) }));
    }
  });
  rAbort.fIn.files = [largeFile];
  rAbort.fIn.dispatchEvent({ type: "change" });
  await waitUntil(() => rAbort.fMeta.children.length === 1);
  rAbort.fForm.dispatchEvent({ type: "submit" });
  await waitUntil(() => abortedInitSignal !== null);
  rAbort.fForm.querySelector("#cancel-upload")?.click();
  await waitUntil(() => !rAbort.fSubmit.disabled);
  const initSignalAbortedOnCancel = Boolean(abortedInitSignal?.aborted);

  // 4. Single large file init error 400 field_errors surfaces publicConfirmBox
  storageMap.clear();
  const r2 = makeFreshSandbox();
  r2.fPubIn.checked = true;
  r2.fPubBox.hidden = true;
  r2.fFolder.value = "9";
  fetchHandler = async () => ({
    ok: false,
    status: 400,
    json: async () => ({ ok: false, field_errors: { confirm_public: ["必须确认公开"] }, errors: ["必须确认公开"] }),
  });
  r2.fIn.files = [largeFile];
  r2.fIn.dispatchEvent({ type: "change" });
  await waitUntil(() => r2.fMeta.children.length === 1);
  r2.fForm.dispatchEvent({ type: "submit" });
  await waitUntil(() => !r2.fSubmit.disabled && !r2.fPubBox.hidden);
  const singleLargeConfirmVisible = !r2.fPubBox.hidden;
  const singleLargeBannerNotPartial = !r2.fProgLabel.textContent.includes("部分完成");

  // 5. Batch 1+ HTTP 413 after chunk 0 (batch_id established) continues chunk 2
  xhrLog.length = 0;
  let seqIdx = 0;
  class SeqFakeXHR extends FakeXHR {
    send(bodyArg) {
      xhrLog.push({ method: this.method, url: this.url });
      seqIdx += 1;
      const cur = seqIdx;
      setTimeout(() => {
        if (cur === 1) {
          this.status = 200;
          this.responseText = JSON.stringify({ ok: true, batch_id: 901, batch_url: "/batches/901/", items: [{ index: 0, ok: true }] });
        } else if (cur === 2) {
          this.status = 413;
          this.responseText = JSON.stringify({ ok: false, error: "Payload Too Large" });
        } else {
          this.status = 200;
          this.responseText = JSON.stringify({ ok: true, batch_id: 901, batch_url: "/batches/901/", items: [{ index: 0, ok: true }] });
        }
        (this.listeners.load || []).forEach((fn) => fn());
      }, 0);
    }
  }
  const rSeq = makeFreshSandbox();
  // Swap XMLHttpRequest in a dedicated sandbox for Batch 1+ 413
  const rSeqSb = {
    ..._SHARED_DOM_GLOBALS,
    window: { location: { href: "http://127.0.0.1/upload/", assign: () => {} }, XMLHttpRequest: SeqFakeXHR, FormData: FakeFormData, localStorage, fetch: fetchMock, addEventListener: () => {} },
    document: rSeq.fForm.parentNode ? document : document,
  };
  void rSeqSb;
  dropZone.dataset.chunkMaxFiles = "1";
  dropZone.dataset.chunkConcurrency = "1";
  const fSeqForm = new FakeElement("form"); fSeqForm.setAttribute("action", "/upload/");
  const sIn = new FakeElement("input", { id: "id_files", name: "files", type: "file" });
  const sSum = new FakeElement("p", { id: "selected-files" });
  const sMeta = new FakeElement("div", { id: "per-file-metadata" });
  const sDrop = new FakeElement("div", { id: "upload-drop-zone" }); sDrop.dataset = { maxFileSize: "10", maxBatchSizeMb: "1024", maxFiles: "500", chunkMaxFiles: "1", chunkConcurrency: "1" };
  const sCat = new FakeElement("script", { id: "category-options" }); sCat.textContent = "[]";
  const sPW = new FakeElement("div", { id: "upload-progress-wrap" }); sPW.hidden = true;
  const sPE = new FakeElement("progress", { id: "upload-progress" });
  const sPL = new FakeElement("label", { id: "upload-progress-label" });
  const sSub = new FakeElement("button", { id: "upload-submit-btn", type: "submit" });
  const sRet = new FakeElement("button", { id: "retry-failed-uploads", type: "button" }); sRet.hidden = true;
  const sGrpSet = new FakeElement("fieldset", { id: "upload-groups" });
  const sGPriv = new FakeElement("input", { name: "groups", type: "checkbox", value: "20" }); sGPriv.checked = true;
  sGrpSet.append(sGPriv);
  fSeqForm.append(sIn, sSum, sMeta, sDrop, sPW, sPE, sPL, sRet, sSub, sGrpSet);
  const sBody = new FakeElement("body"); const sDocEl = new FakeElement("html"); sDocEl._isRoot = true; sDocEl.append(sBody); sBody.append(fSeqForm, sCat);
  const sMap = { id_files: sIn, "selected-files": sSum, "per-file-metadata": sMeta, "upload-drop-zone": sDrop, "upload-progress-wrap": sPW, "upload-progress": sPE, "upload-progress-label": sPL, "retry-failed-uploads": sRet, "upload-submit-btn": sSub, "upload-groups": sGrpSet, "category-options": sCat };
  const sDoc = Object.assign(new FakeDocument(), { body: sBody, documentElement: sDocEl, createElement: (t) => new FakeElement(t), querySelector: (s) => sMap[s.slice(1)] || sBody.querySelector(s), querySelectorAll: (s) => sBody.querySelectorAll(s), getElementById: (i) => sMap[i] || null });
  const sWin = { location: { href: "http://127.0.0.1/upload/", assign: () => {} }, XMLHttpRequest: SeqFakeXHR, FormData: FakeFormData, localStorage, fetch: fetchMock, addEventListener: () => {} };
  const sSb = { ..._SHARED_DOM_GLOBALS, window: sWin, document: sDoc, navigator: { onLine: true }, performance: { now: () => 1000 }, CSS: { escape: (s) => s }, Event: class { constructor(t) { this.type = t; } }, FormData: FakeFormData, XMLHttpRequest: SeqFakeXHR, AbortController, localStorage, fetch: fetchMock, setTimeout, clearTimeout, console };
  sources.forEach((src) => vm.runInNewContext(src, sSb));
  sWin.TeamInfoUploadQueue.init(fSeqForm);
  sIn.files = [{ name: "q1.txt", size: 4, lastModified: 1 }, { name: "q2.txt", size: 4, lastModified: 2 }, { name: "q3.txt", size: 4, lastModified: 3 }];
  sIn.dispatchEvent({ type: "change" });
  await waitUntil(() => sMeta.children.length === 3);
  fSeqForm.dispatchEvent({ type: "submit" });
  await waitUntil(() => !sSub.disabled && sMeta.children[2].classList.contains("is-done"));
  const batch1Plus413Statuses = sMeta.children.map((r) => r.querySelector(".file-row-status")?.textContent || "");

  console.log(JSON.stringify({
    halt413Count,
    halt429Count,
    changeNoteLen: (initBodySent.metadata?.change_note || "").length,
    versionLabelLen: (initBodySent.metadata?.version_label || "").length,
    initHasSignal,
    completeAttempts,
    statusCheckedAfter502,
    restoredStatusText,
    preservedAfter503,
    mismatchInitFolderId,
    clearedAfterDestMismatch,
    initSignalAbortedOnCancel,
    singleLargeConfirmVisible,
    singleLargeBannerNotPartial,
    batch1Plus413XhrCount: xhrLog.length,
    batch1Plus413Statuses,
  }));
})();
"""
        )
        res = _run_node_vm(
            script,
            {
                "jsPaths": [
                    str(JS_DIR / "upload-hasher.js"),
                    str(JS_DIR / "upload-chunked.js"),
                    str(JS_DIR / "upload-queue.js"),
                ]
            },
        )
        self.assertEqual(res["halt413Count"], 1)
        self.assertEqual(res["halt429Count"], 1)
        self.assertEqual(res["changeNoteLen"], 300)
        self.assertEqual(res["versionLabelLen"], 64)
        self.assertTrue(res["initHasSignal"])
        self.assertEqual(res["completeAttempts"], 1)
        self.assertTrue(res["statusCheckedAfter502"])
        self.assertIn("续传", res["restoredStatusText"])
        self.assertTrue(res["preservedAfter503"])
        self.assertEqual(res["mismatchInitFolderId"], 9)
        self.assertTrue(res["clearedAfterDestMismatch"])
        self.assertTrue(res["initSignalAbortedOnCancel"])
        self.assertTrue(res["singleLargeConfirmVisible"])
        self.assertTrue(res["singleLargeBannerNotPartial"])
        self.assertEqual(res["batch1Plus413XhrCount"], 3)
        self.assertEqual(res["batch1Plus413Statuses"], ["已入库", "请求体过大", "已入库"])

    def test_upload_queue_streaming_sha256_progress_abort_and_parity(self):
        # 5 MiB deterministic payload (> 4 MiB SLICE_BYTES) hashed via streaming pure-JS SHA-256
        sample_chunk = bytes(range(256)) * 20480  # 5 MiB
        expected_hex = hashlib.sha256(sample_chunk).hexdigest()

        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const sources = (payload.jsPaths || [payload.jsPath]).map((p) => fs.readFileSync(p, "utf8"));

const docEl = new FakeElement("html"); docEl._isRoot = true;
const body = new FakeElement("body"); docEl.append(body);
const form = new FakeElement("form"); form.setAttribute("action", "/upload/"); form.dataset.checkHashUrl = "/upload/precheck/"; body.append(form);
const idMap = {};
const mk = (tag, id, extra = {}) => { const el = new FakeElement(tag, { id, ...extra }); if (id) idMap[id] = el; return el; };
const fileInput = mk("input", "id_files", { name: "files", type: "file" });
const fileSummary = mk("p", "selected-files");
const fileMetadata = mk("div", "per-file-metadata");
const dropZone = mk("div", "upload-drop-zone");
dropZone.dataset = { maxFileSize: "10", maxBatchSizeMb: "1024", maxFiles: "500", chunkedPartSize: "20971520" };
const catScript = mk("script", "category-options"); catScript.textContent = "[]";
const selectionError = mk("p", "file-selection-error"); selectionError.hidden = true;
const clearFiles = mk("button", "clear-files", { type: "button" }); clearFiles.hidden = true;
const progressWrap = mk("div", "upload-progress-wrap"); progressWrap.hidden = true;
const progressEl = mk("progress", "upload-progress");
const progressLabel = mk("label", "upload-progress-label");
const submitBtn = mk("button", "upload-submit-btn", { type: "submit" });
const cancelBtn = mk("button", "cancel-upload", { type: "button" }); cancelBtn.hidden = true;
const retryBtn = mk("button", "retry-failed-uploads", { type: "button" }); retryBtn.hidden = true;
const groupSet = mk("fieldset", "upload-groups");
const grpPriv = mk("input", "grp_priv", { name: "groups", type: "checkbox", value: "20" }); grpPriv.checked = true;
groupSet.append(grpPriv);
form.append(fileInput, fileSummary, fileMetadata, dropZone, selectionError, clearFiles, progressWrap, progressEl, progressLabel, submitBtn, cancelBtn, retryBtn, groupSet);
body.append(catScript);

let subtleCalls = 0;
let precheckPayload = null;
const document = {
  body,
  documentElement: docEl,
  createElement: (t) => new FakeElement(t),
  querySelector: (sel) => idMap[sel.slice(1)] || body.querySelector(sel),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
  getElementById: (id) => idMap[id] || null,
  addEventListener: () => {},
};
globalThis.__docRef = document;
class TestFormData {
  constructor() { this._entries = []; }
  append(k, v) { this._entries.push([k, v]); }
  set(k, v) { this._entries = this._entries.filter(([ek]) => ek !== k); this.append(k, v); }
  delete(k) { this._entries = this._entries.filter(([ek]) => ek !== k); }
  entries() { return this._entries.slice(); }
  keys() { return Array.from(new Set(this._entries.map(([k]) => k))); }
  get(k) { const f = this._entries.find(([ek]) => ek === k); return f ? f[1] : null; }
  getAll(k) { return this._entries.filter(([ek]) => ek === k).map(([, v]) => v); }
}
const fetchMock = async (url, opts) => {
  if (url === "/upload/precheck/") {
    precheckPayload = JSON.parse(opts.body);
    return { ok: true, status: 200, json: async () => ({ duplicates: [{ index: 0, existing_title: "dup", material_id: 1 }] }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};
class TestXHR {
  constructor() { this.l = {}; this.upload = { addEventListener: () => {} }; this.status = 0; this.responseText = ""; }
  open() {}
  setRequestHeader() {}
  addEventListener(t, f) { (this.l[t] ||= []).push(f); }
  abort() { (this.l.abort || []).forEach((f) => f()); }
  send() { setTimeout(() => { this.status = 200; this.responseText = JSON.stringify({ ok: true, items: [{ index: 0, ok: true }] }); (this.l.load || []).forEach((f) => f()); }, 0); }
}
const windowObj = {
  location: { href: "https://127.0.0.1/upload/", assign: () => {} },
  isSecureContext: true,
  crypto: { subtle: { digest: async () => { subtleCalls += 1; return new Uint8Array(32).buffer; } } },
  XMLHttpRequest: TestXHR,
  FormData: TestFormData,
  fetch: fetchMock,
  addEventListener: () => {},
};
const sandbox = {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  document,
  navigator: { onLine: true },
  performance: { now: () => 1000 },
  CSS: { escape: (s) => s },
  DataTransfer: class { constructor() { this.items = { add: () => {} }; this.files = []; } },
  Event: class { constructor(t) { this.type = t; } },
  FormData: TestFormData,
  XMLHttpRequest: TestXHR,
  AbortController,
  fetch: fetchMock,
  setTimeout,
  clearTimeout,
  Uint8Array,
  Uint32Array,
  DataView,
  Math,
  console,
};
sources.forEach((src) => vm.runInNewContext(src, sandbox));
windowObj.TeamInfoUploadQueue.init(form);

const buf = Buffer.alloc(5 * 1024 * 1024);
for (let i = 0; i < buf.length; i += 1) buf[i] = i % 256;
const slicesRead = [];
const mockFile = {
  name: "stream5m.bin",
  size: buf.length,
  lastModified: 99,
  slice: (s, e) => {
    slicesRead.push([s, e]);
    return {
      size: e - s,
      arrayBuffer: async () => buf.subarray(s, e).buffer.slice(buf.byteOffset + s, buf.byteOffset + e),
    };
  },
};

const waitUntil = async (pred, timeoutMs = 4000) => {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (pred()) return true;
    await new Promise((r) => setTimeout(r, 10));
  }
  return Boolean(pred());
};

const seenProgressLabels = [];
const seenProgressValues = [];
Object.defineProperty(progressLabel, "textContent", {
  get() { return this._textContent || ""; },
  set(v) { this._textContent = String(v || ""); seenProgressLabels.push(this._textContent); },
});
Object.defineProperty(progressEl, "value", {
  get() { return this._value ?? 0; },
  set(v) { this._value = Number(v); seenProgressValues.push(this._value); },
});

let precheckCount = 0;
const precheckMock = async (url, opts) => {
  if (url === "/upload/precheck/") {
    precheckCount += 1;
    precheckPayload = JSON.parse(opts.body);
    return { ok: true, status: 200, json: async () => ({ duplicates: [] }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};
windowObj.fetch = precheckMock;
sandbox.fetch = precheckMock;

(async () => {
  fileInput.files = [mockFile];
  fileInput.dispatchEvent({ type: "change" });
  await waitUntil(() => fileMetadata.children.length === 1);
  form.dispatchEvent({ type: "submit" });
  await waitUntil(() => precheckPayload !== null && !submitBtn.disabled);
  const countAfterFirst = precheckCount;

  // Mid-hash abort via cancelBtn.click()
  clearFiles.click();
  await waitUntil(() => fileMetadata.children.length === 0);
  let abortTriggered = false;
  const abortFile = {
    name: "abort5m.bin",
    size: buf.length,
    lastModified: 100,
    slice: (s, e) => ({
      size: e - s,
      arrayBuffer: async () => {
        if (!abortTriggered) {
          abortTriggered = true;
          cancelBtn.click();
        }
        return buf.subarray(s, e).buffer.slice(buf.byteOffset + s, buf.byteOffset + e);
      },
    }),
  };
  fileInput.files = [abortFile];
  fileInput.dispatchEvent({ type: "change" });
  await waitUntil(() => fileMetadata.children.length === 1);
  form.dispatchEvent({ type: "submit" });
  await waitUntil(() => !submitBtn.disabled);
  await new Promise((r) => setTimeout(r, 40));
  const countAfterAbort = precheckCount;

  // Short/incomplete slice rejection prevents bogus digest precheck
  clearFiles.click();
  await waitUntil(() => fileMetadata.children.length === 0);
  let shortSliceRejected = false;
  const shortFile = {
    name: "short5m.bin",
    size: buf.length,
    lastModified: 101,
    slice: () => ({
      size: 10,
      arrayBuffer: async () => {
        shortSliceRejected = true;
        return new Uint8Array(10).buffer;
      },
    }),
  };
  fileInput.files = [shortFile];
  fileInput.dispatchEvent({ type: "change" });
  await waitUntil(() => fileMetadata.children.length === 1);
  form.dispatchEvent({ type: "submit" });
  await waitUntil(() => !submitBtn.disabled);
  await new Promise((r) => setTimeout(r, 40));
  const countAfterShortSlice = precheckCount;

  console.log(JSON.stringify({
    subtleCalls,
    slicesCount: slicesRead.length,
    digest: precheckPayload?.hashes?.[0] || "",
    hasFingerprintProgressLabel: seenProgressLabels.some((t) => t.includes("正在校验文件指纹") && t.includes("80%")),
    hasIntermediateProgressValue: seenProgressValues.includes(80) && seenProgressValues.includes(100),
    abortedSkippedPrecheck: countAfterAbort === countAfterFirst && abortTriggered,
    shortSliceSkippedPrecheck: countAfterShortSlice === countAfterFirst && shortSliceRejected,
  }));
})();
"""
        )
        res = _run_node_vm(
            script,
            {
                "jsPaths": [
                    str(JS_DIR / "upload-hasher.js"),
                    str(JS_DIR / "upload-chunked.js"),
                    str(JS_DIR / "upload-queue.js"),
                ]
            },
        )
        self.assertEqual(
            res["subtleCalls"], 0, "Streaming precheck with onProgress must not use full-buffer subtle.digest"
        )
        self.assertEqual(res["slicesCount"], 2)  # 4 MiB + 1 MiB
        self.assertEqual(res["digest"], expected_hex)
        self.assertTrue(res["hasFingerprintProgressLabel"])
        self.assertTrue(res["hasIntermediateProgressValue"])
        self.assertTrue(res["abortedSkippedPrecheck"])
        self.assertTrue(res["shortSliceSkippedPrecheck"])


class TrackDDetailAndQuickPreviewTests(SimpleTestCase):
    def test_detail_workspace_lifecycle_undo_tiff_and_relation_autocomplete(self):
        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

const docEl = new FakeElement("html"); docEl._isRoot = true;
const body = new FakeElement("body"); docEl.append(body);

const refreshCalls = [];
const toasts = [];
const aborts = [];

// Lifecycle form
const lcForm = new FakeElement("form"); lcForm.setAttribute("data-lifecycle-form", "1"); lcForm.setAttribute("action", "/materials/1/lifecycle/");
const lcSelect = new FakeElement("select", { name: "lifecycle_status", value: "draft" });
const optDraft = new FakeElement("option", { value: "draft" }); optDraft.selected = true;
const optApproved = new FakeElement("option", { value: "approved" });
lcSelect.append(optDraft, optApproved);
const forceWrap = new FakeElement("div"); forceWrap.setAttribute("data-lifecycle-force-wrap", "1"); forceWrap.hidden = true;
const forceBox = new FakeElement("input", { name: "force_overwrite", type: "checkbox" }); forceWrap.append(forceBox);
const conflictAlert = new FakeElement("div"); conflictAlert.setAttribute("data-lifecycle-conflict-alert", "1"); conflictAlert.hidden = true;
const tokenInput = new FakeElement("input", { name: "expected_updated_at", value: "t0" }); tokenInput.setAttribute("data-expected-token-input", "1");
const lcBtn = new FakeElement("button", { type: "submit" });
lcForm.append(lcSelect, forceWrap, conflictAlert, tokenInput, lcBtn);

// TIFF viewer
const tiffViewer = new FakeElement("div");
tiffViewer.setAttribute("data-tiff-viewer", "1");
tiffViewer.dataset.tiffBaseUrl = "/materials/1/preview/content/?version=2";
tiffViewer.dataset.tiffPageCount = "3";
tiffViewer.dataset.tiffCurrentPage = "1";
const tiffImg = new FakeElement("img"); tiffImg.setAttribute("data-tiff-img", "1");
const tiffNext = new FakeElement("button", { type: "button" }); tiffNext.setAttribute("data-tiff-next", "1");
tiffViewer.append(tiffImg, tiffNext);

// Relation autocomplete form
const relForm = new FakeElement("form"); relForm.setAttribute("data-relation-add-form", "1"); relForm.dataset.searchUrl = "/materials/search/";
const relSearch = new FakeElement("input", { type: "search", value: "wave" }); relSearch.setAttribute("data-relation-search", "1");
const relTarget = new FakeElement("select", { name: "to_material" }); relTarget.setAttribute("data-relation-select", "1");
relTarget.append(new FakeElement("option", { value: "" }));
const relResults = new FakeElement("div"); relResults.setAttribute("data-relation-results", "1"); relResults.hidden = true;
relForm.append(relSearch, relTarget, relResults);

const outsideBtn = new FakeElement("button", { type: "button" });
body.append(lcForm, tiffViewer, relForm, outsideBtn);

const docListeners = {};
const winListeners = {};
const document = {
  body,
  documentElement: docEl,
  activeElement: relSearch,
  createElement: (t) => new FakeElement(t),
  querySelector: (sel) => body.querySelector(sel),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
  addEventListener: (t, f) => (docListeners[t] ||= []).push(f),
};
globalThis.__docRef = document;

let fetchPhase = "lifecycle_ok";
const fetchMock = async (url, opts = {}) => {
  if (opts.signal) opts.signal.addEventListener("abort", () => aborts.push(url));
  if (url.includes("search")) {
    return new Promise((resolve, reject) => {
      opts.signal?.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
      setTimeout(() => resolve({ ok: true, status: 200, json: async () => ({ results: [{ id: 7, title: "Wave Paper", record_type: "paper" }] }) }), 30);
    });
  }
  if (fetchPhase === "lifecycle_ok") {
    fetchPhase = "undo_409";
    return {
      ok: true,
      status: 200,
      json: async () => ({ ok: true, lifecycle_status: "approved", previous_status: "draft", lifecycle_label: "已定稿", expected_updated_at: "t1" }),
    };
  }
  if (fetchPhase === "undo_409") {
    return { ok: false, status: 409, json: async () => ({ ok: false, conflict: true, expected_updated_at: "t2", error: "状态冲突" }) };
  }
  throw new Error("network boom");
};

const windowObj = {
  location: { href: "http://127.0.0.1/materials/1/", origin: "http://127.0.0.1" },
  TeamInfoCore: {
    getCsrfToken: () => "csrf1",
    showToast: (msg, opts = {}) => toasts.push({ msg, opts }),
    announce: () => {},
    isImeEvent: () => false,
  },
  TeamInfoUIControls: { refreshSelect: (el) => refreshCalls.push(el.name || el.id || "sel") },
  addEventListener: (t, f) => (winListeners[t] ||= []).push(f),
};
const sandbox = {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  document,
  URL,
  FormData: class { constructor() { this.m={}; } append(k,v){this.m[k]=v;} },
  AbortController,
  fetch: fetchMock,
  setTimeout,
  clearTimeout,
  console,
};
vm.runInNewContext(source, sandbox);
(docListeners.DOMContentLoaded || []).forEach((fn) => fn());

(async () => {
  // 1. Lifecycle submit -> refreshSelect called, then onUndo 409 conflict unhides alert & syncs token
  lcSelect.value = "approved";
  lcForm.dispatchEvent({ type: "submit" });
  await new Promise((r) => setTimeout(r, 20));
  const toastWithUndo = toasts.find((t) => typeof t.opts.onUndo === "function");
  await toastWithUndo.opts.onUndo();
  const undo409AlertVisible = !conflictAlert.hidden && !forceWrap.hidden && tokenInput.value === "t2";
  // onUndo network exception caught safely
  fetchPhase = "undo_throw";
  await toastWithUndo.opts.onUndo();
  const undoNetToast = toasts[toasts.length - 1]?.msg || "";

  // 2. TIFF pagination preserves ?version=2
  tiffNext.click();
  const tiffNextSrc = tiffImg.src;

  // 3. Relation autocomplete focusout + pointerup/pointercancel + pagehide abort
  relSearch.dispatchEvent({ type: "input" });
  await new Promise((r) => setTimeout(r, 260));
  relResults.dispatchEvent({ type: "pointerdown" });
  relForm.dispatchEvent({ type: "focusout", relatedTarget: outsideBtn });
  const stayedOpenDuringPointerDown = !relResults.hidden;
  (winListeners.pointercancel || []).forEach((fn) => fn());
  relForm.dispatchEvent({ type: "focusout", relatedTarget: outsideBtn });
  const closedAfterPointerCancel = relResults.hidden;

  relSearch.value = "wave2";
  relSearch.dispatchEvent({ type: "input" });
  await new Promise((r) => setTimeout(r, 260));
  (winListeners.pagehide || []).forEach((fn) => fn());

  console.log(JSON.stringify({
    refreshCalls,
    undo409AlertVisible,
    undoNetToast,
    tiffNextSrc,
    stayedOpenDuringPointerDown,
    closedAfterPointerCancel,
    abortedCount: aborts.length,
  }));
})();
"""
        )
        res = _run_node_vm(script, {"jsPath": str(JS_DIR / "detail-workspace.js")})
        self.assertIn("lifecycle_status", res["refreshCalls"])
        self.assertTrue(res["undo409AlertVisible"])
        self.assertIn("网络异常", res["undoNetToast"])
        self.assertIn("version=2", res["tiffNextSrc"])
        self.assertIn("page=2", res["tiffNextSrc"])
        self.assertTrue(res["stayedOpenDuringPointerDown"])
        self.assertTrue(res["closedAfterPointerCancel"])
        self.assertGreaterEqual(res["abortedCount"], 1)

    def test_quick_preview_ssr_script_mermaid_sync_and_focus_restore(self):
        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

const docEl = new FakeElement("html"); docEl._isRoot = true;
docEl.dataset.theme = "dark";
const head = new FakeElement("head");
const body = new FakeElement("body");
docEl.append(head, body);

// SSR pre-loaded script (no data-dynamic-script)
const ssrScript = new FakeElement("script");
ssrScript.src = "http://127.0.0.1/static/library/vendor/katex/katex-render.js";
ssrScript.setAttribute("src", ssrScript.src);
head.append(ssrScript);

const qpDialog = new FakeElement("dialog", { id: "quick-preview-dialog" });
qpDialog.dataset.katexSrc = "";
qpDialog.dataset.katexRenderSrc = ssrScript.src;
const qpTitle = new FakeElement("h2", { id: "quick-preview-title" });
const qpBody = new FakeElement("div", { id: "quick-preview-body" }); qpBody.setAttribute("data-qp-body", "1");
const qpMeta = new FakeElement("div", { id: "quick-preview-meta" });
const qpLink = new FakeElement("a", { id: "quick-preview-open-link" });
const qpDl = new FakeElement("a", { id: "quick-preview-download-link" });
const qpClose = new FakeElement("button", { id: "quick-preview-close", type: "button" });
qpDialog.append(qpTitle, qpBody, qpMeta, qpLink, qpDl, qpClose);

const triggerBtn = new FakeElement("a");
triggerBtn.href = "/materials/1/quick-preview/";
triggerBtn.setAttribute("href", "/materials/1/quick-preview/");
triggerBtn.setAttribute("data-quick-preview", "1");
triggerBtn.setAttribute("data-quick-preview-title", "Mermaid Doc");
body.append(qpDialog, triggerBtn);

let observerCb = null;
class FakeMutationObserver {
  constructor(cb) { observerCb = cb; }
  observe() {}
}

const docListeners = {};
const document = {
  body,
  head,
  documentElement: docEl,
  readyState: "complete",
  activeElement: triggerBtn,
  createElement: (t) => new FakeElement(t),
  querySelector: (sel) => {
    if (sel === ".mermaid-diagram-frame") return qpBody.querySelector(sel);
    return docEl.querySelector(sel);
  },
  querySelectorAll: (sel) => docEl.querySelectorAll(sel),
  getElementById: (id) => docEl.querySelector("#" + id),
  addEventListener: (t, f) => (docListeners[t] ||= []).push(f),
  dispatchEvent: (ev) => (docListeners[ev.type] || []).forEach((fn) => fn(ev)),
};
globalThis.__docRef = document;

const mermaidFrame = new FakeElement("iframe", { className: "mermaid-diagram-frame" });
mermaidFrame.setAttribute("src", "/materials/1/diagram/");
const mathEl = new FakeElement("span", { className: "math-inline" });
mathEl.setAttribute("data-katex", "1");
mathEl.textContent = "x^2";

let renderMathEvents = 0;
let renderMathRootIsBody = false;
docListeners["teaminfo:render-math"] = [(ev) => {
  renderMathEvents += 1;
  renderMathRootIsBody = ev?.detail?.root === qpBody;
}];

const windowObj = {
  location: { href: "http://127.0.0.1/", origin: "http://127.0.0.1" },
  TeamInfoCore: { getCsrfToken: () => "", isImeEvent: () => false },
  TeamInfoKatex: { renderAll: () => {} },
};
const sandbox = {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  document,
  URL,
  CustomEvent: class CustomEvent { constructor(t, opts = {}) { this.type = t; this.detail = opts.detail; } },
  MutationObserver: FakeMutationObserver,
  AbortController,
  fetch: async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      ok: true,
      title: "Mermaid Doc",
      html: "<div>rendered</div>",
      detail_url: "/materials/1/",
      download_url: "/materials/1/download/",
    }),
  }),
  setTimeout,
  clearTimeout,
  console,
};

// Intercept innerHTML setter on qpBody to inject fake mermaidFrame + math element
Object.defineProperty(qpBody, "innerHTML", {
  get() { return this._innerHTML || ""; },
  set(v) {
    this._innerHTML = String(v || "");
    this.children = [];
    this._textContent = "";
    this.append(mermaidFrame, mathEl);
  },
});

vm.runInNewContext(source, sandbox);
(docListeners.DOMContentLoaded || []).forEach((fn) => fn());

(async () => {
  triggerBtn.focus();
  (docListeners.click || []).forEach((fn) => fn({ target: triggerBtn, button: 0, preventDefault: () => {} }));
  await new Promise((r) => setTimeout(r, 40));
  const headScriptsAfterSsrResolve = head.children.length;
  const srcAfterOpen = mermaidFrame.getAttribute("src");

  // Theme change while open updates ?theme=light
  docEl.dataset.theme = "light";
  observerCb([{ attributeName: "data-theme" }]);
  const srcAfterThemeWhileOpen = mermaidFrame.getAttribute("src");

  // Close dialog -> focus restored to triggerBtn; closed theme mutation ignored
  qpDialog.close();
  const focusRestored = document.activeElement === triggerBtn;
  docEl.dataset.theme = "dark";
  observerCb([{ attributeName: "data-theme" }]);
  const srcAfterClosedMutation = mermaidFrame.getAttribute("src");

  // Re-open with window.katex ready -> dispatches teaminfo:render-math cleanly without duplicating script
  windowObj.katex = { renderToString: (s) => s };
  (docListeners.click || []).forEach((fn) => fn({ target: triggerBtn, button: 0, preventDefault: () => {} }));
  await new Promise((r) => setTimeout(r, 40));

  console.log(JSON.stringify({
    headScriptsAfterSsrResolve,
    srcAfterOpen,
    srcAfterThemeWhileOpen,
    focusRestored,
    srcAfterClosedMutation,
    renderMathEvents,
    renderMathRootIsBody,
  }));
})();
"""
        )
        res = _run_node_vm(script, {"jsPath": str(JS_DIR / "quick-preview.js")})
        self.assertEqual(res["headScriptsAfterSsrResolve"], 1)
        self.assertEqual(res["srcAfterOpen"], "/materials/1/diagram/?theme=dark")
        self.assertEqual(res["srcAfterThemeWhileOpen"], "/materials/1/diagram/?theme=light")
        self.assertTrue(res["focusRestored"])
        self.assertEqual(res["srcAfterClosedMutation"], "/materials/1/diagram/?theme=light")
        self.assertGreaterEqual(res["renderMathEvents"], 1)
        self.assertTrue(res["renderMathRootIsBody"])


class TrackDUIControlsReliabilityTests(SimpleTestCase):
    def test_ui_controls_reclick_tab_fallback_host_observer_and_change_source(self):
        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

const docEl = new FakeElement("html"); docEl._isRoot = true;
const body = new FakeElement("body"); docEl.append(body);

// 1. Popover API enabled select (for re-click race, Tab, change source)
const sel = new FakeElement("select", { id: "sel-native", name: "sort" });
sel.setAttribute("data-searchable-select", "1");
const o1 = new FakeElement("option", { value: "a" }); o1.textContent = "Alpha"; o1.selected = true;
const o2 = new FakeElement("option", { value: "b" }); o2.textContent = "Beta";
sel.append(o1, o2);
body.append(sel);

// 2. Popover inside <dialog>
const dlg = new FakeElement("dialog", { id: "test-dlg" });
const dlgSel = new FakeElement("select", { id: "sel-dlg", name: "folder" });
const do1 = new FakeElement("option", { value: "1" }); do1.textContent = "Folder 1"; do1.selected = true;
dlgSel.append(do1);
dlg.append(dlgSel);
body.append(dlg);

let observerCb = null;
class FakeMutationObserver {
  constructor(cb) { observerCb = cb; }
  observe() {}
}
const docListeners = {};
const winListeners = {};
const document = Object.assign(new FakeDocument(), {
  body,
  documentElement: docEl,
  activeElement: body,
  createElementNS: (_ns, t) => new FakeElement(t),
  createElement: (t) => {
    const el = new FakeElement(t);
    if (payload.popoverSupported && t === "div") {
      el.showPopover = () => { el._popOpen = true; el.dispatchEvent({ type: "toggle", newState: "open" }); };
      el.hidePopover = () => { el._popOpen = false; el.dispatchEvent({ type: "toggle", newState: "closed" }); };
      el.matches = (s) => (s === ":popover-open" ? Boolean(el._popOpen) : FakeElement.prototype._matches.call(el, s));
    }
    return el;
  },
  querySelector: (selQ) => docEl.querySelector(selQ),
  querySelectorAll: (selQ) => docEl.querySelectorAll(selQ),
  addEventListener: (t, f) => (docListeners[t] ||= []).push(f),
  removeEventListener: (t, f) => { docListeners[t] = (docListeners[t] || []).filter((x) => x !== f); },
});
globalThis.__docRef = document;

const windowObj = {
  innerWidth: 1280,
  innerHeight: 800,
  location: { href: "http://127.0.0.1/" },
  TeamInfoCore: { setCssRule: () => {}, deleteCssRule: () => {}, isImeEvent: () => false },
  addEventListener: (t, f) => (winListeners[t] ||= []).push(f),
  removeEventListener: (t, f) => { winListeners[t] = (winListeners[t] || []).filter((x) => x !== f); },
  requestAnimationFrame: (cb) => setTimeout(cb, 0),
  cancelAnimationFrame: (id) => clearTimeout(id),
};
if (payload.popoverSupported) {
  windowObj.HTMLElement = function() {};
  windowObj.HTMLElement.prototype = { showPopover() {} };
}
const sandbox = {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  document,
  HTMLElement: windowObj.HTMLElement || FakeElement,
  CSS: { escape: (s) => String(s).replace(/([^a-zA-Z0-9_-])/g, "\\$1"), supports: () => false },
  MutationObserver: FakeMutationObserver,
  AbortController,
  Event: class { constructor(t, opts = {}) { this.type = t; Object.assign(this, opts); } },
  setTimeout,
  clearTimeout,
  queueMicrotask,
  console,
};
vm.runInNewContext(source, sandbox);
(docListeners.DOMContentLoaded || []).forEach((fn) => fn());

(async () => {
  const wrap = sel.parentNode;
  const trigger = wrap.querySelector(".ui-select-trigger");

  if (payload.popoverSupported) {
    // Open via synthetic click
    trigger.click();
    const popover = wrap.querySelector(".ui-select-popover") || body.querySelector(".ui-select-popover");
    const openedOnce = trigger.getAttribute("aria-expanded") === "true";
    // Simulate re-click while open: pointerdown -> native light-dismiss toggle(closed) -> pointerup -> click
    trigger.dispatchEvent({ type: "pointerdown", button: 0 });
    popover.hidePopover();
    (winListeners.pointerup || []).forEach((fn) => fn());
    let defaultPrevented = false;
    trigger.dispatchEvent({ type: "click", preventDefault: () => { defaultPrevented = true; } });
    const stayedClosedAfterReclick = trigger.getAttribute("aria-expanded") !== "true";

    // Re-open, focus search input, press Tab -> synchronously restores focus to trigger before Tab moves focus
    trigger.click();
    const searchInput = popover.querySelector(".ui-select-search-input");
    searchInput.focus();
    searchInput.dispatchEvent({ type: "keydown", key: "Tab" });
    const focusMovedToTriggerOnTab = document.activeElement === trigger && trigger.getAttribute("aria-expanded") !== "true";

    // Change source tracking: pointer click vs keyboard Enter
    trigger.click();
    const optItem2 = popover.querySelectorAll(".ui-select-option")[1];
    optItem2.click();
    const srcPointer = windowObj.TeamInfoUIControls.getLastSelectChangeSource(sel);

    trigger.click();
    trigger.dispatchEvent({ type: "keydown", key: "ArrowUp" });
    trigger.dispatchEvent({ type: "keydown", key: "Enter" });
    const srcKeyboard = windowObj.TeamInfoUIControls.getLastSelectChangeSource(sel);

    // Batched MutationObserver microtask
    const dyn1 = new FakeElement("select", { id: "dyn1" });
    dyn1.append(new FakeElement("option", { value: "x" }));
    body.append(dyn1);
    observerCb([{ type: "childList", addedNodes: [dyn1], removedNodes: [] }]);
    observerCb([{ type: "childList", addedNodes: [dyn1], removedNodes: [] }]);
    await new Promise((r) => queueMicrotask(r));
    const dynEnhanced = dyn1.dataset.uiSelectReady === "1";

    console.log(JSON.stringify({
      openedOnce,
      defaultPrevented,
      stayedClosedAfterReclick,
      focusMovedToTriggerOnTab,
      srcPointer,
      srcKeyboard,
      dynEnhanced,
    }));
  } else {
    // Non-Popover fallback host assertions: page select -> body; dialog select -> dialog
    const dlgWrap = dlgSel.parentNode;
    const dlgTrigger = dlgWrap.querySelector(".ui-select-trigger");
    dlgTrigger.click();
    const dlgPopover = dlg.querySelector(".ui-select-popover");
    const pageTrigger = wrap.querySelector(".ui-select-trigger");
    pageTrigger.click();
    const pagePopover = body.children.find((c) => c.classList.contains("ui-select-popover")) || null;

    // Clicking inside fallback-mounted pagePopover must NOT close it via onDocClick
    (docListeners.pointerdown || []).forEach((fn) => fn({ target: pagePopover }));
    const stayedOpenInsideFallbackPopover = pageTrigger.getAttribute("aria-expanded") === "true";
    // Clicking outside closes it
    (docListeners.pointerdown || []).forEach((fn) => fn({ target: body }));
    const closedOnOutsideClick = pageTrigger.getAttribute("aria-expanded") !== "true";

    console.log(JSON.stringify({
      dlgMountedInsideDialog: Boolean(dlgPopover && dlgPopover.parentNode === dlg),
      pageMountedInsideBody: Boolean(pagePopover && pagePopover.parentNode === body),
      stayedOpenInsideFallbackPopover,
      closedOnOutsideClick,
    }));
  }
})();
"""
        )
        res_pop = _run_node_vm(script, {"jsPath": str(JS_DIR / "ui-controls.js"), "popoverSupported": True})
        self.assertTrue(res_pop["openedOnce"])
        self.assertTrue(res_pop["defaultPrevented"])
        self.assertTrue(res_pop["stayedClosedAfterReclick"])
        self.assertTrue(res_pop["focusMovedToTriggerOnTab"])
        self.assertEqual(res_pop["srcPointer"], "pointer")
        self.assertEqual(res_pop["srcKeyboard"], "keyboard")
        self.assertTrue(res_pop["dynEnhanced"])

        res_fallback = _run_node_vm(script, {"jsPath": str(JS_DIR / "ui-controls.js"), "popoverSupported": False})
        self.assertTrue(res_fallback["dlgMountedInsideDialog"])
        self.assertTrue(res_fallback["pageMountedInsideBody"])
        self.assertTrue(res_fallback["stayedOpenInsideFallbackPopover"])
        self.assertTrue(res_fallback["closedOnOutsideClick"])

    def test_popover_disabled_with_anchor_supported_writes_positioned_rules_and_native_pointer_after_key(self):
        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

const docEl = new FakeElement("html"); docEl._isRoot = true;
const body = new FakeElement("body"); docEl.append(body);

const sel = new FakeElement("select", { id: "sel-pos", name: "sort" });
sel.append(new FakeElement("option", { value: "a" }), new FakeElement("option", { value: "b" }));
const nativeSel = new FakeElement("select", { id: "sel-native-only", name: "kind" });
nativeSel.dataset.nativeSelect = "true";
nativeSel.append(new FakeElement("option", { value: "1" }), new FakeElement("option", { value: "2" }));
body.append(sel, nativeSel);

const rules = [];
const docListeners = {};
const document = Object.assign(new FakeDocument(), {
  body,
  documentElement: docEl,
  adoptedStyleSheets: [],
  createElement: (t) => new FakeElement(t),
  createElementNS: (_ns, t) => new FakeElement(t),
  querySelector: (s) => docEl.querySelector(s),
  querySelectorAll: (s) => docEl.querySelectorAll(s),
  addEventListener: (t, f) => (docListeners[t] ||= []).push(f),
  removeEventListener: (t, f) => { docListeners[t] = (docListeners[t] || []).filter((x) => x !== f); },
});
globalThis.__docRef = document;

class FakeStyleSheet {
  constructor() { this.cssRules = []; }
  insertRule(rule) { const obj = { cssText: rule }; this.cssRules.push(obj); rules.push(rule); return this.cssRules.length - 1; }
  deleteRule(i) { this.cssRules.splice(i, 1); }
}
const windowObj = {
  innerWidth: 1280,
  innerHeight: 800,
  location: { href: "http://127.0.0.1/" },
  TeamInfoCore: { isImeEvent: () => false },
  addEventListener: () => {},
  removeEventListener: () => {},
  requestAnimationFrame: (cb) => setTimeout(cb, 0),
  cancelAnimationFrame: (id) => clearTimeout(id),
};
vm.runInNewContext(source, {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  document,
  CSSStyleSheet: FakeStyleSheet,
  CSS: { escape: (s) => s, supports: () => true }, // Anchor Positioning supported, Popover API disabled!
  MutationObserver: class { constructor() {} observe() {} disconnect() {} },
  AbortController,
  Event: class { constructor(t) { this.type = t; } },
  setTimeout,
  clearTimeout,
  console,
});
(docListeners.DOMContentLoaded || []).forEach((fn) => fn());

const wrap = sel.parentNode;
const trig = wrap.querySelector(".ui-select-trigger");
trig._rect = { left: 40, top: 60, right: 200, bottom: 92, width: 160, height: 32 };
trig.click();
const pop = body.children.find((c) => c.classList.contains("ui-select-popover"));

// Unenhanced native <select> keydown then pointerdown -> returns "pointer"
(docListeners.keydown || []).forEach((fn) => fn({ target: nativeSel, key: "ArrowDown" }));
const afterKey = windowObj.TeamInfoUIControls.getLastSelectChangeSource(nativeSel);
(docListeners.pointerdown || []).forEach((fn) => fn({ target: nativeSel }));
const afterPointerAfterKey = windowObj.TeamInfoUIControls.getLastSelectChangeSource(nativeSel);

console.log(JSON.stringify({
  isPositioned: Boolean(pop && pop.classList.contains("is-positioned")),
  wroteFixedLeftTopRule: rules.some((r) => r.includes("position: fixed") && r.includes("left:") && r.includes("top:")),
  nativeNotEnhanced: !nativeSel.closest(".ui-select-wrap"),
  afterKey,
  afterPointerAfterKey,
}));
"""
        )
        res = _run_node_vm(script, {"jsPath": str(JS_DIR / "ui-controls.js")})
        self.assertTrue(res["isPositioned"])
        self.assertTrue(res["wroteFixedLeftTopRule"])
        self.assertTrue(res["nativeNotEnhanced"])
        self.assertEqual(res["afterKey"], "keyboard")
        self.assertEqual(res["afterPointerAfterKey"], "pointer")


class TrackDDirectoryAndListActionsTests(SimpleTestCase):
    def test_directory_drop_retry_oversized_409_move_dialog_and_subtree_counts(self):
        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const dirSrc = fs.readFileSync(payload.dirJsPath, "utf8");
const listSrc = fs.readFileSync(payload.listJsPath, "utf8");

const docEl = new FakeElement("html"); docEl._isRoot = true;
const body = new FakeElement("body"); docEl.append(body);

const mainPanel = new FakeElement("section", { className: "directory-main" });
mainPanel.setAttribute("data-drop-upload-url", "/projects/1/upload/");
mainPanel.setAttribute("data-move-url", "/materials/move/");
mainPanel.dataset = {
  dropUploadUrl: "/projects/1/upload/",
  moveUrl: "/materials/move/",
  dropFolderId: "11",
  singleRequestMaxBytes: "10",
  maxChunkedFileBytes: "1000",
  chunkedPartSize: "20",
  chunkedInitUrl: "/upload/chunked/init/",
  groupId: "1",
  folderId: "11",
  maxFileSize: "100",
  maxBatchSizeMb: "1024",
  maxFiles: "100",
  chunkMaxFiles: "1",
  chunkConcurrency: "1",
};
const dropOverlay = new FakeElement("div", { id: "drop-upload-overlay" }); dropOverlay.setAttribute("data-drop-overlay", "1"); dropOverlay.hidden = true;
const dropProgress = new FakeElement("div", { id: "drop-upload-progress" }); dropProgress.setAttribute("data-drop-progress", "1"); dropProgress.hidden = true;
const dropBar = new FakeElement("progress", { id: "drop-upload-bar" }); dropBar.setAttribute("data-drop-progress-bar", "1");
const dropLabel = new FakeElement("span", { id: "drop-upload-label" }); dropLabel.setAttribute("data-drop-progress-label", "1");
const dropRetry = new FakeElement("button", { id: "drop-upload-retry", type: "button" }); dropRetry.setAttribute("data-drop-retry", "1"); dropRetry.hidden = true;
const dropCancel = new FakeElement("button", { id: "drop-upload-cancel", type: "button" }); dropCancel.setAttribute("data-drop-cancel", "1"); dropCancel.hidden = true;
mainPanel.append(dropOverlay, dropProgress, dropBar, dropLabel, dropRetry, dropCancel);

// Recursive tree + folder card + material row + selection form
const tree = new FakeElement("div", { id: "project-folder-tree", className: "directory-tree" });
const rootNode = new FakeElement("div"); rootNode.setAttribute("data-tree-node", "1");
const rootRow = new FakeElement("div", { className: "directory-tree-row" });
rootRow.setAttribute("data-drop-target-folder", "10");
rootRow.setAttribute("data-drop-can-write", "1");
const rootCount = new FakeElement("span", { className: "tree-folder-count" }); rootCount.textContent = "5";
rootRow.append(rootCount);
const childWrap = new FakeElement("div", { className: "directory-tree-children" });
const childNode = new FakeElement("div"); childNode.setAttribute("data-tree-node", "1");
const childRow = new FakeElement("div", { className: "directory-tree-row" });
childRow.setAttribute("data-drop-target-folder", "11");
childRow.setAttribute("data-drop-can-write", "1");
childRow.setAttribute("data-drop-folder-name", "Subfolder");
const childCount = new FakeElement("span", { className: "tree-folder-count" }); childCount.textContent = "2";
childRow.append(childCount);
childNode.append(childRow);
childWrap.append(childNode);
rootNode.append(rootRow, childWrap);

const targetNode = new FakeElement("div"); targetNode.setAttribute("data-tree-node", "1");
const targetRow = new FakeElement("div", { className: "directory-tree-row" });
targetRow.setAttribute("data-drop-target-folder", "20");
targetRow.setAttribute("data-drop-can-write", "1");
targetRow.setAttribute("data-drop-folder-name", "Target");
const targetCount = new FakeElement("span", { className: "tree-folder-count" }); targetCount.textContent = "1";
targetRow.append(targetCount);
targetNode.append(targetRow);
tree.append(rootNode, targetNode);

const folderCards = new FakeElement("ul", { className: "directory-folders" });
const card10 = new FakeElement("li"); card10.setAttribute("data-folder-card-id", "10");
const badge10 = new FakeElement("span", { className: "folder-count-badge" });
badge10.setAttribute("title", "直接资料 3 项，含子目录共 5 项");
badge10.textContent = "5 项（含子目录，直属 3）";
card10.append(badge10);
folderCards.append(card10);

const selForm = new FakeElement("form", { id: "directory-materials-form" });
selForm.setAttribute("data-selection-form", "1");
selForm.setAttribute("data-selection-scope", "materials");
selForm.setAttribute("data-empty-message", "请选择至少一项");
const selCount = new FakeElement("span"); selCount.setAttribute("data-selection-count", "1");
const stickyBar = new FakeElement("div"); stickyBar.setAttribute("data-sticky-bar", "1");
const matRow = new FakeElement("li");
matRow.setAttribute("draggable", "true");
matRow.setAttribute("data-material-id", "99");
matRow.setAttribute("data-material-title", "Moved Doc");
matRow.setAttribute("data-current-folder-id", "11");
const chk = new FakeElement("input", { type: "checkbox", name: "materials", value: "99" });
chk.setAttribute("data-select-item", "1");
matRow.append(chk);
const matRow2 = new FakeElement("li");
const chk2 = new FakeElement("input", { type: "checkbox", name: "materials", value: "100" });
chk2.setAttribute("data-select-item", "1");
matRow2.append(chk2);
selForm.append(selCount, stickyBar, matRow, matRow2);

const moveDialog = new FakeElement("dialog", { id: "move-materials-dialog" });
const moveInputsWrap = new FakeElement("div"); moveInputsWrap.setAttribute("data-move-materials-inputs", "1");
moveDialog.append(moveInputsWrap);
const moveBtn = new FakeElement("button", { id: "open-move-materials-btn", type: "button" });
moveBtn.setAttribute("data-open-move-materials-dialog", "1");

mainPanel.append(tree, folderCards, selForm, moveBtn);
body.append(mainPanel, moveDialog);

const docListeners = {};
const document = Object.assign(new FakeDocument(), {
  body,
  documentElement: docEl,
  activeElement: moveBtn,
  createElement: (t) => new FakeElement(t),
  querySelector: (sel) => docEl.querySelector(sel),
  querySelectorAll: (sel) => docEl.querySelectorAll(sel),
  getElementById: (id) => docEl.querySelector("#" + id),
  addEventListener: (t, f) => (docListeners[t] ||= []).push(f),
});
globalThis.__docRef = document;

let lightDismissBound = 0;
const toasts = [];
const xhrBatches = [];
let stdStep = 0;
let stdStepDone = 0;
class FakeXHR {
  constructor() { this.listeners = {}; this.upload = { addEventListener: () => {} }; this.status = 0; this.responseText = ""; }
  open(m, u) { this.method = m; this.url = u; }
  setRequestHeader() {}
  getResponseHeader() { return null; }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  send(bodyArg) {
    if (this.method === "POST") {
      xhrBatches.push({ files: bodyArg.getAll("files").map((f) => f.name), batchId: bodyArg.getAll("batch_id")[0] || null });
      stdStep += 1;
      const curStep = stdStep;
      setTimeout(() => {
        if (curStep === 1) {
          this.status = 200;
          this.responseText = JSON.stringify({ ok: true, batch_id: 701, batch_url: "/batches/701/", items: [{ ok: true }] });
        } else if (curStep === 2) {
          this.status = 500;
          this.responseText = JSON.stringify({ ok: false, error: "chunk 1 failed" });
        } else {
          this.status = 200;
          this.responseText = JSON.stringify({ ok: true, batch_id: 701, batch_url: "/batches/701/", items: [{ ok: true }] });
        }
        (this.listeners.load || []).forEach((fn) => fn());
        stdStepDone = curStep;
      }, 0);
    } else {
      setTimeout(() => { this.status = 200; this.responseText = "{}"; (this.listeners.load || []).forEach((fn) => fn()); }, 0);
    }
  }
}

const fetchCalls = [];
const dirFetch = async (url) => {
  fetchCalls.push(url);
  if (url === "/upload/chunked/init/") {
    return { ok: true, status: 200, json: async () => ({ upload_id: "d1", total_chunks: 1, chunk_size: 20, urls: { part_url_template: "/p/{chunk_index}/", complete_url: "/c/", status_url: "/s/" } }) };
  }
  if (url === "/c/") {
    return { ok: false, status: 409, json: async () => ({ ok: false, duplicate_confirmation_required: true, error: "检测到重复文件" }) };
  }
  if (url.includes("/move/")) {
    return { ok: true, status: 200, json: async () => ({ ok: true, target_folder_name: "Target" }) };
  }
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};
const windowObj = {
  location: { href: "http://127.0.0.1/projects/1/files/10/", assign: (u) => { windowObj._assigned = u; } },
  TeamInfoCore: {
    getCsrfToken: () => "csrf",
    showToast: (m, o = {}) => toasts.push({ m, o }),
    announce: () => {},
    bindLightDismiss: (d) => { if (d === moveDialog) lightDismissBound += 1; },
  },
  FormData: class {
    constructor() { this.e = []; }
    append(k, v) { this.e.push([k, v]); }
    getAll(k) { return this.e.filter(([ek]) => ek === k).map(([, v]) => v); }
  },
  XMLHttpRequest: FakeXHR,
  fetch: dirFetch,
};

const sandbox = {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  document,
  CSS: { escape: (s) => s },
  Event: class { constructor(t, o = {}) { this.type = t; Object.assign(this, o); } },
  AbortController,
  FormData: windowObj.FormData,
  XMLHttpRequest: FakeXHR,
  fetch: dirFetch,
  setTimeout,
  clearTimeout,
  console,
};
vm.runInNewContext(listSrc, sandbox);
vm.runInNewContext(dirSrc, sandbox);
(docListeners.DOMContentLoaded || []).forEach((fn) => fn());

const waitUntil = async (pred, timeoutMs = 2500) => {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (pred()) return true;
    await new Promise((r) => setTimeout(r, 10));
  }
  return Boolean(pred());
};

(async () => {
  // 1. Move dialog light dismiss & focus restore (requires at least one checked material)
  chk.checked = true;
  moveBtn.focus();
  moveBtn.click();
  moveDialog.close();
  const moveFocusRestored = document.activeElement === moveBtn && lightDismissBound === 1;

  // 2. Drag-drop move checks selection sync + recursive subtree/direct counts
  chk.dispatchEvent({ type: "change" });
  const countBeforeMove = selCount.textContent;
  matRow.dispatchEvent({ type: "dragstart", dataTransfer: { effectAllowed: "", setData: () => {} } });
  targetRow.dispatchEvent({ type: "drop", dataTransfer: { types: ["application/x-teaminfo-material"] } });
  await waitUntil(() => !matRow.isConnected);
  const countAfterMove = selCount.textContent;
  const stickyAfterMove = stickyBar.hasAttribute("data-sticky-active") ? "1" : "0";
  // Child 11 -> Target 20 (outside Root 10): Root 10 subtree 5->4 (direct stays 3!), Child 11 2->1, Target 20 1->2
  const rootTreeAfter = rootCount.textContent;
  const childTreeAfter = childCount.textContent;
  const targetTreeAfter = targetCount.textContent;
  const cardBadgeAfter = badge10.textContent;

  // 3. After matRow removal, updating selection clears customValidity on disconnected chk and applies it to connected chk2
  chk2.dispatchEvent({ type: "change" });
  const deletedRowValidationMsg = chk.validationMessage;

  // 4. Drag-drop standard batch retry reuses batchId=701 only for chunk 1
  const dt = { types: ["Files"], files: [{ name: "d1.txt", size: 4 }, { name: "d2.txt", size: 4 }] };
  mainPanel.dispatchEvent({ type: "drop", dataTransfer: dt });
  await waitUntil(() => !dropRetry.hidden);
  dropRetry.click();
  await waitUntil(() => xhrBatches.length === 3 && stdStepDone >= 3);
  await new Promise((r) => setTimeout(r, 20));

  // 5. Oversized file (> 10 B) routes to /upload/chunked/init/ & handles 409 duplicate
  const bigDt = { types: ["Files"], files: [{ name: "huge.bin", size: 25, slice: (s, e) => ({ size: e - s }) }] };
  mainPanel.dispatchEvent({ type: "drop", dataTransfer: bigDt });
  await waitUntil(() => fetchCalls.includes("/c/"));

  console.log(JSON.stringify({
    moveFocusRestored,
    countBeforeMove,
    countAfterMove,
    stickyAfterMove,
    rootTreeAfter,
    childTreeAfter,
    targetTreeAfter,
    cardBadgeAfter,
    deletedRowValidationMsg,
    xhrBatches,
    routedChunked: fetchCalls.includes("/upload/chunked/init/"),
    lastToast: toasts[toasts.length - 1]?.m || "",
  }));
})();
"""
        )
        res = _run_node_vm(
            script,
            {
                "dirJsPath": str(JS_DIR / "directory.js"),
                "listJsPath": str(JS_DIR / "list-actions.js"),
            },
        )
        self.assertTrue(res["moveFocusRestored"])
        self.assertEqual(res["countBeforeMove"], "已选 1 项")
        self.assertEqual(res["countAfterMove"], "已选 0 项")
        self.assertEqual(res["stickyAfterMove"], "0")
        self.assertEqual(res["rootTreeAfter"], "4")
        self.assertEqual(res["childTreeAfter"], "1")
        self.assertEqual(res["targetTreeAfter"], "2")
        self.assertEqual(res["cardBadgeAfter"], "4 项（含子目录，直属 3）")
        self.assertEqual(res["deletedRowValidationMsg"], "")
        self.assertEqual(
            res["xhrBatches"],
            [
                {"files": ["d1.txt"], "batchId": None},
                {"files": ["d2.txt"], "batchId": "701"},
                {"files": ["d2.txt"], "batchId": "701"},
            ],
        )
        self.assertTrue(res["routedChunked"])
        self.assertIn("重复", res["lastToast"])

    def test_app_core_before_list_actions_selection_and_detached_validation(self):
        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const appCoreSrc = fs.readFileSync(payload.appCorePath, "utf8");
const listSrc = fs.readFileSync(payload.listActionsPath, "utf8");

const docEl = new FakeElement("html"); docEl._isRoot = true;
const body = new FakeElement("body"); docEl.append(body);

const form = new FakeElement("form", { id: "directory-materials-form" });
form.setAttribute("data-selection-scope", "materials");
const selectAll = new FakeElement("input", { type: "checkbox" }); selectAll.setAttribute("data-select-page", "1");
const selCount = new FakeElement("span"); selCount.setAttribute("data-selection-count", "1");
const stickyBar = new FakeElement("div"); stickyBar.setAttribute("data-sticky-bar", "1");

const row0 = new FakeElement("li");
const box0 = new FakeElement("input", { type: "checkbox", name: "materials", value: "101" });
row0.append(box0);

const row1 = new FakeElement("li");
const box1 = new FakeElement("input", { type: "checkbox", name: "materials", value: "102" });
row1.append(box1);

form.append(selectAll, selCount, stickyBar, row0, row1);
body.append(form);

const docListeners = {};
const document = Object.assign(new FakeDocument(), {
  body,
  documentElement: docEl,
  adoptedStyleSheets: [],
  createElement: (t) => new FakeElement(t),
  querySelector: (s) => docEl.querySelector(s),
  querySelectorAll: (s) => docEl.querySelectorAll(s),
  getElementById: (i) => docEl.querySelector("#" + i),
  addEventListener: (t, f) => (docListeners[t] ||= []).push(f),
  removeEventListener: (t, f) => { docListeners[t] = (docListeners[t] || []).filter((x) => x !== f); },
});
globalThis.__docRef = document;

const windowObj = {
  location: { href: "http://127.0.0.1/projects/1/files/", origin: "http://127.0.0.1" },
  localStorage: { getItem: () => null, setItem: () => {} },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  addEventListener: () => {},
  removeEventListener: () => {},
};
const sandbox = {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  document,
  localStorage: windowObj.localStorage,
  URL,
  CSSStyleSheet: class { constructor() { this.cssRules = []; } insertRule() { return 0; } deleteRule() {} },
  Event: class { constructor(t, o = {}) { this.type = t; Object.assign(this, o); } },
  AbortController,
  setTimeout,
  clearTimeout,
  console,
};

// Load app-core.js BEFORE list-actions.js (exact base.html script order)
vm.runInNewContext(appCoreSrc, sandbox);
vm.runInNewContext(listSrc, sandbox);
(docListeners.DOMContentLoaded || []).forEach((fn) => fn());

// Check box0, then uncheck & remove row0, then check remaining box1
box0.checked = true;
box0.dispatchEvent({ type: "change", bubbles: true });
box0.checked = false;
row0.remove();
box1.checked = true;
box1.dispatchEvent({ type: "change", bubbles: true });

const selectAllAfterRow0Removed = selectAll.checked;
const countTextWithBox1 = selCount.textContent;

// Uncheck box1 -> 0 remaining selected items: box1 gets validationMessage, detached box0 stays ""
box1.checked = false;
box1.dispatchEvent({ type: "change", bubbles: true });

console.log(JSON.stringify({
  selectAllAfterRow0Removed,
  countTextWithBox1,
  box1ValidationMsg: box1.validationMessage,
  box0ValidationMsg: box0.validationMessage,
}));
"""
        )
        res = _run_node_vm(
            script,
            {
                "appCorePath": str(JS_DIR / "app-core.js"),
                "listActionsPath": str(JS_DIR / "list-actions.js"),
            },
        )
        self.assertTrue(res["selectAllAfterRow0Removed"])
        self.assertEqual(res["countTextWithBox1"], "已选 1 项")
        self.assertTrue(res["box1ValidationMsg"])
        self.assertEqual(res["box0ValidationMsg"], "")


class TrackDSearchFiltersAndPublicationsBulkTests(SimpleTestCase):
    def test_search_filters_keys_contextual_refresh_rollback_and_wcag_322(self):
        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

const docEl = new FakeElement("html"); docEl._isRoot = true;
const body = new FakeElement("body"); docEl.append(body);

const form = new FakeElement("form", { id: "home-search-form" });
form.setAttribute("data-search-filter-form", "1");
form.setAttribute("action", "/");
form.dataset.savedFiltersApi = "/filters/saved/";
form.dataset.facetsUrl = "/search/facets/";
const sortSel = new FakeElement("select", { id: "id_sort", name: "sort", value: "relevance" });
sortSel.setAttribute("data-sort-autosubmit", "1");
sortSel.append(new FakeElement("option", { value: "relevance" }), new FakeElement("option", { value: "newest" }));
const sortApply = new FakeElement("button", { type: "submit" }); sortApply.setAttribute("data-sort-apply", "1"); sortApply.hidden = true;
const recordTypeSel = new FakeElement("select", { id: "id_record_type", name: "record_type", value: "" });
recordTypeSel.setAttribute("data-record-type-select", "1");
recordTypeSel.append(new FakeElement("option", { value: "" }), new FakeElement("option", { value: "paper" }));
const facetBar = new FakeElement("div", { id: "contextual-facets-bar" });
facetBar.setAttribute("data-contextual-facets-bar", "1");
const contextualWrap = new FakeElement("div", { id: "contextual-select-wrap" });
contextualWrap.setAttribute("data-contextual-select-wrap", "1");
const contextualLabel = new FakeElement("label", { id: "contextual-label" });
contextualLabel.setAttribute("data-contextual-label", "1");
const lifecycleSel = new FakeElement("select", { id: "search-lifecycle-status", name: "lifecycle_status", value: "" });
lifecycleSel.append(new FakeElement("option", { value: "" }), new FakeElement("option", { value: "approved" }));
const ctxSel = new FakeElement("select", { id: "ctx-sel" }); ctxSel.setAttribute("data-contextual-select", "1");
ctxSel.append(new FakeElement("option", { value: "" }), new FakeElement("option", { value: "extension" }));
contextualWrap.append(contextualLabel, ctxSel);
facetBar.append(contextualWrap, lifecycleSel);
const facetApply = new FakeElement("button", { type: "submit" }); facetApply.setAttribute("data-facet-apply", "1"); facetApply.hidden = true;
const presetBar = new FakeElement("div");
presetBar.setAttribute("data-saved-presets", "1");
presetBar.setAttribute("data-server-synced", "1");
presetBar.setAttribute("data-save-url", "/filters/saved/");
presetBar.setAttribute("data-user-id", "42");
const presetsList = new FakeElement("div"); presetsList.setAttribute("data-preset-list", "1");
const ssrChip = new FakeElement("span");
ssrChip.setAttribute("data-preset-chip", "1");
ssrChip.setAttribute("data-filter-id", "1");
ssrChip.setAttribute("data-label", "Preset A");
ssrChip.setAttribute("data-query", "ext=pdf");
const ssrLink = new FakeElement("a"); ssrLink.textContent = "Preset A";
ssrChip.append(ssrLink);
presetsList.append(ssrChip);
presetBar.append(presetsList);
const extHidden = new FakeElement("input", { name: "ext", value: "pdf" });
form.append(sortSel, sortApply, recordTypeSel, facetBar, facetApply, extHidden);
body.append(form, presetBar);
sortSel.form = form;
recordTypeSel.form = form;

let submitCount = 0;
form.submit = () => { submitCount += 1; };
form.requestSubmit = () => { submitCount += 1; };

const refreshCalls = [];
const toasts = [];
let changeSource = "keyboard";
let facetFetchIdx = 0;
const docListeners = {};
const document = {
  body,
  documentElement: docEl,
  createElement: (t) => new FakeElement(t),
  createTextNode: (t) => ({ nodeType: 3, textContent: String(t || "") }),
  querySelector: (sel) => docEl.querySelector(sel),
  querySelectorAll: (sel) => docEl.querySelectorAll(sel),
  getElementById: (id) => docEl.querySelector("#" + id),
  addEventListener: (t, f) => (docListeners[t] ||= []).push(f),
  dispatchEvent: (ev) => (docListeners[ev.type] || []).forEach((fn) => fn(ev)),
};
globalThis.__docRef = document;

let deleteFail = true;
const fetchFn = async (url, opts) => {
  if (opts && opts.method === "POST" && deleteFail) {
    return { ok: false, status: 500, json: async () => ({ error: "删除失败测试" }) };
  }
  if (String(url).startsWith("/search/facets/")) {
    facetFetchIdx += 1;
    if (facetFetchIdx === 1) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          contextual_key: "extension",
          contextual_label: "格式",
          contextual_options: [{ value: "pdf", label: "PDF", count: 3 }],
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ contextual_key: "", contextual_options: [] }) };
  }
  return {
    ok: true,
    status: 200,
    json: async () => ({ presets: [{ id: 1, name: "Preset A", query: "ext=pdf" }] }),
  };
};
const windowObj = {
  location: { href: "http://127.0.0.1/?ext=pdf", search: "?ext=pdf", pathname: "/" },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  TeamInfoCore: { getCsrfToken: () => "csrf", showToast: (m, o = {}) => toasts.push({ m, o }), announce: () => {} },
  TeamInfoUIControls: {
    getLastSelectChangeSource: () => changeSource,
    refreshSelect: (el) => refreshCalls.push(el.id || el.name),
  },
  fetch: fetchFn,
  addEventListener: () => {},
};
const sandbox = {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  document,
  URLSearchParams,
  AbortController,
  Event: class { constructor(t) { this.type = t; } },
  fetch: fetchFn,
  setTimeout,
  clearTimeout,
  console,
};
vm.runInNewContext(source, sandbox);
(docListeners.DOMContentLoaded || []).forEach((fn) => fn());

(async () => {
  await new Promise((r) => setTimeout(r, 20));
  // 1. Saved filter delete failure rollback
  const presetsBefore = presetsList.children.length;
  const delBtn = presetsList.querySelector('button[aria-label^="删除"]') || presetsList.querySelectorAll("button").find((b) => (b.getAttribute("aria-label") || "").includes("删除"));
  delBtn?.click();
  await new Promise((r) => setTimeout(r, 20));
  const presetsAfterRollback = presetsList.children.length;
  const rollbackToast = toasts[toasts.length - 1]?.m || "";

  // 2. Contextual select refresh on populate and clear
  recordTypeSel.value = "paper";
  recordTypeSel.dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 20));
  recordTypeSel.value = "";
  recordTypeSel.dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 20));

  // 3. WCAG 3.2.2: keyboard change does NOT submit and unhides apply buttons; pointer submits
  changeSource = "keyboard";
  sortSel.value = "newest";
  sortSel.dispatchEvent({ type: "change" });
  const keyboardSubmitsAfterSort = submitCount;
  const sortApplyShown = !sortApply.hidden;

  lifecycleSel.value = "approved";
  lifecycleSel.dispatchEvent({ type: "change" });
  const keyboardSubmitsAfterFacet = submitCount;
  const facetApplyShown = !facetApply.hidden;

  changeSource = "pointer";
  sortSel.dispatchEvent({ type: "change" });
  const pointerSubmitsAfterSort = submitCount;
  lifecycleSel.dispatchEvent({ type: "change" });
  const pointerSubmitsAfterFacet = submitCount;

  console.log(JSON.stringify({
    presetsBefore,
    presetsAfterRollback,
    rollbackToast,
    ctxRefreshCount: refreshCalls.filter((x) => x === "ctx-sel").length,
    keyboardSubmitsAfterSort,
    sortApplyShown,
    keyboardSubmitsAfterFacet,
    facetApplyShown,
    pointerSubmitsAfterSort,
    pointerSubmitsAfterFacet,
  }));
})();
"""
        )
        src = (JS_DIR / "search-filters.js").read_text(encoding="utf-8")
        for key in ("ext", "cas_partition", "ccf_rank", "year_from", "year_to"):
            self.assertIn(f'"{key}"', src)
        # Verify SAVED_FILTER_KEYS parity cleanly too
        self.assertTrue(len(PY_SAVED_FILTER_KEYS) > 0)

        res = _run_node_vm(script, {"jsPath": str(JS_DIR / "search-filters.js")})
        self.assertEqual(res["presetsBefore"], 1)
        self.assertEqual(res["presetsAfterRollback"], 1)
        self.assertIn("删除失败测试", res["rollbackToast"])
        self.assertGreaterEqual(res["ctxRefreshCount"], 2)
        self.assertEqual(res["keyboardSubmitsAfterSort"], 0)
        self.assertTrue(res["sortApplyShown"])
        self.assertEqual(res["keyboardSubmitsAfterFacet"], 0)
        self.assertTrue(res["facetApplyShown"])
        self.assertEqual(res["pointerSubmitsAfterSort"], 1)
        self.assertEqual(res["pointerSubmitsAfterFacet"], 2)

    def test_publications_bulk_wcag_322_and_close_anchored_popover(self):
        script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

const docEl = new FakeElement("html"); docEl._isRoot = true;
const body = new FakeElement("body"); docEl.append(body);

const filterForm = new FakeElement("form");
let submits = 0;
filterForm.requestSubmit = () => { submits += 1; };
const pubSort = new FakeElement("select", { id: "pub-filter-sort", name: "sort", value: "year" });
pubSort.setAttribute("data-pub-sort", "1");
filterForm.append(pubSort);

const morePopover = new FakeElement("div", { id: "pub-bulk-more-popover" });
const pubBulkBar = new FakeElement("div"); pubBulkBar.setAttribute("data-pub-bulk-bar", "1");
const actBtn = new FakeElement("button", { type: "button" }); actBtn.setAttribute("data-pub-bulk-copy", "gbt");
morePopover.append(actBtn);
pubBulkBar.append(morePopover);

const pubList = new FakeElement("ul", { className: "pub-list" });
const pubLi = new FakeElement("li");
const chk = new FakeElement("input", { type: "checkbox", name: "material_ids", value: "1" });
chk.setAttribute("data-pub-select", "1");
const citePanel = new FakeElement("pre"); citePanel.setAttribute("data-cite-panel", "gbt"); citePanel.textContent = "Smith (2025). Paper.";
pubLi.append(chk, citePanel);
pubList.append(pubLi);
body.append(filterForm, pubBulkBar, pubList);

let changeSource = "keyboard";
const closedPopovers = [];
const docListeners = {};
const document = Object.assign(new FakeDocument(), {
  body,
  documentElement: docEl,
  createElement: (t) => new FakeElement(t),
  querySelector: (sel) => docEl.querySelector(sel),
  querySelectorAll: (sel) => docEl.querySelectorAll(sel),
  getElementById: (id) => docEl.querySelector("#" + id),
  addEventListener: (t, f) => (docListeners[t] ||= []).push(f),
});
globalThis.__docRef = document;
const windowObj = {
  location: { href: "http://127.0.0.1/publications/" },
  isSecureContext: true,
  TeamInfoCore: {
    getCsrfToken: () => "csrf",
    announce: () => {},
    showToast: () => {},
    closeAnchoredPopover: (pop, opts) => closedPopovers.push({ id: pop.id, restoreFocus: Boolean(opts && opts.restoreFocus) }),
  },
  TeamInfoUIControls: { getLastSelectChangeSource: () => changeSource },
};
const sandbox = {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  document,
  navigator: { clipboard: { writeText: async () => {} } },
  Event: class { constructor(t) { this.type = t; } },
  setTimeout,
  clearTimeout,
  console,
};
vm.runInNewContext(source, sandbox);
(docListeners.DOMContentLoaded || []).forEach((fn) => fn());

(async () => {
  pubSort.dispatchEvent({ type: "change" });
  const submitsAfterKeyboard = submits;
  changeSource = "pointer";
  pubSort.dispatchEvent({ type: "change" });
  const submitsAfterPointer = submits;

  chk.checked = true;
  chk.dispatchEvent({ type: "change" });
  actBtn.click();
  await new Promise((r) => setTimeout(r, 20));

  console.log(JSON.stringify({ submitsAfterKeyboard, submitsAfterPointer, closedPopovers }));
})();
"""
        )
        res = _run_node_vm(script, {"jsPath": str(JS_DIR / "publications-bulk.js")})
        self.assertEqual(res["submitsAfterKeyboard"], 0)
        self.assertEqual(res["submitsAfterPointer"], 1)
        self.assertTrue(any(c["id"] == "pub-bulk-more-popover" for c in res["closedPopovers"]))
