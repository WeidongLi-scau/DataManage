"""Complementary opaque-box F17 (UX/No-JS/Mobile) & F18 (WCAG 2.2 AA axe-core) E2E tests.

Covers every uncovered and partially covered gap relative to `test_phase3_a11y_axe.py`
with zero duplication of tests already performed there.
"""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from typing import Any
import unittest

from tests.e2e.a11y_axe import (
    WAIT_FOR_SETTLED_ANIMATIONS_JS,
    assert_no_a11y_violations,
    audit_routes_matrix,
    run_axe_audit_batch,
)
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_bibtex_str,
    make_pdf_bytes,
    make_text_bytes,
    run_node_playwright,
)

ensure_e2e_django()

_ALL_VIEWPORTS: list[tuple[int, int]] = [(1440, 900), (1280, 800), (390, 844), (320, 640)]


class Phase3ComplementaryUxAndA11yTests(unittest.TestCase):
    """Complementary F17 & F18 behavioral and WCAG 2.2 AA accessibility tests."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from library.models import MaterialAnnotation, UploadBatch, UploadBatchItem

        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "ux_comp_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        cls.empty_user = SeedFactory.create_user(
            "ux_comp_empty",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=False,
            first_name="静",
            last_name="王",
            must_change_password=False,
        )
        cls.forced_pw_user = SeedFactory.create_user(
            "ux_comp_forced",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=False,
            first_name="新",
            last_name="赵",
            must_change_password=True,
        )
        cls.group = SeedFactory.create_group(
            "F17/F18 补全验证组",
            members=[cls.staff],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "实验归档目录", created_by=cls.staff)
        cls.category = SeedFactory.create_category("学术论文")
        cls.journal = SeedFactory.create_journal("IEEE Transactions on Robotics", abbreviation="T-RO")
        cls.collection = SeedFactory.create_collection("F18 合集", groups=[cls.group], created_by=cls.staff)

        cls.pub_mat, cls.pub_ver = SeedFactory.create_material_with_version(
            title="Complementary A11y Benchmark Paper",
            description="Primary seeded publication for complementary F17/F18 verification.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            category=cls.category,
            collections=[cls.collection],
            record_type="publication",
            file_name="comp_benchmark_2026.pdf",
            file_bytes=make_pdf_bytes("Complementary A11y Benchmark"),
            extracted_text="Complementary benchmark extracted text for preview and axe scans.",
            pub_kwargs={
                "authors": "Zhang, Ming",
                "journal": cls.journal,
                "journal_name": cls.journal.name,
                "publication_year": 2026,
                "volume": "42",
                "issue": "1",
                "pages": "1--12",
                "doi": "10.1109/TRO.2026.1718001",
                "bibtex_raw": make_bibtex_str(
                    title="Complementary A11y Benchmark Paper",
                    author="Zhang, Ming",
                    year="2026",
                    journal="IEEE Transactions on Robotics",
                    doi="10.1109/TRO.2026.1718001",
                ),
            },
        )
        cls.edit_pub_mat, _ = SeedFactory.create_material_with_version(
            title="NoJS Edit Target Publication",
            description="Dedicated publication edited in no-JS and 409 conflict checks.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            category=cls.category,
            record_type="publication",
            file_name="nojs_edit_target.pdf",
            file_bytes=make_pdf_bytes("NoJS Edit Target"),
            pub_kwargs={
                "authors": "Original, Author",
                "journal": cls.journal,
                "journal_name": cls.journal.name,
                "publication_year": 2025,
                "doi": "10.1109/TRO.2025.1718002",
            },
        )
        cls.note_mat, _ = SeedFactory.create_material_with_version(
            title="Complementary Markdown Notes",
            description="Markdown notes fixture.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="comp_notes.md",
            file_bytes=make_text_bytes("# Lab Notes\n\n- Check sensor alignment\n"),
            extracted_text="Lab Notes Check sensor alignment",
        )
        MaterialAnnotation.objects.create(
            material=cls.pub_mat,
            version=cls.pub_ver,
            version_number=cls.pub_ver.version_number,
            author=cls.staff,
            body="基线批注已确认。",
        )
        cls.batch = UploadBatch.objects.create(created_by=cls.staff, title="F18 Seeded Batch")
        UploadBatchItem.objects.create(
            batch=cls.batch,
            material=cls.pub_mat,
            original_name=cls.pub_ver.original_name,
            status="ready",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # F17-T1-1 / T1-3 / T1-4 complementary gaps
    def test_f17_t1_no_js_edit_publication_fields_submit_and_keep_open_and_question_toggle(self) -> None:
        scenario_js = r"""
// 1) No-JS edit POST on /materials/<id>/edit/ persists publication fields without JS
const noJsCtx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const noJsPage = await noJsCtx.newPage();
await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await noJsPage.fill('input[name="username"]', payload.username);
await noJsPage.fill('input[name="password"]', payload.password);
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
  noJsPage.click('button[type="submit"]'),
]);
await noJsPage.goto(`${payload.baseUrl}/materials/${payload.editPubId}/edit/`, { waitUntil: "networkidle" });
const pubVisible = await noJsPage.evaluate(() => {
  const sec = document.querySelector("#publication-fields");
  return Boolean(sec && !sec.hasAttribute("hidden") && sec.getBoundingClientRect().height > 0);
});
if (!pubVisible) throw new Error("#publication-fields not visible in no-JS edit view");
await noJsPage.fill("#id_authors", "Wang, Jing and Zhang, Ming");
await noJsPage.fill("#id_doi", "10.1109/TRO.2026.998877");
await noJsPage.fill("#id_publication_year", "2026");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
  noJsPage.click('button[type="submit"].primary'),
]);
const detailText = await noJsPage.evaluate(() => document.body.textContent || "");
await noJsCtx.close();
if (!detailText.includes("Wang, Jing") || !detailText.includes("10.1109/TRO.2026.998877")) {
  throw new Error(`No-JS publication edit failed to persist: ${detailText.slice(0, 400)}`);
}

// 2) Mobile 390x844 data-keep-open="1" keeps filter disclosure open + userToggled preserves state
const mobCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true });
const mobPage = await mobCtx.newPage();
await mobPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await mobPage.fill('input[name="username"]', payload.username);
await mobPage.fill('input[name="password"]', payload.password);
await Promise.all([
  mobPage.waitForNavigation({ waitUntil: "networkidle" }),
  mobPage.click('button[type="submit"]'),
]);
await mobPage.goto(`${payload.baseUrl}/?folder=999999`, { waitUntil: "networkidle" });
const keepOpenCheck = await mobPage.evaluate(() => {
  const details = document.querySelector("[data-mobile-filters]");
  return {
    keepOpen: details?.dataset.keepOpen || "",
    open: details?.open === true,
    hasFolderError: Boolean(document.querySelector(".alert.error")),
  };
});
if (keepOpenCheck.keepOpen !== "1" || !keepOpenCheck.open || !keepOpenCheck.hasFolderError) {
  throw new Error(`Mobile data-keep-open failed: ${JSON.stringify(keepOpenCheck)}`);
}

await mobPage.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await mobPage.click(".search-filters-summary");
await mobPage.setViewportSize({ width: 360, height: 740 });
await mobPage.waitForTimeout(80);
const userToggledCheck = await mobPage.evaluate(() => {
  const details = document.querySelector("[data-mobile-filters]");
  return {
    userToggled: details?.dataset.userToggled || "",
    open: details?.open === true,
  };
});
await mobCtx.close();
if (userToggledCheck.userToggled !== "1" || !userToggledCheck.open) {
  throw new Error(`Mobile userToggled preservation failed: ${JSON.stringify(userToggledCheck)}`);
}

// 3) Shortcut modal: ? second-press toggles closed & close button returns focus
const deskCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const deskPage = await deskCtx.newPage();
await deskPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await deskPage.fill('input[name="username"]', payload.username);
await deskPage.fill('input[name="password"]', payload.password);
await Promise.all([
  deskPage.waitForNavigation({ waitUntil: "networkidle" }),
  deskPage.click('button[type="submit"]'),
]);
await deskPage.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await deskPage.focus("a.button.primary");
await deskPage.keyboard.press("?");
const open1 = await deskPage.evaluate(() => document.querySelector("#shortcut-help-dialog")?.open === true);
await deskPage.keyboard.press("?");
const closedBySecondPress = await deskPage.evaluate(() => document.querySelector("#shortcut-help-dialog")?.open === false);
await deskPage.focus("a.button.primary");
await deskPage.keyboard.press("?");
await deskPage.click('#shortcut-help-dialog .dialog-actions form[method="dialog"] button');
const closedByBtn = await deskPage.evaluate(() => ({
  open: document.querySelector("#shortcut-help-dialog")?.open === true,
  focusClass: document.activeElement?.className || "",
}));
await deskCtx.close();
if (!open1 || !closedBySecondPress || closedByBtn.open || !closedByBtn.focusClass.includes("button")) {
  throw new Error(`Shortcut second-press / close-btn check failed: open1=${open1}, closed2=${closedBySecondPress}, btn=${JSON.stringify(closedByBtn)}`);
}
return { keepOpenCheck, userToggledCheck, closedByBtn };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "editPubId": self.edit_pub_mat.pk,
            },
        )

    # F17-T2-1 complementary (<textarea> + real CDP Input.imeSetComposition)
    def test_f17_t2_shortcut_question_mark_ignored_in_textarea_and_cdp_ime(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const cdp = await ctx.newCDPSession(page);

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

// 1) Real <textarea> on /upload/ (#id_description) & /materials/<id>/ (#ann-body-input)
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.focus("#id_description");
await page.keyboard.press("?");
const uploadTa = await page.evaluate(() => ({
  open: document.querySelector("#shortcut-help-dialog")?.open === true,
  val: document.querySelector("#id_description")?.value || "",
}));
if (uploadTa.open || !uploadTa.val.includes("?")) {
  throw new Error(`Textarea #id_description ? guard failed: ${JSON.stringify(uploadTa)}`);
}

await page.goto(`${payload.baseUrl}/materials/${payload.pubId}/`, { waitUntil: "networkidle" });
await page.focus("#ann-body-input");
await page.keyboard.press("?");
const annTa = await page.evaluate(() => ({
  open: document.querySelector("#shortcut-help-dialog")?.open === true,
  val: document.querySelector("#ann-body-input")?.value || "",
}));
if (annTa.open || !annTa.val.includes("?")) {
  throw new Error(`Textarea #ann-body-input ? guard failed: ${JSON.stringify(annTa)}`);
}

// 2) Real CDP Input.imeSetComposition + keydown during active composition
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await page.focus("#search-query");
await cdp.send("Input.imeSetComposition", { text: "？", selectionStart: 1, selectionEnd: 1 });
await cdp.send("Input.dispatchKeyEvent", {
  type: "rawKeyDown",
  key: "?",
  windowsVirtualKeyCode: 229,
  nativeVirtualKeyCode: 229,
});
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyUp",
  key: "?",
  windowsVirtualKeyCode: 229,
  nativeVirtualKeyCode: 229,
});
const openDuringSearchIme = await page.evaluate(() => document.querySelector("#shortcut-help-dialog")?.open === true);
await cdp.send("Input.insertText", { text: "？" });

// Also verify CDP keyCode=229 IME key event on non-input document.body does NOT open shortcut dialog
await page.evaluate(() => document.body.focus());
await cdp.send("Input.dispatchKeyEvent", {
  type: "rawKeyDown",
  key: "?",
  windowsVirtualKeyCode: 229,
  nativeVirtualKeyCode: 229,
});
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyUp",
  key: "?",
  windowsVirtualKeyCode: 229,
  nativeVirtualKeyCode: 229,
});
const openDuringBodyIme = await page.evaluate(() => document.querySelector("#shortcut-help-dialog")?.open === true);
await ctx.close();
if (openDuringSearchIme || openDuringBodyIme) {
  throw new Error(`CDP IME composition opened shortcut dialog: search=${openDuringSearchIme}, body=${openDuringBodyIme}`);
}
return { uploadTa, annTa, openDuringSearchIme, openDuringBodyIme };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pubId": self.pub_mat.pk,
            },
        )

    # F17-T2-2 complementary ([data-no-js-only] strictly hidden when JS enabled)
    def test_f17_t2_no_js_controls_strictly_hidden_when_js_enabled(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

const summary = {};
for (const route of payload.routes) {
  await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const res = await page.evaluate(() => {
    const hasJs = document.documentElement.classList.contains("has-js");
    const els = Array.from(document.querySelectorAll("[data-no-js-only]"));
    const visible = els
      .filter((el) => getComputedStyle(el).display !== "none")
      .map((el) => ({ tag: el.tagName, cls: el.className, display: getComputedStyle(el).display }));
    return { hasJs, count: els.length, visible };
  });
  if (!res.hasJs || res.visible.length > 0) {
    throw new Error(`[data-no-js-only] visible under JS on ${route}: ${JSON.stringify(res)}`);
  }
  summary[route] = res.count;
}
await ctx.close();
return summary;
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "routes": [
                    "/?record_type=publication",
                    "/upload/",
                    f"/materials/{self.pub_mat.pk}/",
                    "/publications/",
                    "/recycle-bin/",
                    f"/projects/{self.group.pk}/files/",
                ],
            },
        )

    # F17-T2-4
    def test_f17_t2_24px_os_text_scale_zero_clipping(self) -> None:
        scenario_js = r"""
const summary = {};
for (const profile of payload.profiles) {
  const vp = profile.viewport;
  const ctx = await browser.newContext({
    viewport: vp,
    hasTouch: vp.width <= 480,
    bypassCSP: true,
  });
  const page = await ctx.newPage();
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  for (const route of profile.routes) {
    await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
    await page.addStyleTag({ content: "html { font-size: 24px !important; }" });
    await page.waitForTimeout(40);
    const audit = await page.evaluate(() => {
      const rootSize = parseFloat(getComputedStyle(document.documentElement).fontSize);
      const scrollW = document.documentElement.scrollWidth;
      const innerW = window.innerWidth;
      const clipped = [];
      for (const el of document.querySelectorAll("main button, main a.button, main input:not([type='hidden']), main select")) {
        if (el.closest("details:not([open])")) continue;
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) continue;
        if (rect.right > innerW + 2) {
          clipped.push({ tag: el.tagName, text: (el.textContent || el.value || "").trim().slice(0, 30), right: rect.right, innerW });
        }
      }
      return { rootSize, scrollW, innerW, clipped };
    });
    if (audit.rootSize < 23.5 || audit.scrollW > audit.innerW || audit.clipped.length > 0) {
      throw new Error(`24px OS text-scale clipping/overflow on ${route} @ ${vp.width}: ${JSON.stringify(audit)}`);
    }
    summary[`${vp.width}:${route}`] = { rootSize: audit.rootSize, scrollW: audit.scrollW, innerW: audit.innerW };
  }
  await ctx.close();
}
return summary;
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "profiles": [
                    {
                        "viewport": {"width": 1280, "height": 800},
                        "routes": [
                            "/",
                            "/upload/",
                            f"/materials/{self.pub_mat.pk}/",
                            "/workspace/starred/",
                        ],
                    },
                    {
                        "viewport": {"width": 390, "height": 844},
                        "routes": [
                            "/",
                            "/upload/",
                            f"/materials/{self.pub_mat.pk}/",
                            "/workspace/starred/",
                        ],
                    },
                ],
            },
        )

    # F17-T2-5
    def test_f17_t2_no_js_end_to_end_core_flows_zero_blocked_actions(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();

// 1) Login
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

// 2) Upload a publication without JS
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles("#id_files", {
  name: "nojs_flow_paper.pdf",
  mimeType: "application/pdf",
  buffer: Buffer.from(payload.pdfBase64, "base64"),
});
await page.selectOption("#id_record_type", "publication");
await page.fill("#id_title", "NoJS Full Journey Paper");
await page.check('#upload-groups input[type="checkbox"]');
await page.fill("#id_authors", "Zhang, Ming");
await page.fill("#id_publication_year", "2026");
await page.fill("#id_doi", "10.1109/NOJS.2026.777");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click("#upload-submit-btn"),
]);
const matHref = await page.getAttribute('.manage-table a[href^="/materials/"]', "href");
if (!matHref) throw new Error("Missing uploaded material link on batch page");

// 3) Toggle star on detail page -> verify in /workspace/starred/
await page.goto(`${payload.baseUrl}${matHref}`, { waitUntil: "networkidle" });
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('[data-star-form] button[type="submit"]'),
]);
await page.goto(`${payload.baseUrl}/workspace/starred/`, { waitUntil: "networkidle" });
const starredOk = await page.evaluate(() => document.body.textContent.includes("NoJS Full Journey Paper"));
if (!starredOk) throw new Error("No-JS starred material missing from /workspace/starred/");

// 4) Post annotation without JS
await page.goto(`${payload.baseUrl}${matHref}`, { waitUntil: "networkidle" });
await page.fill("#ann-body-input", "No-JS end-to-end annotation check.");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('form.annotation-create-form button[type="submit"]'),
]);
const annOk = await page.evaluate(() => document.body.textContent.includes("No-JS end-to-end annotation check."));
if (!annOk) throw new Error("No-JS annotation did not persist");

// 5) Save filter via no-JS disclosure
await page.goto(`${payload.baseUrl}/?record_type=publication`, { waitUntil: "networkidle" });
await page.click("details.save-filter-disclosure summary");
await page.fill("#save-filter-name", "NoJS Journey Preset");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click("details.save-filter-disclosure button[type='submit']"),
]);
const sfOk = await page.evaluate(() => document.body.textContent.includes("NoJS Journey Preset"));
if (!sfOk) throw new Error("No-JS saved filter missing from preset bar");

// 6) Soft-delete via [data-delete-fallback] and verify removed from /workspace/starred/
await page.goto(`${payload.baseUrl}${matHref}`, { waitUntil: "networkidle" });
await page.click("details[data-delete-fallback] summary");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('details[data-delete-fallback] button[type="submit"]'),
]);
await page.goto(`${payload.baseUrl}/workspace/starred/`, { waitUntil: "networkidle" });
const removedFromStarred = await page.evaluate(() => !document.body.textContent.includes("NoJS Full Journey Paper"));
await ctx.close();
if (!removedFromStarred) throw new Error("Soft-deleted material still visible in /workspace/starred/");
return { matHref, starredOk, annOk, sfOk, removedFromStarred };
"""
        res = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pdfBase64": base64.b64encode(make_pdf_bytes("NoJS Full Journey PDF")).decode("ascii"),
            },
        )
        # Clean up created material & saved filter so empty-state tests remain order-independent
        from library.models import Material, SavedFilter

        mat_id = int(str(res["matHref"]).strip("/").split("/")[-1])
        mat_obj = Material.objects.get(pk=mat_id)
        mat_obj.current_version = None
        mat_obj.save(update_fields=["current_version"])
        mat_obj.versions.all().delete()
        mat_obj.delete()
        SavedFilter.objects.filter(user=self.staff, name="NoJS Journey Preset").delete()

    # F18-T1-1 / T1-2 / T1-3 complementary (6 missing §5.1 routes + mobile expanded filters + explicit dark)
    def test_f18_t1_missing_core_routes_light_dark_and_mobile_expanded_filters_axe(self) -> None:
        missing_staff_routes = [
            {"path": f"/batches/{self.batch.pk}/", "label": "batch-detail"},
            {"path": "/my/uploads/", "label": "my-uploads"},
            {"path": "/manage/groups/", "label": "manage-groups"},
            {"path": "/manage/categories/", "label": "manage-categories"},
            {"path": "/manage/journals/", "label": "manage-journals"},
        ]
        staff_reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=missing_staff_routes,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            viewports=_ALL_VIEWPORTS,
            schemes=["light", "dark"],
            timeout=240.0,
            test_case=self,
        )
        assert_no_a11y_violations(staff_reports, check_overflow=True, test_case=self)

        # /password/change/ with forced-password-change user across all 4 viewports in light & dark
        pw_reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=[{"path": "/password/change/", "label": "password-change"}],
            credentials=(self.forced_pw_user.username, DEFAULT_E2E_PASSWORD),
            viewports=_ALL_VIEWPORTS,
            schemes=["light", "dark"],
            timeout=180.0,
            test_case=self,
        )
        assert_no_a11y_violations(pw_reports, check_overflow=True, test_case=self)

        # Mobile 390x844 & 320x640 expanded filters state on / in light & dark
        mob_contexts = [
            {"viewport": (390, 844), "colorScheme": "light", "forcedColors": "none", "hasTouch": True},
            {"viewport": (390, 844), "colorScheme": "dark", "forcedColors": "none", "hasTouch": True},
            {"viewport": (320, 640), "colorScheme": "light", "forcedColors": "none", "hasTouch": True},
            {"viewport": (320, 640), "colorScheme": "dark", "forcedColors": "none", "hasTouch": True},
        ]
        mob_expanded_reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=[
                {
                    "path": "/",
                    "label": "home-mobile-filters-expanded",
                    "actionJs": "document.querySelector('.search-filters-summary')?.click();",
                }
            ],
            contexts=mob_contexts,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            test_case=self,
        )
        assert_no_a11y_violations(mob_expanded_reports, check_overflow=True, test_case=self)

        # Explicit [data-theme-set="dark"] scan on secondary CSS pages (/materials/<id>/, /upload/, /manage/audit/)
        explicit_dark_routes = [
            {
                "path": f"/materials/{self.pub_mat.pk}/",
                "label": "explicit-dark-detail",
                "actionJs": "document.querySelector('#workspace-topbar [data-theme-set=\"dark\"]')?.click();",
            },
            {
                "path": "/upload/",
                "label": "explicit-dark-upload",
                "actionJs": "document.querySelector('#workspace-topbar [data-theme-set=\"dark\"]')?.click();",
            },
            {
                "path": "/manage/audit/",
                "label": "explicit-dark-audit",
                "actionJs": "document.querySelector('#workspace-topbar [data-theme-set=\"dark\"]')?.click();",
            },
        ]
        dark_sec_reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=explicit_dark_routes,
            contexts=[
                {"viewport": (1280, 800), "colorScheme": "light", "forcedColors": "none"},
                {"viewport": (390, 844), "colorScheme": "light", "forcedColors": "none", "hasTouch": True},
            ],
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            test_case=self,
        )
        assert_no_a11y_violations(dark_sec_reports, check_overflow=True, test_case=self)

    # F18-T1-4
    def test_f18_t1_forced_colors_active_all_4_viewports_borders_and_focus_rings(self) -> None:
        fc_routes = [
            {"path": "/?record_type=publication", "label": "fc-home-chips-toggle"},
            {"path": "/upload/", "label": "fc-upload-form"},
            {"path": "/manage/users/", "label": "fc-manage-table"},
            {
                "path": f"/materials/{self.pub_mat.pk}/",
                "label": "fc-detail-open-dialog",
                "actionJs": "document.querySelector('[data-open-delete-dialog]')?.click();",
            },
        ]
        fc_reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=fc_routes,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            viewports=_ALL_VIEWPORTS,
            schemes=["forced-colors"],
            timeout=240.0,
            test_case=self,
        )
        assert_no_a11y_violations(fc_reports, check_overflow=True, test_case=self)

        # Verify computed borders & :focus-visible outline under forced-colors: active
        scenario_js = r"""
for (const vp of [{ width: 1280, height: 800 }, { width: 320, height: 640 }]) {
  const ctx = await browser.newContext({
    viewport: vp,
    colorScheme: "light",
    forcedColors: "active",
    hasTouch: vp.width <= 480,
  });
  const page = await ctx.newPage();
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  await page.goto(`${payload.baseUrl}/?record_type=publication`, { waitUntil: "networkidle" });
  // Trigger keyboard Tab focus so :focus-visible activates
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  const homeFc = await page.evaluate(() => {
    const active = document.activeElement;
    const activeCs = active ? getComputedStyle(active) : null;
    const btn = document.querySelector("a.button.primary");
    const chip = document.querySelector("a.filter-chip");
    const card = document.querySelector(".material-card");
    return {
      forcedColorsMatch: window.matchMedia("(forced-colors: active)").matches,
      activeTag: active?.tagName || "",
      focusOutlineStyle: activeCs?.outlineStyle || "",
      focusOutlineWidth: parseFloat(activeCs?.outlineWidth || "0"),
      btnBorderWidth: btn ? parseFloat(getComputedStyle(btn).borderTopWidth) : 0,
      chipBorderWidth: chip ? parseFloat(getComputedStyle(chip).borderTopWidth) : 0,
      cardBorderWidth: card
        ? Math.max(parseFloat(getComputedStyle(card).borderTopWidth), parseFloat(getComputedStyle(card).borderBottomWidth))
        : 0,
    };
  });
  if (
    !homeFc.forcedColorsMatch ||
    homeFc.focusOutlineStyle === "none" ||
    homeFc.focusOutlineWidth < 1 ||
    homeFc.btnBorderWidth < 1 ||
    homeFc.chipBorderWidth < 1 ||
    homeFc.cardBorderWidth < 1
  ) {
    throw new Error(`Forced-colors borders/focus check failed (${vp.width}): ${JSON.stringify(homeFc)}`);
  }

  await page.goto(`${payload.baseUrl}/materials/${payload.pubId}/`, { waitUntil: "networkidle" });
  await page.click("[data-open-delete-dialog]");
  const dlgBorder = await page.evaluate(() => {
    const dlg = document.querySelector("#delete-material-dialog");
    return dlg && dlg.open ? parseFloat(getComputedStyle(dlg).borderTopWidth) : 0;
  });
  await ctx.close();
  if (dlgBorder < 1) {
    throw new Error(`Forced-colors open <dialog> border missing (${vp.width}): ${dlgBorder}`);
  }
}
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pubId": self.pub_mat.pk,
            },
        )

    # F18-T1-5
    def test_f18_t1_axe_runs_without_external_network_and_under_strict_csp(self) -> None:
        routes = [
            "/",
            "/workspace/starred/",
            "/publications/",
            "/upload/",
            f"/materials/{self.pub_mat.pk}/",
            "/manage/audit/",
            "/system/",
        ]
        reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=routes,
            contexts=[
                {"viewport": (1280, 800), "colorScheme": "light", "forcedColors": "none"},
                {"viewport": (1280, 800), "colorScheme": "dark", "forcedColors": "none"},
            ],
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            check_external_requests=True,
            test_case=self,
        )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)
        for rep in reports:
            self.assertEqual(rep.get("externalRequests"), [])

        # Confirm zero securitypolicyviolation events while axe runs with bypassCSP: false
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push(e.violatedDirective);
  });
});
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await page.evaluate(helpers.axeSrc);
const res = await page.evaluate(async () => {
  const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
  await settleAnimations();
  const report = await window.axe.run(document, {
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    iframes: false,
  });
  return {
    blocking: (report.violations || []).filter((v) => ["critical", "serious"].includes(v.impact)),
    cspViolations: window.__cspViolations || [],
  };
});
await ctx.close();
if (res.blocking.length || res.cspViolations.length) {
  throw new Error(`Strict-CSP axe scan failed: ${JSON.stringify(res)}`);
}
return { ok: true };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
            include_axe=True,
        )

    # F18-T2-1
    def test_f18_t2_axe_open_dialogs_command_palette_and_shortcut_modal(self) -> None:
        # #command-palette in light mode (test_phase3_a11y_axe scanned dark)
        cmd_light = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=[
                {
                    "path": "/",
                    "label": "command-palette-light",
                    "actionJs": (
                        "(async () => {"
                        "  document.querySelector('.cmd-trigger[data-open-command-palette]')?.click();"
                        "  await new Promise((r) => setTimeout(r, 250));"
                        "})()"
                    ),
                }
            ],
            contexts=[{"viewport": (1280, 800), "colorScheme": "light", "forcedColors": "none"}],
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            test_case=self,
        )
        assert_no_a11y_violations(cmd_light, check_overflow=True, test_case=self)

        # #shortcut-help-dialog in dark mode + 320x640 light/dark (test_phase3_a11y_axe scanned 1280x800 light)
        shortcut_reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=[
                {
                    "path": "/",
                    "label": "shortcut-dialog",
                    "actionJs": (
                        "(async () => {"
                        "  document.querySelector('#shortcut-help-dialog')?.showModal();"
                        "  await new Promise((r) => setTimeout(r, 250));"
                        "})()"
                    ),
                }
            ],
            contexts=[
                {"viewport": (1280, 800), "colorScheme": "dark", "forcedColors": "none"},
                {"viewport": (320, 640), "colorScheme": "light", "forcedColors": "none", "hasTouch": True},
                {"viewport": (320, 640), "colorScheme": "dark", "forcedColors": "none", "hasTouch": True},
            ],
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            test_case=self,
        )
        assert_no_a11y_violations(shortcut_reports, check_overflow=True, test_case=self)

        # #delete-material-dialog & #new-folder-dialog in light & dark
        modal_reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=[
                {
                    "path": f"/materials/{self.pub_mat.pk}/",
                    "label": "delete-material-dialog",
                    "actionJs": (
                        "(async () => {"
                        "  document.querySelector('[data-open-delete-dialog]')?.click();"
                        "  await new Promise((r) => setTimeout(r, 250));"
                        "})()"
                    ),
                },
                {
                    "path": f"/projects/{self.group.pk}/files/",
                    "label": "new-folder-dialog",
                    "actionJs": (
                        "(async () => {"
                        "  document.querySelector('[data-modal-open=\"new-folder-dialog\"]')?.click();"
                        "  await new Promise((r) => setTimeout(r, 250));"
                        "})()"
                    ),
                },
            ],
            contexts=[
                {"viewport": (1280, 800), "colorScheme": "light", "forcedColors": "none"},
                {"viewport": (1280, 800), "colorScheme": "dark", "forcedColors": "none"},
            ],
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            test_case=self,
        )
        assert_no_a11y_violations(modal_reports, check_overflow=True, test_case=self)

    # F18-T2-2
    def test_f18_t2_axe_empty_states_light_and_dark(self) -> None:
        empty_ctx = [
            {"viewport": (1280, 800), "colorScheme": "light", "forcedColors": "none"},
            {"viewport": (1280, 800), "colorScheme": "dark", "forcedColors": "none"},
            {"viewport": (390, 844), "colorScheme": "light", "forcedColors": "none", "hasTouch": True},
            {"viewport": (390, 844), "colorScheme": "dark", "forcedColors": "none", "hasTouch": True},
        ]
        # Empty / (no search match) & empty /recycle-bin/ as staff
        staff_empty_reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=[
                {"path": "/?q=no_such_match_xyz_999", "label": "home-empty"},
                {"path": "/recycle-bin/", "label": "recycle-bin-empty"},
            ],
            contexts=empty_ctx,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            test_case=self,
        )
        assert_no_a11y_violations(staff_empty_reports, check_overflow=True, test_case=self)

        # Empty /projects/ & /workspace/starred/ as 0-group, 0-star user
        user_empty_reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=[
                {"path": "/projects/", "label": "projects-empty"},
                {"path": "/workspace/starred/", "label": "starred-empty"},
            ],
            contexts=empty_ctx,
            credentials=(self.empty_user.username, DEFAULT_E2E_PASSWORD),
            test_case=self,
        )
        assert_no_a11y_violations(user_empty_reports, check_overflow=True, test_case=self)

    # F18-T2-3
    def test_f18_t2_axe_form_validation_error_and_409_states(self) -> None:
        scenario_js = r"""
const runAxeOnCurrent = async (page, label, expectedStatus) => {
  await page.evaluate(helpers.axeSrc);
  const report = await page.evaluate(async () => {
    const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
    await settleAnimations();
    const r = await window.axe.run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
      iframes: false,
    });
    return {
      axeVersion: (r.testEngine && r.testEngine.version) || "",
      violations: r.violations || [],
      overflow: {
        scrollWidth: document.documentElement.scrollWidth,
        innerWidth: window.innerWidth,
        hasOverflow: document.documentElement.scrollWidth > window.innerWidth,
      },
    };
  });
  return {
    label,
    route: new URL(page.url()).pathname,
    httpStatus: expectedStatus,
    violations: report.violations,
    overflow: report.overflow,
    errors: [],
  };
};

const reports = [];
for (const scheme of ["light", "dark"]) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme: scheme });
  const page = await ctx.newPage();

  // 1) /login/ invalid credentials error alert
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', "Wrong-Password!999");
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);
  await page.waitForSelector(".alert.error", { timeout: 5000 });
  reports.push(await runAxeOnCurrent(page, `login-error-${scheme}`, 200));

  // Now login cleanly
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  // 2) /publications/import-bib/ empty/malformed BibTeX error alert
  await page.goto(`${payload.baseUrl}/publications/import-bib/`, { waitUntil: "networkidle" });
  await page.fill("#bib-text-input", "not valid bibtex {{{");
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"].primary'),
  ]);
  await page.waitForSelector(".alert.error", { timeout: 5000 });
  reports.push(await runAxeOnCurrent(page, `import-bib-error-${scheme}`, 200));

  // 3) /upload/ client-side group validation error state (#group-error visible with aria-invalid="true")
  await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
  await page.setInputFiles("#id_files", {
    name: "validation_sample.txt",
    mimeType: "text/plain",
    buffer: Buffer.from("sample"),
  });
  await page.evaluate(() => {
    for (const cb of document.querySelectorAll('#upload-groups input[type="checkbox"]')) {
      if (cb.checked) cb.click();
    }
    const form = document.querySelector("form.upload-layout");
    if (form) form.noValidate = true;
  });
  await page.click("#upload-submit-btn");
  await page.waitForSelector("#group-error:not([hidden])", { timeout: 5000 });
  reports.push(await runAxeOnCurrent(page, `upload-error-${scheme}`, 200));

  // 4) /materials/<id>/edit/ HTTP 409 conflict banner state
  await page.goto(`${payload.baseUrl}/materials/${payload.editPubId}/edit/`, { waitUntil: "networkidle" });
  // Simulate stale expected_updated_at token before submitting
  await page.evaluate(() => {
    const inp = document.querySelector('input[name="expected_updated_at"]');
    if (inp) inp.value = "1000000000";
  });
  const [resp409] = await Promise.all([
    page.waitForResponse((r) => r.url().includes(`/materials/${payload.editPubId}/edit/`) && r.request().method() === "POST"),
    page.click('button[type="submit"].primary'),
  ]);
  await page.waitForSelector(".conflict-banner", { timeout: 5000 });
  reports.push(await runAxeOnCurrent(page, `edit-409-conflict-${scheme}`, resp409.status()));

  await ctx.close();
}
return { reports };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        data = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "editPubId": self.edit_pub_mat.pk,
            },
            include_axe=True,
        )
        reports = data["reports"]
        self.assertEqual(len(reports), 8)
        conflict_statuses = [r["httpStatus"] for r in reports if "409-conflict" in r["label"]]
        self.assertEqual(conflict_statuses, [409, 409])
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)

    # F18-T2-4
    def test_f18_t2_axe_helper_detects_intentional_violation_regression_check(self) -> None:
        bad_html = (
            b'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            b"<title>Intentional A11y Violation Fixture</title></head>"
            b'<body><main id="main-content"><h1>Broken Fixture</h1>'
            b'<img src="/ok"><button type="button"></button><input type="text">'
            b"</main></body></html>"
        )

        class _BrokenHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(bad_html)))
                self.end_headers()
                self.wfile.write(bad_html)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _BrokenHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            reports = run_axe_audit_batch(
                base_url=f"http://127.0.0.1:{port}",
                routes=[{"path": "/broken", "label": "intentional-violation"}],
                contexts=[{"viewport": (1280, 800), "colorScheme": "light", "forcedColors": "none"}],
                test_case=self,
            )
            with self.assertRaises(self.failureException) as ctx:
                assert_no_a11y_violations(reports, test_case=self)
            msg = str(ctx.exception)
            self.assertIn("blocking violation", msg)
            self.assertTrue("image-alt" in msg or "button-name" in msg or "label" in msg)
        finally:
            httpd.shutdown()
            httpd.server_close()

    # F18-T2-5
    def test_f18_t2_all_core_pages_single_h1_landmarks_and_heading_hierarchy(self) -> None:
        routes = [
            "/",
            "/workspace/starred/",
            "/workspace/recent/",
            "/filters/saved/",
            "/projects/",
            f"/projects/{self.group.pk}/",
            f"/projects/{self.group.pk}/files/",
            f"/projects/{self.group.pk}/files/{self.folder.pk}/",
            "/publications/",
            "/publications/import-bib/",
            "/upload/",
            f"/batches/{self.batch.pk}/",
            "/my/uploads/",
            f"/materials/{self.pub_mat.pk}/",
            f"/materials/{self.pub_mat.pk}/edit/",
            f"/materials/{self.pub_mat.pk}/preview/",
            "/account/",
            "/recycle-bin/",
            "/system/",
            "/manage/",
            "/manage/users/",
            "/manage/groups/",
            "/manage/collections/",
            "/manage/categories/",
            "/manage/journals/",
            "/manage/audit/",
        ]
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

const failures = [];
for (const route of payload.routes) {
  const resp = await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const status = resp ? resp.status() : 0;
  const audit = await page.evaluate(() => {
    const mainCount = document.querySelectorAll("main").length;
    const headerCount = document.querySelectorAll("header").length;
    const navCount = document.querySelectorAll("nav").length;
    const navCurrentCount = document.querySelectorAll('nav.main-nav [aria-current="page"]').length;

    const visibleHeadings = Array.from(document.querySelectorAll("h1, h2, h3, h4, h5, h6")).filter((h) => {
      const dlg = h.closest("dialog");
      if (dlg && !dlg.open) return false;
      return true;
    });
    const h1Count = visibleHeadings.filter((h) => h.tagName === "H1").length;
    const levels = visibleHeadings.map((h) => Number(h.tagName.slice(1)));
    let skipped = null;
    for (let i = 1; i < levels.length; i += 1) {
      if (levels[i] > levels[i - 1] + 1) {
        skipped = { from: levels[i - 1], to: levels[i], levels };
        break;
      }
    }
    return { mainCount, headerCount, navCount, navCurrentCount, h1Count, skipped };
  });
  if (
    status !== 200 ||
    audit.mainCount !== 1 ||
    audit.headerCount < 1 ||
    audit.navCount < 1 ||
    audit.navCurrentCount !== 1 ||
    audit.h1Count !== 1 ||
    audit.skipped !== null
  ) {
    failures.push({ route, status, ...audit });
  }
}
await ctx.close();
if (failures.length) {
  throw new Error(`Landmark / heading hierarchy check failed: ${JSON.stringify(failures)}`);
}
return { checkedRoutes: payload.routes.length };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "routes": routes,
            },
        )
