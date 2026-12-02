"""Opaque-box Playwright E2E tests for Phase 2 UI/UX & workflow upgrades.

Covers:
- Tri-state Light / Dark / System theme toggle, persistence, zero-FOUC, cross-tab sync
- Global keyboard shortcuts (/ search focus, Ctrl+K Command Palette, Esc, CJK IME guard) & sidebar collapse
- Home List/Card toggle, Filter Chips, Saved Filter Presets, Contextual Sticky Bulk Bar, Snippet Highlighting
- Citation tabs (BibTeX / GB/T 7714 / APA) + Copy on Detail & Publications + BibTeX parse preview on Upload
- Upload queue duplicate warnings, partial/HTTP failure retry, and cancellation
- Directory native <dialog> modals (New Folder, Rename) + direct drag-and-drop upload
- Detail version rollback <dialog>, Toast notification + Undo delete, and live admin table filter
"""

from __future__ import annotations

import unittest

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
    make_text_bytes,
)
from tests.e2e.test_f8_ui_playwright import _run_chromium_scenario

ensure_e2e_django()


class Phase2PlaywrightE2ETests(unittest.TestCase):
    """Real headless Chromium E2E tests for all Phase 2 user workflows."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "p2_e2e_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="志远",
            last_name="陈",
            must_change_password=False,
        )
        cls.member = SeedFactory.create_user(
            "p2_e2e_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="思齐",
            last_name="林",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "Phase2 具身操控组",
            members=[cls.staff, cls.member],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "2026 实验归档", created_by=cls.staff)
        cls.journal = SeedFactory.create_journal("IEEE Transactions on Robotics", abbreviation="T-RO")
        cls.pub_material, _ = SeedFactory.create_material_with_version(
            title="Bimanual Tactile Manipulation Benchmark",
            description="Differentiable tactile simulation for dexterous control.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            record_type="publication",
            file_name="tactile_paper.pdf",
            file_bytes=make_pdf_bytes("Differentiable tactile simulation benchmark paper"),
            extracted_text="Differentiable tactile simulation enables zero-shot sim-to-real transfer.",
            pub_kwargs={
                "authors": "Chen, Zhiyuan and Lin, Siqi",
                "journal": cls.journal,
                "journal_name": cls.journal.name,
                "publication_year": 2026,
                "volume": "42",
                "issue": "2",
                "pages": "412--428",
                "doi": "10.1109/TRO.2026.999999",
            },
        )
        cls.versioned_material, _ = SeedFactory.create_material_with_version(
            title="双臂标定流程文档",
            description="用于验证版本回滚模态框与删除撤销提示",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="calibration_v1.txt",
            file_bytes=make_text_bytes("calibration version 1"),
        )
        # Add v2 to versioned_material
        from django.core.files.uploadedfile import SimpleUploadedFile

        from library.services.uploads import create_version

        v2 = create_version(
            material=cls.versioned_material,
            uploaded_file=SimpleUploadedFile("calibration_v2.txt", make_text_bytes("calibration version 2")),
            user=cls.staff,
            version_number=2,
        )
        v2.status = "ready"
        v2.save(update_fields=["status"])
        cls.versioned_material.current_version = v2
        cls.versioned_material.save(update_fields=["current_version"])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_p2_theme_tri_state_persistence_and_cross_tab_sync(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ colorScheme: "light", viewport: { width: 1440, height: 900 } });
const page1 = await ctx.newPage();
const errors = [];
page1.on("pageerror", (e) => errors.push(e.message));
page1.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });

await page1.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page1.fill('input[name="username"]', payload.username);
await page1.fill('input[name="password"]', payload.password);
await Promise.all([page1.waitForNavigation({ waitUntil: "networkidle" }), page1.click('button[type="submit"]')]);

// Switch to dark mode
await page1.click('#workspace-topbar [data-theme-set="dark"]');
const darkState = await page1.evaluate(() => ({
  attr: document.documentElement.dataset.theme,
  stored: localStorage.getItem("teaminfo:theme"),
  bg: getComputedStyle(document.body).backgroundColor,
  pressed: document.querySelector('#workspace-topbar [data-theme-set="dark"]').getAttribute("aria-pressed"),
}));

// Reload and confirm persistence without flash
await page1.reload({ waitUntil: "networkidle" });
const afterReload = await page1.evaluate(() => ({
  attr: document.documentElement.dataset.theme,
  bg: getComputedStyle(document.body).backgroundColor,
}));

// Cross-tab sync: open tab 2, switch tab 1 to light, verify tab 2 updates
const page2 = await ctx.newPage();
await page2.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await page1.click('#workspace-topbar [data-theme-set="light"]');
await page2.waitForFunction(() => document.documentElement.dataset.theme === "light", null, { timeout: 5000 });
const tab2Light = await page2.evaluate(() => ({
  attr: document.documentElement.dataset.theme,
  bg: getComputedStyle(document.body).backgroundColor,
}));

// Switch back to system
await page1.click('#workspace-topbar [data-theme-set="system"]');
const systemState = await page1.evaluate(() => ({
  attr: document.documentElement.dataset.theme || "",
  stored: localStorage.getItem("teaminfo:theme"),
}));

await ctx.close();
return { errors, darkState, afterReload, tab2Light, systemState };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertEqual(data["errors"], [])
        self.assertEqual(data["darkState"]["attr"], "dark")
        self.assertEqual(data["darkState"]["stored"], "dark")
        self.assertEqual(data["darkState"]["bg"], "rgb(13, 15, 18)")
        self.assertEqual(data["darkState"]["pressed"], "true")
        self.assertEqual(data["afterReload"]["attr"], "dark")
        self.assertEqual(data["afterReload"]["bg"], "rgb(13, 15, 18)")
        self.assertEqual(data["tab2Light"]["attr"], "light")
        self.assertEqual(data["tab2Light"]["bg"], "rgb(247, 247, 248)")
        self.assertEqual(data["systemState"]["attr"], "")
        self.assertIsNone(data["systemState"]["stored"])

    def test_p2_shortcuts_command_palette_ime_guard_and_sidebar_collapse(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

// 1. Sidebar collapse toggle persists across reload
await page.click('[data-sidebar-toggle]');
const collapsed1 = await page.evaluate(() => document.documentElement.dataset.sidebar === "collapsed");
await page.reload({ waitUntil: "networkidle" });
const collapsed2 = await page.evaluate(() => document.documentElement.dataset.sidebar === "collapsed");
await page.click('[data-sidebar-toggle]');

// 2. Pressing '/' focuses #search-query
await page.keyboard.press("/");
const focusedId = await page.evaluate(() => document.activeElement && document.activeElement.id);
await page.keyboard.press("Escape");

// 3. IME guard: active composition Enter in search input must NOT submit
await page.focus("#search-query");
const cdp = await ctx.newCDPSession(page);
await cdp.send("Input.imeSetComposition", { text: "触觉", selectionStart: 2, selectionEnd: 2 });
await page.keyboard.press("Enter");
await page.waitForTimeout(250);
const urlAfterImeEnter = page.url();
await cdp.send("Input.insertText", { text: "触觉" });
await page.keyboard.press("Escape");
await page.evaluate(() => document.activeElement?.blur());

// 4. Ctrl+K opens Command Palette with first active item, filters, and navigates
await page.keyboard.press("Control+k");
await page.waitForSelector("#command-palette[open]", { timeout: 5000 });
const paletteOpen = await page.evaluate(() => {
  const dlg = document.getElementById("command-palette");
  const active = dlg.querySelector('.cmd-item[aria-selected="true"]');
  return { open: dlg.open, hasActive: Boolean(active) };
});
await page.fill("#cmd-palette-input", "回收站");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.keyboard.press("Enter"),
]);
const navigatedPath = new URL(page.url()).pathname;

await ctx.close();
return { errors, collapsed1, collapsed2, focusedId, urlAfterImeEnter, paletteOpen, navigatedPath };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertEqual(data["errors"], [])
        self.assertTrue(data["collapsed1"])
        self.assertTrue(data["collapsed2"])
        self.assertEqual(data["focusedId"], "search-query")
        self.assertNotIn("q=", data["urlAfterImeEnter"])
        self.assertTrue(data["paletteOpen"]["open"])
        self.assertTrue(data["paletteOpen"]["hasActive"])
        self.assertEqual(data["navigatedPath"], "/recycle-bin/")

    def test_p2_home_highlight_chips_presets_view_toggle_and_sticky_bulk_bar(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

await page.goto(`${payload.baseUrl}/?q=tactile`, { waitUntil: "networkidle" });
const searchInfo = await page.evaluate(() => ({
  highlights: document.querySelectorAll("mark.search-hl").length,
  chips: document.querySelectorAll(".filter-chip").length,
  stickyVisibleInitial: document.querySelector("[data-sticky-bar]").hasAttribute("data-sticky-active"),
}));

// Save filter preset & verify persistence
await page.click("[data-save-preset]");
await page.waitForSelector("#save-filter-name");
await Promise.all([
  page.waitForResponse((r) => r.url().includes("/filters/saved/") && r.request().method() === "POST"),
  page.click('.save-filter-form button[type="submit"]'),
]);
const presetAfterSave = await page.evaluate(() => ({
  barVisible: !document.querySelector("[data-saved-presets]").hidden,
  count: document.querySelectorAll(".preset-chip").length,
}));

// Switch list <-> cards view and verify persistence across reload
await page.click('[data-view-mode="cards"]');
const isCards1 = await page.evaluate(() => document.getElementById("material-results-list").classList.contains("is-cards"));
await page.reload({ waitUntil: "networkidle" });
const afterReload = await page.evaluate(() => ({
  isCards: document.getElementById("material-results-list").classList.contains("is-cards"),
  presetsCount: document.querySelectorAll(".preset-chip").length,
}));

// Sticky bulk bar floats on checkbox selection and clears on button click
await page.check('#material-results-list input[name="materials"]');
const stickyShown = await page.evaluate(() => ({
  visible: document.querySelector("[data-sticky-bar]").hasAttribute("data-sticky-active"),
  text: document.querySelector("[data-selection-count]").textContent.trim(),
}));
await page.click("[data-clear-selection]");
const stickyHidden = await page.evaluate(() => !document.querySelector("[data-sticky-bar]").hasAttribute("data-sticky-active"));

await ctx.close();
return { errors, searchInfo, presetAfterSave, isCards1, afterReload, stickyShown, stickyHidden };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertEqual(data["errors"], [])
        self.assertGreaterEqual(data["searchInfo"]["highlights"], 1)
        self.assertEqual(data["searchInfo"]["chips"], 1)
        self.assertFalse(data["searchInfo"]["stickyVisibleInitial"])
        self.assertTrue(data["presetAfterSave"]["barVisible"])
        self.assertEqual(data["presetAfterSave"]["count"], 1)
        self.assertTrue(data["isCards1"])
        self.assertTrue(data["afterReload"]["isCards"])
        self.assertEqual(data["afterReload"]["presetsCount"], 1)
        self.assertTrue(data["stickyShown"]["visible"])
        self.assertIn("已选 1 项", data["stickyShown"]["text"])
        self.assertTrue(data["stickyHidden"])

    def test_p2_citations_copy_and_upload_bibtex_preview_and_retry(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

// 1. Detail page citation tabs + copy
await page.goto(`${payload.baseUrl}/materials/${payload.pubId}/`, { waitUntil: "networkidle" });
await page.click('[data-cite-tab="gbt"]');
const gbtText = await page.textContent('[data-cite-panel="gbt"]');
await page.click('[data-cite-tab="apa"]');
const apaText = await page.textContent('[data-cite-panel="apa"]');
await page.click(".citation-box .copy-button");
await page.waitForFunction(
  () => (document.querySelector(".citation-box .copy-status")?.textContent || "").trim().length > 0,
  null,
  { timeout: 5000 }
);
const copyStatus = await page.textContent(".citation-box .copy-status");

// 2. Upload page: BibTeX preview + duplicate warning + failed upload retry
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
const initialQueueEmpty = await page.evaluate(() =>
  document.getElementById("upload-submit-btn").classList.contains("is-queue-empty")
);
await page.selectOption("#id_record_type", "publication");
await page.fill(
  "#id_bibtex_raw",
  "@article{test2026,\n title={Dexterous {Grasping} \\& Control},\n author={Chen, Zhiyuan and Lin, Siqi},\n journal={IEEE Transactions on Robotics},\n pages={10--20}\n}"
);
await page.click("[data-parse-bibtex]");
await page.waitForFunction(() => !document.querySelector("[data-bibtex-preview]").hidden, null, { timeout: 5000 });
const bibtexState = await page.evaluate(() => ({
  previewText: document.querySelector("[data-bibtex-preview]").textContent,
  authorsVal: document.getElementById("id_authors").value,
  pagesVal: document.getElementById("id_pages").value,
}));

// Switch back to regular material for queue test
await page.selectOption("#id_record_type", "material");
await page.setInputFiles("#id_files", [
  { name: "dup.txt", mimeType: "text/plain", buffer: Buffer.from("first copy") },
  { name: "dup.txt", mimeType: "text/plain", buffer: Buffer.from("second copy") },
]);
const dupeWarning = await page.textContent("#queue-warnings");
const queueReady = await page.evaluate(() =>
  !document.getElementById("upload-submit-btn").classList.contains("is-queue-empty")
);
// Remove second duplicate so we upload 1 clean file
await page.locator(".remove-file").last().click();
await page.locator('#upload-groups input[type="checkbox"]').first().check();

// Intercept first POST with 500 to verify retry flow
let intercepted = false;
await page.route("**/upload/", async (route) => {
  if (route.request().method() === "POST" && !intercepted) {
    intercepted = true;
    await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ ok: false, errors: ["模拟服务暂不可用"] }) });
    return;
  }
  await route.continue();
});

await page.click("#upload-submit-btn");
await page.waitForFunction(() => !document.getElementById("retry-failed-uploads").hidden, null, { timeout: 5000 });
const failedRowCount = await page.locator(".file-metadata-row.is-failed").count();

// Click retry -> succeeds and navigates to /batches/<id>/
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click("#retry-failed-uploads"),
]);
const batchPath = new URL(page.url()).pathname;

await ctx.close();
return { errors, gbtText, apaText, copyStatus, initialQueueEmpty, bibtexState, dupeWarning, queueReady, failedRowCount, batchPath };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pubId": self.pub_material.pk,
            },
        )
        self.assertEqual(data["errors"], [])
        self.assertIn("[J]", data["gbtText"])
        self.assertIn("(2026).", data["apaText"])
        self.assertIn("已复制", data["copyStatus"])
        self.assertTrue(data["initialQueueEmpty"])
        self.assertIn("Dexterous Grasping & Control", data["bibtexState"]["previewText"])
        self.assertIn("年份", data["bibtexState"]["previewText"])
        self.assertIn("Chen, Zhiyuan", data["bibtexState"]["authorsVal"])
        self.assertEqual(data["bibtexState"]["pagesVal"], "10--20")
        self.assertIn("重名文件", data["dupeWarning"])
        self.assertTrue(data["queueReady"])
        self.assertEqual(data["failedRowCount"], 1)
        self.assertTrue(data["batchPath"].startswith("/batches/"))

    def test_p2_directory_modals_drag_drop_rollback_undo_and_table_filter(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

// 1. Directory native <dialog> New Folder creation
await page.goto(`${payload.baseUrl}/projects/${payload.groupId}/files/${payload.folderId}/`, { waitUntil: "networkidle" });
await page.click('[data-modal-open="new-folder-dialog"]');
await page.waitForSelector("#new-folder-dialog[open]", { timeout: 5000 });
await page.fill('#new-folder-dialog input[name="name"]', "模态新建子目录");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('#new-folder-dialog button.primary'),
]);
const createdFolderInTree = await page.locator("body").textContent();

// 2. Direct drag-and-drop file upload onto .directory-main
await page.goto(`${payload.baseUrl}/projects/${payload.groupId}/files/${payload.folderId}/`, { waitUntil: "networkidle" });
const navPromise = page.waitForNavigation({ waitUntil: "networkidle" });
await page.evaluate(() => {
  const zone = document.querySelector("[data-drop-upload-url]");
  const dt = new DataTransfer();
  dt.items.add(new File(["drag-drop-content"], "dropped_note.txt", { type: "text/plain" }));
  zone.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
});
await navPromise;
const afterDropText = await page.locator(".directory-main").textContent();

// 3. Detail Version Rollback <dialog>
await page.goto(`${payload.baseUrl}/materials/${payload.versionedId}/`, { waitUntil: "networkidle" });
await page.locator('[data-modal-open^="restore-version-dialog-"]').first().click();
await page.waitForSelector('dialog[id^="restore-version-dialog-"][open]', { timeout: 5000 });
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('dialog[id^="restore-version-dialog-"][open] button.primary'),
]);
const afterRollbackText = await page.locator(".versions-card").textContent();

// 4. Soft-delete via <dialog> -> Toast Undo restores material
await page.click("[data-open-delete-dialog]");
await page.waitForSelector("#delete-material-dialog[open]", { timeout: 5000 });
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('#delete-material-dialog button.danger'),
]);
await page.waitForSelector('#toast-region [data-toast-undo-form] button[type="submit"]', { timeout: 5000 });
const toastRect = await page.evaluate(() => {
  const r = document.querySelector("#toast-region .toast").getBoundingClientRect();
  return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, vw: window.innerWidth, vh: window.innerHeight };
});
if (toastRect.left < toastRect.vw / 2 || toastRect.top < toastRect.vh / 2) {
  throw new Error(`Toast escaped bottom-right quadrant: ${JSON.stringify(toastRect)}`);
}
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('#toast-region [data-toast-undo-form] button[type="submit"]'),
]);
const restoredOk = (await page.goto(`${payload.baseUrl}/materials/${payload.versionedId}/`, { waitUntil: "networkidle" })).status();

// 5. Manage users instant table filter
await page.goto(`${payload.baseUrl}/manage/users/`, { waitUntil: "networkidle" });
const totalRows = await page.locator("#manage-users-table tbody tr:not([data-filter-empty])").count();
await page.fill('[data-table-filter="manage-users-table"]', payload.memberUsername);
const filteredVisible = await page.evaluate(() =>
  Array.from(document.querySelectorAll("#manage-users-table tbody tr:not([data-filter-empty])")).filter((tr) => !tr.hidden).length
);
await page.fill('[data-table-filter="manage-users-table"]', "");
const restoredVisible = await page.evaluate(() =>
  Array.from(document.querySelectorAll("#manage-users-table tbody tr:not([data-filter-empty])")).filter((tr) => !tr.hidden).length
);

await ctx.close();
return { errors, createdFolderInTree, afterDropText, afterRollbackText, restoredOk, totalRows, filteredVisible, restoredVisible };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "groupId": self.group.pk,
                "folderId": self.folder.pk,
                "versionedId": self.versioned_material.pk,
                "memberUsername": self.member.username,
            },
        )
        self.assertEqual(data["errors"], [])
        self.assertIn("模态新建子目录", data["createdFolderInTree"])
        self.assertIn("dropped_note.txt", data["afterDropText"])
        self.assertIn("v3", data["afterRollbackText"])
        self.assertEqual(data["restoredOk"], 200)
        self.assertGreaterEqual(data["totalRows"], 2)
        self.assertEqual(data["filteredVisible"], 1)
        self.assertEqual(data["restoredVisible"], data["totalRows"])
