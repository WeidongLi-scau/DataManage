from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

REPO_ROOT = Path(__file__).resolve().parents[2]
CSS_DIR = REPO_ROOT / "library" / "static" / "library" / "css"
JS_DIR = REPO_ROOT / "library" / "static" / "library" / "js"
User = get_user_model()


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


class TrackFCSSSplitTests(SimpleTestCase):
    def test_css_split_files_exist_preserve_layers_tokens_selectors_and_craft_floor(self):
        app_css = (CSS_DIR / "app.css").read_text(encoding="utf-8")
        overlays_css = (CSS_DIR / "app-overlays.css").read_text(encoding="utf-8")
        widgets_css = (CSS_DIR / "app-widgets.css").read_text(encoding="utf-8")

        for name, css in (
            ("app.css", app_css),
            ("app-overlays.css", overlays_css),
            ("app-widgets.css", widgets_css),
        ):
            self.assertTrue(css.strip(), f"{name} must not be empty")
            self.assertEqual(css.count("{"), css.count("}"), f"{name} has unbalanced braces")
            self.assertNotIn("@import", css, f"{name} must not use @import")
            for lineno, line in enumerate(css.splitlines(), 1):
                m = re.search(r"font-size:\s*([0-9.]+)(rem|px)", line)
                if m:
                    val, unit = float(m.group(1)), m.group(2)
                    px = val * 16 if unit == "rem" else val
                    self.assertGreaterEqual(px, 12.0, f"{name}:{lineno} font-size < 12px: {line.strip()}")

        self.assertIn(
            "@layer reset, tokens, base, layout, components, pages, utilities;",
            app_css,
        )
        self.assertIn("@view-transition", app_css)
        self.assertIn("@layer components", overlays_css)
        self.assertIn("@layer utilities", overlays_css)
        self.assertIn("@layer components", widgets_css)
        self.assertIn("@layer utilities", widgets_css)

        required_tokens = (
            "--canvas",
            "--surface",
            "--text",
            "--muted",
            "--border",
            "--accent",
            "--border-control",
            "--focus-ring",
            "--font-sans",
            "--font-mono",
            "--pdf-paper-bg",
            "--media-backdrop",
        )
        for token in required_tokens:
            self.assertRegex(app_css, rf"{re.escape(token)}\s*:")

        required_app_patterns = (
            r"\[hidden\]\s*\{[^}]*display:\s*none\s*!important",
            r'html\.has-until-found\s+\[hidden="until-found"\]',
            r":focus-visible\s*\{",
            r"@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)",
            r':root\[data-theme="dark"\]',
            r"@media\s*\(\s*forced-colors\s*:\s*active\s*\)",
            r':root\.has-js\[data-sidebar="collapsed"\]',
        )
        for pat in required_app_patterns:
            self.assertRegex(app_css, pat)

        required_app_selectors = (
            ".workspace-frame.is-auth-shell",
            ".page-shell",
            ".manage-panel",
            ".manage-panel h2",
            ".error-state-panel",
            ".error-code-badge",
            ".form-actions",
            ".button",
            ".button.secondary",
            ".button.ghost",
            ".file-badge",
            ".search-surface",
            ".citation-box",
            ".bulk-selection-toolbar",
            "details:not(.toolbar-disclosure)::details-content",
            ".select-all-inline",
            ".archive-path",
            ".saved-filter-rename-disclosure",
            ".code-preview-lines",
            ".nav-top-block",
            ".table-wrap",
            "dialog.confirm-dialog",
        )
        for sel in required_app_selectors:
            self.assertIn(sel, app_css, f"app.css missing required selector {sel}")

        overlay_selectors = (
            ".toast-region",
            "dialog.shortcut-help-dialog",
            "dialog.command-palette",
            "dialog.quick-preview-dialog",
            ".action-popover",
            ".confirm-inline-fallback",
        )
        for sel in overlay_selectors:
            self.assertIn(sel, overlays_css, f"{sel} missing from app-overlays.css")
            self.assertNotRegex(
                app_css,
                rf"{re.escape(sel)}(?![a-zA-Z0-9_-])",
                f"{sel} should be extracted from app.css",
            )

        widget_selectors = (
            ".ui-select-popover",
            ".ui-file-picker",
            ".date-presets",
            ".filter-chips-bar",
            ".tag-suggest-dropdown",
            ".pdf-viewer-shell",
            ".pdf-thumbs-drawer",
            ".pdf-outline-drawer",
            ".pdf-text-drawer",
            ".workspace-tablist",
            ".onboarding-card",
            ".filter-tabs",
            ".advanced-filters",
        )
        for sel in widget_selectors:
            self.assertIn(sel, widgets_css, f"{sel} missing from app-widgets.css")
            self.assertNotIn(sel, app_css, f"{sel} should be extracted from app.css")

    def test_base_and_upload_templates_load_split_assets_in_order(self):
        base_html = (REPO_ROOT / "templates" / "library" / "base.html").read_text(encoding="utf-8")
        p_app = base_html.index("{% static 'library/css/app.css' %}")
        p_ov = base_html.index("{% static 'library/css/app-overlays.css' %}")
        p_wg = base_html.index("{% static 'library/css/app-widgets.css' %}")
        p_extra = base_html.index("{% block extra_css %}")
        self.assertLess(p_app, p_ov)
        self.assertLess(p_ov, p_wg)
        self.assertLess(p_wg, p_extra)

        upload_html = (REPO_ROOT / "templates" / "library" / "upload.html").read_text(encoding="utf-8")
        p_hash = upload_html.index("{% static 'library/js/upload-hasher.js' %}")
        p_chunk = upload_html.index("{% static 'library/js/upload-chunked.js' %}")
        p_queue = upload_html.index("{% static 'library/js/upload-queue.js' %}")
        p_upload = upload_html.index("{% static 'library/js/upload.js' %}")
        self.assertLess(p_hash, p_chunk)
        self.assertLess(p_chunk, p_queue)
        self.assertLess(p_queue, p_upload)


class TrackFJSSplitModuleTests(SimpleTestCase):
    def test_js_split_syntax_and_static_contracts(self):
        for fname in ("upload-hasher.js", "upload-chunked.js", "upload-queue.js"):
            fpath = JS_DIR / fname
            self.assertTrue(fpath.is_file(), f"Missing JS module: {fname}")
            proc = subprocess.run(["node", "--check", str(fpath)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"node --check failed for {fname}: {proc.stderr}")

        hasher_js = (JS_DIR / "upload-hasher.js").read_text(encoding="utf-8")
        chunked_js = (JS_DIR / "upload-chunked.js").read_text(encoding="utf-8")
        queue_js = (JS_DIR / "upload-queue.js").read_text(encoding="utf-8")

        self.assertIn("window.TeamInfoUploadHasher", hasher_js)
        self.assertIn("window.TeamInfoUploadChunked", chunked_js)
        self.assertIn("window.TeamInfoUploadQueue", queue_js)
        self.assertNotIn("createSha256Hasher", queue_js)
        self.assertNotIn("sendChunkPartXhr", queue_js)

        for token in (
            "planChunks",
            "formatSpeed",
            "formatEta",
            "batch_id",
            "apply-batch-metadata",
            "syncSingleParsedTitle",
            "fitTitle",
            '"offline"',
            '"online"',
            "is-queue-empty",
            "retry-failed-uploads",
            "重名文件",
            "空文件",
        ):
            self.assertIn(token, queue_js)

    def test_upload_hasher_and_chunked_module_apis_in_node_vm(self):
        sample_5m = bytes((i * 13 + 7) % 256 for i in range(5 * 1024 * 1024))
        expected_5m_hex = hashlib.sha256(sample_5m).hexdigest()
        small_bytes = b"teaminfo-fastpath-check"
        expected_small_hex = hashlib.sha256(small_bytes).hexdigest()

        script = r"""
const fs = require("fs");
const vm = require("vm");
const crypto = require("crypto");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const hasherSrc = fs.readFileSync(payload.hasherPath, "utf8");
const chunkedSrc = fs.readFileSync(payload.chunkedPath, "utf8");

const storageMap = new Map();
const localStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => storageMap.set(k, String(v)),
  removeItem: (k) => storageMap.delete(k),
};

let subtleCalls = 0;
const windowObj = {
  isSecureContext: true,
  localStorage,
  crypto: {
    subtle: {
      digest: async (alg, buf) => {
        subtleCalls += 1;
        return new Uint8Array(crypto.createHash("sha256").update(Buffer.from(buf)).digest()).buffer;
      },
    },
  },
};

const sandbox = {
  window: windowObj,
  localStorage,
  AbortController,
  Uint8Array,
  Uint32Array,
  Math,
  setTimeout,
  clearTimeout,
  console,
};
vm.runInNewContext(hasherSrc, sandbox);
vm.runInNewContext(chunkedSrc, sandbox);

(async () => {
  const hasher = windowObj.TeamInfoUploadHasher;
  const chunked = windowObj.TeamInfoUploadChunked;

  // 1. Small buffer fast-path via crypto.subtle
  const smallText = Buffer.from("teaminfo-fastpath-check");
  const smallBlob = {
    size: smallText.length,
    arrayBuffer: async () => smallText.buffer.slice(smallText.byteOffset, smallText.byteOffset + smallText.byteLength),
  };
  const smallHex = await hasher.computeSha256Hex(smallBlob, { fastPathLimit: 1024 });

  // 2. Streaming 5 MiB slice parity with progress callback (skips crypto.subtle)
  const buf = Buffer.alloc(5 * 1024 * 1024);
  for (let i = 0; i < buf.length; i += 1) buf[i] = (i * 13 + 7) % 256;
  const progressEvents = [];
  const largeBlob = {
    size: buf.length,
    slice: (s, e) => ({
      size: e - s,
      arrayBuffer: async () => buf.subarray(s, e).buffer.slice(buf.byteOffset + s, buf.byteOffset + e),
    }),
  };
  const streamHex = await hasher.computeSha256Hex(largeBlob, {
    onProgress: (done, total) => progressEvents.push([done, total]),
  });

  // 3. AbortSignal stops hashing cleanly
  const ctrl = new AbortController();
  ctrl.abort();
  let abortCaught = false;
  try {
    await hasher.computeSha256Hex(largeBlob, { signal: ctrl.signal });
  } catch (err) {
    abortCaught = err && err.name === "AbortError";
  }

  // 4. Chunked session persistence + destination validation
  const fakeForm = {
    dataset: { userId: "7" },
    getAttribute: () => "/upload/",
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const entry = { file: { name: "paper.pdf", size: 999, lastModified: 11 } };
  const dest = chunked.getFormDestination(fakeForm, { value: "5" });
  const sessionInfo = {
    upload_id: "sess-7",
    total_chunks: 2,
    chunk_size: 512,
    expires_at: new Date(Date.now() + 60000).toISOString(),
    urls: { status_url: "/upload/chunked/sess-7/status/" },
  };
  chunked.persistChunkSession(fakeForm, entry, sessionInfo, dest);
  const readBack = chunked.readPersistedChunkSessions(fakeForm);
  const sig = chunked.getChunkSessionSignature(entry, dest);
  const validSame = chunked.isChunkSessionDestinationValid(readBack[sig], dest);
  const validDiff = chunked.isChunkSessionDestinationValid(readBack[sig], { ...dest, folderId: 9 });
  chunked.removePersistedChunkSession(fakeForm, entry, { value: "5" });
  const afterRemove = chunked.readPersistedChunkSessions(fakeForm);

  console.log(JSON.stringify({
    subtleCalls,
    smallHex,
    streamHex,
    progressCount: progressEvents.length,
    abortCaught,
    persistedId: readBack[sig]?.uploadId || "",
    validSame,
    validDiff,
    remainingKeys: Object.keys(afterRemove).length,
  }));
})();
"""
        res = _run_node_vm(
            script,
            {
                "hasherPath": str(JS_DIR / "upload-hasher.js"),
                "chunkedPath": str(JS_DIR / "upload-chunked.js"),
            },
        )
        self.assertEqual(res["subtleCalls"], 1)
        self.assertEqual(res["smallHex"], expected_small_hex)
        self.assertEqual(res["streamHex"], expected_5m_hex)
        self.assertEqual(res["progressCount"], 2)
        self.assertTrue(res["abortCaught"])
        self.assertEqual(res["persistedId"], "sess-7")
        self.assertTrue(res["validSame"])
        self.assertFalse(res["validDiff"])
        self.assertEqual(res["remainingKeys"], 0)


class TrackFSplitIntegrationAndStaticTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="f6_user", password="Password123!")

    def test_rendered_pages_and_manifest_collectstatic(self):
        self.client.force_login(self.user)
        home_html = self.client.get(reverse("home")).content.decode("utf-8")
        idx_app = home_html.index("app.css")
        idx_ov = home_html.index("app-overlays.css")
        idx_wg = home_html.index("app-widgets.css")
        self.assertLess(idx_app, idx_ov)
        self.assertLess(idx_ov, idx_wg)

        upload_html = self.client.get(reverse("upload")).content.decode("utf-8")
        idx_hash = upload_html.index("upload-hasher.js")
        idx_chunk = upload_html.index("upload-chunked.js")
        idx_queue = upload_html.index("upload-queue.js")
        self.assertLess(idx_hash, idx_chunk)
        self.assertLess(idx_chunk, idx_queue)

        with tempfile.TemporaryDirectory() as static_dir:
            with override_settings(
                DEBUG=False,
                STATIC_ROOT=static_dir,
                STORAGES={
                    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"},
                },
            ):
                call_command("collectstatic", "--noinput", verbosity=0)
                manifest = json.loads((Path(static_dir) / "staticfiles.json").read_text(encoding="utf-8"))
                paths = manifest.get("paths", {})
                for asset in (
                    "library/css/app.css",
                    "library/css/app-overlays.css",
                    "library/css/app-widgets.css",
                    "library/js/upload-hasher.js",
                    "library/js/upload-chunked.js",
                    "library/js/upload-queue.js",
                ):
                    self.assertIn(asset, paths, f"ManifestStaticFilesStorage missing {asset}")
                    self.assertTrue((Path(static_dir) / paths[asset]).is_file())
