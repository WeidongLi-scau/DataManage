import unittest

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
    make_pdf_bytes,
    make_text_bytes,
    run_node_playwright,
)
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class C1UiUxAndAccessibilityE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user("c1_e2e_staff", is_staff=True, must_change_password=False)
        cls.manager = SeedFactory.create_user("c1_e2e_mgr", is_staff=False, must_change_password=False)
        cls.member = SeedFactory.create_user("c1_e2e_mem", is_staff=False, must_change_password=False)

        # Ensure staff onboarding dismissed so mobile 390x844 has clean layout, while manager keeps onboarding card
        from library.models import (
            CollectionItem,
            FolderTemplate,
            Material,
            MaterialAnnotation,
            SavedFilter,
            UserAccountState,
        )

        UserAccountState.objects.filter(user=cls.staff).update(onboarding_dismissed=True)
        UserAccountState.objects.filter(user=cls.manager).update(onboarding_dismissed=False)

        cls.group = SeedFactory.create_group(
            "C1 E2E Group",
            members=[cls.member],
            managers=[cls.staff, cls.manager],
            created_by=cls.staff,
        )
        cls.folder_alpha = SeedFactory.create_folder(cls.group, "Alpha_Signals", created_by=cls.staff)
        cls.folder_beta = SeedFactory.create_folder(cls.group, "Beta_Target", created_by=cls.staff)
        cls.sub_folder = SeedFactory.create_folder(
            cls.group, "Sub_Matched_Dir", parent=cls.folder_alpha, created_by=cls.staff
        )

        cls.mat_pub, cls.ver_pub = SeedFactory.create_material_with_version(
            title="C1 Tactile Sensing Paper",
            tags="tactile, robotics",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder_alpha,
            record_type=Material.RecordType.PUBLICATION,
            file_name="c1_tactile.pdf",
            file_bytes=make_pdf_bytes("C1 Tactile Sensing Paper"),
            extracted_text="Tactile sensing and robotics benchmarks.",
            pub_kwargs={
                "authors": "Chaoda Peng and Ada Lovelace",
                "publication_year": 2025,
                "journal_name": "IEEE Transactions on Robotics",
            },
        )
        cls.mat_note, cls.ver_note = SeedFactory.create_material_with_version(
            title="C1 Lab Protocol Note",
            tags="protocol, robotics",
            uploaded_by=cls.manager,
            groups=[cls.group],
            folder=cls.folder_alpha,
            file_name="c1_protocol.txt",
            file_bytes=make_text_bytes("Protocol step 1"),
            extracted_text="Protocol step 1",
        )
        cls.collection = SeedFactory.create_collection(
            "C1 Reading Collection",
            groups=[cls.group],
            created_by=cls.staff,
        )
        CollectionItem.objects.create(collection=cls.collection, material=cls.mat_pub, added_by=cls.staff)
        cls.template = FolderTemplate.objects.create(
            name="C1 E2E Template",
            group=cls.group,
            structure_json=[{"name": "01_Raw"}, {"name": "02_Analysis"}],
            created_by=cls.staff,
        )
        MaterialAnnotation.objects.create(
            material=cls.mat_pub,
            version=cls.ver_pub,
            author=cls.manager,
            body="Unresolved C1 E2E Annotation",
            is_resolved=False,
        )
        MaterialAnnotation.objects.create(
            material=cls.mat_pub,
            version=cls.ver_pub,
            author=cls.staff,
            body="Resolved C1 E2E Annotation",
            is_resolved=True,
        )
        SavedFilter.objects.create(
            user=cls.manager,
            name="C1 Saved Preset",
            query_string="q=Tactile",
            query_params={"q": "Tactile"},
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_c1_strict_csp_zero_console_errors_and_a11y_4x3_matrix(self) -> None:
        # 1. Strict CSP (zero securitypolicyviolation) and zero console/page errors across all C1 pages
        csp_routes = [
            "/",
            f"/projects/{self.group.pk}/files/",
            f"/materials/{self.mat_pub.pk}/",
            "/upload/",
            "/publications/",
            "/collections/",
            "/manage/tags/",
            "/manage/folder-templates/",
            "/manage/",
            "/account/",
        ]
        csp_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();
const consoleErrors = [];
const pageErrors = [];
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});
page.on("pageerror", (err) => pageErrors.push(err.message));

await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({
      violatedDirective: e.violatedDirective,
      blockedURI: e.blockedURI,
      sourceFile: e.sourceFile,
    });
  });
});

for (const route of payload.routes) {
  await helpers.gotoReady(page, `${payload.baseUrl}${route}`);
  const violations = await page.evaluate(() => window.__cspViolations || []);
  if (violations.length) {
    throw new Error(`CSP violations on ${route}: ${JSON.stringify(violations)}`);
  }
}
await ctx.close();
if (consoleErrors.length) throw new Error(`Console errors: ${consoleErrors.join("; ")}`);
if (pageErrors.length) throw new Error(`Page errors: ${pageErrors.join("; ")}`);
return { checked: payload.routes.length };
"""
        csp_res = run_playwright_script(
            self,
            csp_js,
            {"baseUrl": self.server.base_url, "routes": csp_routes},
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertEqual(csp_res["checked"], len(csp_routes))

        # 2. Full 4 viewports x 3 themes axe-core WCAG 2.2 AA + 0px horizontal overflow
        matrix_routes = [
            {"path": "/", "label": "c1-home"},
            {"path": f"/projects/{self.group.pk}/files/", "label": "c1-directory"},
            {"path": f"/materials/{self.mat_pub.pk}/", "label": "c1-detail"},
            {"path": "/upload/", "label": "c1-upload"},
            {"path": "/publications/", "label": "c1-publications"},
            {"path": "/manage/", "label": "c1-manage-home"},
            {"path": "/manage/tags/", "label": "c1-manage-tags"},
            {"path": "/manage/folder-templates/", "label": "c1-manage-folder-templates"},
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
            routes=matrix_routes,
            contexts=contexts,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            check_overflow=True,
            test_case=self,
        )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)

    def test_c1_no_js_flows_onboarding_confirm_fallback_manager_nav_and_detail(self) -> None:
        from library.models import MaterialAnnotation, SavedFilter, UserAccountState

        scenario_js = r"""
const ctx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();

// Login as non-staff group manager
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await page.fill('input[name="username"]', payload.mgrUsername);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForURL((u) => !u.pathname.includes("/login/")),
  page.click('button[type="submit"]'),
]);

// 1. Onboarding card visible initially -> dismiss persists across reload
await page.goto(`${payload.baseUrl}/`, { waitUntil: "load" });
if ((await page.locator("[data-onboarding-card]").count()) !== 1) {
  throw new Error("Expected onboarding card visible before dismissal");
}
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click("[data-onboarding-dismiss-btn]"),
]);
await page.reload({ waitUntil: "load" });
if ((await page.locator("[data-onboarding-card]").count()) !== 0) {
  throw new Error("Onboarding card reappeared after reload");
}

// 2. Home ?view=table & ?view=card + facet/tag stack toggle + zero-result relax & recycle-bin link
await page.goto(`${payload.baseUrl}/?view=table`, { waitUntil: "load" });
if ((await page.locator("#material-results-table").count()) !== 1) {
  throw new Error("Expected #material-results-table in ?view=table mode");
}
await page.goto(`${payload.baseUrl}/?view=card`, { waitUntil: "load" });
if ((await page.locator("#material-results-list.is-cards").count()) !== 1) {
  throw new Error("Expected #material-results-list.is-cards in ?view=card mode");
}
await page.goto(`${payload.baseUrl}/?q=NoSuchC1MaterialXYZ&tag=robotics`, { waitUntil: "load" });
const relaxCount = await page.locator(".empty-relax-chip").count();
const recycleHref = await page.locator('.empty-actions a[href="/recycle-bin/"]').count();
if (relaxCount < 1 || recycleHref < 1) {
  throw new Error(`Zero-result relax (${relaxCount}) or recycle-bin link (${recycleHref}) missing`);
}

// 3. Non-staff group manager can visit /manage/, /manage/tags/, /manage/folder-templates/ and follow 返回管理首页; /manage/groups/ is 404
await page.goto(`${payload.baseUrl}/manage/`, { waitUntil: "load" });
if (!(await page.locator("main").textContent()).includes("标签治理")) {
  throw new Error("Non-staff manager missing tags link on /manage/");
}
await page.goto(`${payload.baseUrl}/manage/tags/`, { waitUntil: "load" });
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click('a:has-text("返回管理首页")'),
]);
if (!page.url().endsWith("/manage/")) {
  throw new Error(`Expected 返回管理首页 from /manage/tags/ to reach /manage/, got ${page.url()}`);
}
await page.goto(`${payload.baseUrl}/manage/folder-templates/`, { waitUntil: "load" });
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click('a:has-text("返回管理首页")'),
]);
if (!page.url().endsWith("/manage/")) {
  throw new Error(`Expected 返回管理首页 from /manage/folder-templates/ to reach /manage/, got ${page.url()}`);
}
const grpResp = await page.goto(`${payload.baseUrl}/manage/groups/`, { waitUntil: "load" });
if (grpResp.status() !== 404) {
  throw new Error(`Expected 404 on /manage/groups/ for non-staff manager, got ${grpResp.status()}`);
}

// 4. Confirm inline fallback without JS on SavedFilter delete
await page.goto(`${payload.baseUrl}/filters/saved/`, { waitUntil: "load" });
const sfRow = page.locator(".saved-filter-manage-row", { hasText: "C1 Saved Preset" });
await sfRow.locator("details.confirm-inline-fallback summary").click();
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  sfRow.locator('form[data-confirm-form] button[type="submit"]').click(),
]);

// 5. Detail ?ann_filter=unresolved + inline quick edit + confirm-inline-fallback on annotation delete
await page.goto(`${payload.baseUrl}/materials/${payload.pubMatId}/?ann_filter=unresolved`, { waitUntil: "load" });
const annText = await page.locator("#annotations-section").textContent();
if (!annText.includes("Unresolved C1 E2E Annotation") || annText.includes("Resolved C1 E2E Annotation")) {
  throw new Error(`?ann_filter=unresolved failed: ${annText}`);
}

// Delete unresolved annotation via confirm-inline-fallback without JS
const annCard = page.locator("#annotations-section .annotation-item", { hasText: "Unresolved C1 E2E Annotation" });
await annCard.locator("details.confirm-inline-fallback summary").click();
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  annCard.locator('form[data-confirm-form] button[type="submit"]').click(),
]);

// Inline quick-edit no-JS submit
await page.click("details.quick-edit-details:has(form[data-quick-edit-form]) summary");
await page.fill('form[data-quick-edit-form] input[name="title"]', "C1 Tactile Paper NoJS Edited");
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click('form[data-quick-edit-form] button[type="submit"]'),
]);
if (!(await page.locator(".detail-title-main h1").textContent()).includes("C1 Tactile Paper NoJS Edited")) {
  throw new Error("No-JS inline quick-edit did not update title");
}

await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "mgrUsername": self.manager.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pubMatId": self.mat_pub.pk,
            },
        )
        self.assertTrue(UserAccountState.objects.get(user=self.manager).onboarding_dismissed)
        self.assertFalse(SavedFilter.objects.filter(user=self.manager, name="C1 Saved Preset").exists())
        self.assertFalse(MaterialAnnotation.objects.filter(body="Unresolved C1 E2E Annotation").exists())
        # Restore title for subsequent tests
        self.mat_pub.refresh_from_db()
        self.assertEqual(self.mat_pub.title, "C1 Tactile Paper NoJS Edited")

    def test_c1_interactive_js_command_palette_kbd_ime_toast_and_mobile_drawer(self) -> None:
        scenario_js = r"""
// 1. Desktop 1280x800: Command Palette, ? shortcut dialog, Toast above open dialog, j/k/Enter, CJK IME tag autocomplete
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();
await helpers.gotoReady(page, `${payload.baseUrl}/`);

// Open Command Palette via Ctrl+K
await page.keyboard.press("Control+k");
await page.waitForSelector("#command-palette[open]");
const lookups = [];
page.on("request", req => {
  const url = new URL(req.url());
  if (url.pathname === "/workspace/quick-search/" && url.searchParams.has("q")) {
    lookups.push(url.searchParams.get("q"));
  }
});
const palette = page.locator("#cmd-palette-input");
await palette.dispatchEvent("compositionstart");
await palette.fill("chuan");
await page.waitForTimeout(260);
if (lookups.length) throw new Error("Query sent before IME commit");
await palette.fill("传感器");
await palette.dispatchEvent("compositionend");
await page.waitForTimeout(320);
if (lookups.join() !== "传感器") throw new Error("Expected one lookup on IME commit");
await page.keyboard.press("Escape");
await page.waitForFunction(() => !document.querySelector("#command-palette")?.hasAttribute("open"));

// Open Command Palette via '/' when not typing
await page.keyboard.press("/");
const focusedOrPalette = await page.evaluate(() => ({
  activeId: document.activeElement?.id || "",
  paletteOpen: Boolean(document.querySelector("#command-palette")?.hasAttribute("open")),
}));
if (focusedOrPalette.activeId !== "search-query" && !focusedOrPalette.paletteOpen) {
  throw new Error(`'/' shortcut did not focus search or open palette: ${JSON.stringify(focusedOrPalette)}`);
}
if (focusedOrPalette.paletteOpen) {
  await page.keyboard.press("Escape");
}
await page.evaluate(() => document.activeElement?.blur?.());

// Open shortcut help dialog via '?' and verify Top-Layer Toast renders visibly above open modal
await page.keyboard.press("?");
await page.waitForSelector("#shortcut-help-dialog[open]");
const toastCheck = await page.evaluate(() => {
  const t = window.TeamInfoCore?.showToast?.("弹窗上方提示验证", { level: "success" });
  const region = document.getElementById("toast-region");
  const rect = t?.getBoundingClientRect?.();
  return {
    created: Boolean(t),
    popoverOpen: Boolean(region && region.matches(":popover-open")),
    visible: Boolean(rect && rect.width > 0 && rect.height > 0),
    dialogOpen: Boolean(document.querySelector("#shortcut-help-dialog[open]")),
  };
});
if (!toastCheck.created || !toastCheck.popoverOpen || !toastCheck.visible || !toastCheck.dialogOpen) {
  throw new Error(`Top-layer toast above open dialog failed: ${JSON.stringify(toastCheck)}`);
}
await page.keyboard.press("Escape");
await page.waitForFunction(() => !document.querySelector("#shortcut-help-dialog")?.hasAttribute("open"));

// List keyboard navigation: j -> k -> Enter navigates to material detail
await page.evaluate(() => document.activeElement?.blur?.());
await page.keyboard.press("j");
await page.waitForSelector(".material-card.is-kbd-active");
await Promise.all([
  page.waitForURL("**/materials/**"),
  page.keyboard.press("Enter"),
]);

// CJK IME-safe tag autocomplete on /upload/
await helpers.gotoReady(page, `${payload.baseUrl}/upload/`);
if (await page.locator("details.upload-more-details:not([open]) > summary").count()) {
  await page.click("details.upload-more-details:not([open]) > summary");
}
const tagInput = page.locator("#id_tags");
await tagInput.focus();
await page.route("**/*suggest*/**", async route => {
  await new Promise(resolve => setTimeout(resolve, 320));
  await route.continue();
});
await tagInput.fill("rob");
await page.waitForTimeout(205);
await tagInput.blur();
await page.waitForTimeout(500);
if (await page.locator("#id_tags-suggest-list").isVisible()) throw new Error("Suggestions reopened after blur");
await page.unroute("**/*suggest*/**");
await tagInput.focus();
await page.evaluate(() => {
  const el = document.querySelector("#id_tags");
  el.value = "rob";
  el.dispatchEvent(new Event("input", { bubbles: true }));
});
await page.waitForSelector("#id_tags-suggest-list:not([hidden])");

// During IME composition: Enter must NOT apply suggestion or submit form
await page.evaluate(() => {
  const el = document.querySelector("#id_tags");
  el.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true }));
});
await page.keyboard.press("ArrowDown");
await page.keyboard.press("Enter");
const duringIme = await page.evaluate(() => ({
  val: document.querySelector("#id_tags")?.value || "",
  url: window.location.pathname,
}));
if (duringIme.url !== "/upload/" || duringIme.val !== "rob") {
  throw new Error(`IME Enter prematurely modified/submitted tag input: ${JSON.stringify(duringIme)}`);
}
await page.evaluate(() => {
  const el = document.querySelector("#id_tags");
  el.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true, data: "rob" }));
});
// Normal ArrowDown -> Enter selects suggestion
await page.keyboard.press("ArrowDown");
await page.keyboard.press("Enter");
const afterSelect = await tagInput.inputValue();
if (!afterSelect.includes("robotics")) {
  throw new Error(`Expected ArrowDown+Enter to select 'robotics', got ${afterSelect}`);
}
await ctx.close();

// 2. Mobile 390x844 nav drawer: scroll lock, focus containment, backdrop dismiss
const mCtx = await browser.newContext({
  viewport: { width: 390, height: 844 },
  hasTouch: true,
  storageState: helpers.storageState || undefined,
});
const mPage = await mCtx.newPage();
await helpers.gotoReady(mPage, `${payload.baseUrl}/`);
await mPage.click("[data-mobile-drawer-toggle]");
await mPage.waitForFunction(() => document.body.classList.contains("is-nav-drawer-open"));
await mPage.waitForFunction(() => {
  const panel = document.getElementById("workspace-nav-panel");
  return Boolean(panel && panel.contains(document.activeElement));
});
// Tab inside drawer stays contained in #workspace-nav-panel
await mPage.keyboard.press("Tab");
const stillInDrawer = await mPage.evaluate(() => {
  const panel = document.getElementById("workspace-nav-panel");
  return Boolean(panel && panel.contains(document.activeElement));
});
if (!stillInDrawer) {
  throw new Error("Tab escaped mobile nav drawer");
}
// Click visible backdrop outside drawer (drawer is 336px wide on 390px viewport) to dismiss
await mPage.mouse.click(370, 400);
await mPage.waitForFunction(() => !document.body.classList.contains("is-nav-drawer-open"));
await mCtx.close();
return { ok: true };
"""
        run_playwright_script(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url},
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )

    def test_c1_directory_and_upload_interactive_flows(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();

// 1. Directory: tree filter + data-tree-size splitter + unified checkboxes + drag-and-drop move
await helpers.gotoReady(page, `${payload.baseUrl}/projects/${payload.groupId}/files/${payload.alphaId}/`);
await page.fill("#tree-filter-input", "Sub_Matched");
await page.waitForFunction(() => !document.querySelector("[data-tree-filter-status]")?.hidden);
await page.fill("#tree-filter-input", "");

// Splitter keyboard resize -> wide -> Home -> default
const splitter = page.locator("[data-tree-splitter]");
await splitter.focus();
await page.keyboard.press("ArrowRight");
const sizeWide = await page.getAttribute(".directory-layout", "data-tree-size");
await page.keyboard.press("Home");
const sizeDefault = await page.getAttribute(".directory-layout", "data-tree-size");
if (sizeWide !== "wide" || sizeDefault !== "default") {
  throw new Error(`Splitter resize presets failed: wide=${sizeWide}, default=${sizeDefault}`);
}

// Unified checkboxes
await page.click("[data-select-page]");
const selCountText = (await page.locator("[data-selection-count]").textContent()).trim();
if (selCountText === "已选 0 项") {
  throw new Error(`Unified select-all did not update count: ${selCountText}`);
}

// Drag-and-drop material row onto Beta_Target folder in tree
const sourceRow = page.locator(`li[data-material-id="${payload.noteMatId}"]`).first();
const targetRow = page.locator(`[data-drop-target-folder="${payload.betaId}"]`).first();
await Promise.all([
  page.waitForResponse((r) => r.url().includes("/materials/move/") && r.request().method() === "POST"),
  sourceRow.dragTo(targetRow),
]);

// 2. Upload page: >3 files collapsed rows, sticky summary bar, smart filename/date prefill, conditional extract_zip
await helpers.gotoReady(page, `${payload.baseUrl}/upload/`);
const zipWrapHiddenInitial = await page.getAttribute("[data-extract-zip-wrap]", "hidden");
if (zipWrapHiddenInitial === null) {
  throw new Error("Expected extract_zip wrap hidden before ZIP selection");
}

await page.setInputFiles("#id_files", [
  { name: "2026-03-15_experiment_notes.txt", mimeType: "text/plain", buffer: Buffer.from("a") },
  { name: "second_file.txt", mimeType: "text/plain", buffer: Buffer.from("b") },
  { name: "third_file.txt", mimeType: "text/plain", buffer: Buffer.from("c") },
  { name: "fourth_file.txt", mimeType: "text/plain", buffer: Buffer.from("d") },
]);
await page.waitForSelector("#per-file-metadata details.file-row-details");
const rowStates = await page.evaluate(() => {
  const rows = Array.from(document.querySelectorAll("#per-file-metadata details.file-row-details"));
  return {
    count: rows.length,
    openCount: rows.filter((r) => r.open).length,
    firstTitle: rows[0]?.querySelector('[data-file-field="title"]')?.value || "",
    firstDate: rows[0]?.querySelector('[data-file-field="document_date"]')?.value || "",
    stickySummary: document.querySelector("#upload-sticky-summary")?.textContent?.trim() || "",
  };
});
if (
  rowStates.count !== 4 ||
  rowStates.openCount !== 0 ||
  rowStates.firstDate !== "2026-03-15" ||
  !rowStates.firstTitle.includes("experiment") ||
  !rowStates.stickySummary.includes("4 个文件")
) {
  throw new Error(`Upload >3 collapsed/prefill/sticky check failed: ${JSON.stringify(rowStates)}`);
}

// Clear prior 4 files, select 1 ZIP + 1 target group -> reveals extract_zip wrap
await page.click("#clear-files");
const groupCbs = page.locator('#upload-groups input[name="groups"]');
const cbCount = await groupCbs.count();
for (let idx = 0; idx < cbCount; idx += 1) {
  const cb = groupCbs.nth(idx);
  const val = await cb.getAttribute("value");
  if (val === String(payload.groupId)) {
    if (!(await cb.isChecked())) await cb.check();
  } else if (await cb.isChecked()) {
    await cb.uncheck();
  }
}
await page.setInputFiles("#id_files", [
  { name: "archive_bundle.zip", mimeType: "application/zip", buffer: Buffer.from("PK\x05\x06" + "\x00".repeat(18)) },
]);
await page.waitForFunction(() => {
  const wrap = document.querySelector("[data-extract-zip-wrap]");
  const inp = document.querySelector("#id_extract_zip");
  return wrap && !wrap.hidden && inp && !inp.disabled;
});

await ctx.close();
return { ok: true };
"""
        run_playwright_script(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "groupId": self.group.pk,
                "alphaId": self.folder_alpha.pk,
                "betaId": self.folder_beta.pk,
                "noteMatId": self.mat_note.pk,
            },
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.mat_note.refresh_from_db()
        self.assertEqual(self.mat_note.folder_id, self.folder_beta.pk)
