"""Opaque-box E2E tests for Phase 3 F7 (Multi-Format Preview), F8 (Batch BibTeX & Bulk Citations), and F9 (Annotations & Relations)."""

from __future__ import annotations

import json
import unittest

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_bibtex_str,
    make_jpeg_bytes,
    make_pdf_bytes,
    make_pptx_bytes,
    make_text_bytes,
    make_webp_bytes,
    make_xlsx_bytes,
    make_zip_bytes,
    run_node_playwright,
)

ensure_e2e_django()


class F7MultiFormatPreviewE2ETests(unittest.TestCase):
    """Tier 1 & Tier 2 E2E tests for F7 (Multi-Format Safe Preview, Text View, & Desktop Resizer)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.user = SeedFactory.create_user(
            "f7_user",
            password=DEFAULT_E2E_PASSWORD,
            first_name="预",
            last_name="览",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "F7 多格式预览组",
            members=[cls.user],
            managers=[cls.user],
            with_default_folder=True,
            created_by=cls.user,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "F7 预览目录", created_by=cls.user)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1 (5)
    # ------------------------------------------------------------------

    def test_f7_t1_image_previews_jpg_jpeg_webp_headers_and_render(self) -> None:
        from library.models import Material

        jpg_bytes = make_jpeg_bytes(40, 30, (20, 100, 200))
        jpeg_bytes = make_jpeg_bytes(48, 36, (180, 60, 40))
        webp_bytes = make_webp_bytes(44, 32, (30, 150, 90))

        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            up = client.upload_files(
                files=[
                    ("img_one.jpg", jpg_bytes, "image/jpeg"),
                    ("img_two.jpeg", jpeg_bytes, "image/jpeg"),
                    ("img_three.webp", webp_bytes, "image/webp"),
                ],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "folder": str(self.folder.pk),
                },
            )
            self.assertEqual(up.status_code, 200)

            mat_jpg = Material.objects.get(title="img_one", current_version__extension=".jpg")
            mat_jpeg = Material.objects.get(title="img_two", current_version__extension=".jpeg")
            mat_webp = Material.objects.get(title="img_three", current_version__extension=".webp")

            for mat, expected_ctype, expected_bytes in (
                (mat_jpg, "image/jpeg", jpg_bytes),
                (mat_jpeg, "image/jpeg", jpeg_bytes),
                (mat_webp, "image/webp", webp_bytes),
            ):
                detail = client.get(f"/materials/{mat.pk}/")
                self.assertEqual(detail.status_code, 200)
                self.assertIn("data-preview-img", detail.text)
                self.assertIn(f"/materials/{mat.pk}/preview/content/", detail.text)

                preview_page = client.get(f"/materials/{mat.pk}/preview/")
                self.assertEqual(preview_page.status_code, 200)
                self.assertIn("<img", preview_page.text)

                content_resp = client.get(f"/materials/{mat.pk}/preview/content/")
                self.assertEqual(content_resp.status_code, 200)
                self.assertEqual(content_resp.headers.get("Content-Type"), expected_ctype)
                self.assertEqual(content_resp.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(content_resp.headers.get("Cache-Control"), "private, no-store")
                csp = content_resp.headers.get("Content-Security-Policy", "")
                self.assertIn("default-src 'none'", csp)
                self.assertIn("frame-ancestors 'self'", csp)
                self.assertEqual(content_resp.content, expected_bytes)
        finally:
            client.close()

        # Verify real image decode & rendering in Chromium
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);
for (const matId of payload.matIds) {
  await page.goto(`${payload.baseUrl}/materials/${matId}/`, { waitUntil: "networkidle" });
  await page.waitForFunction(
    () => {
      const img = document.querySelector("[data-preview-img]");
      return Boolean(img && img.complete && img.naturalWidth > 0);
    },
    null,
    { timeout: 10000 }
  );
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "matIds": [mat_jpg.pk, mat_jpeg.pk, mat_webp.pk],
            },
        )

    def test_f7_t1_markdown_preview_safe_formatting_and_extracted_text(self) -> None:
        from library.models import Material

        md_source = (
            "# F7 Markdown Heading\n\n"
            "- Alpha item\n"
            "- Beta **bold** item\n\n"
            "| Metric | Score |\n| --- | --- |\n| F1 | 0.96 |\n\n"
            "```python\nprint('hello f7')\n```\n\n"
            "[Reference](https://example.org/f7-paper)\n"
        )
        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            up = client.upload_files(
                files=[("notes_f7.md", make_text_bytes(md_source), "text/markdown")],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "folder": str(self.folder.pk),
                },
            )
            self.assertEqual(up.status_code, 200)
            mat = Material.objects.get(title="notes_f7", current_version__extension=".md")
            self.assertIn("F7 Markdown Heading", mat.current_version.extracted_text)

            detail = client.get(f"/materials/{mat.pk}/")
            self.assertEqual(detail.status_code, 200)
            self.assertIn("markdown-preview", detail.text)
            self.assertIn("<h1>F7 Markdown Heading</h1>", detail.text)
            self.assertIn("<ul>", detail.text)
            self.assertIn("<table>", detail.text)
            self.assertIn("<pre><code", detail.text)
            self.assertIn("https://example.org/f7-paper", detail.text)

            preview = client.get(f"/materials/{mat.pk}/preview/")
            self.assertEqual(preview.status_code, 200)
            self.assertIn("<h1>F7 Markdown Heading</h1>", preview.text)
        finally:
            client.close()

    def test_f7_t1_code_and_structured_text_previews(self) -> None:
        from library.models import Material

        samples = [
            ("plain_f7.txt", "Plain text F7 payload line 1\nline 2\n", "text/plain", "Plain text F7 payload"),
            ("table_f7.csv", "Name,Value,Unit\nLaser,1550,nm\nPower,12.5,mW\n", "text/csv", "1550"),
            ("config_f7.json", json.dumps({"experiment": "f7", "epochs": 50}, indent=2), "application/json", "epochs"),
            ("params_f7.yaml", "learning_rate: 0.001\noptimizer: adamw\n", "application/yaml", "adamw"),
            ("script_f7.py", "def compute_loss(x):\n    return x * 2\n", "text/x-python", "compute_loss"),
            (
                "paper_f7.tex",
                "\\section{Introduction}\nQuantum optics experiment.\n",
                "application/x-tex",
                "Quantum optics",
            ),
        ]
        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            up = client.upload_files(
                files=[(name, make_text_bytes(body), ctype) for name, body, ctype, _ in samples],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "folder": str(self.folder.pk),
                },
            )
            self.assertEqual(up.status_code, 200)

            for name, _, _, marker in samples:
                stem, ext = name.rsplit(".", 1)
                mat = Material.objects.get(title=stem, current_version__extension=f".{ext}")
                detail = client.get(f"/materials/{mat.pk}/")
                self.assertEqual(detail.status_code, 200)
                self.assertIn(marker, detail.text)
                if ext == "csv":
                    self.assertIn("csv-preview-table", detail.text)
                    self.assertIn('<th scope="col">Name</th>', detail.text)
                else:
                    self.assertIn("code-preview", detail.text)

                content = client.get(f"/materials/{mat.pk}/preview/content/")
                self.assertEqual(content.status_code, 200)
                self.assertEqual(content.headers.get("Content-Type"), "text/plain; charset=utf-8")
                self.assertEqual(content.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(content.headers.get("Cache-Control"), "private, no-store")
                self.assertIn("default-src 'none'", content.headers.get("Content-Security-Policy", ""))
                self.assertIn(marker, content.text)
        finally:
            client.close()

    def test_f7_t1_office_pptx_and_xlsx_sandboxed_pdf_preview(self) -> None:
        from library.models import Material

        pptx_bytes = make_pptx_bytes("F7 Deck Title", "F7 Slide Body Content")
        xlsx_bytes = make_xlsx_bytes([["Metric", "Score"], ["F7Accuracy", "99.4"]])

        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            up = client.upload_files(
                files=[
                    (
                        "deck_f7.pptx",
                        pptx_bytes,
                        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    ),
                    (
                        "sheet_f7.xlsx",
                        xlsx_bytes,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    ),
                ],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "folder": str(self.folder.pk),
                },
            )
            self.assertEqual(up.status_code, 200)

            pptx_mat = Material.objects.get(title="deck_f7", current_version__extension=".pptx")
            xlsx_mat = Material.objects.get(title="sheet_f7", current_version__extension=".xlsx")

            self.assertTrue(bool(pptx_mat.current_version.preview_file))
            self.assertTrue(bool(xlsx_mat.current_version.preview_file))
            self.assertIn("F7 Deck Title", pptx_mat.current_version.extracted_text)
            self.assertIn("F7Accuracy", xlsx_mat.current_version.extracted_text)

            # .pptx keeps sandboxed LibreOffice PDF iframe preview; .xlsx renders native bounded HTML sheet table (R6 C2.3).
            detail_pptx = client.get(f"/materials/{pptx_mat.pk}/")
            self.assertEqual(detail_pptx.status_code, 200)
            self.assertIn("<iframe", detail_pptx.text)
            self.assertIn(f"/materials/{pptx_mat.pk}/preview/content/", detail_pptx.text)

            preview_pptx = client.get(f"/materials/{pptx_mat.pk}/preview/")
            self.assertEqual(preview_pptx.status_code, 200)
            self.assertIn("<iframe", preview_pptx.text)

            pdf_resp = client.get(f"/materials/{pptx_mat.pk}/preview/content/")
            self.assertEqual(pdf_resp.status_code, 200)
            self.assertEqual(pdf_resp.headers.get("Content-Type"), "application/pdf")
            self.assertEqual(pdf_resp.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(pdf_resp.headers.get("Cache-Control"), "private, no-store")
            csp = pdf_resp.headers.get("Content-Security-Policy", "")
            self.assertIn("default-src 'none'", csp)
            self.assertIn("frame-ancestors 'self'", csp)
            self.assertTrue(pdf_resp.content.startswith(b"%PDF-"))

            detail_xlsx = client.get(f"/materials/{xlsx_mat.pk}/")
            self.assertEqual(detail_xlsx.status_code, 200)
            self.assertIn("xlsx-preview-shell", detail_xlsx.text)
            self.assertIn("F7Accuracy", detail_xlsx.text)
            preview_xlsx = client.get(f"/materials/{xlsx_mat.pk}/preview/")
            self.assertEqual(preview_xlsx.status_code, 200)
            self.assertIn("xlsx-preview-shell", preview_xlsx.text)
            self.assertIn("F7Accuracy", preview_xlsx.text)
        finally:
            client.close()

    def test_f7_t1_toggle_original_vs_text_view_and_resizer_width(self) -> None:
        mat, _ = SeedFactory.create_material_with_version(
            title="F7 Toggle & Resizer Material",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            file_name="toggle_resizer.md",
            file_bytes=make_text_bytes("# Toggle Heading\n\nParagraph text for extracted view."),
            extracted_text="# Toggle Heading\n\nParagraph text for extracted view.",
        )

        # Verify no-JS ?view=text first
        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            nojs_text_resp = client.get(f"/materials/{mat.pk}/?view=text")
            self.assertEqual(nojs_text_resp.status_code, 200)
            self.assertIn(
                'id="panel-preview-original" role="tabpanel" aria-labelledby="tab-preview-original" data-preview-panel="original" hidden',
                nojs_text_resp.text,
            )
            self.assertIn(
                'id="panel-preview-text" role="tabpanel" aria-labelledby="tab-preview-text" data-preview-panel="text">',
                nojs_text_resp.text,
            )
        finally:
            client.close()

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (e) => pageErrors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/materials/${payload.materialId}/`, { waitUntil: "networkidle" });

const origTab = page.locator('[data-preview-mode="original"]');
const textTab = page.locator('[data-preview-mode="text"]');
const origPanel = page.locator('[data-preview-panel="original"]');
const textPanel = page.locator('[data-preview-panel="text"]');

if (!(await origPanel.isVisible()) || (await textPanel.isVisible())) {
  throw new Error("Expected original panel visible and text panel hidden initially");
}

await textTab.click();
if ((await textTab.getAttribute("aria-selected")) !== "true" || !(await textPanel.isVisible()) || (await origPanel.isVisible())) {
  throw new Error("Clicking text view tab did not switch panel");
}
await page.waitForSelector('#panel-preview-text[data-text-loaded="1"]');
const extracted = await page.locator("#extracted-text-body").textContent();
if (!extracted.includes("Paragraph text for extracted view.")) {
  throw new Error("Extracted text body missing expected text");
}

await origTab.click();
if ((await origTab.getAttribute("aria-selected")) !== "true" || !(await origPanel.isVisible()) || (await textPanel.isVisible())) {
  throw new Error("Clicking original view tab did not switch back");
}

// Drag [data-detail-resizer] left by 90px to widen inspector
const resizer = page.locator("[data-detail-resizer]");
const box = await resizer.boundingBox();
if (!box) throw new Error("Expected desktop resizer to have a bounding box at 1280x800");
const startX = box.x + box.width / 2;
const startY = Math.min(box.y + box.height / 2, box.y + 200, 700);
await page.mouse.move(startX, startY);
await page.mouse.down();
await page.mouse.move(startX - 90, startY, { steps: 5 });
await page.mouse.up();

const savedWidth = await page.evaluate(() => localStorage.getItem("teaminfo:detail-inspector-width"));
const ariaVal = await resizer.getAttribute("aria-valuenow");
if (!savedWidth || Number(savedWidth) <= 344 || savedWidth !== ariaVal) {
  throw new Error(`Expected widened persisted width > 344, got saved=${savedWidth}, aria=${ariaVal}`);
}

await page.reload({ waitUntil: "networkidle" });
const persistedAfterReload = await page.locator("[data-detail-resizer]").getAttribute("aria-valuenow");
if (persistedAfterReload !== savedWidth) {
  throw new Error(`Expected inspector width ${savedWidth} after reload, got ${persistedAfterReload}`);
}
if (pageErrors.length) throw new Error(`Page errors: ${pageErrors.join("; ")}`);
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "materialId": mat.pk,
            },
        )

    # ------------------------------------------------------------------
    # Tier 2 (5)
    # ------------------------------------------------------------------

    def test_f7_t2_markdown_xss_payloads_stripped(self) -> None:
        from library.models import Material

        xss_md = (
            "# Safe Heading\n\n"
            '<script>window.__xssExecuted = "script";</script>\n'
            '<img src="x" onerror="window.__xssExecuted = \'img\'">\n'
            '<a href="javascript:alert(1)">BadLink</a>\n'
            '<iframe src="https://evil.example.com/frame"></iframe>\n'
            '<div style="color:red">Styled</div>\n'
            "<svg onload=\"window.__xssExecuted = 'svg'\"></svg>\n"
        )
        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            up = client.upload_files(
                files=[("xss_probe.md", make_text_bytes(xss_md), "text/markdown")],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "folder": str(self.folder.pk),
                },
            )
            self.assertEqual(up.status_code, 200)
            mat = Material.objects.get(title="xss_probe", current_version__extension=".md")
        finally:
            client.close()

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
let dialogFired = false;
page.on("dialog", async (d) => { dialogFired = true; await d.dismiss(); });

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

for (const route of [`/materials/${payload.materialId}/`, `/materials/${payload.materialId}/preview/`]) {
  await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const audit = await page.evaluate(() => {
    const md = document.querySelector(".markdown-preview");
    if (!md) return { missing: true };
    return {
      missing: false,
      xssFlag: window.__xssExecuted || null,
      dangerousCount: md.querySelectorAll("script, iframe, object, embed, svg, [onerror], [onload], [style]").length,
      badLinks: Array.from(md.querySelectorAll("a")).filter((a) => (a.getAttribute("href") || "").toLowerCase().startsWith("javascript:")).length,
      html: md.innerHTML,
    };
  });
  if (audit.missing) throw new Error(`Missing .markdown-preview on ${route}`);
  if (audit.xssFlag !== null || audit.dangerousCount > 0 || audit.badLinks > 0 || dialogFired) {
    throw new Error(`XSS sanitization failed on ${route}: ${JSON.stringify(audit)}`);
  }
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "materialId": mat.pk,
            },
        )

    def test_f7_t2_polyglot_or_corrupt_image_magic_bytes_rejected(self) -> None:
        from library.models import Material

        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            up = client.upload_files(
                files=[
                    ("polyglot.jpg", b"<html><script>alert(1)</script></html>", "image/jpeg"),
                    ("corrupt.webp", b"RIFF\x10\x00\x00\x00WEBPcorruptedbytes", "image/webp"),
                ],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "folder": str(self.folder.pk),
                },
            )
            self.assertEqual(up.status_code, 200)

            for stem, ext in (("polyglot", ".jpg"), ("corrupt", ".webp")):
                mat = Material.objects.get(title=stem, current_version__extension=ext)
                self.assertEqual(mat.current_version.status, "failed")

                detail = client.get(f"/materials/{mat.pk}/")
                self.assertEqual(detail.status_code, 200)
                self.assertIn("当前版本无法生成在线预览", detail.text)
                self.assertNotIn("data-preview-img", detail.text)

                self.assertEqual(client.get(f"/materials/{mat.pk}/preview/content/").status_code, 404)
                prev = client.get(f"/materials/{mat.pk}/preview/", allow_redirects=False)
                self.assertEqual(prev.status_code, 302)
                self.assertIn(f"/materials/{mat.pk}/", prev.headers.get("Location", ""))
        finally:
            client.close()

    def test_f7_t2_oversize_text_and_csv_row_cap_enforced(self) -> None:
        from django.conf import settings

        max_bytes = int(getattr(settings, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024))
        max_rows = int(getattr(settings, "PREVIEW_CSV_MAX_ROWS", 500))

        big_payload = ("A" * 1023 + "\n") * ((max_bytes // 1024) + 5)
        big_bytes = big_payload.encode("utf-8")
        self.assertGreater(len(big_bytes), max_bytes)

        csv_lines = ["id,label"] + [f"{i},row_{i}" for i in range(1, max_rows + 55)]
        csv_bytes = ("\n".join(csv_lines) + "\n").encode("utf-8")

        big_mat, _ = SeedFactory.create_material_with_version(
            title="F7 Oversize Text Cap",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            file_name="oversize_f7.txt",
            file_bytes=big_bytes,
        )
        csv_mat, _ = SeedFactory.create_material_with_version(
            title="F7 CSV Row Cap",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            file_name="big_table_f7.csv",
            file_bytes=csv_bytes,
        )

        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            big_detail = client.get(f"/materials/{big_mat.pk}/")
            self.assertEqual(big_detail.status_code, 200)
            self.assertIn("preview-truncation-banner", big_detail.text)
            big_content = client.get(f"/materials/{big_mat.pk}/preview/content/")
            self.assertEqual(big_content.status_code, 200)
            self.assertLessEqual(len(big_content.content), max_bytes)
            self.assertEqual(client.get(f"/materials/{big_mat.pk}/download/").content, big_bytes)

            csv_detail = client.get(f"/materials/{csv_mat.pk}/")
            self.assertEqual(csv_detail.status_code, 200)
            self.assertIn("preview-truncation-banner", csv_detail.text)
            table_start = csv_detail.text.index('<table class="csv-preview-table">')
            table_end = csv_detail.text.index("</table>", table_start)
            csv_table_html = csv_detail.text[table_start:table_end]
            self.assertIn("row_100", csv_table_html)
            self.assertEqual(csv_table_html.count("<tr>"), 101)
            # Last paginated page (5 x 100 = 500) contains row_500 and still truncates row_501+
            csv_last_page = client.get(f"/materials/{csv_mat.pk}/?tpage=5")
            self.assertEqual(csv_last_page.status_code, 200)
            last_start = csv_last_page.text.index('<table class="csv-preview-table">')
            last_end = csv_last_page.text.index("</table>", last_start)
            last_table_html = csv_last_page.text[last_start:last_end]
            self.assertIn(f"row_{max_rows}", last_table_html)
            self.assertNotIn(f"row_{max_rows + 1}", last_table_html)
            self.assertEqual(last_table_html.count("<tr>"), 101)
            self.assertEqual(client.get(f"/materials/{csv_mat.pk}/download/").content, csv_bytes)
        finally:
            client.close()

    def test_f7_t2_malformed_office_or_zip_bomb_pptx_xlsx_fails_safely(self) -> None:
        from library.models import Material

        corrupt_pptx = b"not-a-valid-zip-or-pptx-archive"
        bomb_entries = {f"junk/entry_{i:04d}.txt": b"x" for i in range(5005)}
        bomb_entries["xl/workbook.xml"] = b"<workbook/>"
        bomb_xlsx = make_zip_bytes(bomb_entries)

        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            up = client.upload_files(
                files=[
                    (
                        "corrupt_f7.pptx",
                        corrupt_pptx,
                        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    ),
                    (
                        "bomb_f7.xlsx",
                        bomb_xlsx,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    ),
                ],
                data={
                    "record_type": "material",
                    "groups": [str(self.group.pk)],
                    "folder": str(self.folder.pk),
                },
            )
            self.assertEqual(up.status_code, 200)

            for stem, ext, orig_bytes in (
                ("corrupt_f7", ".pptx", corrupt_pptx),
                ("bomb_f7", ".xlsx", bomb_xlsx),
            ):
                mat = Material.objects.get(title=stem, current_version__extension=ext)
                self.assertEqual(mat.current_version.status, "failed")
                self.assertFalse(bool(mat.current_version.preview_file))

                detail = client.get(f"/materials/{mat.pk}/")
                self.assertEqual(detail.status_code, 200)
                self.assertIn("detail-failed-banner", detail.text)
                self.assertIn("当前版本无法生成在线预览", detail.text)
                self.assertNotIn("Traceback", detail.text)
                self.assertNotIn("ValueError", detail.text)

                self.assertEqual(client.get(f"/materials/{mat.pk}/preview/content/").status_code, 404)
                dl = client.get(f"/materials/{mat.pk}/download/")
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(dl.content, orig_bytes)
        finally:
            client.close()

    def test_f7_t2_resizer_keyboard_a11y_and_320px_clamp(self) -> None:
        mat, _ = SeedFactory.create_material_with_version(
            title="F7 Keyboard Resizer & Clamp",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            file_name="clamp.txt",
            file_bytes=make_text_bytes("resizer clamp test"),
        )
        scenario_js = r"""
const ctxDesktop = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctxDesktop.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/materials/${payload.materialId}/`, { waitUntil: "networkidle" });
const resizer = page.locator("[data-detail-resizer]");
await resizer.focus();
for (let i = 0; i < 10; i++) {
  await page.keyboard.press("Shift+ArrowLeft");
}
const maxVal = Number(await resizer.getAttribute("aria-valuenow"));
const maxBound = Number(await resizer.getAttribute("aria-valuemax"));
if (maxVal > 520 || maxVal !== maxBound) {
  throw new Error(`Expected upper clamp <= 520 and equal to aria-valuemax (${maxBound}), got ${maxVal}`);
}

for (let i = 0; i < 15; i++) {
  await page.keyboard.press("Shift+ArrowRight");
}
const minVal = Number(await resizer.getAttribute("aria-valuenow"));
if (minVal !== 280) {
  throw new Error(`Expected lower clamp at 280, got ${minVal}`);
}

await page.keyboard.press("Home");
const resetVal = Number(await resizer.getAttribute("aria-valuenow"));
if (resetVal !== 344) {
  throw new Error(`Expected Home key reset to 344, got ${resetVal}`);
}
await ctxDesktop.close();

// 320x640 mobile: resizer hidden & zero horizontal overflow
const ctxMob = await browser.newContext({ viewport: { width: 320, height: 640 }, hasTouch: true });
const mobPage = await ctxMob.newPage();
await mobPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await mobPage.fill('input[name="username"]', payload.username);
await mobPage.fill('input[name="password"]', payload.password);
await Promise.all([
  mobPage.waitForURL((u) => !u.pathname.includes("/login/")),
  mobPage.click('button[type="submit"]'),
]);
await mobPage.goto(`${payload.baseUrl}/materials/${payload.materialId}/`, { waitUntil: "networkidle" });
const mobState = await mobPage.evaluate(() => {
  const r = document.querySelector("[data-detail-resizer]");
  return {
    hidden: r ? r.hidden : true,
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  };
});
if (!mobState.hidden || mobState.scrollWidth > mobState.innerWidth) {
  throw new Error(`Mobile 320px clamp failed: ${JSON.stringify(mobState)}`);
}
await ctxMob.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "materialId": mat.pk,
            },
        )


class F8BatchBibtexAndBulkCitationsE2ETests(unittest.TestCase):
    """Tier 1 & Tier 2 E2E tests for F8 (Batch BibTeX Import & Bulk Citations)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.user = SeedFactory.create_user(
            "f8_bib_user",
            password=DEFAULT_E2E_PASSWORD,
            first_name="文",
            last_name="周",
            must_change_password=False,
        )
        cls.other_user = SeedFactory.create_user(
            "f8_bib_other",
            password=DEFAULT_E2E_PASSWORD,
            first_name="私",
            last_name="郑",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "F8 成果导入组",
            members=[cls.user],
            managers=[cls.user],
            with_default_folder=True,
            created_by=cls.user,
        )
        cls.private_group = SeedFactory.create_group(
            "F8 隔离成果组",
            members=[cls.other_user],
            managers=[cls.other_user],
            with_default_folder=True,
            created_by=cls.other_user,
        )
        cls.cat = SeedFactory.create_category("F8 期刊论文")
        cls.journal_nature = SeedFactory.create_journal("Nature Photonics", abbreviation="Nat. Photonics")
        cls.journal_science = SeedFactory.create_journal("Science Robotics", abbreviation="Sci. Robot.")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1 (5)
    # ------------------------------------------------------------------

    def test_f8_t1_batch_bib_upload_preview_and_import_success(self) -> None:
        from library.models import Material

        bib_content = "\n".join(
            [
                make_bibtex_str(
                    key="f8batch1",
                    title="F8 Batch One Optical Switching",
                    author="Zhou, Wen and Wu, Lei",
                    year="2025",
                    journal="Nature Photonics",
                    doi="10.1038/f8.batch.1",
                ),
                make_bibtex_str(
                    key="f8batch2",
                    title="F8 Batch Two Tactile Control",
                    author="Li, Hua and Chen, Min",
                    year="2024",
                    journal="Science Robotics",
                    doi="10.1126/f8.batch.2",
                ),
                make_bibtex_str(
                    key="f8batch3",
                    title="F8 Batch Three Laser Cavity",
                    author="Wang, Qiang",
                    year="2025",
                    journal="Optica",
                    doi="10.1364/f8.batch.3",
                ),
            ]
        )

        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            preview = client.post_multipart(
                "/publications/import-bib/",
                files={"bib_file": ("batch_f8.bib", bib_content.encode("utf-8"), "text/plain")},
                data={"step": "preview", "groups": [str(self.group.pk)]},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(preview.status_code, 200)
            self.assertIn("bib-preview-table", preview.text)
            for t in (
                "F8 Batch One Optical Switching",
                "F8 Batch Two Tactile Control",
                "F8 Batch Three Laser Cavity",
                "10.1038/f8.batch.1",
                "10.1126/f8.batch.2",
            ):
                self.assertIn(t, preview.text)

            confirm_data = {
                "step": "confirm",
                "groups": [str(self.group.pk)],
                "category": str(self.cat.pk),
                "entry_indices": ["0", "1", "2"],
                "selected_entries": ["0", "1", "2"],
                "entry_0_title": "F8 Batch One Optical Switching",
                "entry_0_authors": "Zhou, Wen and Wu, Lei",
                "entry_0_journal_name": "Nature Photonics",
                "entry_0_publication_year": "2025",
                "entry_0_doi": "10.1038/f8.batch.1",
                "entry_0_citation_key": "f8batch1",
                "entry_1_title": "F8 Batch Two Tactile Control",
                "entry_1_authors": "Li, Hua and Chen, Min",
                "entry_1_journal_name": "Science Robotics",
                "entry_1_publication_year": "2024",
                "entry_1_doi": "10.1126/f8.batch.2",
                "entry_1_citation_key": "f8batch2",
                "entry_2_title": "F8 Batch Three Laser Cavity",
                "entry_2_authors": "Wang, Qiang",
                "entry_2_journal_name": "Optica",
                "entry_2_publication_year": "2025",
                "entry_2_doi": "10.1364/f8.batch.3",
                "entry_2_citation_key": "f8batch3",
            }
            confirm = client.post(
                "/publications/import-bib/",
                data=confirm_data,
                allow_redirects=False,
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(confirm.status_code, 302)
            self.assertEqual(confirm.headers.get("Location"), "/publications/")

            pubs_html = client.get("/publications/").text
            self.assertIn("F8 Batch One Optical Switching", pubs_html)
            self.assertIn("F8 Batch Two Tactile Control", pubs_html)
            self.assertIn("F8 Batch Three Laser Cavity", pubs_html)
            self.assertEqual(
                Material.objects.filter(
                    record_type="publication",
                    title__startswith="F8 Batch ",
                    groups=self.group,
                ).count(),
                3,
            )
        finally:
            client.close()

    def test_f8_t1_batch_bib_duplicate_doi_and_title_warning(self) -> None:
        SeedFactory.create_material_with_version(
            title="Existing DOI Paper F8",
            uploaded_by=self.user,
            groups=[self.group],
            record_type="publication",
            file_name="dup_doi.pdf",
            file_bytes=make_pdf_bytes("dup doi"),
            pub_kwargs={
                "authors": "Zhou, Wen",
                "journal": self.journal_nature,
                "journal_name": self.journal_nature.name,
                "publication_year": 2024,
                "doi": "10.1000/dup.doi.f8",
            },
        )
        SeedFactory.create_material_with_version(
            title="Existing Title Paper F8",
            uploaded_by=self.user,
            groups=[self.group],
            record_type="publication",
            file_name="dup_title.pdf",
            file_bytes=make_pdf_bytes("dup title"),
            pub_kwargs={
                "authors": "Zhou, Wen",
                "journal": self.journal_science,
                "journal_name": self.journal_science.name,
                "publication_year": 2023,
                "doi": "10.1000/unique.existing.title",
            },
        )

        bib_text = "\n".join(
            [
                make_bibtex_str(
                    key="dup1",
                    title="Completely Different Title",
                    doi="https://doi.org/10.1000/DUP.DOI.F8",
                ),
                make_bibtex_str(
                    key="dup2",
                    title="Existing Title Paper: F8!",
                    doi="10.1000/brand.new.doi",
                ),
                make_bibtex_str(
                    key="fresh1",
                    title="Brand New Non-Duplicate Paper F8",
                    doi="10.1000/fresh.f8.paper",
                ),
            ]
        )

        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.post(
                "/publications/import-bib/",
                data={"step": "preview", "bibtex_text": bib_text, "groups": [str(self.group.pk)]},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("bib-row-duplicate", resp.text)
            self.assertIn("DOI 与已有成果重复", resp.text)
            self.assertIn("标题与已有成果重复", resp.text)
            self.assertIn("未发现重复", resp.text)
        finally:
            client.close()

    def test_f8_t1_publications_multi_select_bulk_copy_gbt_apa_bib(self) -> None:
        iso_group = SeedFactory.create_group(
            "F8 批量复制隔离组",
            members=[self.user],
            managers=[self.user],
            created_by=self.user,
        )
        SeedFactory.create_material_with_version(
            title="F8 Bulk Copy Alpha",
            uploaded_by=self.user,
            groups=[iso_group],
            record_type="publication",
            file_name="bc_alpha.pdf",
            file_bytes=make_pdf_bytes("alpha"),
            pub_kwargs={
                "authors": "Zhou, Wen",
                "journal": self.journal_nature,
                "journal_name": self.journal_nature.name,
                "publication_year": 2025,
                "doi": "10.1000/bc.alpha",
            },
        )
        SeedFactory.create_material_with_version(
            title="F8 Bulk Copy Beta",
            uploaded_by=self.user,
            groups=[iso_group],
            record_type="publication",
            file_name="bc_beta.pdf",
            file_bytes=make_pdf_bytes("beta"),
            pub_kwargs={
                "authors": "Li, Hua",
                "journal": self.journal_science,
                "journal_name": self.journal_science.name,
                "publication_year": 2024,
                "doi": "10.1000/bc.beta",
            },
        )

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
await ctx.addInitScript(() => {
  window.__copiedPayloads = [];
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: {
      writeText: async (txt) => {
        window.__copiedPayloads.push(String(txt));
      },
    },
  });
});
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/publications/?group=${payload.groupId}`, { waitUntil: "networkidle" });
const boxes = page.locator("[data-pub-select]");
if ((await boxes.count()) < 2) throw new Error("Expected at least 2 publication checkboxes");
await boxes.nth(0).check();
await boxes.nth(1).check();

const countText = (await page.locator("[data-pub-selected-count]").textContent()).trim();
if (countText !== "已选 2 篇") throw new Error(`Expected '已选 2 篇', got '${countText}'`);

for (const fmt of ["gbt", "apa", "bibtex"]) {
  const btn = page.locator(`[data-pub-bulk-copy="${fmt}"]`);
  if (await btn.isDisabled()) throw new Error(`Expected bulk copy button ${fmt} to be enabled`);
  if (fmt !== "gbt") {
    await page.click('[data-popover-trigger="pub-bulk-more-popover"]');
  }
  await btn.click();
  await page.waitForFunction(
    (expectedLen) => (window.__copiedPayloads || []).length >= expectedLen,
    fmt === "gbt" ? 1 : fmt === "apa" ? 2 : 3
  );
}

const payloads = await page.evaluate(() => window.__copiedPayloads);
const statusMsg = (await page.locator("[data-pub-copy-status]").textContent()).trim();
if (!statusMsg.includes("已批量复制 2 篇")) {
  throw new Error(`Unexpected copy status: ${statusMsg}`);
}
for (const copied of payloads) {
  if (!copied.includes("F8 Bulk Copy Alpha") || !copied.includes("F8 Bulk Copy Beta")) {
    throw new Error(`Bulk copied text missing selected titles: ${copied}`);
  }
}
if (!payloads[0].includes("[J]")) throw new Error(`Expected GB/T 7714 marker [J]: ${payloads[0]}`);
if (!payloads[1].includes("https://doi.org/10.1000/bc.alpha")) throw new Error(`Expected APA DOI URL: ${payloads[1]}`);
if (!payloads[2].includes("@article{")) throw new Error(`Expected BibTeX @article{: ${payloads[2]}`);

await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "groupId": iso_group.pk,
            },
        )

    def test_f8_t1_publications_overview_strip_counts_accurate(self) -> None:
        strip_group = SeedFactory.create_group(
            "F8 概览统计隔离组",
            members=[self.user],
            managers=[self.user],
            created_by=self.user,
        )
        for idx, (yr, jnl) in enumerate(
            [
                (2025, self.journal_nature),
                (2025, self.journal_nature),
                (2024, self.journal_science),
            ]
        ):
            SeedFactory.create_material_with_version(
                title=f"F8 Overview Pub {idx}",
                uploaded_by=self.user,
                groups=[strip_group],
                record_type="publication",
                file_name=f"ov_{idx}.pdf",
                file_bytes=make_pdf_bytes(f"ov {idx}"),
                pub_kwargs={
                    "authors": "Zhou, Wen",
                    "journal": jnl,
                    "journal_name": jnl.name,
                    "publication_year": yr,
                },
            )
        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            all_resp = client.get(f"/publications/?group={strip_group.pk}")
            self.assertEqual(all_resp.status_code, 200)
            self.assertIn("pub-overview-strip", all_resp.text)
            self.assertIn("2025 · 2 篇", all_resp.text)
            self.assertIn("2024 · 1 篇", all_resp.text)
            self.assertIn("Nature Photonics · 2", all_resp.text)
            self.assertIn("Science Robotics · 1", all_resp.text)

            y2025 = client.get(f"/publications/?group={strip_group.pk}&year=2025")
            self.assertEqual(y2025.status_code, 200)
            self.assertIn("2025 · 2 篇", y2025.text)
            self.assertNotIn("2024 · 1 篇", y2025.text)
        finally:
            client.close()

    def test_f8_t1_batch_bib_no_js_submission_works(self) -> None:
        bib_text = make_bibtex_str(
            key="f8nojs2026",
            title="F8 NoJS Batch Imported Paper",
            author="Zhou, Wen",
            year="2026",
            journal="Nature Photonics",
            doi="10.1000/f8.nojs.2026",
        )
        scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/publications/import-bib/`, { waitUntil: "load" });
await page.fill("#bib-text-input", payload.bibText);
await page.check(`#bib-init-group-${payload.groupId}`);
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click('button[type="submit"]:has-text("解析并查重预览")'),
]);

if (!(await page.locator(".bib-preview-table").textContent()).includes("F8 NoJS Batch Imported Paper") &&
    !(await page.inputValue("#entry-0-title")).includes("F8 NoJS Batch Imported Paper")) {
  throw new Error("No-JS BibTeX preview missing expected parsed entry");
}

await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click('button[type="submit"]:has-text("确认导入勾选文献")'),
]);
if (!page.url().includes("/publications/")) {
  throw new Error(`Expected redirect to /publications/, got ${page.url()}`);
}
if (!(await page.locator("main").textContent()).includes("F8 NoJS Batch Imported Paper")) {
  throw new Error("Imported publication missing on /publications/");
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user.username,
                "password": DEFAULT_E2E_PASSWORD,
                "bibText": bib_text,
                "groupId": self.group.pk,
            },
        )

    # ------------------------------------------------------------------
    # Tier 2 (5)
    # ------------------------------------------------------------------

    def test_f8_t2_malformed_or_empty_bib_rejected_with_feedback(self) -> None:
        from library.models import Material

        before_count = Material.objects.filter(record_type="publication").count()
        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            empty_resp = client.post(
                "/publications/import-bib/",
                data={"step": "preview", "bibtex_text": "   \n  "},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(empty_resp.status_code, 200)
            self.assertIn("alert error", empty_resp.text)

            binary_resp = client.post_multipart(
                "/publications/import-bib/",
                files={"bib_file": ("bad.bib", b"\x00\xff\xfe\xfdnot-bibtex", "application/octet-stream")},
                data={"step": "preview"},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(binary_resp.status_code, 200)
            self.assertIn("alert error", binary_resp.text)

            broken_resp = client.post(
                "/publications/import-bib/",
                data={"step": "preview", "bibtex_text": "@article{broken_unclosed"},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(broken_resp.status_code, 200)
            self.assertIn("alert error", broken_resp.text)
            self.assertEqual(Material.objects.filter(record_type="publication").count(), before_count)
        finally:
            client.close()

    def test_f8_t2_batch_bib_unauthorized_group_rejected(self) -> None:
        from library.models import Material

        before_count = Material.objects.filter(record_type="publication").count()
        bib_text = make_bibtex_str(key="unauth1", title="Unauthorized Group Bib Attempt", doi="10.1000/unauth.1")

        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            preview_resp = client.post(
                "/publications/import-bib/",
                data={"step": "preview", "bibtex_text": bib_text, "groups": [str(self.private_group.pk)]},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(preview_resp.status_code, 200)
            self.assertIn("alert error", preview_resp.text)
            self.assertIn("包含无权限或无效的项目分组。", preview_resp.text)

            confirm_resp = client.post(
                "/publications/import-bib/",
                data={
                    "step": "confirm",
                    "groups": [str(self.private_group.pk)],
                    "entry_indices": ["0"],
                    "selected_entries": ["0"],
                    "entry_0_title": "Unauthorized Group Bib Attempt",
                    "entry_0_authors": "Hacker",
                    "entry_0_journal_name": "Evil Journal",
                    "entry_0_publication_year": "2025",
                },
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(confirm_resp.status_code, 200)
            self.assertIn("alert error", confirm_resp.text)
            self.assertIn("包含无权限或无效的项目分组。", confirm_resp.text)
            self.assertEqual(Material.objects.filter(record_type="publication").count(), before_count)
        finally:
            client.close()

    def test_f8_t2_batch_bib_duplicate_check_respects_group_isolation(self) -> None:
        SeedFactory.create_material_with_version(
            title="F8 Secret Private Quantum Paper",
            uploaded_by=self.other_user,
            groups=[self.private_group],
            record_type="publication",
            file_name="secret_priv.pdf",
            file_bytes=make_pdf_bytes("secret"),
            pub_kwargs={
                "authors": "Zheng, Si",
                "journal_name": "Private Journal",
                "publication_year": 2025,
                "doi": "10.9999/f8.secret.private",
            },
        )
        bib_probe = make_bibtex_str(
            key="probe_priv",
            title="F8 Secret Private Quantum Paper",
            doi="10.9999/f8.secret.private",
        )
        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.post(
                "/publications/import-bib/",
                data={"step": "preview", "bibtex_text": bib_probe, "groups": [str(self.group.pk)]},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("DOI 与已有成果重复", resp.text)
            self.assertNotIn("标题与已有成果重复", resp.text)
            self.assertIn("未发现重复", resp.text)
        finally:
            client.close()

    def test_f8_t2_publications_bulk_copy_zero_selected_safe(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (e) => pageErrors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
const initialCount = (await page.locator("[data-pub-selected-count]").textContent()).trim();
if (initialCount !== "已选 0 篇") throw new Error(`Expected '已选 0 篇', got '${initialCount}'`);

for (const sel of ['[data-pub-bulk-copy="gbt"]', '[data-pub-bulk-copy="apa"]', '[data-pub-bulk-copy="bibtex"]', '[data-pub-clear-selection]']) {
  const btn = page.locator(sel);
  if ((await btn.count()) > 0 && !(await btn.isDisabled())) {
    throw new Error(`Expected ${sel} to be disabled when 0 publications selected`);
  }
}

// Select one then clear selection -> verify safe re-disable & zero errors
const boxes = page.locator("[data-pub-select]");
if ((await boxes.count()) > 0) {
  await boxes.first().check();
  await page.locator("[data-pub-clear-selection]").click();
  if (!(await page.locator('[data-pub-bulk-copy="gbt"]').isDisabled())) {
    throw new Error("Expected bulk copy button to re-disable after clearing selection");
  }
}
if (pageErrors.length) throw new Error(`Page errors: ${pageErrors.join("; ")}`);
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.user.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )

    def test_f8_t2_batch_bib_oversize_or_excessive_entries_bounded(self) -> None:
        from library.models import Material

        before_count = Material.objects.filter(record_type="publication").count()
        many_entries = "\n".join(
            make_bibtex_str(key=f"excess_{i}", title=f"Excessive Paper {i}", doi=f"10.1000/excess.{i}")
            for i in range(205)
        )
        oversize_bib = b"% oversize bib\n" + (b"x" * (2 * 1024 * 1024 + 1024))

        client = self.server.make_client()
        try:
            client.login(self.user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            too_many = client.post(
                "/publications/import-bib/",
                data={"step": "preview", "bibtex_text": many_entries, "groups": [str(self.group.pk)]},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(too_many.status_code, 200)
            self.assertIn("单次最多解析 200 条", too_many.text)

            too_big = client.post_multipart(
                "/publications/import-bib/",
                files={"bib_file": ("huge.bib", oversize_bib, "text/plain")},
                data={"step": "preview"},
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(too_big.status_code, 200)
            self.assertIn("BibTeX 文件不能超过 2 MB", too_big.text)

            # Confirm step with invalid row field surfaces row-level error cleanly without partial creation
            bad_confirm = client.post(
                "/publications/import-bib/",
                data={
                    "step": "confirm",
                    "groups": [str(self.group.pk)],
                    "entry_indices": ["0", "1"],
                    "selected_entries": ["0", "1"],
                    "entry_0_title": "Valid Row Should Not Partial Commit",
                    "entry_0_publication_year": "2025",
                    "entry_1_title": "Invalid Year Row",
                    "entry_1_publication_year": "9999",
                },
                csrf_from="/publications/import-bib/",
            )
            self.assertEqual(bad_confirm.status_code, 200)
            self.assertIn("发表年份须为 1500–2200", bad_confirm.text)
            self.assertEqual(Material.objects.filter(record_type="publication").count(), before_count)
        finally:
            client.close()


class F9AnnotationsAndRelationsE2ETests(unittest.TestCase):
    """Tier 1 & Tier 2 E2E tests for F9 (Annotations & Related Materials Workflows & Permissions)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.author = SeedFactory.create_user(
            "f9_author",
            password=DEFAULT_E2E_PASSWORD,
            first_name="标",
            last_name="陈",
            must_change_password=False,
        )
        cls.peer = SeedFactory.create_user(
            "f9_peer",
            password=DEFAULT_E2E_PASSWORD,
            first_name="协",
            last_name="林",
            must_change_password=False,
        )
        cls.outsider = SeedFactory.create_user(
            "f9_outsider",
            password=DEFAULT_E2E_PASSWORD,
            first_name="外",
            last_name="徐",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "f9_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="黄",
            must_change_password=False,
        )
        cls.group_main = SeedFactory.create_group(
            "F9 协同标注组",
            members=[cls.author, cls.peer, cls.staff],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.group_other = SeedFactory.create_group(
            "F9 独立实验组",
            members=[cls.outsider, cls.staff],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.folder_main = SeedFactory.create_folder(cls.group_main, "F9 主目录", created_by=cls.author)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1 (5)
    # ------------------------------------------------------------------

    def test_f9_t1_create_version_bound_annotation_with_and_without_js(self) -> None:
        mat, _ = SeedFactory.create_material_with_version(
            title="F9 Annotation Dual Mode Doc",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="f9_ann.txt",
            file_bytes=make_text_bytes("annotation dual mode"),
        )
        scenario_js = r"""
// 1) JS enabled
const ctxJs = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const pageJs = await ctxJs.newPage();
await pageJs.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await pageJs.fill('input[name="username"]', payload.username);
await pageJs.fill('input[name="password"]', payload.password);
await Promise.all([
  pageJs.waitForURL((u) => !u.pathname.includes("/login/")),
  pageJs.click('button[type="submit"]'),
]);
await pageJs.goto(`${payload.baseUrl}/materials/${payload.materialId}/`, { waitUntil: "networkidle" });
await pageJs.fill("#ann-body-input", "F9 JS Annotation Body");
await Promise.all([
  pageJs.waitForNavigation({ waitUntil: "networkidle" }),
  pageJs.click('.annotation-create-form button[type="submit"]'),
]);
const listJs = await pageJs.locator(".annotation-list").textContent();
if (!listJs.includes("F9 JS Annotation Body") || !listJs.includes("陈标") || !listJs.includes("v1")) {
  throw new Error(`Missing expected JS annotation metadata: ${listJs}`);
}
await ctxJs.close();

// 2) No-JS
const ctxNoJs = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const pageNoJs = await ctxNoJs.newPage();
await pageNoJs.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await pageNoJs.fill('input[name="username"]', payload.username);
await pageNoJs.fill('input[name="password"]', payload.password);
await Promise.all([
  pageNoJs.waitForURL((u) => !u.pathname.includes("/login/")),
  pageNoJs.click('button[type="submit"]'),
]);
await pageNoJs.goto(`${payload.baseUrl}/materials/${payload.materialId}/`, { waitUntil: "load" });
await pageNoJs.fill("#ann-body-input", "F9 NoJS Annotation Body");
await Promise.all([
  pageNoJs.waitForNavigation({ waitUntil: "load" }),
  pageNoJs.click('.annotation-create-form button[type="submit"]'),
]);
const listNoJs = await pageNoJs.locator(".annotation-list").textContent();
if (!listNoJs.includes("F9 NoJS Annotation Body")) {
  throw new Error("Missing expected No-JS annotation body");
}
const timeCount = await pageNoJs.locator(".annotation-list time").count();
if (timeCount < 2) throw new Error("Expected timestamp <time> tags on annotations");
await ctxNoJs.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.author.username,
                "password": DEFAULT_E2E_PASSWORD,
                "materialId": mat.pk,
            },
        )

    def test_f9_t1_author_and_staff_edit_delete_annotation(self) -> None:
        from library.models import AuditLog

        mat, v1 = SeedFactory.create_material_with_version(
            title="F9 Author Edit Staff Delete Doc",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="f9_ae_sd.txt",
            file_bytes=make_text_bytes("author edit staff delete"),
        )
        c_author = self.server.make_client()
        c_staff = self.server.make_client()
        try:
            c_author.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            created = c_author.post(
                f"/materials/{mat.pk}/annotations/",
                data={"version_id": str(v1.pk), "body": "Initial F9 Comment"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(created.status_code, 201)
            ann_id = created.json()["annotation"]["id"]

            edited = c_author.post(
                f"/annotations/{ann_id}/edit/",
                data={"body": "Author Edited F9 Comment"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(edited.status_code, 200)
            self.assertIn("Author Edited F9 Comment", c_author.get(f"/materials/{mat.pk}/").text)

            c_staff.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            deleted = c_staff.post(
                f"/annotations/{ann_id}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(deleted.status_code, 302)
            self.assertNotIn("Author Edited F9 Comment", c_author.get(f"/materials/{mat.pk}/").text)

            self.assertTrue(AuditLog.objects.filter(action="material.annotation.edit", object_id=str(mat.pk)).exists())
            self.assertTrue(
                AuditLog.objects.filter(action="material.annotation.delete", object_id=str(mat.pk)).exists()
            )
        finally:
            c_author.close()
            c_staff.close()

    def test_f9_t1_relation_autocomplete_search_and_add(self) -> None:
        mat_a, _ = SeedFactory.create_material_with_version(
            title="F9 Autocomplete Primary Paper",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            record_type="publication",
            file_name="ac_paper.pdf",
            file_bytes=make_pdf_bytes("ac paper"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F9 Autocomplete UniqueDatasetXYZ",
            uploaded_by=self.peer,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="ac_dataset.csv",
            file_bytes=make_text_bytes("x,y\n1,2\n"),
        )

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/materials/${payload.matAId}/`, { waitUntil: "networkidle" });
const searchInput = page.locator("[data-relation-search]");
await searchInput.fill("UniqueDatasetXYZ");
await page.waitForSelector('[data-relation-results] [role="option"]');
const option = page.locator('[data-relation-results] [role="option"]', { hasText: "UniqueDatasetXYZ" });
await option.click();

const selectedVal = await page.inputValue("#rel-target-select");
if (selectedVal !== String(payload.matBId)) {
  throw new Error(`Expected select value ${payload.matBId}, got ${selectedVal}`);
}
await page.selectOption("#rel-type-select", "paper_dataset");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('.relation-add-form button[type="submit"]'),
]);

if (!(await page.locator("[data-relation-list]").textContent()).includes("F9 Autocomplete UniqueDatasetXYZ")) {
  throw new Error("Related material B not shown on A's detail page");
}
await page.goto(`${payload.baseUrl}/materials/${payload.matBId}/`, { waitUntil: "networkidle" });
if (!(await page.locator("[data-relation-list]").textContent()).includes("F9 Autocomplete Primary Paper")) {
  throw new Error("Bidirectional relation A not shown on B's detail page");
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.author.username,
                "password": DEFAULT_E2E_PASSWORD,
                "matAId": mat_a.pk,
                "matBId": mat_b.pk,
            },
        )

    def test_f9_t1_relation_delete_from_detail_page(self) -> None:
        from library.models import AuditLog

        mat_a, _ = SeedFactory.create_material_with_version(
            title="F9 Del Detail Source",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="dd_a.txt",
            file_bytes=make_text_bytes("dd a"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F9 Del Detail Target",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="dd_b.txt",
            file_bytes=make_text_bytes("dd b"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            created = client.post(
                f"/materials/{mat_a.pk}/relations/",
                data={"target_material_id": str(mat_b.pk), "relation_type": "related"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(created.status_code, 201)
            rel_id = created.json()["relation"]["id"]

            del_resp = client.post(
                f"/materials/{mat_a.pk}/relations/{rel_id}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(del_resp.status_code, 302)
            detail_a = client.get(f"/materials/{mat_a.pk}/").text
            detail_b = client.get(f"/materials/{mat_b.pk}/").text
            self.assertNotIn("data-relation-list", detail_a)
            self.assertIn("暂无可访问的关联资料", detail_a)
            self.assertNotIn("data-relation-list", detail_b)
            self.assertIn("暂无可访问的关联资料", detail_b)
            self.assertTrue(
                AuditLog.objects.filter(action="material.relation.delete", object_id=str(mat_a.pk)).exists()
            )
        finally:
            client.close()

    def test_f9_t1_no_js_relation_add_and_delete(self) -> None:
        mat_a, _ = SeedFactory.create_material_with_version(
            title="F9 NoJS Rel Source",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="nojs_a.txt",
            file_bytes=make_text_bytes("nojs a"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F9 NoJS Rel TargetFilterable",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="nojs_b.txt",
            file_bytes=make_text_bytes("nojs b"),
        )
        scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/materials/${payload.matAId}/`, { waitUntil: "load" });
await page.fill("#rel-q-input", "TargetFilterable");
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click('.relation-filter-form button[type="submit"]'),
]);

await page.selectOption("#rel-target-select", String(payload.matBId));
await page.selectOption("#rel-type-select", "paper_code");
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click('.relation-add-form button[type="submit"]'),
]);
if (!(await page.locator("[data-relation-list]").textContent()).includes("F9 NoJS Rel TargetFilterable")) {
  throw new Error("No-JS relation add failed");
}

await page.locator(".relation-item details.confirm-inline-fallback summary").first().click();
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.locator('.relation-item form button[type="submit"]').first().click(),
]);
if ((await page.locator("[data-relation-list]").count()) > 0 &&
    (await page.locator("[data-relation-list]").textContent()).includes("F9 NoJS Rel TargetFilterable")) {
  throw new Error("No-JS relation delete failed");
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.author.username,
                "password": DEFAULT_E2E_PASSWORD,
                "matAId": mat_a.pk,
                "matBId": mat_b.pk,
            },
        )

    # ------------------------------------------------------------------
    # Tier 2 (5)
    # ------------------------------------------------------------------

    def test_f9_t2_non_author_member_cannot_edit_or_delete_annotation(self) -> None:
        mat, v1 = SeedFactory.create_material_with_version(
            title="F9 Non-Author Lock Doc",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="non_author.txt",
            file_bytes=make_text_bytes("non author lock"),
        )
        c_author = self.server.make_client()
        c_peer = self.server.make_client()
        c_outsider = self.server.make_client()
        try:
            c_author.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            created = c_author.post(
                f"/materials/{mat.pk}/annotations/",
                data={"version_id": str(v1.pk), "body": "Author Protected Annotation"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(created.status_code, 201)
            ann_id = created.json()["annotation"]["id"]

            # Same-group non-author member receives 403
            c_peer.login(self.peer.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(
                c_peer.post(
                    f"/annotations/{ann_id}/edit/",
                    data={"body": "Peer Tamper"},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from=f"/materials/{mat.pk}/",
                ).status_code,
                403,
            )
            self.assertEqual(
                c_peer.post(
                    f"/annotations/{ann_id}/edit/",
                    data={"body": "Peer Tamper HTML"},
                    csrf_from=f"/materials/{mat.pk}/",
                ).status_code,
                403,
            )
            self.assertEqual(
                c_peer.post(
                    f"/annotations/{ann_id}/delete/",
                    data={},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from=f"/materials/{mat.pk}/",
                ).status_code,
                403,
            )

            # Outsider without material access receives 404
            c_outsider.login(self.outsider.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(
                c_outsider.post(
                    f"/annotations/{ann_id}/edit/",
                    data={"body": "Outsider Tamper"},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from="/",
                ).status_code,
                404,
            )
            self.assertEqual(
                c_outsider.post(
                    f"/annotations/{ann_id}/delete/",
                    data={},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from="/",
                ).status_code,
                404,
            )

            self.assertIn("Author Protected Annotation", c_author.get(f"/materials/{mat.pk}/").text)
        finally:
            c_author.close()
            c_peer.close()
            c_outsider.close()

    def test_f9_t2_outsider_cannot_view_post_or_search_relations(self) -> None:
        mat_a, _ = SeedFactory.create_material_with_version(
            title="F9 Outsider Guard A",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="og_a.txt",
            file_bytes=make_text_bytes("og a"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F9 Outsider Guard B",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="og_b.txt",
            file_bytes=make_text_bytes("og b"),
        )
        c_author = self.server.make_client()
        c_outsider = self.server.make_client()
        try:
            c_author.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            rel = c_author.post(
                f"/materials/{mat_a.pk}/relations/",
                data={"target_material_id": str(mat_b.pk), "relation_type": "related"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(rel.status_code, 201)
            rel_id = rel.json()["relation"]["id"]

            c_outsider.login(self.outsider.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(c_outsider.get(f"/materials/{mat_a.pk}/").status_code, 404)
            self.assertEqual(
                c_outsider.get(f"/materials/{mat_a.pk}/relations/search/?format=json&q=F9").status_code,
                404,
            )
            self.assertEqual(
                c_outsider.post(
                    f"/materials/{mat_a.pk}/annotations/",
                    data={"body": "Outsider injection"},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from="/",
                ).status_code,
                404,
            )
            self.assertEqual(
                c_outsider.post(
                    f"/materials/{mat_a.pk}/relations/",
                    data={"target_material_id": str(mat_b.pk)},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from="/",
                ).status_code,
                404,
            )
            self.assertEqual(
                c_outsider.post(
                    f"/materials/{mat_a.pk}/relations/{rel_id}/delete/",
                    data={},
                    ajax=True,
                    headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    csrf_from="/",
                ).status_code,
                404,
            )
        finally:
            c_author.close()
            c_outsider.close()

    def test_f9_t2_relation_search_excludes_unauthorized_and_deleted(self) -> None:
        anchor, _ = SeedFactory.create_material_with_version(
            title="F9 SearchProbe Anchor",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="sp_anchor.txt",
            file_bytes=make_text_bytes("anchor"),
        )
        valid_cand, _ = SeedFactory.create_material_with_version(
            title="F9 SearchProbe ValidCandidate",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="sp_valid.txt",
            file_bytes=make_text_bytes("valid"),
        )
        already_linked, _ = SeedFactory.create_material_with_version(
            title="F9 SearchProbe AlreadyLinked",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="sp_linked.txt",
            file_bytes=make_text_bytes("linked"),
        )
        soft_deleted_mat, _ = SeedFactory.create_material_with_version(
            title="F9 SearchProbe SoftDeletedMat",
            uploaded_by=self.staff,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="sp_deleted.txt",
            file_bytes=make_text_bytes("deleted"),
        )
        del_folder = SeedFactory.create_folder(self.group_main, "F9 SearchProbe DeletedFolder", created_by=self.staff)
        in_del_folder, _ = SeedFactory.create_material_with_version(
            title="F9 SearchProbe DeletedFolderChild",
            uploaded_by=self.staff,
            groups=[self.group_main],
            folder=del_folder,
            file_name="sp_delfld.txt",
            file_bytes=make_text_bytes("delfld"),
        )
        unauth_mat, _ = SeedFactory.create_material_with_version(
            title="F9 SearchProbe UnauthorizedMat",
            uploaded_by=self.outsider,
            groups=[self.group_other],
            file_name="sp_unauth.txt",
            file_bytes=make_text_bytes("unauth"),
        )

        c_staff = self.server.make_client()
        c_author = self.server.make_client()
        try:
            c_staff.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            c_staff.post(
                f"/materials/{anchor.pk}/relations/",
                data={"target_material_id": str(already_linked.pk), "relation_type": "related"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{anchor.pk}/",
            )
            c_staff.post(
                f"/materials/{soft_deleted_mat.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{soft_deleted_mat.pk}/",
            )
            c_staff.post(
                f"/projects/{self.group_main.pk}/folders/{del_folder.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/projects/{self.group_main.pk}/files/{del_folder.pk}/",
            )

            c_author.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = c_author.get(f"/materials/{anchor.pk}/relations/search/?format=json&q=SearchProbe")
            self.assertEqual(resp.status_code, 200)
            result_ids = {item["id"] for item in resp.json()["results"]}
            self.assertIn(valid_cand.pk, result_ids)
            self.assertNotIn(anchor.pk, result_ids)
            self.assertNotIn(already_linked.pk, result_ids)
            self.assertNotIn(soft_deleted_mat.pk, result_ids)
            self.assertNotIn(in_del_folder.pk, result_ids)
            self.assertNotIn(unauth_mat.pk, result_ids)
        finally:
            c_staff.close()
            c_author.close()

    def test_f9_t2_existing_relation_hidden_after_target_access_revoked(self) -> None:
        temp_user = SeedFactory.create_user("f9_temp_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        grp_one = SeedFactory.create_group("F9 保留组", members=[temp_user, self.staff], created_by=self.staff)
        grp_two = SeedFactory.create_group("F9 撤销组", members=[temp_user, self.staff], created_by=self.staff)

        mat_a, _ = SeedFactory.create_material_with_version(
            title="F9 Kept Anchor Material",
            uploaded_by=self.staff,
            groups=[grp_one],
            file_name="kept.txt",
            file_bytes=make_text_bytes("kept"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F9 Revoked Linked Target",
            uploaded_by=self.staff,
            groups=[grp_two],
            file_name="revoked_link.txt",
            file_bytes=make_text_bytes("revoked link"),
        )
        c_staff = self.server.make_client()
        c_temp = self.server.make_client()
        try:
            c_staff.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            c_staff.post(
                f"/materials/{mat_a.pk}/relations/",
                data={"target_material_id": str(mat_b.pk), "relation_type": "related"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )

            c_temp.login(temp_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertIn("F9 Revoked Linked Target", c_temp.get(f"/materials/{mat_a.pk}/").text)

            grp_two.members.remove(temp_user)
            self.assertNotIn("F9 Revoked Linked Target", c_temp.get(f"/materials/{mat_a.pk}/").text)
        finally:
            c_staff.close()
            c_temp.close()

    def test_f9_t2_annotation_and_relation_xss_and_csrf_protection(self) -> None:
        mat_a, v1 = SeedFactory.create_material_with_version(
            title="F9 XSS & CSRF Anchor",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="xss_csrf_a.txt",
            file_bytes=make_text_bytes("xss csrf a"),
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F9 XSS & CSRF Target",
            uploaded_by=self.author,
            groups=[self.group_main],
            folder=self.folder_main,
            file_name="xss_csrf_b.txt",
            file_bytes=make_text_bytes("xss csrf b"),
        )
        client = self.server.make_client()
        try:
            client.login(self.author.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Missing CSRF -> 403 across annotation & relation endpoints
            self.assertEqual(
                client.post(
                    f"/materials/{mat_a.pk}/annotations/", data={"body": "no csrf"}, omit_csrf=True
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    f"/materials/{mat_a.pk}/relations/",
                    data={"target_material_id": str(mat_b.pk)},
                    omit_csrf=True,
                ).status_code,
                403,
            )

            created_ann = client.post(
                f"/materials/{mat_a.pk}/annotations/",
                data={
                    "version_id": str(v1.pk),
                    "body": '<img src=x onerror="window.__annXss=1"><script>window.__annXss=2</script>',
                },
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(created_ann.status_code, 201)
            ann_id = created_ann.json()["annotation"]["id"]

            created_rel = client.post(
                f"/materials/{mat_a.pk}/relations/",
                data={"target_material_id": str(mat_b.pk), "relation_type": "related"},
                ajax=True,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                csrf_from=f"/materials/{mat_a.pk}/",
            )
            self.assertEqual(created_rel.status_code, 201)
            rel_id = created_rel.json()["relation"]["id"]

            self.assertEqual(
                client.post(f"/annotations/{ann_id}/edit/", data={"body": "no csrf"}, omit_csrf=True).status_code,
                403,
            )
            self.assertEqual(
                client.post(f"/annotations/{ann_id}/delete/", data={}, omit_csrf=True).status_code,
                403,
            )
            self.assertEqual(
                client.post(f"/materials/{mat_a.pk}/relations/{rel_id}/delete/", data={}, omit_csrf=True).status_code,
                403,
            )
        finally:
            client.close()

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
let dialogFired = false;
page.on("pageerror", (e) => pageErrors.push(e.message));
page.on("dialog", async (d) => { dialogFired = true; await d.dismiss(); });

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/materials/${payload.materialId}/`, { waitUntil: "networkidle" });
const check = await page.evaluate(() => {
  const ann = document.querySelector(".annotation-body");
  return {
    text: ann ? ann.textContent : "",
    xss: window.__annXss || null,
    scriptsInsideAnn: document.querySelectorAll(".annotation-list script, .annotation-list img").length,
  };
});
if (check.xss !== null || check.scriptsInsideAnn > 0 || dialogFired || !check.text.includes("<script>")) {
  throw new Error(`Annotation XSS escape check failed: ${JSON.stringify(check)}`);
}
if (pageErrors.length) throw new Error(`Page errors: ${pageErrors.join("; ")}`);
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.author.username,
                "password": DEFAULT_E2E_PASSWORD,
                "materialId": mat_a.pk,
            },
        )


if __name__ == "__main__":
    unittest.main()
