"""Opaque-box Playwright + self-hosted axe-core E2E tests for R2 & R3.

Covers:
- Home search `命中第 N 页` link -> `view=passages` SSR cards -> jump to `/materials/<id>/?q=...#page=N`
- Canvas PDF.js viewer match bar (`上一命中页`/`下一命中页`, pills), `文内查页` search & clear
- `批注当前页` pre-filling `#ann-location-input` (and hidden for read-only viewer), `复制本页链接` `aria-live`
- `localStorage` reading progress (`scale` in `0.6..2.4`, overridden by `#page=M`) & reset-to-page-1
- Switching `?view=text` <-> `原始预览` canvas re-render & scoped IME-safe keyboard navigation
- Multi-viewport (1280x800, 390x844, 320x640) x 3-theme (light, dark, forced-colors) axe-core WCAG 2.2 AA & 0px overflow
"""

from __future__ import annotations

import io
import unittest

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from tests.e2e.a11y_axe import (
    CANONICAL_FULL_SCHEMES,
    VIEWPORT_MATRIX,
    assert_no_a11y_violations,
    run_axe_audit_batch,
)
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
)
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


def _make_multipage_text_pdf(page_texts: list[str]) -> bytes:
    writer = PdfWriter()
    for text in page_texts:
        page = writer.add_blank_page(width=595, height=842)
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font_dict)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 14 Tf 72 720 Td ({safe}) Tj ET".encode("latin1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class PdfSearchAndCanvasViewerE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from library.models import GroupMembership, Material, UserAccountState
        from library.services.search import sync_version_text_chunks

        cls.server = LiveE2EServer(isolated=True).start()
        cls.contributor = SeedFactory.create_user(
            "pdf_e2e_contrib",
            password=DEFAULT_E2E_PASSWORD,
            first_name="研",
            last_name="张",
            must_change_password=False,
        )
        cls.viewer = SeedFactory.create_user(
            "pdf_e2e_viewer",
            password=DEFAULT_E2E_PASSWORD,
            first_name="观",
            last_name="李",
            must_change_password=False,
        )
        cls.outsider = SeedFactory.create_user(
            "pdf_e2e_outsider",
            password=DEFAULT_E2E_PASSWORD,
            first_name="外",
            last_name="王",
            must_change_password=False,
        )
        UserAccountState.objects.filter(user__in=[cls.contributor, cls.viewer, cls.outsider]).update(
            onboarding_dismissed=True
        )

        cls.group = SeedFactory.create_group(
            "PDF 精读实验组",
            members=[cls.contributor, cls.viewer],
            managers=[cls.contributor],
            created_by=cls.contributor,
        )
        GroupMembership.objects.update_or_create(
            user=cls.viewer,
            group=cls.group,
            defaults={"role": GroupMembership.Role.VIEWER},
        )
        cls.private_group = SeedFactory.create_group(
            "私密隔离组",
            members=[cls.outsider],
            managers=[cls.outsider],
            created_by=cls.outsider,
        )

        cls.folder = SeedFactory.create_folder(cls.group, "量子光学文献", created_by=cls.contributor)
        cls.private_folder = SeedFactory.create_folder(cls.private_group, "私密文献", created_by=cls.outsider)

        pages = [
            "Page 1 abstract overview for optics",
            "Page 2 quantum entanglement benchmark results",
            "Page 3 neural decoding pipeline analysis",
            "Page 4 quantum error correction conclusion",
        ]
        cls.pdf_mat, cls.pdf_ver = SeedFactory.create_material_with_version(
            title="Quantum Optics Benchmark PDF",
            description="Multi-page PDF for search jump and Canvas viewer E2E.",
            uploaded_by=cls.contributor,
            groups=[cls.group],
            folder=cls.folder,
            record_type=Material.RecordType.PUBLICATION,
            file_name="quantum_optics.pdf",
            file_bytes=_make_multipage_text_pdf(pages),
            extracted_text="\n\f\n".join(pages),
        )
        cls.pdf_ver.extraction_meta = {"page_count": 4, "ocr_applied": False}
        cls.pdf_ver._skip_text_chunk_sync = True
        try:
            cls.pdf_ver.save(update_fields=["extraction_meta"])
        finally:
            cls.pdf_ver._skip_text_chunk_sync = False
        sync_version_text_chunks(cls.pdf_ver)

        secret_pages = ["Secret quantum payload that must stay hidden"]
        _, secret_ver = SeedFactory.create_material_with_version(
            title="Secret Quantum Private PDF",
            uploaded_by=cls.outsider,
            groups=[cls.private_group],
            folder=cls.private_folder,
            file_name="secret_quantum.pdf",
            file_bytes=_make_multipage_text_pdf(secret_pages),
            extracted_text=secret_pages[0],
        )
        secret_ver.extraction_meta = {"page_count": 1, "ocr_applied": False}
        secret_ver._skip_text_chunk_sync = True
        try:
            secret_ver.save(update_fields=["extraction_meta"])
        finally:
            secret_ver._skip_text_chunk_sync = False
        sync_version_text_chunks(secret_ver)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_search_passages_to_canvas_pdf_viewer_loop_and_keyboard_guard(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();
const pageErrors = [];
const consoleErrors = [];
const cspViolations = [];
page.on("pageerror", (e) => pageErrors.push(String(e)));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});
await page.addInitScript(() => {
  window.__teaminfoCsp = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__teaminfoCsp.push(`${e.violatedDirective}:${e.blockedURI}`);
  });
});

try {
  // 1) Home search displays "命中第 2 页" and hides unauthorized group PDF
  await helpers.gotoReady(page, `${payload.baseUrl}/?q=quantum`);
  const homeMatchText = await page.locator("a.matched-page-link").first().innerText();
  const homeBody = await page.locator("#main-content").innerText();
  if (!homeMatchText.includes("命中第 2 页") || homeBody.includes("Secret Quantum Private PDF")) {
    throw new Error(`Unexpected home search state: match=${homeMatchText}`);
  }

  // 2) Switch to view=passages
  await Promise.all([
    page.waitForURL((u) => u.searchParams.get("view") === "passages"),
    page.click('[data-view-mode="passages"]'),
  ]);
  await helpers.waitForPageReady(page, { selector: ".passage-card" });
  const passagesInfo = await page.evaluate(() => ({
    cardCount: document.querySelectorAll(".passage-card").length,
    hlCount: document.querySelectorAll(".passage-card mark.search-hl").length,
    bodyText: document.getElementById("passage-results-list")?.innerText || "",
  }));
  if (passagesInfo.cardCount < 2 || passagesInfo.hlCount < 2 || !passagesInfo.bodyText.includes("第 2 页")) {
    throw new Error(`Unexpected passages view: ${JSON.stringify(passagesInfo)}`);
  }

  // 3) Jump to /materials/<id>/?q=quantum#page=2 -> Canvas renders page 2 with match pills
  await Promise.all([
    page.waitForNavigation({ waitUntil: "load" }),
    page.click('.passage-card a[href*="#page=2"]'),
  ]);
  await helpers.waitForPageReady(page, { selector: "[data-pdf-canvas]" });
  await page.waitForFunction(
    () => {
      const status = document.querySelector("[data-pdf-status]")?.textContent || "";
      const canvas = document.querySelector("[data-pdf-canvas]");
      const bar = document.querySelector("[data-pdf-match-bar]");
      return (
        status.includes("第 2 / 4 页") &&
        canvas &&
        canvas.width > 0 &&
        canvas.height > 0 &&
        bar &&
        !bar.hidden &&
        bar.querySelectorAll("[data-pdf-match-page]").length === 2
      );
    },
    null,
    { timeout: 15000 }
  );

  const activePillInitial = await page.getAttribute('[data-pdf-match-page="2"]', "aria-current");
  await page.click("[data-pdf-match-next]");
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 4 / 4 页"),
    null,
    { timeout: 10000 }
  );
  await page.click("[data-pdf-match-prev]");
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 2 / 4 页"),
    null,
    { timeout: 10000 }
  );

  // 4) Built-in toolbar "文内查页" searches "neural" -> jumps to page 3, then clear
  await page.fill("[data-pdf-search-input]", "neural");
  await page.click("[data-pdf-search-submit]");
  await page.waitForFunction(
    () => {
      const status = document.querySelector("[data-pdf-status]")?.textContent || "";
      const pills = document.querySelectorAll("[data-pdf-match-page]");
      return status.includes("第 3 / 4 页") && pills.length === 1 && pills[0].textContent.includes("第 3 页");
    },
    null,
    { timeout: 10000 }
  );
  // Sharing a page never discloses the current query or list state.
  await page.evaluate(() => Object.defineProperty(navigator, "clipboard", {
    value: {writeText: async (text) => { window.copiedPageLink = text; }},
  }));
  await page.click("[data-pdf-more-trigger]");
  await page.click("[data-pdf-copy-link]");
  await page.waitForFunction(() => window.copiedPageLink);
  const copied = await page.evaluate(() => window.copiedPageLink);
  if (copied !== payload.baseUrl + "/materials/" + payload.matId + "/#page=3") {
    throw Error("Page link included private query or navigation state");
  }
  await page.keyboard.press("Escape");
  await page.click("[data-pdf-search-clear]");
  await page.waitForFunction(
    () => document.querySelector("[data-pdf-match-bar]")?.hidden === true,
    null,
    { timeout: 5000 }
  );

  // 5) "批注当前页" pre-fills #ann-location-input and focuses #ann-body-input
  await page.click("[data-pdf-annotate-page]");
  const annotateState = await page.evaluate(() => ({
    locValue: document.getElementById("ann-location-input")?.value || "",
    focusedId: document.activeElement?.id || "",
  }));

  // 6) "复制本页链接" inside [data-pdf-more-popover] updates aria-live status
  await page.click("[data-pdf-more-trigger]");
  await page.click("[data-pdf-copy-link]");
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-copy-status]")?.textContent || "").includes("已复制第 3 页链接"),
    null,
    { timeout: 5000 }
  );
  const copyStatus = await page.textContent("[data-pdf-copy-status]");

  // 7) Zoom in -> persists localStorage {page: 3, scale: 1.2}; reload restores; #page=1 overrides; reset clears
  await page.click("[data-pdf-zoom-in]");
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-zoom-label]")?.textContent || "") === "120%",
    null,
    { timeout: 5000 }
  );
  const storageKey = `teaminfo:pdf-pos:m${payload.matId}:v${payload.verId}`;
  const savedJson = await page.evaluate((k) => JSON.parse(localStorage.getItem(k) || "null"), storageKey);

  // Reload without ?q or #page= -> restores page 3 & scale 1.2
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.matId}/`);
  await page.waitForFunction(
    () =>
      (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 3 / 4 页") &&
      (document.querySelector("[data-pdf-zoom-label]")?.textContent || "") === "120%",
    null,
    { timeout: 15000 }
  );

  // Explicit #page=1 on fresh load overrides saved page=3 in localStorage
  await page.goto("about:blank");
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.matId}/#page=1`);
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 1 / 4 页"),
    null,
    { timeout: 15000 }
  );

  // Click reset-to-page-1 inside [data-pdf-more-popover] clears localStorage and restores scale 100%
  await page.click("[data-pdf-next]");
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 2 / 4 页"),
    null,
    { timeout: 10000 }
  );
  await page.click("[data-pdf-more-trigger]");
  await page.click("[data-pdf-more-reset]");
  await page.waitForFunction(
    () =>
      (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 1 / 4 页") &&
      (document.querySelector("[data-pdf-zoom-label]")?.textContent || "") === "100%",
    null,
    { timeout: 10000 }
  );
  const clearedStorage = await page.evaluate((k) => localStorage.getItem(k), storageKey);

  // 8) Scoped keyboard nav: works on canvasWrap, ignored in hidden tab / inputs / IME isComposing
  await page.focus("[data-pdf-canvas-wrap]");
  await page.keyboard.press("ArrowRight");
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 2 / 4 页"),
    null,
    { timeout: 10000 }
  );

  // Ignored inside #ann-body-input & [data-pdf-search-input]
  await page.focus("#ann-body-input");
  await page.keyboard.press("ArrowRight");
  await page.focus("[data-pdf-search-input]");
  await page.keyboard.press("ArrowRight");
  await page.waitForTimeout(150);
  const pageAfterInputArrows = await page.inputValue("[data-pdf-page-input]");

  // Ignored when IME isComposing: true on viewer root
  await page.focus("[data-pdf-canvas-wrap]");
  await page.evaluate(() => {
    const wrap = document.querySelector("[data-pdf-canvas-wrap]");
    const ev = new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true, cancelable: true });
    Object.defineProperty(ev, "isComposing", { value: true });
    wrap.dispatchEvent(ev);
  });
  await page.waitForTimeout(150);
  const pageAfterIme = await page.inputValue("[data-pdf-page-input]");

  // 9) Switch to text view -> ignored keyboard nav while hidden -> switch back re-renders canvas cleanly
  await page.click('[data-preview-mode="text"]');
  await page.waitForSelector('#panel-preview-text[data-text-loaded="1"]', { timeout: 10000 });
  await page.evaluate(() => {
    const viewer = document.querySelector("[data-pdf-viewer]");
    viewer.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true, cancelable: true }));
  });
  await page.waitForTimeout(150);
  const pageWhileHidden = await page.inputValue("[data-pdf-page-input]");

  await page.click('[data-preview-mode="original"]');
  await page.waitForFunction(
    () => {
      const canvas = document.querySelector("[data-pdf-canvas]");
      const panel = document.querySelector('[data-preview-panel="original"]');
      return panel && !panel.hidden && canvas && !canvas.hidden && canvas.width > 0 && canvas.height > 0;
    },
    null,
    { timeout: 10000 }
  );

  const cspSeen = await page.evaluate(() => window.__teaminfoCsp || []);
  cspViolations.push(...cspSeen);
  return {
    pageErrors,
    consoleErrors,
    cspViolations,
    activePillInitial,
    annotateState,
    copyStatus,
    savedJson,
    clearedStorage,
    pageAfterInputArrows,
    pageAfterIme,
    pageWhileHidden,
  };
} finally {
  await ctx.close();
}
"""
        data = run_playwright_script(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "matId": self.pdf_mat.pk,
                "verId": self.pdf_ver.pk,
            },
            credentials=(self.contributor.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertEqual(data["pageErrors"], [])
        self.assertEqual(data["consoleErrors"], [])
        self.assertEqual(data["cspViolations"], [])
        self.assertEqual(data["activePillInitial"], "true")
        self.assertEqual(data["annotateState"]["locValue"], "第 3 页")
        self.assertEqual(data["annotateState"]["focusedId"], "ann-body-input")
        self.assertIn("已复制第 3 页链接", data["copyStatus"])
        self.assertEqual(data["savedJson"]["page"], 3)
        self.assertGreaterEqual(data["savedJson"]["scale"], 0.6)
        self.assertLessEqual(data["savedJson"]["scale"], 2.4)
        self.assertAlmostEqual(data["savedJson"]["scale"], 1.2)
        self.assertIsNone(data["clearedStorage"])
        self.assertEqual(data["pageAfterInputArrows"], "2")
        self.assertEqual(data["pageAfterIme"], "2")
        self.assertEqual(data["pageWhileHidden"], "2")

        # Verify read-only VIEWER does NOT see [data-pdf-annotate-page]
        viewer_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
try {
  const page = await ctx.newPage();
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.matId}/?q=quantum`);
  await page.waitForSelector("[data-pdf-toolbar]", { state: "visible", timeout: 15000 });
  return {
    annotateBtnCount: await page.locator("[data-pdf-annotate-page]").count(),
    copyBtnCount: await page.locator("[data-pdf-copy-link]").count(),
  };
} finally {
  await ctx.close();
}
"""
        viewer_res = run_playwright_script(
            self,
            viewer_js,
            {"baseUrl": self.server.base_url, "matId": self.pdf_mat.pk},
            credentials=(self.viewer.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertEqual(viewer_res["annotateBtnCount"], 0)
        self.assertEqual(viewer_res["copyBtnCount"], 1)

    def test_quick_pdf_switch_and_close_release_requests_and_listeners(self) -> None:
        for label in ("A", "B"):
            SeedFactory.create_material_with_version(
                title=f"ViewerCycle {label}",
                uploaded_by=self.contributor,
                groups=[self.group],
                folder=self.folder,
                file_name=f"cycle_{label}.pdf",
                file_bytes=_make_multipage_text_pdf([label, "More"]),
                extracted_text=f"{label}\fMore",
            )
        result = run_playwright_script(
            self,
            r"""
const ctx = await browser.newContext({storageState: helpers.storageState});
try {
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", e => errors.push(String(e)));
  await helpers.gotoReady(page, payload.baseUrl + "/?q=ViewerCycle");
  await page.evaluate(() => {
    window.viewerCounts = {media: 0, jumps: 0, aborts: 0};
    for (const [method, delta] of [["addEventListener", 1], ["removeEventListener", -1]]) {
      const original = EventTarget.prototype[method];
      EventTarget.prototype[method] = function(type, ...rest) {
        if (this instanceof MediaQueryList && type === "change") window.viewerCounts.media += delta;
        if (this === document && type === "teaminfo:pdf-jump") window.viewerCounts.jumps += delta;
        return original.call(this, type, ...rest);
      };
    }
    const originalFetch = window.fetch;
    window.fetch = (url, options) => {
      if (String(url).includes("fragment=1")) {
        options.signal.addEventListener("abort", () => window.viewerCounts.aborts++);
      }
      return originalFetch(url, options);
    };
  });
  const trigger = page.locator("a[data-quick-preview]:visible").first();
  const dialog = page.locator("#quick-preview-dialog");
  const loaded = () => page.waitForFunction(() =>
    document.querySelector("[data-qp-body] [data-pdf-status]")?.textContent.includes("第 1 / 2 页")
  );
  await trigger.focus();
  await trigger.press("Enter");
  await loaded();
  await dialog.locator("[data-qp-next]").click();
  await loaded();
  await dialog.locator("[data-qp-prev]").click();
  await loaded();
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => document.querySelector("[data-qp-body]").childElementCount === 0);
  const focused = await trigger.evaluate(el => el === document.activeElement);
  const counts = await page.evaluate(() => window.viewerCounts);
  return {errors, focused, counts, canvases: await dialog.locator("canvas").count()};
} finally {
  await ctx.close();
}
""",
            {"baseUrl": self.server.base_url},
            credentials=(self.contributor.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["focused"])
        self.assertEqual(result["canvases"], 0)
        self.assertEqual(result["counts"], {"media": 0, "jumps": 0, "aborts": 3})

    def test_passages_and_pdf_viewer_axe_wcag22_aa_and_zero_overflow(self) -> None:
        routes = [
            {
                "path": "/?q=quantum&view=passages",
                "label": "home-view-passages",
                "waitForSelector": ".passage-card",
            },
            {
                "path": f"/materials/{self.pdf_mat.pk}/?q=quantum",
                "label": "detail-pdf-viewer-matches",
                "waitForSelector": "[data-pdf-match-page]",
            },
        ]
        viewports = [
            VIEWPORT_MATRIX["desktop"],
            VIEWPORT_MATRIX["mobile"],
            VIEWPORT_MATRIX["mobile_xs"],
        ]
        contexts = [
            {
                "viewport": vp,
                "colorScheme": "dark" if scheme == "dark" else "light",
                "forcedColors": "active" if scheme == "forced-colors" else "none",
                "label": f"{vp[0]}x{vp[1]}-{scheme}",
            }
            for vp in viewports
            for scheme in CANONICAL_FULL_SCHEMES
        ]
        reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=routes,
            contexts=contexts,
            credentials=(self.contributor.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            check_overflow=True,
            test_case=self,
        )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)
