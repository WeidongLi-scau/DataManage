"""Playwright E2E regression tests for custom UI controls, disclosures, alerts, pickers, and quick actions."""

from __future__ import annotations

import unittest

from tests.e2e.a11y_axe import WAIT_FOR_SETTLED_ANIMATIONS_JS
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
    make_png_bytes,
    make_text_bytes,
    run_node_playwright,
)

ensure_e2e_django()


class UiControlsPlaywrightTests(unittest.TestCase):
    """End-to-end Playwright tests for F13 (custom UI controls & progressive enhancement)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from library.models import AuditLog

        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "ui_e2e_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        cls.group_a = SeedFactory.create_group(
            "Alpha 控制组",
            members=[cls.staff],
            managers=[cls.staff],
            created_by=cls.staff,
        )
        cls.group_b = SeedFactory.create_group(
            "Beta 控制组",
            members=[cls.staff],
            managers=[cls.staff],
            created_by=cls.staff,
        )
        cls.folder_a1 = SeedFactory.create_folder(cls.group_a, "Alpha 数据", created_by=cls.staff)
        cls.folder_a2 = SeedFactory.create_folder(cls.group_a, "Alpha 论文", created_by=cls.staff)
        cls.folder_b1 = SeedFactory.create_folder(cls.group_b, "Beta 样本", created_by=cls.staff)

        for idx in range(1, 9):
            SeedFactory.create_category(f"类别 {idx:02d}")

        cls.mat_pdf, _ = SeedFactory.create_material_with_version(
            title="E2E Sample PDF",
            description="Sample PDF for custom UI controls verification.",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a1,
            file_name="sample.pdf",
            file_bytes=make_pdf_bytes("UI Controls Sample PDF"),
            preview_pdf_bytes=make_pdf_bytes("UI Controls Sample PDF"),
            record_type="material",
        )
        cls.mat_img, _ = SeedFactory.create_material_with_version(
            title="E2E Sample Chart",
            description="Sample PNG publication for preview zoom and filter tests.",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a1,
            file_name="chart.png",
            file_bytes=make_png_bytes(160, 100, (34, 84, 209, 255)),
            record_type="publication",
            pub_kwargs={"authors": "Zhang, Ming", "publication_year": 2026},
        )
        cls.mat_txt, _ = SeedFactory.create_material_with_version(
            title="E2E Sample Notes",
            description="Sample text file for multi-select checkbox tests.",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a1,
            file_name="notes.txt",
            file_bytes=make_text_bytes("UI controls sample notes.\n"),
            record_type="material",
        )

        AuditLog.objects.create(
            actor=cls.staff,
            action="material.upload",
            object_type="material",
            object_id=str(cls.mat_pdf.pk),
            details={"title": cls.mat_pdf.title, "file": "sample.pdf"},
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_custom_select_open_search_ime_keyboard_cascading_and_no_js(self) -> None:
        scenario_js = r"""
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const pageErrors = [];
const cspViolations = [];
page.on("pageerror", (err) => pageErrors.push(err.message));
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

  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await page.waitForSelector('select#search-group[data-ui-select-ready="1"]');
  await page.evaluate(settleAnimations);

  const initialInlineStyles = await page.evaluate(() => document.querySelectorAll("[style]").length);
  if (initialInlineStyles !== 0) {
    throw new Error(`Expected 0 [style] attributes on initial / load, found ${initialInlineStyles}`);
  }

  // 1. Open & Select on #search-group
  const nativeInfo = await page.evaluate(() => {
    const sel = document.getElementById("search-group");
    const wrap = sel?.closest(".ui-select-wrap");
    const cs = sel ? getComputedStyle(sel) : null;
    return {
      hasWrap: Boolean(wrap),
      hasNativeClass: Boolean(sel?.classList.contains("ui-select-native")),
      opacity: cs?.opacity || "",
      pointerEvents: cs?.pointerEvents || "",
      tabIndex: sel?.tabIndex ?? null,
    };
  });
  if (!nativeInfo.hasWrap || !nativeInfo.hasNativeClass || nativeInfo.opacity !== "0" || nativeInfo.pointerEvents !== "none" || nativeInfo.tabIndex !== -1) {
    throw new Error(`Unexpected native select wrapper state: ${JSON.stringify(nativeInfo)}`);
  }

  const groupTrigger = page.locator(".ui-select-wrap:has(#search-group) > button.ui-select-trigger");
  const groupPopover = page.locator(".ui-select-wrap:has(#search-group) .ui-select-popover");
  await groupTrigger.click();
  if ((await groupTrigger.getAttribute("aria-expanded")) !== "true") {
    throw new Error("Expected #search-group trigger aria-expanded=true after click");
  }
  const openPopoverCheck = await page.evaluate(() => {
    const trig = document.querySelector(".ui-select-wrap:has(#search-group) > button.ui-select-trigger");
    const pop = document.querySelector(".ui-select-wrap:has(#search-group) .ui-select-popover");
    const trigRect = trig.getBoundingClientRect();
    const popRect = pop.getBoundingClientRect();
    return {
      inlineStyleCount: document.querySelectorAll("[style]").length,
      trigRect: { left: trigRect.left, bottom: trigRect.bottom, width: trigRect.width },
      popRect: { left: popRect.left, top: popRect.top, width: popRect.width, height: popRect.height },
      anchorAttr: trig.dataset.uiAnchor || "",
      popAnchorAttr: pop.dataset.uiAnchor || "",
    };
  });
  if (
    openPopoverCheck.inlineStyleCount !== 0 ||
    !openPopoverCheck.anchorAttr ||
    openPopoverCheck.anchorAttr !== openPopoverCheck.popAnchorAttr ||
    openPopoverCheck.popRect.height <= 0 ||
    openPopoverCheck.popRect.top < openPopoverCheck.trigRect.bottom - 1 ||
    openPopoverCheck.popRect.top > openPopoverCheck.trigRect.bottom + 24 ||
    Math.abs(openPopoverCheck.popRect.left - openPopoverCheck.trigRect.left) > 24 ||
    openPopoverCheck.popRect.width < openPopoverCheck.trigRect.width - 1
  ) {
    throw new Error(`Open popover alignment / zero-style check failed: ${JSON.stringify(openPopoverCheck)}`);
  }
  await groupPopover.locator(`.ui-select-option[data-value="${payload.groupAId}"]`).click();
  const groupState = await page.evaluate(() => ({
    val: document.getElementById("search-group").value,
    text: document.querySelector(".ui-select-wrap:has(#search-group) .ui-select-value")?.textContent?.trim() || "",
    expanded: document.querySelector(".ui-select-wrap:has(#search-group) > button.ui-select-trigger")?.getAttribute("aria-expanded"),
  }));
  if (groupState.val !== String(payload.groupAId) || !groupState.text.includes("Alpha 控制组") || groupState.expanded !== "false") {
    throw new Error(`#search-group select failed: ${JSON.stringify(groupState)}`);
  }

  // Reset #search-group back to "" so #search-folder shows both Alpha and Beta groups
  await groupTrigger.click();
  await groupPopover.locator('.ui-select-option[data-value=""]').click();

  // 2. Auto-search >= 8 options (category) vs < 8 (record_type), plus folder search & empty state
  const catTrigger = page.locator('.ui-select-wrap:has(select[name="category"]) > button.ui-select-trigger');
  await catTrigger.click();
  const catSearchHidden = await page.locator('.ui-select-wrap:has(select[name="category"]) .ui-select-search').evaluate((el) => el.hidden);
  if (catSearchHidden) {
    throw new Error("Expected category select (>= 8 options) to show search box");
  }
  await page.keyboard.press("Escape");

  const recTrigger = page.locator('.ui-select-wrap:has(select[name="record_type"]) > button.ui-select-trigger');
  await recTrigger.click();
  const recSearchHidden = await page.locator('.ui-select-wrap:has(select[name="record_type"]) .ui-select-search').evaluate((el) => el.hidden);
  if (!recSearchHidden) {
    throw new Error("Expected record_type select (3 options) to hide search box");
  }
  await page.keyboard.press("Escape");

  const folderTrigger = page.locator(".ui-select-wrap:has(#search-folder) > button.ui-select-trigger");
  const folderPopover = page.locator(".ui-select-wrap:has(#search-folder) .ui-select-popover");
  await folderTrigger.click();
  await page.waitForFunction(() => document.activeElement?.classList.contains("ui-select-search-input"));
  const folderSearchInput = folderPopover.locator(".ui-select-search-input");
  await folderSearchInput.fill("Alpha 数据");
  const searchMatchState = await folderPopover.evaluate((pop) => {
    const visibleOpts = Array.from(pop.querySelectorAll(".ui-select-option:not([hidden])")).map((el) => el.textContent.trim());
    const visibleGroups = Array.from(pop.querySelectorAll(".ui-select-group:not([hidden])")).length;
    const emptyHidden = pop.querySelector(".ui-select-empty")?.hidden;
    return { visibleOpts, visibleGroups, emptyHidden };
  });
  if (searchMatchState.visibleOpts.length !== 1 || !searchMatchState.visibleOpts[0].includes("Alpha 数据") || searchMatchState.visibleGroups !== 1 || !searchMatchState.emptyHidden) {
    throw new Error(`Folder search filter failed: ${JSON.stringify(searchMatchState)}`);
  }

  await folderSearchInput.fill("zzz_no_match");
  const emptyState = await folderPopover.evaluate((pop) => ({
    visibleOpts: pop.querySelectorAll(".ui-select-option:not([hidden])").length,
    emptyHidden: pop.querySelector(".ui-select-empty")?.hidden,
    emptyText: pop.querySelector(".ui-select-empty")?.textContent?.trim() || "",
  }));
  if (emptyState.visibleOpts !== 0 || emptyState.emptyHidden || emptyState.emptyText !== "没有匹配的选项") {
    throw new Error(`Folder empty state failed: ${JSON.stringify(emptyState)}`);
  }

  // 3. IME Guard on #search-folder search input
  await folderSearchInput.fill("");
  const beforeImeVal = await page.evaluate(() => document.getElementById("search-folder").value);
  const cdp = await ctx.newCDPSession(page);
  await cdp.send("Input.imeSetComposition", { text: "样本", selectionStart: 2, selectionEnd: 2 });
  await page.keyboard.press("Enter");
  await page.keyboard.press("Escape");
  const afterCdpIme = await page.evaluate(() => ({
    expanded: document.querySelector(".ui-select-wrap:has(#search-folder) > button.ui-select-trigger")?.getAttribute("aria-expanded"),
    val: document.getElementById("search-folder").value,
  }));
  if (afterCdpIme.expanded !== "true" || afterCdpIme.val !== beforeImeVal) {
    throw new Error(`CDP IME composition guard failed: ${JSON.stringify(afterCdpIme)}`);
  }
  await folderPopover.locator(".ui-select-search-input").evaluate((el) => {
    el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", keyCode: 229, bubbles: true, cancelable: true }));
    el.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", keyCode: 229, bubbles: true, cancelable: true }));
  });
  if ((await folderTrigger.getAttribute("aria-expanded")) !== "true") {
    throw new Error("Expected keyCode===229 guard to keep popover open");
  }
  await cdp.send("Input.insertText", { text: "样本" });
  await page.keyboard.press("Escape");
  if ((await folderTrigger.getAttribute("aria-expanded")) !== "false") {
    throw new Error("Expected Escape after IME commit to close popover");
  }

  // 4. Full Keyboard Nav on non-searchable select[name="sort"] + closed-trigger typeahead on #search-group
  const sortTrigger = page.locator('.ui-select-wrap:has(select[name="sort"]) > button.ui-select-trigger');
  await sortTrigger.focus();
  await page.keyboard.press("ArrowDown");
  if ((await sortTrigger.getAttribute("aria-expanded")) !== "true") {
    throw new Error("Expected ArrowDown on closed sort trigger to open popover");
  }
  await page.keyboard.press("End");
  const endActive = await page.evaluate(() => {
    const trig = document.querySelector('.ui-select-wrap:has(select[name="sort"]) > button.ui-select-trigger');
    const activeId = trig?.getAttribute("aria-activedescendant");
    return activeId ? document.getElementById(activeId)?.dataset.value : null;
  });
  if (endActive !== "file_size") {
    throw new Error(`Expected End to activate last sort option, got ${endActive}`);
  }
  await page.keyboard.press("Home");
  const homeActive = await page.evaluate(() => {
    const trig = document.querySelector('.ui-select-wrap:has(select[name="sort"]) > button.ui-select-trigger');
    const activeId = trig?.getAttribute("aria-activedescendant");
    return activeId ? document.getElementById(activeId)?.dataset.value : null;
  });
  if (homeActive !== "") {
    throw new Error(`Expected Home to activate automatic sorting, got ${homeActive}`);
  }
  // Step through explicit latest upload to earliest upload, then exercise Space and ArrowUp.
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Space");
  const afterSpace = await page.evaluate(() => ({
    val: document.querySelector('select[name="sort"]').value,
    expanded: document.querySelector('.ui-select-wrap:has(select[name="sort"]) > button.ui-select-trigger')?.getAttribute("aria-expanded"),
    focused: document.activeElement === document.querySelector('.ui-select-wrap:has(select[name="sort"]) > button.ui-select-trigger'),
  }));
  if (afterSpace.val !== "created_at" || afterSpace.expanded !== "false" || !afterSpace.focused) {
    throw new Error(`Space commit failed: ${JSON.stringify(afterSpace)}`);
  }

  await page.keyboard.press("Enter");
  await page.keyboard.press("ArrowUp");
  await page.keyboard.press("Enter");
  const afterEnter = await page.evaluate(() => document.querySelector('select[name="sort"]').value);
  if (afterEnter !== "-created_at") {
    throw new Error(`ArrowUp + Enter commit failed: ${afterEnter}`);
  }

  await page.keyboard.press("Enter");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Escape");
  const afterEsc = await page.evaluate(() => ({
    val: document.querySelector('select[name="sort"]').value,
    expanded: document.querySelector('.ui-select-wrap:has(select[name="sort"]) > button.ui-select-trigger')?.getAttribute("aria-expanded"),
    focused: document.activeElement === document.querySelector('.ui-select-wrap:has(select[name="sort"]) > button.ui-select-trigger'),
  }));
  if (afterEsc.val !== "-created_at" || afterEsc.expanded !== "false" || !afterEsc.focused) {
    throw new Error(`Escape cancel failed: ${JSON.stringify(afterEsc)}`);
  }

  // Closed-trigger single-char typeahead on #search-group
  await groupTrigger.focus();
  await page.keyboard.press("b");
  const afterTypeahead = await page.evaluate(() => ({
    val: document.getElementById("search-group").value,
    text: document.querySelector(".ui-select-wrap:has(#search-group) .ui-select-value")?.textContent?.trim() || "",
  }));
  if (afterTypeahead.val !== String(payload.groupBId) || !afterTypeahead.text.includes("Beta 控制组")) {
    throw new Error(`Closed-trigger typeahead failed: ${JSON.stringify(afterTypeahead)}`);
  }

  // 5. Cascading #search-group <-> #search-folder & selectOption sync
  await folderTrigger.click();
  await folderPopover.locator(`.ui-select-option[data-value="${payload.folderB1Id}"]`).click();
  if ((await page.evaluate(() => document.getElementById("search-folder").value)) !== String(payload.folderB1Id)) {
    throw new Error("Expected folder_b1 selected under group_b");
  }
  await groupTrigger.click();
  await groupPopover.locator(`.ui-select-option[data-value="${payload.groupAId}"]`).click();

  const cascadeState = await page.evaluate(() => {
    const folderSel = document.getElementById("search-folder");
    const statusEl = document.getElementById("folder-filter-status");
    return {
      folderVal: folderSel.value,
      triggerText: document.querySelector(".ui-select-wrap:has(#search-folder) .ui-select-value")?.textContent?.trim() || "",
      statusVisible: Boolean(statusEl && !statusEl.hidden),
    };
  });
  if (cascadeState.folderVal !== "" || cascadeState.triggerText !== "全部文件夹" || !cascadeState.statusVisible) {
    throw new Error(`Cascading reset failed: ${JSON.stringify(cascadeState)}`);
  }
  await folderTrigger.click();
  const hasFolderB1Option = await folderPopover.locator(`.ui-select-option[data-value="${payload.folderB1Id}"]`).count();
  if (hasFolderB1Option !== 0) {
    throw new Error("Expected folder_b1 to be excluded after switching #search-group to group_a");
  }
  await page.keyboard.press("Escape");

  // Playwright selectOption syncs trigger display
  await page.selectOption('select[name="record_type"]', "publication");
  const syncedTriggerText = await page.locator('.ui-select-wrap:has(select[name="record_type"]) .ui-select-value').innerText();
  if (syncedTriggerText.trim() !== "已发表成果") {
    throw new Error(`Expected selectOption sync to update trigger text, got ${syncedTriggerText}`);
  }

  await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
  await page.waitForSelector('select[data-ui-select-ready="1"]');
  const pubAudit = await page.evaluate(() => ({
    inlineStyleCount: document.querySelectorAll("[style]").length,
    violations: window.__cspViolations || [],
  }));
  if (pubAudit.inlineStyleCount !== 0 || pubAudit.violations.length !== 0) {
    throw new Error(`/publications/ zero-[style]/CSP check failed: ${JSON.stringify(pubAudit)}`);
  }
} finally {
  await ctx.close();
}

// 5b. Fallback positioning mode (without CSS Anchor Positioning) via adoptedStyleSheets
const fbCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const fbPage = await fbCtx.newPage();
fbPage.on("pageerror", (err) => pageErrors.push(err.message));
await fbPage.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
  });
  if (typeof CSS !== "undefined" && typeof CSS.supports === "function") {
    const origSupports = CSS.supports.bind(CSS);
    CSS.supports = (prop, ...rest) => {
      if (typeof prop === "string" && (prop.includes("position-anchor") || prop.includes("position-area"))) {
        return false;
      }
      return origSupports(prop, ...rest);
    };
  }
});
try {
  await fbPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await fbPage.fill('input[name="username"]', payload.username);
  await fbPage.fill('input[name="password"]', payload.password);
  await Promise.all([
    fbPage.waitForNavigation({ waitUntil: "networkidle" }),
    fbPage.click('button[type="submit"]'),
  ]);
  await fbPage.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await fbPage.waitForSelector('select#search-group[data-ui-select-ready="1"]');
  await fbPage.locator(".ui-select-wrap:has(#search-group) > button.ui-select-trigger").click();
  const fbCheck = await fbPage.evaluate(() => {
    const trig = document.querySelector(".ui-select-wrap:has(#search-group) > button.ui-select-trigger");
    const pop = document.querySelector(".ui-select-wrap:has(#search-group) .ui-select-popover");
    const sheet = document.adoptedStyleSheets[document.adoptedStyleSheets.length - 1];
    const initialRules = sheet ? sheet.cssRules.length : 0;
    for (let i = 0; i < 5; i += 1) {
      window.dispatchEvent(new Event("resize"));
    }
    const afterResizeRules = sheet ? sheet.cssRules.length : 0;
    const trigRect = trig.getBoundingClientRect();
    const popRect = pop.getBoundingClientRect();
    return {
      inlineStyleCount: document.querySelectorAll("[style]").length,
      isPositioned: pop.classList.contains("is-positioned"),
      initialRules,
      afterResizeRules,
      trigRect: { left: trigRect.left, bottom: trigRect.bottom, width: trigRect.width },
      popRect: { left: popRect.left, top: popRect.top, width: popRect.width, height: popRect.height },
      violations: window.__cspViolations || [],
    };
  });
  if (
    fbCheck.inlineStyleCount !== 0 ||
    !fbCheck.isPositioned ||
    fbCheck.initialRules < 1 ||
    fbCheck.afterResizeRules !== fbCheck.initialRules ||
    fbCheck.violations.length !== 0 ||
    fbCheck.popRect.height <= 0 ||
    fbCheck.popRect.top < fbCheck.trigRect.bottom - 1 ||
    fbCheck.popRect.top > fbCheck.trigRect.bottom + 24 ||
    Math.abs(fbCheck.popRect.left - fbCheck.trigRect.left) > 24 ||
    fbCheck.popRect.width < fbCheck.trigRect.width - 1
  ) {
    throw new Error(`Fallback positioning check failed: ${JSON.stringify(fbCheck)}`);
  }
} finally {
  await fbCtx.close();
}

// 6. No-JS native <select> fallback
const noJsCtx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const noJsPage = await noJsCtx.newPage();
try {
  await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await noJsPage.fill('input[name="username"]', payload.username);
  await noJsPage.fill('input[name="password"]', payload.password);
  await Promise.all([
    noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
    noJsPage.click('button[type="submit"]'),
  ]);
  await noJsPage.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await noJsPage.locator(".search-filters-summary").press("Enter");
  await noJsPage.locator("[data-mobile-filters][open] #search-group").waitFor();
  const noJsState = await noJsPage.evaluate(() => {
    const wrappers = document.querySelectorAll(".ui-select-wrap, .ui-select-popover").length;
    const grp = document.getElementById("search-group");
    const rec = document.querySelector('select[name="record_type"]');
    return {
      wrappers,
      grpOpacity: grp ? getComputedStyle(grp).opacity : "",
      recOpacity: rec ? getComputedStyle(rec).opacity : "",
      grpRect: grp ? grp.getBoundingClientRect() : null,
      recRect: rec ? rec.getBoundingClientRect() : null,
    };
  });
  if (noJsState.wrappers !== 0 || noJsState.grpOpacity !== "1" || noJsState.recOpacity !== "1" || !(noJsState.grpRect?.height > 0) || !(noJsState.recRect?.height > 0)) {
    throw new Error(`No-JS native select fallback invalid: ${JSON.stringify(noJsState)}`);
  }
  await noJsPage.selectOption('select[name="record_type"]', "publication");
  await Promise.all([
    noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
    noJsPage.click('.search-form button[type="submit"]'),
  ]);
  const filtered = await noJsPage.evaluate(() => ({
    url: window.location.search,
    titles: Array.from(document.querySelectorAll(".material-title")).map((el) => el.textContent.trim()),
  }));
  if (!filtered.url.includes("record_type=publication") || filtered.titles.length !== 1 || filtered.titles[0] !== "E2E Sample Chart") {
    throw new Error(`No-JS native select filter failed: ${JSON.stringify(filtered)}`);
  }
} finally {
  await noJsCtx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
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
                "groupAId": self.group_a.pk,
                "groupBId": self.group_b.pk,
                "folderB1Id": self.folder_b1.pk,
            },
        )

    def test_custom_checkboxes_indeterminate_and_details_disclosure_badge(self) -> None:
        scenario_js = r"""
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (err) => pageErrors.push(err.message));

try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  // 1. Custom checkboxes & :indeterminate on /
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await page.evaluate(settleAnimations);

  const styleInfo = await page.evaluate(() => {
    const box = document.querySelector('input[name="materials"]');
    const cs = box ? getComputedStyle(box) : null;
    const before = box ? getComputedStyle(box, "::before") : null;
    return {
      appearance: cs?.appearance || "",
      borderRadius: cs?.borderRadius || "",
      beforeContent: before?.content || "",
    };
  });
  if (styleInfo.appearance !== "none" || styleInfo.borderRadius !== "4px" || styleInfo.beforeContent === "none") {
    throw new Error(`Custom checkbox style mismatch: ${JSON.stringify(styleInfo)}`);
  }

  const materialBoxes = page.locator('input[name="materials"]');
  const totalBoxes = await materialBoxes.count();
  if (totalBoxes !== 3) {
    throw new Error(`Expected 3 material checkboxes, found ${totalBoxes}`);
  }

  await materialBoxes.nth(0).check();
  const indState = await page.evaluate(() => {
    const all = document.querySelector("[data-select-page]");
    const countText = document.querySelector("[data-selection-count]")?.textContent?.trim() || "";
    return {
      checked: all?.checked,
      indeterminate: all?.indeterminate,
      matchesIndeterminate: all?.matches(":indeterminate"),
      countText,
    };
  });
  if (indState.checked !== false || indState.indeterminate !== true || indState.matchesIndeterminate !== true || indState.countText !== "已选 1 项") {
    throw new Error(`Indeterminate state failed on /: ${JSON.stringify(indState)}`);
  }

  await materialBoxes.nth(1).check();
  await materialBoxes.nth(2).check();
  const allCheckedState = await page.evaluate(() => {
    const all = document.querySelector("[data-select-page]");
    return {
      checked: all?.checked,
      indeterminate: all?.indeterminate,
      countText: document.querySelector("[data-selection-count]")?.textContent?.trim() || "",
    };
  });
  if (allCheckedState.checked !== true || allCheckedState.indeterminate !== false || allCheckedState.countText !== "已选 3 项") {
    throw new Error(`All-checked state failed on /: ${JSON.stringify(allCheckedState)}`);
  }

  await page.locator("[data-select-page]").click();
  const clearedState = await page.evaluate(() => ({
    checkedCount: document.querySelectorAll('input[name="materials"]:checked').length,
    countText: document.querySelector("[data-selection-count]")?.textContent?.trim() || "",
  }));
  if (clearedState.checkedCount !== 0 || clearedState.countText !== "已选 0 项") {
    throw new Error(`Clear selection via [data-select-page] failed: ${JSON.stringify(clearedState)}`);
  }

  // 2. <details.advanced-filters> toggle & live + SSR badge
  const initialAdv = await page.evaluate(() => {
    const details = document.querySelector("details.advanced-filters");
    const badge = details?.querySelector("summary [data-filter-count-badge]");
    return { open: details?.open, badgeVisible: Boolean(badge && !badge.hidden) };
  });
  if (initialAdv.open !== false || initialAdv.badgeVisible) {
    throw new Error(`Expected closed advanced-filters with no badge initially: ${JSON.stringify(initialAdv)}`);
  }

  await page.click("details.advanced-filters > summary");
  await page.evaluate(settleAnimations);
  if (!(await page.evaluate(() => document.querySelector("details.advanced-filters")?.open))) {
    throw new Error("Expected details.advanced-filters to open on summary click");
  }
  const hasPubSub = await page.evaluate(() => Boolean(document.querySelector("details.advanced-filters-sub > summary")));
  if (hasPubSub) {
    await page.click("details.advanced-filters-sub > summary");
    await page.evaluate(settleAnimations);
  }

  await page.fill('input[name="author"]', "Zhang");
  await page.fill('input[name="year"]', "2026");
  const liveBadge = await page.evaluate(() => {
    const badge = document.querySelector("details.advanced-filters summary .filter-active[data-filter-count-badge]");
    return { exists: Boolean(badge), hidden: badge?.hidden, text: badge?.textContent?.trim() || "" };
  });
  if (!liveBadge.exists || liveBadge.hidden || liveBadge.text !== "· 2") {
    throw new Error(`Live advanced filter badge failed: ${JSON.stringify(liveBadge)}`);
  }

  await page.fill('input[name="author"]', "");
  await page.fill('input[name="year"]', "");
  const badgeHiddenAfterClear = await page.evaluate(() => document.querySelector("details.advanced-filters summary [data-filter-count-badge]")?.hidden);
  if (!badgeHiddenAfterClear) {
    throw new Error("Expected advanced filter badge to hide after clearing inputs");
  }

  await page.goto(`${payload.baseUrl}/?author=Zhang&year=2026`, { waitUntil: "networkidle" });
  const ssrAdv = await page.evaluate(() => {
    const details = document.querySelector("details.advanced-filters");
    const badge = details?.querySelector("summary .filter-active");
    return {
      open: details?.open,
      hidden: badge?.hidden,
      text: badge?.textContent?.trim() || "",
    };
  });
  if (ssrAdv.open !== true || ssrAdv.hidden || ssrAdv.text !== "· 2") {
    throw new Error(`SSR advanced-filters badge failed: ${JSON.stringify(ssrAdv)}`);
  }

  // 3. Directory :indeterminate & details.toolbar-disclosure toggle
  await page.goto(`${payload.baseUrl}/projects/${payload.groupAId}/files/${payload.folderA1Id}/`, { waitUntil: "networkidle" });
  await page.evaluate(settleAnimations);
  await page.locator('#directory-materials-form input[name="materials"]').nth(0).check();
  const dirInd = await page.evaluate(() => {
    const all = document.querySelector("#directory-materials-form [data-select-page]");
    return {
      checked: all?.checked,
      indeterminate: all?.indeterminate,
      matchesIndeterminate: all?.matches(":indeterminate"),
    };
  });
  if (dirInd.checked !== false || dirInd.indeterminate !== true || dirInd.matchesIndeterminate !== true) {
    throw new Error(`Directory indeterminate check failed: ${JSON.stringify(dirInd)}`);
  }

  const toolbarInitial = await page.evaluate(() => document.querySelector("details.toolbar-disclosure")?.open);
  if (toolbarInitial !== false) {
    throw new Error(`Expected details.toolbar-disclosure initially closed, got ${toolbarInitial}`);
  }
  await page.click("details.toolbar-disclosure > summary");
  if ((await page.evaluate(() => document.querySelector("details.toolbar-disclosure")?.open)) !== true) {
    throw new Error("Expected details.toolbar-disclosure to open on click");
  }
  await page.click("details.toolbar-disclosure > summary");
  if ((await page.evaluate(() => document.querySelector("details.toolbar-disclosure")?.open)) !== false) {
    throw new Error("Expected details.toolbar-disclosure to close on second click");
  }
} finally {
  await ctx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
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
                "groupAId": self.group_a.pk,
                "folderA1Id": self.folder_a1.pk,
            },
        )

    def test_errorlist_rendering_and_date_presets(self) -> None:
        scenario_js = r"""
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
const pageErrors = [];

// 1. .alert.error ul.errorlist rendering at 1440x900 and 390x844
for (const vp of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
  const ctx = await browser.newContext({ viewport: vp, hasTouch: vp.width <= 480 });
  const page = await ctx.newPage();
  page.on("pageerror", (err) => pageErrors.push(err.message));
  try {
    await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
    await page.fill('input[name="username"]', payload.username);
    await page.fill('input[name="password"]', "WrongPassword!999");
    await Promise.all([
      page.waitForNavigation({ waitUntil: "networkidle" }),
      page.click('button[type="submit"]'),
    ]);
    const errInfo = await page.evaluate(() => {
      const ul = document.querySelector(".alert.error ul.errorlist");
      const cs = ul ? getComputedStyle(ul) : null;
      return {
        exists: Boolean(ul),
        listStyleType: cs?.listStyleType || "",
        paddingLeft: cs?.paddingLeft || "",
        marginLeft: cs?.marginLeft || "",
        ulOverflow: ul ? ul.scrollWidth > ul.clientWidth : true,
        docOverflow: document.documentElement.scrollWidth > window.innerWidth,
      };
    });
    if (!errInfo.exists || errInfo.listStyleType !== "none" || errInfo.paddingLeft !== "0px" || errInfo.marginLeft !== "0px" || errInfo.ulOverflow || errInfo.docOverflow) {
      throw new Error(`Errorlist rendering check failed (${vp.width}x${vp.height}): ${JSON.stringify(errInfo)}`);
    }
  } finally {
    await ctx.close();
  }
}

// 2. Quick date presets on / and /manage/audit/
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
page.on("pageerror", (err) => pageErrors.push(err.message));
try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await page.click("details.advanced-filters > summary");
  await page.evaluate(settleAnimations);

  const computeExpectedRanges = () => {
    const fmt = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const d7 = new Date(today);
    d7.setDate(d7.getDate() - 6);
    const d30 = new Date(today);
    d30.setDate(d30.getDate() - 29);
    return {
      "7d": { from: fmt(d7), to: fmt(today) },
      "30d": { from: fmt(d30), to: fmt(today) },
      "year": { from: `${today.getFullYear()}-01-01`, to: fmt(today) },
    };
  };
  const expectedRanges = computeExpectedRanges();

  for (const preset of ["7d", "30d", "year"]) {
    await page.click(`[data-date-preset="${preset}"]`);
    const expected = expectedRanges[preset];
    const state = await page.evaluate(() => {
      const fromVal = document.getElementById("search-upload-after").value;
      const toVal = document.getElementById("search-upload-before").value;
      const pressedMap = Object.fromEntries(
        Array.from(document.querySelectorAll("[data-date-preset]")).map((b) => [b.dataset.datePreset, b.getAttribute("aria-pressed")])
      );
      const badgeText = document.querySelector("details.advanced-filters summary [data-filter-count-badge]")?.textContent?.trim() || "";
      return { fromVal, toVal, pressedMap, badgeText };
    });

    if (state.fromVal !== expected.from || state.toVal !== expected.to || state.pressedMap[preset] !== "true" || state.badgeText !== "· 2") {
      throw new Error(`Home date preset ${preset} failed: ${JSON.stringify({ expected, ...state })}`);
    }
    for (const other of ["7d", "30d", "year", "clear"].filter((k) => k !== preset)) {
      if (state.pressedMap[other] !== "false") {
        throw new Error(`Expected sibling ${other} aria-pressed=false when ${preset} active: ${JSON.stringify(state.pressedMap)}`);
      }
    }
  }

  await page.click('[data-date-preset="clear"]');
  const clearedHome = await page.evaluate(() => ({
    fromVal: document.getElementById("search-upload-after").value,
    toVal: document.getElementById("search-upload-before").value,
    allFalse: Array.from(document.querySelectorAll("[data-date-preset]")).every((b) => b.getAttribute("aria-pressed") === "false"),
    badgeHidden: document.querySelector("details.advanced-filters summary [data-filter-count-badge]")?.hidden,
  }));
  if (clearedHome.fromVal !== "" || clearedHome.toVal !== "" || !clearedHome.allFalse || !clearedHome.badgeHidden) {
    throw new Error(`Home date preset clear failed: ${JSON.stringify(clearedHome)}`);
  }

  // /manage/audit/ date preset + SSR reload
  await page.goto(`${payload.baseUrl}/manage/audit/`, { waitUntil: "networkidle" });
  await page.click('[data-date-preset="7d"]');
  const auditPreSubmit = await page.evaluate(() => ({
    fromVal: document.getElementById("audit-date-from").value,
    toVal: document.getElementById("audit-date-to").value,
    pressed: document.querySelector('[data-date-preset="7d"]')?.getAttribute("aria-pressed"),
  }));
  if (auditPreSubmit.fromVal !== expectedRanges["7d"].from || auditPreSubmit.toVal !== expectedRanges["7d"].to || auditPreSubmit.pressed !== "true") {
    throw new Error(`Audit 7d preset failed before submit: ${JSON.stringify({ expected: expectedRanges["7d"], ...auditPreSubmit })}`);
  }

  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click(".audit-filter-actions button.primary"),
  ]);
  const auditPostSubmit = await page.evaluate(() => {
    const params = new URLSearchParams(window.location.search);
    return {
      qFrom: params.get("date_from"),
      qTo: params.get("date_to"),
      pressed7d: document.querySelector('[data-date-preset="7d"]')?.getAttribute("aria-pressed"),
      pressed30d: document.querySelector('[data-date-preset="30d"]')?.getAttribute("aria-pressed"),
    };
  });
  if (
    auditPostSubmit.qFrom !== expectedRanges["7d"].from ||
    auditPostSubmit.qTo !== expectedRanges["7d"].to ||
    auditPostSubmit.pressed7d !== "true" ||
    auditPostSubmit.pressed30d !== "false"
  ) {
    throw new Error(`Audit 7d SSR reload failed: ${JSON.stringify({ expected: expectedRanges["7d"], ...auditPostSubmit })}`);
  }
} finally {
  await ctx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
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
        )

    def test_file_picker_preview_clear_and_no_js_fallback(self) -> None:
        scenario_js = r"""
const pageErrors = [];

// 1. JS Mode on detail.html and publications_import_bib.html
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
page.on("pageerror", (err) => pageErrors.push(err.message));
try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  const cases = [
    {
      url: `${payload.baseUrl}/materials/${payload.matPdfId}/`,
      preOpen: "details.replace-details > summary",
      inputSelector: "#replace-file-input",
      fileName: "updated_spec.pdf",
      mimeType: "application/pdf",
      content: "%PDF-1.4\nupdated\n",
    },
    {
      url: `${payload.baseUrl}/publications/import-bib/`,
      preOpen: null,
      inputSelector: "#bib-file-input",
      fileName: "references.bib",
      mimeType: "text/plain",
      content: "@article{k2026, title={Test}, year={2026}}\n",
    },
  ];

  for (const item of cases) {
    await page.goto(item.url, { waitUntil: "networkidle" });
    if (item.preOpen) {
      await page.click(item.preOpen);
    }
    const initPicker = await page.evaluate((sel) => {
      const inp = document.querySelector(sel);
      const picker = inp?.closest(".ui-file-picker");
      const status = picker?.querySelector("[data-file-picker-status]");
      const clear = picker?.querySelector("[data-file-picker-clear]");
      return {
        hasPicker: Boolean(picker),
        clearHidden: clear?.hidden,
        emptyText: status?.dataset.emptyText || "",
      };
    }, item.inputSelector);
    if (!initPicker.hasPicker || !initPicker.clearHidden || !initPicker.emptyText) {
      throw new Error(`Initial file picker state invalid (${item.url}): ${JSON.stringify(initPicker)}`);
    }

    await page.setInputFiles(item.inputSelector, {
      name: item.fileName,
      mimeType: item.mimeType,
      buffer: Buffer.from(item.content, "utf-8"),
    });
    const pickedState = await page.evaluate((sel) => {
      const inp = document.querySelector(sel);
      const picker = inp.closest(".ui-file-picker");
      const status = picker.querySelector("[data-file-picker-status]");
      const clear = picker.querySelector("[data-file-picker-clear]");
      return {
        hasFileClass: picker.classList.contains("has-file"),
        statusText: status.textContent.trim(),
        clearHidden: clear.hidden,
      };
    }, item.inputSelector);
    if (!pickedState.hasFileClass || !pickedState.statusText.includes(item.fileName) || !/(B|KB)$/.test(pickedState.statusText) || pickedState.clearHidden) {
      throw new Error(`Picked file state invalid (${item.url}): ${JSON.stringify(pickedState)}`);
    }

    await page.locator(`${item.inputSelector} ~ [data-file-picker-clear]`).click();
    const clearedState = await page.evaluate((sel) => {
      const inp = document.querySelector(sel);
      const picker = inp.closest(".ui-file-picker");
      const status = picker.querySelector("[data-file-picker-status]");
      const clear = picker.querySelector("[data-file-picker-clear]");
      return {
        filesCount: inp.files.length,
        hasFileClass: picker.classList.contains("has-file"),
        statusText: status.textContent.trim(),
        emptyText: status.dataset.emptyText || "",
        clearHidden: clear.hidden,
      };
    }, item.inputSelector);
    if (clearedState.filesCount !== 0 || clearedState.hasFileClass || clearedState.statusText !== clearedState.emptyText || !clearedState.clearHidden) {
      throw new Error(`Cleared file state invalid (${item.url}): ${JSON.stringify(clearedState)}`);
    }
  }
} finally {
  await ctx.close();
}

// 2. No-JS native <input type="file"> fallback
const noJsCtx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const noJsPage = await noJsCtx.newPage();
try {
  await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await noJsPage.fill('input[name="username"]', payload.username);
  await noJsPage.fill('input[name="password"]', payload.password);
  await Promise.all([
    noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
    noJsPage.click('button[type="submit"]'),
  ]);

  for (const check of [
    { url: `${payload.baseUrl}/materials/${payload.matPdfId}/`, preOpen: "details.replace-details > summary", sel: "#replace-file-input" },
    { url: `${payload.baseUrl}/publications/import-bib/`, preOpen: null, sel: "#bib-file-input" },
  ]) {
    await noJsPage.goto(check.url, { waitUntil: "networkidle" });
    if (check.preOpen) {
      await noJsPage.click(check.preOpen);
    }
    const noJsState = await noJsPage.evaluate((sel) => {
      const inp = document.querySelector(sel);
      const cs = inp ? getComputedStyle(inp) : null;
      const rect = inp ? inp.getBoundingClientRect() : null;
      const jsOnlyDisplays = Array.from(inp.closest(".ui-file-picker").querySelectorAll("[data-js-only]")).map((el) => getComputedStyle(el).display);
      return {
        opacity: cs?.opacity || "",
        position: cs?.position || "",
        height: rect?.height || 0,
        jsOnlyDisplays,
      };
    }, check.sel);
    if (noJsState.opacity !== "1" || noJsState.position !== "static" || !(noJsState.height > 0) || !noJsState.jsOnlyDisplays.every((d) => d === "none")) {
      throw new Error(`No-JS file picker fallback invalid (${check.url}): ${JSON.stringify(noJsState)}`);
    }
  }
} finally {
  await noJsCtx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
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
                "matPdfId": self.mat_pdf.pk,
            },
        )

    def test_home_quick_star_csp_persistence_and_preview_stage_forced_colors(self) -> None:
        scenario_js = r"""
const pageErrors = [];

// 1. Home quick star under Strict CSP + zoomed .preview-stage tabindex="0"
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
page.on("pageerror", (err) => pageErrors.push(err.message));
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

  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  const nestedForms = await page.evaluate(() => document.querySelectorAll(".bulk-select-form form").length);
  if (nestedForms !== 0) {
    throw new Error(`Expected 0 nested forms inside .bulk-select-form, found ${nestedForms}`);
  }

  const starSelector = `[data-star-url="/materials/${payload.matPdfId}/star/"]`;
  const starBtn = page.locator(starSelector);
  if ((await starBtn.getAttribute("aria-pressed")) !== "false") {
    throw new Error("Expected initial quick star aria-pressed=false");
  }

  await Promise.all([
    page.waitForResponse((r) => r.url().includes(`/materials/${payload.matPdfId}/star/`) && r.status() === 200),
    starBtn.click(),
  ]);
  await page.waitForSelector("#toast-region .toast", { timeout: 5000 });
  const starredState = await starBtn.evaluate((btn) => ({
    pressed: btn.getAttribute("aria-pressed"),
    hasClass: btn.classList.contains("is-starred"),
    label: btn.getAttribute("aria-label") || "",
    toastCount: document.querySelectorAll("#toast-region .toast").length,
  }));
  if (starredState.pressed !== "true" || !starredState.hasClass || !starredState.label.startsWith("取消星标") || starredState.toastCount < 1) {
    throw new Error(`Quick star ON failed: ${JSON.stringify(starredState)}`);
  }

  await page.reload({ waitUntil: "networkidle" });
  const reloadedStarred = await page.locator(starSelector).evaluate((btn) => ({
    pressed: btn.getAttribute("aria-pressed"),
    hasClass: btn.classList.contains("is-starred"),
  }));
  if (reloadedStarred.pressed !== "true" || !reloadedStarred.hasClass) {
    throw new Error(`Quick star reload persistence failed: ${JSON.stringify(reloadedStarred)}`);
  }

  await Promise.all([
    page.waitForResponse((r) => r.url().includes(`/materials/${payload.matPdfId}/star/`) && r.status() === 200),
    page.locator(starSelector).click(),
  ]);
  await page.reload({ waitUntil: "networkidle" });
  const unstarredReload = await page.locator(starSelector).evaluate((btn) => ({
    pressed: btn.getAttribute("aria-pressed"),
    hasClass: btn.classList.contains("is-starred"),
  }));
  if (unstarredReload.pressed !== "false" || unstarredReload.hasClass) {
    throw new Error(`Quick star OFF reload persistence failed: ${JSON.stringify(unstarredReload)}`);
  }

  // Zoomed .preview-stage on image detail page under Strict CSP
  await page.goto(`${payload.baseUrl}/materials/${payload.matImgId}/`, { waitUntil: "networkidle" });
  const stageTabindex = await page.locator(".preview-stage").getAttribute("tabindex");
  if (stageTabindex !== "0") {
    throw new Error(`Expected .preview-stage tabindex="0", got ${stageTabindex}`);
  }
  await page.click("[data-preview-zoom-in]");
  const zoomState = await page.evaluate(() => ({
    label: document.querySelector("[data-preview-zoom-label]")?.textContent?.trim() || "",
    transform: getComputedStyle(document.querySelector(".image-preview img")).transform,
    cspViolations: window.__cspViolations || [],
  }));
  if (zoomState.label !== "120%" || zoomState.transform === "none" || zoomState.cspViolations.length > 0) {
    throw new Error(`Preview zoom / Strict CSP failed: ${JSON.stringify(zoomState)}`);
  }
} finally {
  await ctx.close();
}

// 2. forced-colors: active :focus-visible outlineOffset === "-2px" on zoomed .preview-stage
const fcCtx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  colorScheme: "light",
  forcedColors: "active",
});
const fcPage = await fcCtx.newPage();
fcPage.on("pageerror", (err) => pageErrors.push(err.message));
try {
  await fcPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await fcPage.fill('input[name="username"]', payload.username);
  await fcPage.fill('input[name="password"]', payload.password);
  await Promise.all([
    fcPage.waitForNavigation({ waitUntil: "networkidle" }),
    fcPage.click('button[type="submit"]'),
  ]);
  await fcPage.goto(`${payload.baseUrl}/materials/${payload.matImgId}/`, { waitUntil: "networkidle" });
  await fcPage.click("[data-preview-zoom-in]");

  let stageFocused = false;
  for (let i = 0; i < 60; i += 1) {
    await fcPage.keyboard.press("Tab");
    stageFocused = await fcPage.evaluate(() => Boolean(document.activeElement?.classList.contains("preview-stage")));
    if (stageFocused) break;
  }
  if (!stageFocused) {
    throw new Error("Could not reach .preview-stage via keyboard Tab");
  }
  const fcStyle = await fcPage.evaluate(() => {
    const stage = document.querySelector(".preview-stage");
    const cs = getComputedStyle(stage);
    return {
      forcedColorsMatch: window.matchMedia("(forced-colors: active)").matches,
      matchesFocusVisible: stage.matches(":focus-visible"),
      outlineStyle: cs.outlineStyle,
      outlineWidth: parseFloat(cs.outlineWidth || "0"),
      outlineOffset: cs.outlineOffset,
    };
  });
  if (!fcStyle.forcedColorsMatch || !fcStyle.matchesFocusVisible || fcStyle.outlineStyle === "none" || fcStyle.outlineWidth < 2 || fcStyle.outlineOffset !== "-2px") {
    throw new Error(`Forced-colors .preview-stage :focus-visible check failed: ${JSON.stringify(fcStyle)}`);
  }
} finally {
  await fcCtx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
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
                "matPdfId": self.mat_pdf.pk,
                "matImgId": self.mat_img.pk,
            },
        )

    def test_upload_groups_initial_border_and_validation_error(self) -> None:
        scenario_js = r"""
const pageErrors = [];
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, bypassCSP: false });
const page = await ctx.newPage();
page.on("pageerror", (err) => pageErrors.push(err.message));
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

  await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
  await page.waitForSelector('select#upload-folder[data-ui-select-ready="1"]');

  const initialState = await page.evaluate(() => {
    const groups = document.getElementById("upload-groups");
    const err = document.getElementById("group-error");
    return {
      inlineStyleCount: document.querySelectorAll("[style]").length,
      errHidden: err ? err.hidden : null,
      matchesErrorHas: groups ? groups.matches(":has(.field-error:not([hidden]))") : null,
      borderTopColor: groups ? getComputedStyle(groups).borderTopColor : "",
    };
  });
  if (
    initialState.inlineStyleCount !== 0 ||
    initialState.errHidden !== true ||
    initialState.matchesErrorHas !== false ||
    initialState.borderTopColor === "rgb(220, 38, 38)" ||
    initialState.borderTopColor === "rgb(248, 113, 113)"
  ) {
    throw new Error(`Initial /upload/ #upload-groups state invalid: ${JSON.stringify(initialState)}`);
  }

  // Attach a file and submit without selecting a group -> #group-error becomes visible and border turns --bad-dot
  await page.setInputFiles("#id_files", {
    name: "upload-group-validation.txt",
    mimeType: "text/plain",
    buffer: Buffer.from("sample\n", "utf-8"),
  });
  await page.click("#upload-submit-btn");
  await page.waitForSelector("#group-error:not([hidden])");

  const errorState = await page.evaluate(() => {
    const groups = document.getElementById("upload-groups");
    const err = document.getElementById("group-error");
    return {
      errHidden: err ? err.hidden : null,
      matchesErrorHas: groups ? groups.matches(":has(.field-error:not([hidden]))") : null,
      borderTopColor: groups ? getComputedStyle(groups).borderTopColor : "",
    };
  });
  if (
    errorState.errHidden !== false ||
    errorState.matchesErrorHas !== true ||
    errorState.borderTopColor === initialState.borderTopColor ||
    (errorState.borderTopColor !== "rgb(220, 38, 38)" && errorState.borderTopColor !== "rgb(248, 113, 113)")
  ) {
    throw new Error(`Error /upload/ #upload-groups state invalid: ${JSON.stringify({ initialState, errorState })}`);
  }

  // Selecting a group restores neutral border
  await page.locator('#upload-groups input[type="checkbox"]').first().check();
  const recoveredState = await page.evaluate(() => {
    const groups = document.getElementById("upload-groups");
    const err = document.getElementById("group-error");
    return {
      errHidden: err ? err.hidden : null,
      matchesErrorHas: groups ? groups.matches(":has(.field-error:not([hidden]))") : null,
      borderTopColor: groups ? getComputedStyle(groups).borderTopColor : "",
      violations: window.__cspViolations || [],
    };
  });
  if (
    recoveredState.errHidden !== true ||
    recoveredState.matchesErrorHas !== false ||
    recoveredState.borderTopColor !== initialState.borderTopColor ||
    recoveredState.violations.length !== 0
  ) {
    throw new Error(`Recovered /upload/ #upload-groups state invalid: ${JSON.stringify({ initialState, recoveredState })}`);
  }
} finally {
  await ctx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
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
            },
        )

    def test_p3_2_select_destroy_aborts_listeners_and_raf_focus_guard(self) -> None:
        scenario_js = r"""
const pageErrors = [];
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
page.on("pageerror", (err) => pageErrors.push(err.message));

try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
  await page.waitForSelector('select#upload-folder[data-ui-select-ready="1"]');

  const result = await page.evaluate(async () => {
    const host = document.createElement("div");
    host.id = "p3-ephemeral-host";
    const sel = document.createElement("select");
    sel.id = "p3-ephemeral-select";
    sel.dataset.searchable = "true";
    for (let i = 0; i < 4; i += 1) {
      const opt = document.createElement("option");
      opt.value = `v${i}`;
      opt.textContent = `Choice ${i}`;
      sel.append(opt);
    }
    host.append(sel);
    document.body.append(host);

    const attachedSignals = [];
    const origAdd = EventTarget.prototype.addEventListener;
    EventTarget.prototype.addEventListener = function(type, fn, opts) {
      if (opts && typeof opts === "object" && opts.signal) {
        attachedSignals.push(opts.signal);
      }
      return origAdd.call(this, type, fn, opts);
    };

    let inst = null;
    try {
      inst = window.TeamInfoUIControls.enhanceSelect(sel);
      if (!inst) throw new Error("enhanceSelect returned null");

      // Open once to create popover & searchInput, then close, then spy focus and test closed-rAF guard
      inst.trigger.click();
      const listboxId = inst.trigger.getAttribute("aria-controls");
      const listbox = listboxId ? document.getElementById(listboxId) : null;
      const popover = listbox ? listbox.closest(".ui-select-popover") : null;
      const searchInput = popover ? popover.querySelector(".ui-select-search-input") : null;
      if (!searchInput) throw new Error("Missing .ui-select-search-input in popover");

      let focusCallsAfterClose = 0;
      const origFocus = searchInput.focus.bind(searchInput);
      searchInput.focus = (...args) => {
        if (inst.trigger.getAttribute("aria-expanded") !== "true") {
          focusCallsAfterClose += 1;
        }
        return origFocus(...args);
      };

      inst.close();
      await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));

      // Re-open then synchronously close BEFORE rAF fires
      inst.trigger.click();
      inst.close();
      await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));

      const signalsCount = attachedSignals.length;
      const anyAbortedBeforeRemove = attachedSignals.some((s) => s.aborted);

      // Remove host so MutationObserver removedNodes calls destroy()
      host.remove();
      await new Promise((r) => setTimeout(r, 30));

      const allAbortedAfterRemove = attachedSignals.length > 0 && attachedSignals.every((s) => s.aborted);

      // Clicking orphaned trigger after destroy() must not re-open
      inst.trigger.click();
      const expandedAfterDestroy = inst.trigger.getAttribute("aria-expanded");

      return {
        focusCallsAfterClose,
        signalsCount,
        anyAbortedBeforeRemove,
        allAbortedAfterRemove,
        expandedAfterDestroy,
      };
    } finally {
      EventTarget.prototype.addEventListener = origAdd;
    }
  });

  if (
    result.focusCallsAfterClose !== 0 ||
    result.signalsCount < 4 ||
    result.anyAbortedBeforeRemove !== false ||
    result.allAbortedAfterRemove !== true ||
    result.expandedAfterDestroy !== "false"
  ) {
    throw new Error(`P3-2 AbortController / rAF guard failed: ${JSON.stringify(result)}`);
  }
} finally {
  await ctx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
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
            },
        )

    def test_p3_3_saved_presets_isolated_per_user_and_ignores_legacy_key(self) -> None:
        other_user = SeedFactory.create_user(
            "ui_e2e_other_user",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        self.group_a.members.add(other_user)

        scenario_js = r"""
const pageErrors = [];
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
page.on("pageerror", (err) => pageErrors.push(err.message));

const postedFilterRequests = [];
await page.route("**/filters/saved/**", async (route) => {
  if (route.request().method() === "POST") {
    postedFilterRequests.push(route.request().postData() || "");
  }
  await route.continue();
});

try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.evaluate(({ otherUserId }) => {
    localStorage.setItem(
      "teaminfo:saved-filters",
      JSON.stringify([{ label: "Legacy Leak Preset", query: "q=legacy_leak" }])
    );
    localStorage.setItem(
      `teaminfo:saved-filters:u${otherUserId}`,
      JSON.stringify([{ label: "Other User Preset", query: "q=other_user" }])
    );
  }, { otherUserId: payload.otherUserId });

  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  await page.waitForSelector("[data-saved-presets]", { state: "attached" });
  const state = await page.evaluate(({ staffId }) => {
    const bar = document.querySelector("[data-saved-presets]");
    const list = document.querySelector("[data-preset-list]");
    return {
      isHidden: bar ? bar.hidden : null,
      userIdAttr: bar ? bar.getAttribute("data-user-id") : null,
      listText: list ? list.textContent : "",
      scopedValue: localStorage.getItem(`teaminfo:saved-filters:u${staffId}`),
    };
  }, { staffId: payload.staffId });

  if (
    state.isHidden !== true ||
    state.userIdAttr !== String(payload.staffId) ||
    postedFilterRequests.length > 0 ||
    state.listText.includes("Legacy Leak Preset") ||
    state.listText.includes("Other User Preset") ||
    (state.scopedValue && state.scopedValue.includes("Legacy Leak Preset"))
  ) {
    throw new Error(`P3-3 saved presets isolation failed: ${JSON.stringify({ state, postedFilterRequests })}`);
  }
} finally {
  await ctx.close();
}

if (pageErrors.length) {
  throw new Error(`Unexpected pageerrors: ${JSON.stringify(pageErrors)}`);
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
                "staffId": self.staff.pk,
                "otherUserId": other_user.pk,
            },
        )
