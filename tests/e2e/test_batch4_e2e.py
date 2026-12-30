"""Opaque-box Playwright + axe-core E2E tests for Stage 1 Batch 4 (Op 1-10 & P2)."""

from __future__ import annotations

import unittest

from tests.e2e.a11y_axe import AXE_MIN_JS_PATH, WAIT_FOR_SETTLED_ANIMATIONS_JS
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
    make_text_bytes,
)
from tests.e2e.test_system_adaptation_e2e import run_node_playwright

ensure_e2e_django()

from library.models import Material, PersonalAccessToken, PublicationMetadata  # noqa: E402


class Batch4PolishE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "b4_e2e_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="理",
            must_change_password=False,
        )
        cls.manager = SeedFactory.create_user(
            "b4_e2e_manager",
            password=DEFAULT_E2E_PASSWORD,
            first_name="负",
            last_name="责",
            must_change_password=False,
        )
        cls.member = SeedFactory.create_user(
            "b4_e2e_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="成",
            last_name="员",
            must_change_password=False,
        )
        cls.pub_group = SeedFactory.seed_public_group("B4 E2E 公共组")
        cls.priv_group = SeedFactory.create_group(
            "B4 E2E 课题组",
            members=[cls.member],
            managers=[cls.manager],
        )
        cls.folder_priv = SeedFactory.create_folder(cls.priv_group, "实验记录", created_by=cls.staff)

        cls.pdf_mat, _ = SeedFactory.create_material_with_version(
            title="B4 E2E Optical Paper",
            uploaded_by=cls.staff,
            groups=[cls.priv_group],
            folder=cls.folder_priv,
            file_name="optical.pdf",
            file_bytes=make_pdf_bytes("B4 Optical PDF"),
            content_type="application/pdf",
            record_type=Material.RecordType.PUBLICATION,
        )
        PublicationMetadata.objects.create(
            material=cls.pdf_mat,
            authors="Zhang Wei",
            publication_year=2025,
            journal_name="Optics Express",
        )
        cls.txt_mat, _ = SeedFactory.create_material_with_version(
            title="B4 E2E Target Dataset",
            uploaded_by=cls.staff,
            groups=[cls.priv_group],
            folder=cls.folder_priv,
            file_name="dataset.txt",
            file_bytes=make_text_bytes("dataset payload"),
        )
        PersonalAccessToken.create_token(user=cls.member, name="B4PAT", scopes=["read"])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_op1_op2_op3_op6_op7_op8_js_mobile_dark_and_a11y(self) -> None:
        scenario_js = r"""
const fs = require("fs");
const axeSource = fs.readFileSync(payload.axePath, "utf8");
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;

async function checkPage(page, label) {
  const layout = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }));
  if (layout.scrollWidth > layout.clientWidth) {
    throw new Error(`Horizontal overflow on ${label}: ${layout.scrollWidth} > ${layout.clientWidth}`);
  }
  await page.evaluate(settleAnimations);
  await page.evaluate(axeSource);
  const results = await page.evaluate(async () => {
    return await window.axe.run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    });
  });
  const bad = (results.violations || []).filter((v) => v.impact === "serious" || v.impact === "critical");
  if (bad.length) {
    const details = bad.map((v) => ({ id: v.id, nodes: (v.nodes || []).map((n) => n.target) }));
    throw new Error(`axe violations on ${label}: ${JSON.stringify(details)}`);
  }
}

for (const theme of ["light", "dark"]) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await ctx.newPage();
  const cspErrors = [];
  page.on("securitypolicyviolation", (e) => cspErrors.push(e.violatedDirective));
  await page.addInitScript((t) => { localStorage.setItem("teaminfo:theme", t); }, theme);

  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.staffUsername);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([page.waitForURL((u) => !u.pathname.includes("/login/")), page.click('button[type="submit"]')]);

  // 1. Op 1: empty saved-presets hidden when empty & no filters, visible with guidance once filter applied, Esc restore & Enter custom name
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  const presetBarHiddenOnEmpty = await page.evaluate(() => Boolean(document.querySelector("[data-saved-presets]")?.hidden));
  if (!presetBarHiddenOnEmpty) {
    throw new Error(`Expected [data-saved-presets] hidden on default empty home (${theme})`);
  }
  await checkPage(page, `home-${theme}`);

  await page.goto(`${payload.baseUrl}/?sort=created_at`, { waitUntil: "networkidle" });
  await checkPage(page, `home-sort-${theme}`);

  await page.goto(`${payload.baseUrl}/?q=ZeroResultWatch_${theme}`, { waitUntil: "networkidle" });
  const emptyGuidance = await page.locator("[data-preset-empty]").textContent();
  if (!emptyGuidance || !emptyGuidance.includes("设置筛选条件后可保存为常用视图")) {
    throw new Error(`Missing empty guidance in preset bar (${theme}): ${emptyGuidance}`);
  }
  await page.click("[data-save-preset]");
  await page.waitForSelector("#save-filter-name");
  await page.keyboard.press("Escape");
  const closedAfterEsc = await page.evaluate(() => !document.querySelector("[data-save-filter-disclosure]").open);
  if (!closedAfterEsc) throw new Error("Esc did not close save-filter disclosure");

  await page.click("[data-save-preset]");
  await page.fill("#save-filter-name", `Watch_${theme}`);
  await Promise.all([
    page.waitForResponse((r) => r.url().includes("/filters/saved/") && r.status() === 201),
    page.keyboard.press("Enter"),
  ]);
  const renameBtnText = await page.locator(".preset-chip-action").first().textContent();
  if (renameBtnText.trim() !== "重命名") {
    throw new Error(`Expected 重命名 button text, got ${renameBtnText}`);
  }

  // Delete temporary Watch_${theme} so next theme iteration also starts with empty saved_filters
  await Promise.all([
    page.waitForResponse((r) => r.url().includes("/filters/saved/") && r.url().includes("/delete/") && r.status() === 200),
    page.click(`.preset-chip button[aria-label="删除已存筛选 Watch_${theme}"]`),
  ]);

  // 2. Op 3 & Op 7: directory quick preview + star, publications direct preview
  await page.goto(`${payload.baseUrl}/projects/${payload.privGroupId}/files/${payload.folderId}/`, { waitUntil: "networkidle" });
  const dirStarSelector = `.directory-file-actions [data-star-url="/materials/${payload.pdfMatId}/star/"]`;
  await Promise.all([
    page.waitForResponse((r) => r.url().includes(`/materials/${payload.pdfMatId}/star/`) && r.status() === 200),
    page.click(dirStarSelector),
  ]);
  const dirStarred = await page.locator(dirStarSelector).getAttribute("aria-pressed");
  if (dirStarred !== "true") throw new Error(`Expected directory star pressed=true, got ${dirStarred}`);
  await checkPage(page, `directory-${theme}`);

  await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
  const pubPreviewCount = await page.locator(`.pub-item-actions a[href="/materials/${payload.pdfMatId}/preview/"]`).count();
  if (pubPreviewCount !== 1) throw new Error("Missing direct preview link on publications page");
  await checkPage(page, `publications-${theme}`);

  // 3. Op 2: detail page in JS mode lazy-loads #rel-target-select on interaction
  await page.goto(`${payload.baseUrl}/materials/${payload.pdfMatId}/`, { waitUntil: "networkidle" });
  const initialOptCount = await page.locator("#rel-target-select option").count();
  if (initialOptCount !== 1) throw new Error(`Expected 1 placeholder option initially in JS mode, got ${initialOptCount}`);
  await page.click(".relation-add-form .ui-select-wrap:has(#rel-target-select) .ui-select-trigger");
  await page.waitForFunction(() => document.querySelectorAll("#rel-target-select option").length > 1);
  await page.keyboard.press("Escape");
  await checkPage(page, `detail-${theme}`);

  // 4. Op 6: workspace_recent star toggle syncs across lists
  await page.goto(`${payload.baseUrl}/workspace/recent/`, { waitUntil: "networkidle" });
  const recentBtn = page.locator(`[data-star-form][action="/materials/${payload.pdfMatId}/star/"] [data-star-toggle]`).first();
  await Promise.all([
    page.waitForResponse((r) => r.url().includes(`/materials/${payload.pdfMatId}/star/`) && r.status() === 200),
    recentBtn.click(),
  ]);
  const recentPressed = await recentBtn.getAttribute("aria-pressed");
  if (recentPressed !== "false") throw new Error(`Expected unstarred in recent, got ${recentPressed}`);
  await checkPage(page, `recent-${theme}`);

  // 5. Op 8: 3-tier nav, /manage/users/ role/status filters, /manage/groups/ local checkbox search
  await page.goto(`${payload.baseUrl}/manage/users/?role=member&status=has_pat`, { waitUntil: "networkidle" });
  const userRows = await page.locator("#manage-users-table tbody tr:not([data-filter-empty]):not([data-empty-row])").count();
  if (userRows !== 1) throw new Error(`Expected 1 filtered PAT member row, got ${userRows}`);
  await checkPage(page, `manage-users-${theme}`);

  await page.goto(`${payload.baseUrl}/manage/groups/${payload.privGroupId}/`, { waitUntil: "networkidle" });
  const checklistFilter = page.locator("fieldset[data-checklist-filter] .checklist-filter-input").first();
  await checklistFilter.fill("b4_e2e_member");
  const visibleRows = await page.locator("fieldset[data-checklist-filter]").first().locator("input[type='checkbox']:visible").count();
  if (visibleRows !== 1) throw new Error(`Expected 1 visible checkbox after local search, got ${visibleRows}`);
  await checklistFilter.fill("");
  await checkPage(page, `manage-groups-${theme}`);

  if (cspErrors.length) throw new Error(`CSP violations (${theme}): ${cspErrors.join(",")}`);
  await ctx.close();

  // 6. JS-enabled mobile 390x844 (hasTouch: false) WCAG 2.2 AA audit (empty saved_filters + active filters + workspace + manage)
  const mobJsCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: false });
  const mobJsPage = await mobJsCtx.newPage();
  const mobCspErrors = [];
  mobJsPage.on("securitypolicyviolation", (e) => mobCspErrors.push(e.violatedDirective));
  await mobJsPage.addInitScript((t) => { localStorage.setItem("teaminfo:theme", t); }, theme);

  await mobJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await mobJsPage.fill('input[name="username"]', payload.memberUsername);
  await mobJsPage.fill('input[name="password"]', payload.password);
  await Promise.all([mobJsPage.waitForURL((u) => !u.pathname.includes("/login/")), mobJsPage.click('button[type="submit"]')]);

  await mobJsPage.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  const mobPresetHidden = await mobJsPage.evaluate(() => Boolean(document.querySelector("[data-saved-presets]")?.hidden));
  if (!mobPresetHidden) {
    throw new Error(`Expected [data-saved-presets] hidden at 390x844 on empty home (${theme})`);
  }
  const clearFilterBoxes = await mobJsPage.evaluate(() =>
    Array.from(document.querySelectorAll("a.clear-filters")).map((el) => {
      const r = el.getBoundingClientRect();
      return { text: el.textContent.trim(), width: r.width, height: r.height };
    })
  );
  if (clearFilterBoxes.some((b) => b.width > 0 && b.height > 0 && (b.width < 24 || b.height < 24))) {
    throw new Error(`Mobile 390x844 a.clear-filters < 24x24 (${theme}): ${JSON.stringify(clearFilterBoxes)}`);
  }
  await checkPage(mobJsPage, `mobile-390-home-empty-${theme}`);

  await mobJsPage.goto(`${payload.baseUrl}/?q=Optical`, { waitUntil: "networkidle" });
  const emptyPresetVisible = await mobJsPage.locator("[data-preset-empty]").isVisible();
  if (!emptyPresetVisible) {
    throw new Error(`Expected [data-preset-empty] visible at 390x844 with active filter (${theme})`);
  }

  for (const [label, path] of [
    ["home-q", "/?q=Optical"],
    ["home-sort", "/?sort=created_at"],
    ["directory", `/projects/${payload.privGroupId}/files/${payload.folderId}/`],
    ["recent", "/workspace/recent/"],
    ["publications", "/publications/"],
  ]) {
    await mobJsPage.goto(`${payload.baseUrl}${path}`, { waitUntil: "networkidle" });
    await checkPage(mobJsPage, `mobile-390-${label}-${theme}`);
  }
  if (mobCspErrors.length) throw new Error(`Mobile CSP violations (${theme}): ${mobCspErrors.join(",")}`);
  await mobJsCtx.close();

  // Also verify staff admin tables at 390x844 (hasTouch: false)
  const mobStaffCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: false });
  const mobStaffPage = await mobStaffCtx.newPage();
  const mobStaffCspErrors = [];
  mobStaffPage.on("securitypolicyviolation", (e) => mobStaffCspErrors.push(e.violatedDirective));
  await mobStaffPage.addInitScript((t) => { localStorage.setItem("teaminfo:theme", t); }, theme);

  await mobStaffPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await mobStaffPage.fill('input[name="username"]', payload.staffUsername);
  await mobStaffPage.fill('input[name="password"]', payload.password);
  await Promise.all([mobStaffPage.waitForURL((u) => !u.pathname.includes("/login/")), mobStaffPage.click('button[type="submit"]')]);

  for (const [label, path] of [
    ["manage-users", "/manage/users/?role=member&status=has_pat"],
    ["manage-groups", `/manage/groups/${payload.privGroupId}/`],
  ]) {
    await mobStaffPage.goto(`${payload.baseUrl}${path}`, { waitUntil: "networkidle" });
    await checkPage(mobStaffPage, `mobile-390-${label}-${theme}`);
  }
  if (mobStaffCspErrors.length) throw new Error(`Mobile staff CSP violations (${theme}): ${mobStaffCspErrors.join(",")}`);
  await mobStaffCtx.close();
}

// Mobile 390x844 overflow + No-JS end-to-end check
const mobCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, javaScriptEnabled: false });
const mobPage = await mobCtx.newPage();
await mobPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await mobPage.fill('input[name="username"]', payload.memberUsername);
await mobPage.fill('input[name="password"]', payload.password);
await Promise.all([mobPage.waitForURL((u) => !u.pathname.includes("/login/")), mobPage.click('button[type="submit"]')]);

for (const path of ["/", `/projects/${payload.privGroupId}/files/${payload.folderId}/`, "/workspace/recent/", "/publications/"]) {
  await mobPage.goto(`${payload.baseUrl}${path}`, { waitUntil: "load" });
  const ov = await mobPage.evaluate(() => ({
    sw: document.documentElement.scrollWidth,
    cw: document.documentElement.clientWidth,
  }));
  if (ov.sw > ov.cw) throw new Error(`Mobile No-JS overflow on ${path}: ${ov.sw} > ${ov.cw}`);
}

// No-JS home card star via formaction redirects back to home with query preserved
await mobPage.goto(`${payload.baseUrl}/?q=Optical`, { waitUntil: "load" });
const homeNoJsStar = mobPage.locator(`[data-no-js-only][formaction*="/materials/${payload.pdfMatId}/star/"]`);
await Promise.all([
  mobPage.waitForURL((u) => u.pathname === "/" && u.search.includes("q=Optical")),
  homeNoJsStar.click(),
]);
const pressedAfter = await mobPage.locator(`[data-no-js-only][formaction*="/materials/${payload.pdfMatId}/star/"]`).getAttribute("aria-pressed");
if (pressedAfter !== "true") throw new Error(`No-JS home star failed, aria-pressed=${pressedAfter}`);

// Member navigation shows 回收站 but hides staff-only 系统状态/系统管理
const navText = await mobPage.locator("nav.main-nav").textContent();
if (
  !navText.includes("项目协作与工具") ||
  !navText.includes("处理任务") ||
  !navText.includes("回收站") ||
  navText.includes("系统状态") ||
  navText.includes("系统管理")
) {
  throw new Error(`Member nav tiers incorrect: ${navText}`);
}
await mobCtx.close();
return { ok: true };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        res = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "staffUsername": self.staff.username,
                "memberUsername": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
                "privGroupId": self.priv_group.pk,
                "folderId": self.folder_priv.pk,
                "pdfMatId": self.pdf_mat.pk,
                "axePath": str(AXE_MIN_JS_PATH),
            },
        )
        self.assertTrue(res["ok"])
