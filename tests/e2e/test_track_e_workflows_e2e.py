"""Playwright E2E tests for Track E (E1–E4) workflows, PDF viewer, stats, match wizard, and a11y."""

from __future__ import annotations

import io
import unittest

from tests.e2e.a11y_axe import (
    DEFAULT_WCAG22_AA_TAGS,
    WAIT_FOR_SETTLED_ANIMATIONS_JS,
)
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
    run_node_playwright,
)
from tests.e2e.playwright_runner import AXE_MIN_JS_PATH

ensure_e2e_django()


def _make_multipage_pdf_bytes(page_texts: list[str]) -> bytes:
    """Create a valid multi-page PDF with Helvetica text streams parseable by pypdf and PDF.js."""
    objects: list[bytes] = []
    num_pages = len(page_texts)
    # 1: Catalog, 2: Pages, 3: Font, then pairs (Page, Content) starting at 4
    kids = " ".join(f"{4 + i * 2} 0 R" for i in range(num_pages))
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {num_pages} >>\nendobj\n".encode("ascii"))
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")

    for i, text in enumerate(page_texts):
        page_id = 4 + i * 2
        content_id = page_id + 1
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream_data = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1", errors="replace")
        objects.append(
            f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>\nendobj\n".encode("ascii")
        )
        objects.append(
            f"{content_id} 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream\nendobj\n"
        )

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
    buf.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return buf.getvalue()


class TrackEWorkflowsPlaywrightTests(unittest.TestCase):
    """Opaque-box Playwright E2E coverage for Track E (E1–E4)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from library.models import (
            Journal,
            Material,
            MaterialAnnotation,
            MaterialTextChunk,
            PublicationMetadata,
        )

        cls.server = LiveE2EServer(isolated=True).start()
        cls.user = SeedFactory.create_user(
            "tracke_e2e_user",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="研",
            last_name="赵",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "TrackE Lab",
            members=[cls.user],
            managers=[cls.user],
            created_by=cls.user,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "TrackE Papers", created_by=cls.user)
        cls.j_q1_a = Journal.objects.create(name="IEEE TPAMI", cas_partition="1区", ccf_rank="A")
        cls.j_q2_b = Journal.objects.create(name="PR Journal", cas_partition="Q2", ccf_rank="B")

        pdf_bytes = _make_multipage_pdf_bytes(
            [
                "Page 1 attention transformer study",
                "Page 2 attention ablation analysis",
                "Page 3 conclusion and future work",
            ]
        )
        cls.mat_pdf, cls.ver_pdf = SeedFactory.create_material_with_version(
            title="TrackE Attention Transformer Paper",
            description="PDF reader and citation E2E paper.",
            uploaded_by=cls.user,
            groups=[cls.group],
            folder=cls.folder,
            file_name="tracke-attention.pdf",
            file_bytes=pdf_bytes,
            preview_pdf_bytes=pdf_bytes,
            extracted_text=(
                "Page 1 attention transformer study\f"
                "Page 2 attention ablation analysis\f"
                "Page 3 conclusion and future work"
            ),
            record_type="publication",
            pub_kwargs={
                "authors": "Zhao, Yan",
                "author_role": PublicationMetadata.AuthorRole.FIRST,
                "journal": cls.j_q1_a,
                "publication_year": 2024,
                "doi": "10.1109/TRACKE.2024.1",
            },
        )
        MaterialTextChunk.objects.filter(version=cls.ver_pdf).delete()
        MaterialTextChunk.objects.create(
            version=cls.ver_pdf, seq=0, page_number=1, content="Page 1 attention transformer study"
        )
        MaterialTextChunk.objects.create(
            version=cls.ver_pdf, seq=1, page_number=2, content="Page 2 attention ablation analysis"
        )
        cls.ver_pdf.extraction_meta = {
            "reference_identifiers": {"dois": ["10.1000/ref.legacy.2019"], "arxiv_ids": []},
        }
        cls.ver_pdf.save(update_fields=["extraction_meta"])
        MaterialAnnotation.objects.create(
            material=cls.mat_pdf, author=cls.user, body="TrackE key reading note", location_hint="第 1 页"
        )

        # Older Q2/B publication for filter contrast + citation suggestion target
        cls.mat_old, _ = SeedFactory.create_material_with_version(
            title="TrackE Classical Q2 Baseline",
            description="Older 2019 paper.",
            uploaded_by=cls.user,
            groups=[cls.group],
            folder=cls.folder,
            file_name="tracke-old.txt",
            file_bytes=b"baseline text",
            record_type="publication",
            pub_kwargs={
                "authors": "Li, Wei",
                "journal": cls.j_q2_b,
                "publication_year": 2019,
                "doi": "10.1000/ref.legacy.2019",
            },
        )

        # has_file=0 publication for batch PDF match wizard E2E
        cls.mat_missing_pdf = Material.objects.create(
            title="TrackE Unattached Preprint",
            record_type=Material.RecordType.PUBLICATION,
            folder=cls.folder,
            uploaded_by=cls.user,
        )
        cls.mat_missing_pdf.groups.add(cls.group)
        PublicationMetadata.objects.create(
            material=cls.mat_missing_pdf,
            authors="Zhao, Yan",
            journal=cls.j_q1_a,
            publication_year=2025,
            doi="10.1000/unattached.2025",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_publications_filters_scoped_saved_filters_notes_stats_and_match_a11y(self) -> None:
        scenario_js = r"""
const fs = require("fs");
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
const axeSrc = fs.readFileSync(payload.axePath, "utf8");

const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const pageErrors = [];
const consoleErrors = [];
page.on("pageerror", (err) => pageErrors.push(err.message));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
  });
});

async function assertAxeAndNoOverflow(urlPath, viewports) {
  for (const vp of viewports) {
    await page.setViewportSize(vp);
    await page.goto(`${payload.baseUrl}${urlPath}`, { waitUntil: "networkidle" });
    await page.evaluate(settleAnimations);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    if (overflow > 0) {
      throw new Error(`Overflow ${overflow}px on ${urlPath} at ${vp.width}x${vp.height}`);
    }
    await page.evaluate(axeSrc);
    const axe = await page.evaluate(
      async (tags) => await window.axe.run(document, { runOnly: { type: "tag", values: tags }, iframes: false }),
      payload.wcagTags
    );
    const bad = (axe.violations || []).filter((v) => v.impact === "critical" || v.impact === "serious");
    if (bad.length > 0) {
      throw new Error(`axe violations on ${urlPath} (${vp.width}x${vp.height}): ${JSON.stringify(bad.map((v) => v.id))}`);
    }
  }
}

try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  // 1. /publications/ filtering by cas_partition, ccf_rank, year_from + scoped SavedFilter isolation from /
  await page.goto(`${payload.baseUrl}/publications/?cas_partition=1%E5%8C%BA&ccf_rank=A&year_from=2023`, {
    waitUntil: "networkidle",
  });
  const pubText = await page.locator("main").textContent();
  if (!pubText.includes("TrackE Attention Transformer Paper") || pubText.includes("TrackE Classical Q2 Baseline")) {
    throw new Error(`Publications filter mismatch: ${pubText.slice(0, 400)}`);
  }

  // Save a scoped publications filter via the quick/form disclosure
  const saveSummary = page.locator("[data-save-filter-disclosure] summary");
  if ((await saveSummary.count()) > 0) {
    await saveSummary.click();
    await page.fill("#save-filter-name", "PubScopeQ1A");
    await Promise.all([
      page.waitForResponse((r) => r.url().includes("/filters/saved/") && r.status() < 400).catch(() => null),
      page.locator('[data-save-filter-form] button[type="submit"]').click(),
    ]);
    await page.waitForTimeout(150);
  }

  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  const homeHasPubPreset = await page.evaluate(() =>
    Array.from(document.querySelectorAll("[data-preset-chip], .preset-chip")).some((el) =>
      (el.textContent || "").includes("PubScopeQ1A")
    )
  );
  if (homeHasPubPreset) {
    throw new Error("Scoped publications SavedFilter leaked into home / preset bar!");
  }

  // 2. Detail page: notes.md export link & library reference citation candidate
  await page.goto(`${payload.baseUrl}/materials/${payload.matPdfId}/`, { waitUntil: "networkidle" });
  const detailText = await page.locator("main").textContent();
  if (!detailText.includes("TrackE Classical Q2 Baseline")) {
    throw new Error("Expected library citation candidate missing from detail page");
  }
  const notesHref = await page.locator('a[href*="notes.md"]').first().getAttribute("href");
  const notesResp = await page.request.get(`${payload.baseUrl}${notesHref}`);
  if (notesResp.status() !== 200 || !(await notesResp.text()).includes("TrackE key reading note")) {
    throw new Error(`Reading notes export failed: status=${notesResp.status()}`);
  }

  // 3. /publications/stats/: native SVG, single aria-current="page", 4-viewport 0px overflow & axe
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto(`${payload.baseUrl}/publications/stats/?year_from=2024`, { waitUntil: "networkidle" });
  const statsChecks = await page.evaluate(() => ({
    svgCount: document.querySelectorAll("main svg").length,
    ariaCurrentCount: document.querySelectorAll('[aria-current="page"]').length,
  }));
  if (statsChecks.svgCount < 1 || statsChecks.ariaCurrentCount !== 1) {
    throw new Error(`Stats page checks failed: ${JSON.stringify(statsChecks)}`);
  }
  await assertAxeAndNoOverflow("/publications/stats/", [
    { width: 320, height: 640 },
    { width: 390, height: 844 },
    { width: 1280, height: 800 },
    { width: 1440, height: 900 },
  ]);

  // 4. /publications/match-pdfs/: single aria-current="page", axe/overflow, and 2-step PDF attach
  await assertAxeAndNoOverflow("/publications/match-pdfs/", [
    { width: 390, height: 844 },
    { width: 1280, height: 800 },
  ]);
  await page.setViewportSize({ width: 1280, height: 800 });
  const matchAriaCount = await page.locator('[aria-current="page"]').count();
  if (matchAriaCount !== 1) {
    throw new Error(`Expected single aria-current="page" on match-pdfs, got ${matchAriaCount}`);
  }
  await page.setInputFiles('input[type="file"][name="pdf_files"]', {
    name: "unattached-2025.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from(payload.attachPdfBase64, "base64"),
  });
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.locator('form[aria-labelledby="match-pdf-page-title"] button[type="submit"]').click(),
  ]);
  await page.waitForSelector('form[data-match-confirm-form]');
  await page.selectOption('select[name="match_pdf_0"]', String(payload.matMissingPdfId), { force: true });
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.locator('button[data-match-confirm-submit]').click(),
  ]);

  const cspViolations = await page.evaluate(() => window.__cspViolations || []);
  if (pageErrors.length || consoleErrors.length || cspViolations.length) {
    throw new Error(`Errors observed: page=${JSON.stringify(pageErrors)} console=${JSON.stringify(consoleErrors)} csp=${JSON.stringify(cspViolations)}`);
  }
  return { ok: true };
} finally {
  await ctx.close();
}
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        import base64

        attach_pdf_b64 = base64.b64encode(make_pdf_bytes("DOI: 10.1000/unattached.2025")).decode("ascii")
        res = run_node_playwright(
            self,
            scenario_js,
            payload={
                "baseUrl": self.server.base_url,
                "username": self.user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "matPdfId": self.mat_pdf.pk,
                "matMissingPdfId": self.mat_missing_pdf.pk,
                "attachPdfBase64": attach_pdf_b64,
                "axePath": str(AXE_MIN_JS_PATH),
                "wcagTags": list(DEFAULT_WCAG22_AA_TAGS),
            },
            include_axe=True,
        )
        self.assertTrue(res.get("ok"))
        self.mat_missing_pdf.refresh_from_db()
        self.assertIsNotNone(self.mat_missing_pdf.current_version_id)

    def test_pdf_reader_drawers_rotation_scroll_highlight_and_workbench_resume(self) -> None:
        scenario_js = r"""
const fs = require("fs");
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
const axeSrc = fs.readFileSync(payload.axePath, "utf8");

const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const pageErrors = [];
const consoleErrors = [];
page.on("pageerror", (err) => pageErrors.push(err.message));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
  });
});

try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  await page.goto(`${payload.baseUrl}/materials/${payload.matPdfId}/?q=attention`, {
    waitUntil: "networkidle",
  });
  await page.waitForSelector('[data-pdf-viewer][data-pdf-render-state="ready"]', { timeout: 15000 });
  await page.evaluate(settleAnimations);

  // 1. Overlay highlight canvas exists & has dimensions
  const canvasSizes = await page.evaluate(() => {
    const main = document.querySelector("[data-pdf-canvas]");
    const overlay = document.querySelector("[data-pdf-overlay-canvas]");
    return {
      mainW: main?.width || 0,
      mainH: main?.height || 0,
      overlayW: overlay?.width || 0,
      overlayH: overlay?.height || 0,
    };
  });
  if (canvasSizes.mainW <= 0 || canvasSizes.overlayW <= 0) {
    throw new Error(`Expected rendered PDF & overlay canvases, got ${JSON.stringify(canvasSizes)}`);
  }

  // 2. Text excerpt drawer: open -> populated text -> Escape closes & restores focus
  await page.locator("[data-pdf-text-toggle]").click();
  await page.waitForFunction(() => {
    const d = document.querySelector("[data-pdf-text-drawer]");
    const b = document.querySelector("[data-pdf-text-body]");
    return d && !d.hidden && b && b.value.includes("attention");
  });
  await page.locator("[data-pdf-text-drawer]").press("Escape");
  const afterEsc = await page.evaluate(() => ({
    drawerHidden: Boolean(document.querySelector("[data-pdf-text-drawer]")?.hidden),
    focusedToggle: document.activeElement === document.querySelector("[data-pdf-text-toggle]"),
  }));
  if (!afterEsc.drawerHidden || !afterEsc.focusedToggle) {
    throw new Error(`Text drawer Escape behavior failed: ${JSON.stringify(afterEsc)}`);
  }

  // 3. 90-degree rotation swaps canvas aspect ratio (fit-width holds width steady while height changes)
  await page.locator("[data-pdf-rotate-cw]").click();
  await page.waitForFunction(
    (origH) => {
      const c = document.querySelector("[data-pdf-canvas]");
      return c && c.height > 0 && c.height !== origH;
    },
    canvasSizes.mainH
  );
  await page.locator("[data-pdf-rotate-ccw]").click();
  await page.waitForTimeout(100);

  // 4. Thumbnail sidebar open + axe check + jump to page 2
  await page.locator("[data-pdf-thumbs-toggle]").click();
  await page.waitForSelector('[data-pdf-thumb-page="2"]');

  await page.evaluate(axeSrc);
  const axeOpen = await page.evaluate(
    async (tags) => await window.axe.run(document, { runOnly: { type: "tag", values: tags }, iframes: false }),
    payload.wcagTags
  );
  const blocking = (axeOpen.violations || []).filter((v) => v.impact === "critical" || v.impact === "serious");
  if (blocking.length > 0) {
    throw new Error(`axe violations with PDF drawers open: ${JSON.stringify(blocking.map((v) => v.id))}`);
  }

  const syncPromise = page.waitForResponse(
    (r) => r.url().includes("/reading-progress/") && r.request().method() === "POST" && r.status() === 200,
    { timeout: 10000 }
  );
  await page.locator('[data-pdf-thumb-page="2"]').click();
  await syncPromise;

  // 5. Scroll mode toggle (single <-> continuous)
  await page.locator("[data-pdf-scroll-mode-toggle]").click();
  await page.waitForSelector("[data-pdf-page-slot]");

  // 6. Navigate to /workbench/ -> verify persisted "读至第 2 页 · 续读" card
  await page.goto(`${payload.baseUrl}/workbench/`, { waitUntil: "networkidle" });
  const wbHtml = await page.locator("#wb-continue-reading").textContent();
  if (!wbHtml.includes("读至第 2 页 · 续读")) {
    throw new Error(`Expected workbench resume badge for page 2, got: ${wbHtml}`);
  }

  const cspViolations = await page.evaluate(() => window.__cspViolations || []);
  if (pageErrors.length || consoleErrors.length || cspViolations.length) {
    throw new Error(`Errors observed: page=${JSON.stringify(pageErrors)} console=${JSON.stringify(consoleErrors)} csp=${JSON.stringify(cspViolations)}`);
  }
  return { ok: true };
} finally {
  await ctx.close();
}
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        res = run_node_playwright(
            self,
            scenario_js,
            payload={
                "baseUrl": self.server.base_url,
                "username": self.user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "matPdfId": self.mat_pdf.pk,
                "axePath": str(AXE_MIN_JS_PATH),
                "wcagTags": list(DEFAULT_WCAG22_AA_TAGS),
            },
            include_axe=True,
        )
        self.assertTrue(res.get("ok"))
