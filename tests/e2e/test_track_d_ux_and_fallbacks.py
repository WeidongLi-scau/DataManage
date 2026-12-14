"""Playwright E2E tests for Track D frontend reliability, fallbacks, WCAG 3.2.2, and a11y."""

from __future__ import annotations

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
    make_png_bytes,
    make_text_bytes,
    run_node_playwright,
)

ensure_e2e_django()


class TrackDUxAndFallbacksPlaywrightTests(unittest.TestCase):
    """Opaque-box Playwright E2E coverage for Track D (D1–D4)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from library.models import Tag

        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "trackd_e2e_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="雪",
            last_name="林",
            must_change_password=False,
        )
        cls.group_a = SeedFactory.create_group(
            "TrackD Alpha 组",
            members=[cls.staff],
            managers=[cls.staff],
            created_by=cls.staff,
        )
        cls.folder_a1 = SeedFactory.create_folder(cls.group_a, "TrackD 源目录", created_by=cls.staff)
        cls.folder_a2 = SeedFactory.create_folder(cls.group_a, "TrackD 目标目录", created_by=cls.staff)
        cls.tag_d, _ = Tag.objects.get_or_create(name="trackd")

        cls.mat_pdf, _ = SeedFactory.create_material_with_version(
            title="TrackD PDF Paper",
            description="Sample PDF for Track D popover and viewer checks.",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a1,
            file_name="trackd-paper.pdf",
            file_bytes=make_pdf_bytes("TrackD PDF Content"),
            preview_pdf_bytes=make_pdf_bytes("TrackD PDF Content"),
            record_type="publication",
            pub_kwargs={"authors": "Lin, Xue", "publication_year": 2025},
        )
        cls.mat_pdf.tag_items.add(cls.tag_d)

        cls.mat_pub2, _ = SeedFactory.create_material_with_version(
            title="TrackD Chart Pub",
            description="Second publication for publications sort confirmation.",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a1,
            file_name="trackd-chart.png",
            file_bytes=make_png_bytes(120, 80, (24, 96, 192, 255)),
            record_type="publication",
            pub_kwargs={"authors": "Lin, Xue", "publication_year": 2024},
        )
        cls.mat_txt, _ = SeedFactory.create_material_with_version(
            title="TrackD Movable Note",
            description="Movable note for drag-and-drop directory test.",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a1,
            file_name="trackd-note.txt",
            file_bytes=make_text_bytes("Track D drag move test.\n"),
            record_type="material",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_degraded_popover_and_anchor_fallbacks_select_and_commands(self) -> None:
        scenario_js = r"""
const fs = require("fs");
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const pageErrors = [];
const consoleErrors = [];
page.on("pageerror", (err) => pageErrors.push(err.message));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});

// Degraded browser simulation: remove native Popover API + disable CSS Anchor Positioning
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
  });
  delete HTMLElement.prototype.showPopover;
  delete HTMLElement.prototype.hidePopover;
  delete HTMLElement.prototype.togglePopover;
  const origSupports = window.CSS && typeof window.CSS.supports === "function"
    ? window.CSS.supports.bind(window.CSS)
    : null;
  if (window.CSS) {
    window.CSS.supports = (propOrCond, val) => {
      const text = `${propOrCond || ""} ${val || ""}`;
      if (/position-area|position-anchor|anchor-scope/i.test(text)) return false;
      return origSupports ? origSupports(propOrCond, val) : false;
    };
  }
});

try {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  // 1. Home page: degraded .ui-select-wrap mounts on body, selects option without premature close,
  //    re-click closes without reopen race, and Tab from searchable #search-folder moves focus cleanly.
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await page.waitForSelector('select#search-group[data-ui-select-ready="1"]');
  await page.evaluate(settleAnimations);

  const groupTrigger = page.locator(".ui-select-wrap:has(#search-group) > button.ui-select-trigger");
  await groupTrigger.click();
  if ((await groupTrigger.getAttribute("aria-expanded")) !== "true") {
    throw new Error("Degraded #search-group did not open on click");
  }
  const bodyHostCheck = await page.evaluate(() => {
    const trig = document.querySelector(".ui-select-wrap:has(#search-group) > button.ui-select-trigger");
    const listId = trig?.getAttribute("aria-controls") || "";
    const listbox = listId ? document.getElementById(listId) : null;
    const pop = listbox?.closest(".ui-select-popover");
    return {
      hasPop: Boolean(pop),
      mountedOnBody: pop?.parentElement === document.body,
      visible: Boolean(pop && !pop.hidden && pop.classList.contains("is-popover-open")),
    };
  });
  if (!bodyHostCheck.hasPop || !bodyHostCheck.mountedOnBody || !bodyHostCheck.visible) {
    throw new Error(`Degraded #search-group body host check failed: ${JSON.stringify(bodyHostCheck)}`);
  }

  // Re-click trigger must close without re-open race
  await groupTrigger.click();
  if ((await groupTrigger.getAttribute("aria-expanded")) !== "false") {
    throw new Error("Degraded #search-group re-click did not close cleanly");
  }

  // Re-open and click an option -> selects cleanly
  await groupTrigger.click();
  await page.locator(`body > .ui-select-popover.is-popover-open .ui-select-option[data-value="${payload.groupAId}"]`).click();
  const groupVal = await page.locator("#search-group").inputValue();
  if (groupVal !== String(payload.groupAId)) {
    throw new Error(`Expected #search-group value ${payload.groupAId}, got ${groupVal}`);
  }

  // Searchable #search-folder: open, focus search input, press Tab -> moves focus synchronously
  const folderTrigger = page.locator(".ui-select-wrap:has(#search-folder) > button.ui-select-trigger");
  await folderTrigger.click();
  await page.waitForSelector("body > .ui-select-popover.is-popover-open .ui-select-search-input");
  const searchFocused = await page.evaluate(() => {
    const inp = document.querySelector("body > .ui-select-popover.is-popover-open .ui-select-search-input");
    inp?.focus();
    return document.activeElement === inp;
  });
  if (!searchFocused) {
    throw new Error("Search input in degraded #search-folder did not receive focus");
  }
  await page.keyboard.press("Tab");
  const afterTab = await page.evaluate(() => ({
    expanded: document.querySelector(".ui-select-wrap:has(#search-folder) > button.ui-select-trigger")?.getAttribute("aria-expanded"),
    activeIsSearch: Boolean(document.activeElement?.classList?.contains("ui-select-search-input")),
  }));
  if (afterTab.expanded !== "false" || afterTab.activeIsSearch) {
    throw new Error(`Tab from degraded search input did not close/advance focus: ${JSON.stringify(afterTab)}`);
  }

  // 2. Publications page: degraded command="toggle-popover" re-click, outside pointerdown interactivity,
  //    and all 4 popovers (#pub-export-popover, #pub-bulk-more-popover, .pub-cite-menu, .pdf-more-popover in #quick-preview-dialog)
  await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
  await page.waitForSelector('button[data-popover-trigger="pub-export-popover"]');
  await page.evaluate(settleAnimations);

  const checkDegradedPopover = async (triggerSel, popoverSel, { clickOutsidePoint = [5, 5] } = {}) => {
    const trig = page.locator(triggerSel).first();
    const pop = page.locator(popoverSel).first();
    await trig.click();
    if ((await trig.getAttribute("aria-expanded")) !== "true") {
      throw new Error(`Degraded popover did not open: ${popoverSel}`);
    }
    const geom = await page.evaluate(({ tSel, pSel }) => {
      const t = document.querySelector(tSel);
      const p = document.querySelector(pSel);
      const tr = t.getBoundingClientRect();
      const pr = p.getBoundingClientRect();
      const nearHoriz = Math.abs(pr.left - tr.left) <= 220 || Math.abs(pr.right - tr.right) <= 220;
      const nearVert =
        (pr.top >= tr.bottom - 12 && pr.top <= tr.bottom + 36) ||
        (pr.bottom <= tr.top + 12 && pr.bottom >= tr.top - 36);
      return {
        hasOpenClass: p.classList.contains("is-popover-open"),
        height: pr.height,
        width: pr.width,
        right: pr.right,
        bottom: pr.bottom,
        vw: window.innerWidth,
        vh: window.innerHeight,
        nearHoriz,
        nearVert,
        tr,
        pr,
      };
    }, { tSel: triggerSel, pSel: popoverSel });
    if (
      !geom.hasOpenClass ||
      geom.height <= 0 ||
      geom.width <= 0 ||
      geom.right > geom.vw + 2 ||
      geom.bottom > geom.vh + 2 ||
      !geom.nearHoriz ||
      !geom.nearVert
    ) {
      throw new Error(`Degraded popover geometry failed for ${popoverSel}: ${JSON.stringify(geom)}`);
    }

    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("End");
    const endFocused = await pop.evaluate((el) => {
      const items = Array.from(el.querySelectorAll(".action-popover-item:not(:disabled):not([hidden])"));
      return items.length > 0 && document.activeElement === items[items.length - 1];
    });
    await page.keyboard.press("Home");
    const homeFocused = await pop.evaluate((el) => {
      const items = Array.from(el.querySelectorAll(".action-popover-item:not(:disabled):not([hidden])"));
      return items.length > 0 && document.activeElement === items[0];
    });
    await page.keyboard.press("ArrowUp");
    if (!endFocused || !homeFocused) {
      throw new Error(`Degraded popover Home/End keyboard nav failed for ${popoverSel}: end=${endFocused} home=${homeFocused}`);
    }
    await page.keyboard.press("Escape");
    const restoredAfterEsc = await page.evaluate((tSel) => {
      const t = document.querySelector(tSel);
      return t?.getAttribute("aria-expanded") === "false" && document.activeElement === t;
    }, triggerSel);
    if (!restoredAfterEsc) {
      throw new Error(`Degraded popover Escape failed to close/restore focus for ${triggerSel}`);
    }

    // Re-open and light-dismiss cleanly via outside pointerdown
    await trig.click();
    if (typeof clickOutsidePoint === "string") {
      await page.locator(clickOutsidePoint).first().click();
    } else {
      await page.mouse.click(clickOutsidePoint[0], clickOutsidePoint[1]);
    }
    if ((await trig.getAttribute("aria-expanded")) !== "false") {
      throw new Error(`Degraded popover failed outside light-dismiss for ${triggerSel}`);
    }
  };

  const exportTrigger = page.locator('button[data-popover-trigger="pub-export-popover"]');
  await checkDegradedPopover('button[data-popover-trigger="pub-export-popover"]', "#pub-export-popover");
  // Re-click trigger -> closes without reopen race
  await exportTrigger.click();
  await exportTrigger.click();
  if ((await exportTrigger.getAttribute("aria-expanded")) !== "false") {
    throw new Error("Degraded command=toggle-popover re-click reopened or stayed open");
  }
  // Re-open, then click adjacent [data-pub-select-all] directly -> closes popover AND checks checkbox cleanly
  await exportTrigger.click();
  const selectAllChk = page.locator("[data-pub-select-all]");
  await selectAllChk.click();
  const outsideState = await page.evaluate(() => ({
    exportExpanded: document.querySelector('button[data-popover-trigger="pub-export-popover"]')?.getAttribute("aria-expanded"),
    selectAllChecked: Boolean(document.querySelector("[data-pub-select-all]")?.checked),
  }));
  if (outsideState.exportExpanded !== "false" || !outsideState.selectAllChecked) {
    throw new Error(`Outside click did not both close popover and allow adjacent interaction: ${JSON.stringify(outsideState)}`);
  }

  // Degraded #pub-bulk-more-popover and .pub-cite-menu
  await checkDegradedPopover('button[data-popover-trigger="pub-bulk-more-popover"]', "#pub-bulk-more-popover");
  await checkDegradedPopover('button[data-popover-trigger^="pub-cite-menu-"]', ".pub-cite-menu");

  // Degraded .pdf-more-popover inside #quick-preview-dialog (<dialog[open]> { transform: none })
  await page.locator(`a[data-quick-preview][href*="/materials/${payload.matPdfId}/"]`).first().click();
  await page.waitForSelector("#quick-preview-dialog[open] [data-pdf-more-trigger]", { timeout: 15000 });
  await page.evaluate(settleAnimations);
  await checkDegradedPopover(
    "#quick-preview-dialog[open] [data-pdf-more-trigger]",
    "#quick-preview-dialog[open] [data-pdf-more-popover]",
    { clickOutsidePoint: "#quick-preview-title" }
  );
  await page.locator("#quick-preview-dialog .quick-preview-close-form button[type='submit']").click();

  // 3. Directory page: degraded select inside #move-materials-dialog mounts inside <dialog> + accurate positioning + axe scan
  await page.goto(`${payload.baseUrl}/projects/${payload.groupAId}/files/${payload.folderA1Id}/`, { waitUntil: "networkidle" });
  await page.waitForSelector("#move-materials-dialog", { state: "attached" });
  await page.evaluate(settleAnimations);

  await page.locator(`#directory-materials-form input[type="checkbox"][value="${payload.matTxtId}"]`).check();
  await page.locator("[data-open-move-materials-dialog]").click();
  await page.waitForSelector("#move-materials-dialog[open]");

  const modalSelectTrigger = page.locator("#move-materials-dialog .ui-select-wrap:has(#modal-move-materials-target) > button.ui-select-trigger");
  await modalSelectTrigger.click();
  const dialogHostCheck = await page.evaluate(() => {
    const dlg = document.getElementById("move-materials-dialog");
    const trig = dlg?.querySelector(".ui-select-wrap:has(#modal-move-materials-target) > button.ui-select-trigger");
    const listId = trig?.getAttribute("aria-controls") || "";
    const listbox = listId ? document.getElementById(listId) : null;
    const pop = listbox?.closest(".ui-select-popover");
    const tr = trig?.getBoundingClientRect();
    const pr = pop?.getBoundingClientRect();
    return {
      mountedInDialog: Boolean(dlg && pop && pop.parentElement === dlg),
      isPositioned: Boolean(pop && pop.classList.contains("is-positioned")),
      heightOk: Boolean(pr && pr.height > 0),
      alignedLeft: Boolean(tr && pr && Math.abs(pr.left - tr.left) <= 24),
      alignedBelowOrAbove: Boolean(
        tr &&
          pr &&
          ((pr.top >= tr.bottom - 2 && pr.top <= tr.bottom + 24) ||
            (pr.bottom <= tr.top + 2 && pr.bottom >= tr.top - 24))
      ),
      withinViewport: Boolean(pr && pr.right <= window.innerWidth + 2 && pr.bottom <= window.innerHeight + 2),
      tr,
      pr,
      dlgTransform: dlg ? getComputedStyle(dlg).transform : "",
    };
  });
  if (
    !dialogHostCheck.mountedInDialog ||
    !dialogHostCheck.isPositioned ||
    !dialogHostCheck.heightOk ||
    !dialogHostCheck.alignedLeft ||
    !dialogHostCheck.alignedBelowOrAbove ||
    !dialogHostCheck.withinViewport
  ) {
    throw new Error(`Degraded select inside <dialog> host/position check failed: ${JSON.stringify(dialogHostCheck)}`);
  }
  await page.locator(`#move-materials-dialog .ui-select-popover.is-popover-open .ui-select-option[data-value="${payload.folderA2Id}"]`).click();
  const modalTargetVal = await page.locator("#modal-move-materials-target").inputValue();
  if (modalTargetVal !== String(payload.folderA2Id)) {
    throw new Error(`Expected #modal-move-materials-target=${payload.folderA2Id}, got ${modalTargetVal}`);
  }

  // Axe scan with #move-materials-dialog open
  const axeSrc = fs.readFileSync(payload.axePath, "utf8");
  await page.evaluate(axeSrc);
  const axeRes = await page.evaluate(
    async (tags) => await window.axe.run(document, { runOnly: { type: "tag", values: tags }, iframes: false }),
    payload.wcagTags
  );
  const blocking = (axeRes.violations || []).filter((v) => v.impact === "critical" || v.impact === "serious");
  if (blocking.length > 0) {
    throw new Error(`axe violations with #move-materials-dialog open: ${JSON.stringify(blocking.map((v) => v.id))}`);
  }

  const cspViolations = await page.evaluate(() => window.__cspViolations || []);
  if (pageErrors.length || consoleErrors.length || cspViolations.length) {
    throw new Error(`Errors observed: page=${JSON.stringify(pageErrors)} console=${JSON.stringify(consoleErrors)} csp=${JSON.stringify(cspViolations)}`);
  }
} finally {
  await ctx.close();
}

// 4. ONLY Popover API disabled while native CSS.supports remains intact -> !usePopover forces JS positioning
const ctxPopOnly = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const popOnlyPage = await ctxPopOnly.newPage();
const popOnlyErrors = [];
popOnlyPage.on("pageerror", (err) => popOnlyErrors.push(err.message));
await popOnlyPage.addInitScript(() => {
  delete HTMLElement.prototype.showPopover;
  delete HTMLElement.prototype.hidePopover;
  delete HTMLElement.prototype.togglePopover;
});
try {
  await popOnlyPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await popOnlyPage.fill('input[name="username"]', payload.username);
  await popOnlyPage.fill('input[name="password"]', payload.password);
  await Promise.all([
    popOnlyPage.waitForNavigation({ waitUntil: "networkidle" }),
    popOnlyPage.click('button[type="submit"]'),
  ]);
  await popOnlyPage.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await popOnlyPage.waitForSelector('select#search-group[data-ui-select-ready="1"]');
  await popOnlyPage.locator(".ui-select-wrap:has(#search-group) > button.ui-select-trigger").click();
  const popOnlyCheck = await popOnlyPage.evaluate(() => {
    const trig = document.querySelector(".ui-select-wrap:has(#search-group) > button.ui-select-trigger");
    const listId = trig?.getAttribute("aria-controls") || "";
    const listbox = listId ? document.getElementById(listId) : null;
    const pop = listbox?.closest(".ui-select-popover");
    const tr = trig?.getBoundingClientRect();
    const pr = pop?.getBoundingClientRect();
    return {
      isPositioned: Boolean(pop && pop.classList.contains("is-positioned")),
      mountedOnBody: Boolean(pop && pop.parentElement === document.body),
      alignedLeft: Boolean(tr && pr && Math.abs(pr.left - tr.left) <= 24),
      alignedBelow: Boolean(tr && pr && pr.top >= tr.bottom - 2 && pr.top <= tr.bottom + 24),
    };
  });
  if (!popOnlyCheck.isPositioned || !popOnlyCheck.mountedOnBody || !popOnlyCheck.alignedLeft || !popOnlyCheck.alignedBelow) {
    throw new Error(`Popover-only disabled positioning failed: ${JSON.stringify(popOnlyCheck)}`);
  }
  if (popOnlyErrors.length) {
    throw new Error(`Popover-only disabled pageerrors: ${JSON.stringify(popOnlyErrors)}`);
  }
  return { ok: true };
} finally {
  await ctxPopOnly.close();
}
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        res = run_node_playwright(
            self,
            scenario_js,
            payload={
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "groupAId": self.group_a.pk,
                "folderA1Id": self.folder_a1.pk,
                "folderA2Id": self.folder_a2.pk,
                "matPdfId": self.mat_pdf.pk,
                "matTxtId": self.mat_txt.pk,
                "axePath": helpers_axe_path(),
                "wcagTags": list(DEFAULT_WCAG22_AA_TAGS),
            },
            include_axe=True,
        )
        self.assertTrue(res.get("ok"))

    def test_popovers_keyboard_nav_mobile_drawer_inert_and_axe(self) -> None:
        scenario_js = r"""
const fs = require("fs");
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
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

  // 1. Publications popovers: #pub-export-popover, #pub-bulk-more-popover (+ axe), .pub-cite-menu
  await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
  await page.waitForSelector('button[data-popover-trigger="pub-export-popover"]');
  await page.evaluate(settleAnimations);

  const checkMenuKeysAndDismiss = async (triggerSel, popoverSel, { runAxe = false } = {}) => {
    const trig = page.locator(triggerSel).first();
    const pop = page.locator(popoverSel).first();
    await trig.click();
    const openState = await pop.evaluate((el) => {
      const r = el.getBoundingClientRect();
      return {
        height: r.height,
        right: r.right,
        bottom: r.bottom,
        vw: window.innerWidth,
        vh: window.innerHeight,
      };
    });
    if (openState.height <= 0 || openState.right > openState.vw + 2 || openState.bottom > openState.vh + 2) {
      throw new Error(`Popover ${popoverSel} geometry invalid: ${JSON.stringify(openState)}`);
    }

    if (runAxe) {
      const axeSrc = fs.readFileSync(payload.axePath, "utf8");
      await page.evaluate(axeSrc);
      const axeRes = await page.evaluate(
        async (tags) => await window.axe.run(document, { runOnly: { type: "tag", values: tags }, iframes: false }),
        payload.wcagTags
      );
      const blocking = (axeRes.violations || []).filter((v) => v.impact === "critical" || v.impact === "serious");
      if (blocking.length > 0) {
        throw new Error(`axe violations with ${popoverSel} open: ${JSON.stringify(blocking.map((v) => v.id))}`);
      }
    }

    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("End");
    const endFocused = await pop.evaluate((el) => {
      const items = Array.from(el.querySelectorAll(".action-popover-item:not(:disabled):not([hidden])"));
      return items.length > 0 && document.activeElement === items[items.length - 1];
    });
    await page.keyboard.press("Home");
    const homeFocused = await pop.evaluate((el) => {
      const items = Array.from(el.querySelectorAll(".action-popover-item:not(:disabled):not([hidden])"));
      return items.length > 0 && document.activeElement === items[0];
    });
    await page.keyboard.press("ArrowUp");
    if (!endFocused || !homeFocused) {
      throw new Error(`Keyboard nav Home/End failed on ${popoverSel}: end=${endFocused} home=${homeFocused}`);
    }
    await page.keyboard.press("Escape");
    const restoredAfterEsc = await page.evaluate((tSel) => {
      const t = document.querySelector(tSel);
      return t?.getAttribute("aria-expanded") === "false" && document.activeElement === t;
    }, triggerSel);
    if (!restoredAfterEsc) {
      throw new Error(`Escape did not close/restore focus on ${triggerSel}`);
    }

    // Re-open and light-dismiss by clicking outside
    await trig.click();
    await page.waitForFunction(
      (tSel) => document.querySelector(tSel)?.getAttribute("aria-expanded") === "true",
      triggerSel,
      { timeout: 2000 }
    );
    await page.mouse.click(5, 5);
    await page
      .waitForFunction(
        (tSel) => document.querySelector(tSel)?.getAttribute("aria-expanded") === "false",
        triggerSel,
        { timeout: 2000 }
      )
      .catch(() => null);
    const closedOutside = await trig.getAttribute("aria-expanded");
    if (closedOutside !== "false") {
      throw new Error(`Outside click did not light-dismiss ${triggerSel}`);
    }
  };

  await checkMenuKeysAndDismiss('button[data-popover-trigger="pub-export-popover"]', "#pub-export-popover");

  // Select a publication to enable bulk menu items, then test #pub-bulk-more-popover + axe scan
  await page.locator('input[type="checkbox"][data-pub-select]').first().check();
  await checkMenuKeysAndDismiss(
    'button[data-popover-trigger="pub-bulk-more-popover"]',
    "#pub-bulk-more-popover",
    { runAxe: true }
  );

  // Per-row .pub-cite-menu
  await checkMenuKeysAndDismiss('button[data-popover-trigger^="pub-cite-menu-"]', ".pub-cite-menu");

  // 2. Detail page PDF viewer .pdf-more-popover
  await page.goto(`${payload.baseUrl}/materials/${payload.matPdfId}/`, { waitUntil: "networkidle" });
  await page.waitForSelector("[data-pdf-more-trigger]", { timeout: 15000 });
  await page.evaluate(settleAnimations);
  await checkMenuKeysAndDismiss("[data-pdf-more-trigger]", "[data-pdf-more-popover]");

  // 3. Mobile nav drawer (390x844): inert + role=dialog + aria-modal + axe + close + resize cleanup
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await page.waitForSelector("[data-mobile-drawer-toggle]");
  await page.evaluate(settleAnimations);

  const overflowPx = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  if (overflowPx > 0) {
    throw new Error(`Expected 0px horizontal overflow at 390x844, got ${overflowPx}`);
  }

  await page.locator("[data-mobile-drawer-toggle]").click();
  const drawerOpenState = await page.evaluate(() => {
    const panel = document.getElementById("workspace-nav-panel");
    const contentCol = document.querySelector(".workspace-content-col");
    return {
      role: panel?.getAttribute("role"),
      ariaModal: panel?.getAttribute("aria-modal"),
      inert: Boolean(contentCol?.inert),
    };
  });
  if (drawerOpenState.role !== "dialog" || drawerOpenState.ariaModal !== "true" || !drawerOpenState.inert) {
    throw new Error(`Mobile drawer open state invalid: ${JSON.stringify(drawerOpenState)}`);
  }

  // Axe scan with mobile drawer open
  const axeSrc = fs.readFileSync(payload.axePath, "utf8");
  await page.evaluate(axeSrc);
  const axeMobile = await page.evaluate(
    async (tags) => await window.axe.run(document, { runOnly: { type: "tag", values: tags }, iframes: false }),
    payload.wcagTags
  );
  const blockingMobile = (axeMobile.violations || []).filter((v) => v.impact === "critical" || v.impact === "serious");
  if (blockingMobile.length > 0) {
    throw new Error(`axe violations with mobile drawer open: ${JSON.stringify(blockingMobile.map((v) => v.id))}`);
  }

  await page.locator("[data-mobile-drawer-close]").click();
  const drawerClosedState = await page.evaluate(() => {
    const panel = document.getElementById("workspace-nav-panel");
    const contentCol = document.querySelector(".workspace-content-col");
    return {
      role: panel?.getAttribute("role"),
      ariaModal: panel?.getAttribute("aria-modal"),
      inert: Boolean(contentCol?.inert),
    };
  });
  if (drawerClosedState.role || drawerClosedState.ariaModal || drawerClosedState.inert) {
    throw new Error(`Mobile drawer close did not clear attrs/inert: ${JSON.stringify(drawerClosedState)}`);
  }

  // Re-open drawer, then resize to desktop 1280x800 -> clears inert/role/aria-modal
  await page.locator("[data-mobile-drawer-toggle]").click();
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.waitForFunction(() => {
    const panel = document.getElementById("workspace-nav-panel");
    const contentCol = document.querySelector(".workspace-content-col");
    return !contentCol?.inert && !panel?.hasAttribute("role") && !panel?.hasAttribute("aria-modal");
  });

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
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "matPdfId": self.mat_pdf.pk,
                "axePath": helpers_axe_path(),
                "wcagTags": list(DEFAULT_WCAG22_AA_TAGS),
            },
            include_axe=True,
        )
        self.assertTrue(res.get("ok"))

    def test_wcag_322_select_confirm_and_directory_drag_drop_move(self) -> None:
        scenario_js = r"""
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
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

  // 1. Home page WCAG 3.2.2 on #search-lifecycle-status and [data-sort-autosubmit]
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await page.waitForSelector('select#search-lifecycle-status[data-ui-select-ready="1"]');
  await page.waitForSelector('select[data-sort-autosubmit][data-ui-select-ready="1"]');
  await page.evaluate(settleAnimations);

  const initialHomeUrl = page.url();
  // Keyboard change on #search-lifecycle-status -> unhides [data-facet-apply] & does NOT auto-submit
  const lcTrigger = page.locator(".ui-select-wrap:has(#search-lifecycle-status) > button.ui-select-trigger");
  await lcTrigger.click();
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Enter");
  const facetAfterKey = await page.evaluate(() => ({
    url: window.location.href,
    applyHidden: document.querySelector("[data-facet-apply]")?.hidden ?? true,
    source: document.getElementById("search-lifecycle-status")?.dataset.uiLastChangeSource || "",
  }));
  if (facetAfterKey.url !== initialHomeUrl || facetAfterKey.applyHidden || facetAfterKey.source !== "keyboard") {
    throw new Error(`Home lifecycle keyboard WCAG 3.2.2 failed: ${JSON.stringify(facetAfterKey)}`);
  }

  // Keyboard change on [data-sort-autosubmit] -> unhides [data-sort-apply] & does NOT auto-submit
  const sortTrigger = page.locator(".ui-select-wrap:has(select[data-sort-autosubmit]) > button.ui-select-trigger");
  await sortTrigger.click();
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Enter");
  const sortAfterKey = await page.evaluate(() => ({
    url: window.location.href,
    applyHidden: document.querySelector("[data-sort-apply]")?.hidden ?? true,
    source: document.querySelector("select[data-sort-autosubmit]")?.dataset.uiLastChangeSource || "",
  }));
  if (sortAfterKey.url !== initialHomeUrl || sortAfterKey.applyHidden || sortAfterKey.source !== "keyboard") {
    throw new Error(`Home sort keyboard WCAG 3.2.2 failed: ${JSON.stringify(sortAfterKey)}`);
  }

  // Pointer option click on [data-sort-autosubmit] -> DOES auto-submit and update URL
  await sortTrigger.click();
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.locator('.ui-select-wrap:has(select[data-sort-autosubmit]) .ui-select-option[data-value="original_name"]').click(),
  ]);
  if (!page.url().includes("sort=original_name")) {
    throw new Error(`Pointer sort submit did not navigate with sort=original_name: ${page.url()}`);
  }

  // 2. Publications page WCAG 3.2.2 on #pub-filter-sort
  await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
  await page.waitForSelector('select#pub-filter-sort[data-ui-select-ready="1"]');
  await page.evaluate(settleAnimations);

  const initialPubUrl = page.url();
  const pubSortTrigger = page.locator(".ui-select-wrap:has(#pub-filter-sort) > button.ui-select-trigger");
  await pubSortTrigger.click();
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Enter");
  await page.waitForTimeout(150);
  const pubAfterKey = await page.evaluate(() => ({
    url: window.location.href,
    source: document.getElementById("pub-filter-sort")?.dataset.uiLastChangeSource || "",
  }));
  if (pubAfterKey.url !== initialPubUrl || pubAfterKey.source !== "keyboard") {
    throw new Error(`Publications sort keyboard WCAG 3.2.2 failed: ${JSON.stringify(pubAfterKey)}`);
  }

  await pubSortTrigger.click();
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.locator('.ui-select-wrap:has(#pub-filter-sort) .ui-select-option[data-value="title"]').click(),
  ]);
  if (!page.url().includes("sort=title")) {
    throw new Error(`Publications pointer sort submit did not navigate with sort=title: ${page.url()}`);
  }

  // 3. Directory drag-and-drop move updates tree counts and clears bulk selection cleanly
  await page.goto(`${payload.baseUrl}/projects/${payload.groupAId}/files/${payload.folderA1Id}/`, { waitUntil: "networkidle" });
  await page.waitForSelector(`li[data-material-id="${payload.matTxtId}"]`);
  await page.evaluate(settleAnimations);

  const rowChk = page.locator(`li[data-material-id="${payload.matTxtId}"] input[type="checkbox"]`);
  await rowChk.check();
  const countBefore = await page.locator("#directory-materials-form [data-selection-count]").textContent();
  if ((countBefore || "").trim() !== "已选 1 项") {
    throw new Error(`Expected selection count '已选 1 项', got ${countBefore}`);
  }

  const targetRow = page.locator(`#project-folder-tree [data-drop-target-folder="${payload.folderA2Id}"]`);
  const srcCountBefore = Number.parseInt(
    (await page.locator(`#project-folder-tree [data-drop-target-folder="${payload.folderA1Id}"] .tree-folder-count`).textContent()) || "0",
    10
  );
  const dstCountBefore = Number.parseInt(
    (await targetRow.locator(".tree-folder-count").textContent()) || "0",
    10
  );

  await page.locator(`li[data-material-id="${payload.matTxtId}"]`).dragTo(targetRow);
  await page.waitForFunction(
    (mid) => !document.querySelector(`li[data-material-id="${mid}"]`),
    payload.matTxtId
  );

  const postMove = await page.evaluate(({ f1, f2 }) => {
    const srcEl = document.querySelector(`#project-folder-tree [data-drop-target-folder="${f1}"] .tree-folder-count`);
    const dstEl = document.querySelector(`#project-folder-tree [data-drop-target-folder="${f2}"] .tree-folder-count`);
    const selEl = document.querySelector("#directory-materials-form [data-selection-count]");
    return {
      srcCount: Number.parseInt(srcEl?.textContent || "0", 10),
      dstCount: Number.parseInt(dstEl?.textContent || "0", 10),
      selText: (selEl?.textContent || "").trim(),
    };
  }, { f1: payload.folderA1Id, f2: payload.folderA2Id });

  if (postMove.srcCount !== srcCountBefore - 1 || postMove.dstCount !== dstCountBefore + 1 || postMove.selText !== "已选 0 项") {
    throw new Error(`Directory drag-drop post-move state mismatch: before=(${srcCountBefore},${dstCountBefore}) after=${JSON.stringify(postMove)}`);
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
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "groupAId": self.group_a.pk,
                "folderA1Id": self.folder_a1.pk,
                "folderA2Id": self.folder_a2.pk,
                "matTxtId": self.mat_txt.pk,
            },
        )
        self.assertTrue(res.get("ok"))


def helpers_axe_path() -> str:
    from tests.e2e.playwright_runner import AXE_MIN_JS_PATH

    return str(AXE_MIN_JS_PATH)
