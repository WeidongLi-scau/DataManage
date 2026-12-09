import io
import unittest

from openpyxl import Workbook
from pypdf import PdfWriter

from tests.e2e.a11y_axe import (
    CANONICAL_FULL_SCHEMES,
    CANONICAL_FULL_VIEWPORTS,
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


def _make_multipage_pdf_bytes(num_pages: int = 3) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=400, height=560)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_multisheet_xlsx_bytes() -> bytes:
    wb = Workbook()
    ws0 = wb.active
    ws0.title = "Overview"
    ws0.append(["Metric", "Value"])
    ws0.append(["FirstSheetCell", 101])
    ws1 = wb.create_sheet(title="Details")
    ws1.append(["Item", "Status"])
    ws1.append(["SecondSheetCell", "Ready"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class C2RichPreviewsE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.manager = SeedFactory.create_user("c2_e2e_mgr", is_staff=True, must_change_password=False)

        from library.models import Material, MaterialAnnotation, UserAccountState

        UserAccountState.objects.filter(user=cls.manager).update(onboarding_dismissed=True)
        cls.group = SeedFactory.create_group(
            "C2 E2E Group",
            members=[cls.manager],
            managers=[cls.manager],
            created_by=cls.manager,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "C2_Preview_Dir", created_by=cls.manager)

        cls.mat_pdf, cls.ver_pdf = SeedFactory.create_material_with_version(
            title="C2 Multipage PDF Preview",
            tags="pdf, e2e",
            uploaded_by=cls.manager,
            groups=[cls.group],
            folder=cls.folder,
            record_type=Material.RecordType.PUBLICATION,
            file_name="c2_multipage.pdf",
            file_bytes=_make_multipage_pdf_bytes(3),
            extracted_text="Page 1 text\nPage 2 target\nPage 3 end",
        )
        MaterialAnnotation.objects.create(
            material=cls.mat_pdf,
            version=cls.ver_pdf,
            author=cls.manager,
            location_hint="第 2 页",
            body="Check formula on page 2",
            is_resolved=False,
        )

        md_body = (
            b"# C2 Math & Diagram\n\n"
            b"Inline math $a^2 + b^2 = c^2$ and display:\n\n"
            b"$$\n\\sum_{i=1}^{n} x_i\n$$\n\n"
            b"```mermaid\n"
            b"graph TD;\n"
            b"  Start-->Finish;\n"
            b"```\n"
        )
        cls.mat_md, _ = SeedFactory.create_material_with_version(
            title="C2 Markdown Math Mermaid",
            tags="markdown, math",
            uploaded_by=cls.manager,
            groups=[cls.group],
            folder=cls.folder,
            file_name="c2_diagram.md",
            file_bytes=md_body,
            extracted_text="C2 Math & Diagram",
        )

        cls.mat_xlsx, _ = SeedFactory.create_material_with_version(
            title="C2 Multisheet XLSX",
            tags="xlsx, table",
            uploaded_by=cls.manager,
            groups=[cls.group],
            folder=cls.folder,
            file_name="c2_sheets.xlsx",
            file_bytes=_make_multisheet_xlsx_bytes(),
            extracted_text="Overview FirstSheetCell Details SecondSheetCell",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_pdfjs_canvas_and_location_hint_jump(self) -> None:
        js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
try {
  const page = await ctx.newPage();
  const pageErrors = [];
  const consoleErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  await page.addInitScript(() => {
    window.__c2Csp = [];
    document.addEventListener('securitypolicyviolation', (e) => {
      window.__c2Csp.push(`${e.violatedDirective}:${e.blockedURI}`);
    });
  });

  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.pdfId}/`);

  await page.waitForSelector('[data-pdf-canvas]', { state: 'visible', timeout: 15000 });
  await page.waitForFunction(
    () => {
      const status = document.querySelector('[data-pdf-status]')?.textContent || '';
      const canvas = document.querySelector('[data-pdf-canvas]');
      return status.includes('第 1 / 3 页') && canvas && canvas.width > 0 && canvas.height > 0;
    },
    null,
    { timeout: 15000 },
  );

  const jumpSelector = '[data-pdf-jump-page="2"]';
  await page.waitForSelector(jumpSelector, { state: 'visible' });
  await page.click(jumpSelector);
  await page.waitForFunction(
    () => {
      const input = document.querySelector('[data-pdf-page-input]');
      const status = document.querySelector('[data-pdf-status]')?.textContent || '';
      return input && input.value === '2' && status.includes('第 2 / 3 页');
    },
    null,
    { timeout: 15000 },
  );

  const cspSeen = await page.evaluate(() => window.__c2Csp || []);
  return {
    pageErrors,
    consoleErrors,
    cspSeen,
    pageValue: await page.inputValue('[data-pdf-page-input]'),
    statusText: await page.textContent('[data-pdf-status]'),
  };
} finally {
  await ctx.close();
}
"""
        res = run_playwright_script(
            self,
            js,
            {
                "baseUrl": self.server.base_url,
                "pdfId": self.mat_pdf.pk,
            },
            credentials=(self.manager.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertEqual(res["pageErrors"], [])
        self.assertEqual(res["consoleErrors"], [])
        self.assertEqual(res["cspSeen"], [])
        self.assertEqual(res["pageValue"], "2")
        self.assertIn("第 2 / 3 页", res["statusText"])

    def test_katex_mathml_and_mermaid_opaque_iframe(self) -> None:
        js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
try {
  const page = await ctx.newPage();
  const pageErrors = [];
  const consoleErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  await page.addInitScript(() => {
    window.__c2Csp = [];
    document.addEventListener('securitypolicyviolation', (e) => {
      window.__c2Csp.push(`${e.violatedDirective}:${e.blockedURI}`);
    });
  });

  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.mdId}/`);

  await page.waitForFunction(
    () => document.querySelectorAll('[data-katex-rendered="1"] math').length >= 2,
    null,
    { timeout: 15000 },
  );

  const frameEl = page.locator('iframe.mermaid-diagram-frame').first();
  await frameEl.waitFor({ state: 'visible', timeout: 10000 });
  const sandboxAttr = await frameEl.getAttribute('sandbox');

  const frame = page.frameLocator('iframe.mermaid-diagram-frame').first();
  await frame.locator('[data-mermaid-container] svg').waitFor({ state: 'visible', timeout: 15000 });
  const svgCount = await frame.locator('[data-mermaid-container] svg').count();

  return {
    pageErrors,
    consoleErrors,
    cspSeen: await page.evaluate(() => window.__c2Csp || []),
    sandboxAttr,
    svgCount,
    mathCount: await page.locator('[data-katex-rendered="1"] math').count(),
  };
} finally {
  await ctx.close();
}
"""
        res = run_playwright_script(
            self,
            js,
            {
                "baseUrl": self.server.base_url,
                "mdId": self.mat_md.pk,
            },
            credentials=(self.manager.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertEqual(res["pageErrors"], [])
        self.assertEqual(res["consoleErrors"], [])
        self.assertEqual(res["cspSeen"], [])
        self.assertEqual(res["sandboxAttr"], "allow-scripts")
        self.assertGreaterEqual(res["mathCount"], 2)
        self.assertGreaterEqual(res["svgCount"], 1)

    def test_xlsx_sheet_switcher_js_and_no_js(self) -> None:
        js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
try {
  const page = await ctx.newPage();
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.xlsxId}/`);

  await page.waitForSelector('#xlsx-panel-0', { state: 'visible' });
  await page.click('[data-xlsx-tab="1"]');
  await page.waitForSelector('#xlsx-panel-1', { state: 'visible' });
  const jsText = await page.textContent('#xlsx-panel-1');
  const panel0Hidden = await page.locator('#xlsx-panel-0').evaluate((el) => el.hidden);

  // No-JS context check
  const noJsCtx = await browser.newContext({
    javaScriptEnabled: false,
    viewport: { width: 1280, height: 800 },
    storageState: helpers.storageState || undefined,
  });
  try {
    const noJsPage = await noJsCtx.newPage();
    await noJsPage.goto(`${payload.baseUrl}/materials/${payload.xlsxId}/`, { waitUntil: 'load' });
    await Promise.all([
      noJsPage.waitForNavigation({ waitUntil: 'load' }),
      noJsPage.click('nav[data-no-js-only] a[href="?sheet=1"]'),
    ]);
    const noJsText = await noJsPage.textContent('#xlsx-panel-1');
    const noJsHidden = await noJsPage.locator('#xlsx-panel-1').evaluate((el) => el.hidden);
    return { jsText, panel0Hidden, noJsText, noJsHidden };
  } finally {
    await noJsCtx.close();
  }
} finally {
  await ctx.close();
}
"""
        res = run_playwright_script(
            self,
            js,
            {
                "baseUrl": self.server.base_url,
                "xlsxId": self.mat_xlsx.pk,
            },
            credentials=(self.manager.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertTrue(res["panel0Hidden"])
        self.assertIn("SecondSheetCell", res["jsText"])
        self.assertFalse(res["noJsHidden"])
        self.assertIn("SecondSheetCell", res["noJsText"])

    def test_c2_preview_pages_axe_wcag_and_overflow(self) -> None:
        routes = [
            {"path": f"/materials/{self.mat_pdf.pk}/", "label": "c2-preview-pdf"},
            {"path": f"/materials/{self.mat_md.pk}/", "label": "c2-preview-md"},
            {"path": f"/materials/{self.mat_xlsx.pk}/", "label": "c2-preview-xlsx"},
            {"path": "/manage/bulk-metadata/", "label": "c2-manage-bulk-metadata"},
        ]
        contexts = [
            {
                "viewport": vp,
                "colorScheme": "dark" if scheme == "dark" else "light",
                "forcedColors": "active" if scheme == "forced-colors" else "none",
                "label": f"{vp[0]}x{vp[1]}-{scheme}",
            }
            for vp in CANONICAL_FULL_VIEWPORTS
            for scheme in CANONICAL_FULL_SCHEMES
        ]
        reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=routes,
            contexts=contexts,
            credentials=(self.manager.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            check_overflow=True,
            test_case=self,
        )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)
