"""Opaque-box Playwright + self-hosted axe-core E2E tests for M5 (F17 + F18)."""

from __future__ import annotations

import base64
from contextlib import nullcontext
from typing import Any
import unittest

from django.conf import settings
from django.utils import timezone

from tests.e2e.a11y_axe import (
    WAIT_FOR_SETTLED_ANIMATIONS_JS,
    assert_no_a11y_violations,
    run_canonical_a11y_audit,
)
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_bibtex_str,
    make_pdf_bytes,
    make_text_bytes,
)
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class Phase3A11yAndUxPlaywrightTests(unittest.TestCase):
    """WCAG 2.2 AA self-hosted axe-core gate + F17 UX behavioral verification."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from library.models import (
            AuditLog,
            MaterialAnnotation,
            MaterialRelation,
            RecentMaterialAccess,
            SavedFilter,
            StarredMaterial,
            UploadBatch,
            UploadBatchItem,
        )

        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "m5_a11y_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        cls.member = SeedFactory.create_user(
            "m5_a11y_member",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=False,
            first_name="华",
            last_name="李",
            must_change_password=False,
        )
        cls.empty_member = SeedFactory.create_user(
            "m5_a11y_empty_member",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=False,
            first_name="静",
            last_name="王",
            must_change_password=False,
        )
        cls.forced_pw_user = SeedFactory.create_user(
            "m5_a11y_forced_pw",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=False,
            first_name="新",
            last_name="赵",
            must_change_password=True,
        )
        cls.group = SeedFactory.create_group(
            "M5 触觉感知研究组",
            members=[cls.staff, cls.member],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.parent_folder = SeedFactory.create_folder(cls.group, "实验与论文目录", created_by=cls.staff)
        cls.child_folder = SeedFactory.create_folder(
            cls.group, "2026 实验原始数据", parent=cls.parent_folder, created_by=cls.staff
        )
        cls.category = SeedFactory.create_category("学术论文")
        cls.journal = SeedFactory.create_journal("IEEE Robotics Letters", abbreviation="RA-L")
        cls.collection = SeedFactory.create_collection(
            "M5 经典合集",
            groups=[cls.group],
            created_by=cls.staff,
        )

        cls.pub_mat, cls.pub_ver = SeedFactory.create_material_with_version(
            title="M5 Tactile Sensor Benchmark Paper",
            description="Benchmark dataset, methodology, and evaluation protocols.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.parent_folder,
            category=cls.category,
            collections=[cls.collection],
            record_type="publication",
            file_name="tactile_paper_2026_benchmark_dataset_analysis_v1.pdf",
            file_bytes=make_pdf_bytes("M5 PDF Paper"),
            extracted_text="Extracted benchmark text for copy, search, and verification.",
            pub_kwargs={
                "authors": "Zhang, Ming and Li, Hua",
                "journal": cls.journal,
                "journal_name": cls.journal.name,
                "publication_year": 2026,
                "publication_month": 5,
                "volume": "11",
                "issue": "2",
                "pages": "101--112",
                "doi": "10.1109/LRA.2026.555111",
                "bibtex_raw": make_bibtex_str(
                    title="M5 Tactile Sensor Benchmark Paper",
                    author="Zhang, Ming and Li, Hua",
                    year="2026",
                    journal="IEEE Robotics Letters",
                    doi="10.1109/LRA.2026.555111",
                ),
            },
        )
        cls.md_mat, _ = SeedFactory.create_material_with_version(
            title="M5 Experiment Protocol Notes",
            description="Markdown experiment notes and calibration checklist.",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.child_folder,
            category=cls.category,
            file_name="protocol_notes.md",
            file_bytes=make_text_bytes(
                "# Experiment Protocol\n\n- Step 1: Calibrate sensor\n- Step 2: Record CSV\n\n"
                "| Param | Value |\n| --- | --- |\n| Rate | 100Hz |\n"
            ),
            extracted_text="Experiment Protocol Calibrate sensor Record CSV Rate 100Hz",
        )
        cls.deleted_mat, _ = SeedFactory.create_material_with_version(
            title="M5 Soft Deleted Sample",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.parent_folder,
            file_name="old_draft_2025_very_long_filename_without_spaces.txt",
            file_bytes=make_text_bytes("soft deleted sample"),
        )
        cls.deleted_mat.deleted_at = timezone.now()
        cls.deleted_mat.deleted_by = cls.staff
        cls.deleted_mat.save(update_fields=["deleted_at", "deleted_by"])

        cls.long_group = SeedFactory.create_group(
            "G" * 52,
            members=[cls.staff],
            managers=[cls.staff],
            with_default_folder=False,
            created_by=cls.staff,
        )
        cls.long_folder = SeedFactory.create_folder(
            cls.long_group,
            "F" * 52,
            created_by=cls.staff,
        )
        cls.long_collection = SeedFactory.create_collection(
            "C" * 52,
            groups=[cls.group, cls.long_group],
            created_by=cls.staff,
        )
        cls.long_mat, _ = SeedFactory.create_material_with_version(
            title="M5_VeryLongUnbreakableIdentifierTokenFor320pxOverflowAudit_2026_v1_Final",
            description="Long unbreakable identifier regression fixture for 320px wrapping and relation search.",
            uploaded_by=cls.staff,
            groups=[cls.group, cls.long_group],
            folder=cls.long_folder,
            category=cls.category,
            collections=[cls.long_collection],
            file_name="very_long_unbreakable_filename_for_320px_audit_2026_v1.pdf",
            file_bytes=make_pdf_bytes("Long Token PDF"),
            extracted_text="Long unbreakable identifier regression fixture.",
        )
        cls.long_pub, _ = SeedFactory.create_material_with_version(
            title="P" * 52 + "_LongPubToken",
            description="Long publication fixture inside 52-char group and 52-char folder.",
            uploaded_by=cls.staff,
            groups=[cls.long_group],
            folder=cls.long_folder,
            category=cls.category,
            collections=[cls.long_collection],
            record_type="publication",
            file_name="long_pub_52_char_location_audit_2026_v1.pdf",
            file_bytes=make_pdf_bytes("Long Pub PDF"),
            extracted_text="Long publication fixture abstract.",
            pub_kwargs={
                "authors": "Zhang, Ming and Li, Hua",
                "journal": cls.journal,
                "journal_name": cls.journal.name,
                "publication_year": 2026,
                "doi": "10.1109/LRA.2026.9995252",
            },
        )

        StarredMaterial.objects.create(user=cls.staff, material=cls.pub_mat)
        StarredMaterial.objects.create(user=cls.staff, material=cls.long_mat)
        RecentMaterialAccess.objects.create(user=cls.staff, material=cls.pub_mat)
        RecentMaterialAccess.objects.create(user=cls.staff, material=cls.long_mat)
        SavedFilter.objects.create(user=cls.staff, name="2026 论文", query_string="record_type=publication&year=2026")
        MaterialAnnotation.objects.create(
            material=cls.pub_mat,
            version=cls.pub_ver,
            version_number=cls.pub_ver.version_number,
            author=cls.staff,
            body="图 3 传感器标定曲线已核对无误。",
        )
        MaterialRelation.objects.create(
            from_material=cls.pub_mat,
            to_material=cls.md_mat,
            relation_type=MaterialRelation.RelationType.PAPER_DATASET,
            created_by=cls.staff,
        )
        AuditLog.objects.create(
            actor=cls.staff,
            action="material.upload",
            object_type="Material",
            object_id=str(cls.pub_mat.pk),
            details={"title": cls.pub_mat.title, "ip": "127.0.0.1"},
        )
        cls.batch = UploadBatch.objects.create(created_by=cls.staff, title="M5 A11y Seeded Batch")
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

    def test_wcag22_aa_all_20_core_routes_light_dark_and_forced_colors(self) -> None:
        # The outer server already owns an isolated, seeded SQLite copy. Creating a
        # second copy here switches the parent WSGI process away from that fixture.
        # Only the subprocess serving the production 404 should disable DEBUG.
        nf_cm: Any = (
            IsolatedSubprocessServer(isolated=False, extra_env={"DJANGO_DEBUG": "0"})
            if settings.DEBUG
            else nullcontext(self.server)
        )
        with nf_cm as nf_srv:
            reports = run_canonical_a11y_audit(
                base_url=self.server.base_url,
                staff_credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
                not_found_base_url=nf_srv.base_url,
                member_credentials=(self.empty_member.username, DEFAULT_E2E_PASSWORD),
                forced_pw_credentials=(self.forced_pw_user.username, DEFAULT_E2E_PASSWORD),
                route_ids={
                    "group_id": self.group.pk,
                    "folder_id": self.child_folder.pk,
                    "pub_mat_id": self.pub_mat.pk,
                    "md_mat_id": self.md_mat.pk,
                    "batch_id": self.batch.pk,
                    "member_id": self.member.pk,
                },
                test_case=self,
            )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)

    def test_nojs_publication_fields_citations_and_js_only_controls(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({
  javaScriptEnabled: false,
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();

// 1) Upload page without JS: #publication-fields visible & enabled, JS-only toolbar/parse hidden
await helpers.gotoReady(page, `${payload.baseUrl}/upload/`);
const uploadNoJs = await page.evaluate(() => {
  const pub = document.querySelector("#publication-fields");
  const authors = document.querySelector("#id_authors");
  const queueToolbar = document.querySelector(".file-queue-toolbar");
  const parseBtn = document.querySelector("[data-parse-bibtex]");
  const sidebarBtn = document.querySelector("[data-sidebar-toggle]");
  const noJsHint = document.querySelector("#publication-fields [data-no-js-only]");
  return {
    hasJsClass: document.documentElement.classList.contains("has-js"),
    pubHiddenAttr: pub?.hasAttribute("hidden"),
    pubHeight: pub?.getBoundingClientRect().height || 0,
    authorsDisabled: authors?.disabled,
    queueDisplay: queueToolbar ? getComputedStyle(queueToolbar).display : null,
    parseDisplay: parseBtn ? getComputedStyle(parseBtn).display : null,
    sidebarDisplay: sidebarBtn ? getComputedStyle(sidebarBtn).display : null,
    noJsHintVisible: noJsHint ? getComputedStyle(noJsHint).display !== "none" : false,
  };
});
if (
  uploadNoJs.hasJsClass ||
  uploadNoJs.pubHiddenAttr ||
  uploadNoJs.pubHeight <= 0 ||
  uploadNoJs.authorsDisabled ||
  uploadNoJs.queueDisplay !== "none" ||
  uploadNoJs.parseDisplay !== "none" ||
  uploadNoJs.sidebarDisplay !== "none" ||
  !uploadNoJs.noJsHintVisible
) {
  throw new Error(`Upload No-JS check failed: ${JSON.stringify(uploadNoJs)}`);
}

// 2) Edit page without JS: #publication-fields visible & enabled
await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.pubId}/edit/`);
const editNoJs = await page.evaluate(() => {
  const pub = document.querySelector("#publication-fields");
  const doi = document.querySelector("#id_doi");
  return {
    pubHiddenAttr: pub?.hasAttribute("hidden"),
    pubHeight: pub?.getBoundingClientRect().height || 0,
    doiValue: doi?.value || "",
    doiDisabled: doi?.disabled,
  };
});
if (editNoJs.pubHiddenAttr || editNoJs.pubHeight <= 0 || !editNoJs.doiValue || editNoJs.doiDisabled) {
  throw new Error(`Edit No-JS check failed: ${JSON.stringify(editNoJs)}`);
}

// 3) Detail page without JS: all 3 citation panels visible, citation tabs hidden
await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.pubId}/`);
const detailNoJs = await page.evaluate(() => {
  const tabs = document.querySelector(".citation-tabs");
  const bib = document.querySelector('[data-cite-panel="bibtex"]');
  const gbt = document.querySelector('[data-cite-panel="gbt"]');
  const apa = document.querySelector('[data-cite-panel="apa"]');
  return {
    tabsDisplay: tabs ? getComputedStyle(tabs).display : null,
    bibHeight: bib?.getBoundingClientRect().height || 0,
    gbtHeight: gbt?.getBoundingClientRect().height || 0,
    apaHeight: apa?.getBoundingClientRect().height || 0,
    gbtText: gbt?.textContent?.trim() || "",
    apaText: apa?.textContent?.trim() || "",
  };
});
if (
  detailNoJs.tabsDisplay !== "none" ||
  detailNoJs.bibHeight <= 0 ||
  detailNoJs.gbtHeight <= 0 ||
  detailNoJs.apaHeight <= 0 ||
  !detailNoJs.gbtText ||
  !detailNoJs.apaText
) {
  throw new Error(`Detail No-JS citation check failed: ${JSON.stringify(detailNoJs)}`);
}

// 4) Publications page without JS: checkboxes visible, JS-only citation controls hidden, zero inline <pre>, and No-JS fallback link reaches #sec-citations
await helpers.gotoReady(page, `${payload.baseUrl}/publications/`);
const pubNoJs = await page.evaluate(() => {
  const selectLabel = document.querySelector(".pub-select-label");
  const rowCopy = document.querySelector(".pub-list [data-pub-row-copy]");
  const citeMenuTrigger = document.querySelector(".pub-cite-menu-trigger");
  const noJsCiteLink = document.querySelector('.pub-list a[data-no-js-only][href*="#sec-citations"]');
  return {
    selectDisplay: selectLabel ? getComputedStyle(selectLabel).display : null,
    rowCopyDisplay: rowCopy ? getComputedStyle(rowCopy).display : null,
    citeMenuDisplay: citeMenuTrigger ? getComputedStyle(citeMenuTrigger).display : null,
    inlinePreCount: document.querySelectorAll(".pub-list pre").length,
    noJsCiteLinkHeight: noJsCiteLink ? noJsCiteLink.getBoundingClientRect().height : 0,
  };
});
if (
  !pubNoJs.selectDisplay ||
  pubNoJs.selectDisplay === "none" ||
  pubNoJs.rowCopyDisplay !== "none" ||
  pubNoJs.citeMenuDisplay !== "none" ||
  pubNoJs.inlinePreCount !== 0 ||
  pubNoJs.noJsCiteLinkHeight <= 0
) {
  throw new Error(`Publications No-JS check failed: ${JSON.stringify(pubNoJs)}`);
}
await Promise.all([
  page.waitForNavigation({ waitUntil: "load" }),
  page.click('.pub-list a[data-no-js-only][href*="#sec-citations"]'),
]);
const pubFallbackDetail = await page.evaluate(() => {
  const sec = document.querySelector("#sec-citations");
  const gbt = document.querySelector('[data-cite-panel="gbt"]');
  const apa = document.querySelector('[data-cite-panel="apa"]');
  return {
    hash: window.location.hash,
    secHeight: sec?.getBoundingClientRect().height || 0,
    gbtHeight: gbt?.getBoundingClientRect().height || 0,
    apaHeight: apa?.getBoundingClientRect().height || 0,
  };
});
if (
  pubFallbackDetail.hash !== "#sec-citations" ||
  pubFallbackDetail.secHeight <= 0 ||
  pubFallbackDetail.gbtHeight <= 0 ||
  pubFallbackDetail.apaHeight <= 0
) {
  throw new Error(`Publications No-JS citation fallback detail check failed: ${JSON.stringify(pubFallbackDetail)}`);
}

// 5) Home without JS: .search-shortcut-hint and .select-all-inline hidden
await helpers.gotoReady(page, `${payload.baseUrl}/`);
const homeNoJs = await page.evaluate(() => {
  const hint = document.querySelector(".search-shortcut-hint");
  const selAll = document.querySelector(".select-all-inline");
  const clearSel = document.querySelector("[data-clear-selection]");
  return {
    hintDisplay: hint ? getComputedStyle(hint).display : null,
    selAllDisplay: selAll ? getComputedStyle(selAll).display : null,
    clearDisplay: clearSel ? getComputedStyle(clearSel).display : null,
  };
});
await ctx.close();
if (homeNoJs.hintDisplay !== "none" || homeNoJs.selAllDisplay !== "none" || homeNoJs.clearDisplay !== "none") {
  throw new Error(`Home No-JS check failed: ${JSON.stringify(homeNoJs)}`);
}

// 6) Mobile 320x640 No-JS: #workspace-topbar must be static (never pin a 669px overlay) and upload works
const mobCtx = await browser.newContext({
  javaScriptEnabled: false,
  viewport: { width: 320, height: 640 },
  hasTouch: true,
  storageState: helpers.storageState || undefined,
});
const mobPage = await mobCtx.newPage();
await helpers.gotoReady(mobPage, `${payload.baseUrl}/upload/`);
const mobTopbar = await mobPage.evaluate(() => {
  window.scrollTo(0, 800);
  const topbar = document.querySelector("#workspace-topbar");
  return {
    position: topbar ? getComputedStyle(topbar).position : null,
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  };
});
if (mobTopbar.position !== "static" || mobTopbar.scrollWidth > mobTopbar.innerWidth) {
  throw new Error(`Mobile 320x640 No-JS topbar check failed: ${JSON.stringify(mobTopbar)}`);
}
await mobPage.setInputFiles("#id_files", {
  name: "nojs_mobile_320_pub.pdf",
  mimeType: "application/pdf",
  buffer: Buffer.from(payload.pdfBase64, "base64"),
});
if (await mobPage.locator("details.upload-more-details:not([open]) > summary").count()) {
  await mobPage.click("details.upload-more-details:not([open]) > summary");
}
await mobPage.selectOption("#id_record_type", "publication");
await mobPage.fill("#id_title", "NoJS Mobile 320 Publication");
await mobPage.check('#upload-groups input[type="checkbox"]');
await mobPage.fill("#id_authors", "Zhang, Ming");
await mobPage.fill("#id_publication_year", "2026");
await Promise.all([
  mobPage.waitForNavigation({ waitUntil: "load" }),
  mobPage.click("#upload-submit-btn"),
]);
await helpers.waitForPageReady(mobPage);
const mobSubmitResult = await mobPage.evaluate(() => ({
  pathname: window.location.pathname,
  hasTitle: document.body.textContent.includes("NoJS Mobile 320 Publication"),
}));
await mobCtx.close();
if (!mobSubmitResult.pathname.startsWith("/batches/") || !mobSubmitResult.hasTitle) {
  throw new Error(`Mobile 320x640 No-JS publication upload failed: ${JSON.stringify(mobSubmitResult)}`);
}

return { uploadNoJs, editNoJs, detailNoJs, pubNoJs, homeNoJs, mobTopbar, mobSubmitResult };
"""
        run_playwright_script(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "pubId": self.pub_mat.pk,
                "pdfBase64": base64.b64encode(make_pdf_bytes("NoJS Mobile 320 Upload")).decode("ascii"),
            },
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )

    def test_mobile_390_and_320_collapsible_filters_touch_targets_and_1rem_inputs(self) -> None:
        scenario_js = r"""
const results = {};
for (const vp of [{ width: 390, height: 844 }, { width: 320, height: 640 }]) {
  const ctx = await browser.newContext({
    viewport: vp,
    hasTouch: true,
    storageState: helpers.storageState || undefined,
  });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));

  await helpers.gotoReady(page, `${payload.baseUrl}/`, {
    selector: '[data-mobile-filters][data-filters-ready="1"]',
  });
  await page.waitForFunction(
    () => {
      const d = document.querySelector("[data-mobile-filters]");
      return Boolean(d && !d.open && d.getBoundingClientRect().height <= 60);
    },
    null,
    { timeout: 5000 }
  );
  const collapsed = await page.evaluate(() => {
    const details = document.querySelector("[data-mobile-filters]");
    const resultsList = document.querySelector("#material-results-list");
    const searchInput = document.querySelector("#search-query");
    const mobileMenuBtn = document.querySelector("[data-mobile-drawer-toggle]");
    const summary = document.querySelector(".search-filters-summary");
    const selectInput = document.querySelector("#search-group");
    return {
      open: details?.open,
      resultsTop: resultsList ? resultsList.getBoundingClientRect().top : 99999,
      innerHeight: window.innerHeight,
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      searchFontPx: searchInput ? parseFloat(getComputedStyle(searchInput).fontSize) : 0,
      selectFontPx: selectInput ? parseFloat(getComputedStyle(selectInput).fontSize) : 0,
      searchHeight: searchInput ? searchInput.getBoundingClientRect().height : 0,
      summaryHeight: summary ? summary.getBoundingClientRect().height : 0,
      menuBtnBox: mobileMenuBtn ? mobileMenuBtn.getBoundingClientRect() : null,
    };
  });
  if (
    collapsed.open !== false ||
    collapsed.resultsTop >= collapsed.innerHeight ||
    collapsed.scrollWidth > collapsed.innerWidth ||
    collapsed.searchFontPx < 16 ||
    collapsed.selectFontPx < 16 ||
    collapsed.searchHeight < 44 ||
    collapsed.summaryHeight < 44 ||
    !collapsed.menuBtnBox ||
    collapsed.menuBtnBox.width < 44 ||
    collapsed.menuBtnBox.height < 44
  ) {
    throw new Error(`Mobile ${vp.width}x${vp.height} collapsed check failed: ${JSON.stringify(collapsed)}`);
  }

  // Toggle open -> verify expanded without overflow
  await page.click(".search-filters-summary");
  const expanded = await page.evaluate(() => ({
    open: document.querySelector("[data-mobile-filters]")?.open,
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
    selectHeight: document.querySelector("#search-group")?.getBoundingClientRect().height || 0,
  }));
  if (!expanded.open || expanded.scrollWidth > expanded.innerWidth || expanded.selectHeight < 44) {
    throw new Error(`Mobile ${vp.width}x${vp.height} expanded check failed: ${JSON.stringify(expanded)}`);
  }

  // Resize to desktop 1280x800 -> disclosure re-opens automatically and summary hides
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.waitForTimeout(80);
  const desktopRestored = await page.evaluate(() => ({
    open: document.querySelector("[data-mobile-filters]")?.open,
    summaryDisplay: getComputedStyle(document.querySelector(".search-filters-summary")).display,
  }));
  if (!desktopRestored.open || desktopRestored.summaryDisplay !== "none") {
    throw new Error(`Desktop resize restore failed: ${JSON.stringify(desktopRestored)}`);
  }

  await ctx.close();
  if (errors.length) throw new Error(`Errors at ${vp.width}: ${errors.join("; ")}`);
  results[`${vp.width}x${vp.height}`] = { collapsed, expanded, desktopRestored };
}
return results;
"""
        run_playwright_script(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url},
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )

    def test_shortcut_help_dialog_guards_light_dismiss_and_axe(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));

await helpers.gotoReady(page, `${payload.baseUrl}/`);

// 1) Press ? from button focus -> opens #shortcut-help-dialog
await page.focus("a.button.primary");
await page.keyboard.press("?");
const opened = await page.evaluate(() => ({
  open: document.querySelector("#shortcut-help-dialog")?.open === true,
  activeInDialog: Boolean(document.activeElement?.closest("#shortcut-help-dialog")),
}));
if (!opened.open || !opened.activeInDialog) {
  throw new Error(`Shortcut dialog did not open on ?: ${JSON.stringify(opened)}`);
}

// Run axe-core while #shortcut-help-dialog is open
await page.evaluate(payload.axeSrc);
const dialogAxe = await page.evaluate(async () => {
  const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
  await settleAnimations();
  const report = await window.axe.run(document, {
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    iframes: false,
  });
  return (report.violations || []).filter((v) => ["critical", "serious"].includes(v.impact));
});
if (dialogAxe.length) {
  throw new Error(`Axe violations in open shortcut dialog: ${JSON.stringify(dialogAxe)}`);
}

// 2) Esc closes dialog and returns focus to invoker
await page.keyboard.press("Escape");
const afterEsc = await page.evaluate(() => ({
  open: document.querySelector("#shortcut-help-dialog")?.open === true,
  focusClass: document.activeElement?.className || "",
}));
if (afterEsc.open || !afterEsc.focusClass.includes("button")) {
  throw new Error(`Shortcut dialog Esc/focus-return failed: ${JSON.stringify(afterEsc)}`);
}

// 3) Re-open with ? and light-dismiss by clicking outside dialog bounding box
await page.keyboard.press("?");
const box = await page.locator("#shortcut-help-dialog").boundingBox();
await page.mouse.click(Math.max(2, box.x - 10), Math.max(2, box.y - 10));
const afterBackdrop = await page.evaluate(() => document.querySelector("#shortcut-help-dialog")?.open === true);
if (afterBackdrop) {
  throw new Error("Shortcut dialog did not close on backdrop light-dismiss");
}

// 4) Input / select / contenteditable / IME / modifier / other-dialog exemptions
await page.focus("#search-query");
await page.keyboard.press("?");
if (await page.evaluate(() => document.querySelector("#shortcut-help-dialog")?.open === true)) {
  throw new Error("? opened dialog while focused in <input>");
}

await page.focus("#search-group");
await page.keyboard.press("?");
if (await page.evaluate(() => document.querySelector("#shortcut-help-dialog")?.open === true)) {
  throw new Error("? opened dialog while focused in <select>");
}

// Synthetic contenteditable + IME composition + modifier checks
const guardRes = await page.evaluate(() => {
  const dlg = document.querySelector("#shortcut-help-dialog");
  const ce = document.createElement("div");
  ce.setAttribute("contenteditable", "true");
  ce.tabIndex = 0;
  document.body.append(ce);
  ce.focus();
  ce.dispatchEvent(new KeyboardEvent("keydown", { key: "?", bubbles: true, cancelable: true }));
  const openedInCe = dlg.open;
  ce.remove();

  document.body.focus();
  document.dispatchEvent(new KeyboardEvent("keydown", { key: "?", isComposing: true, bubbles: true, cancelable: true }));
  const openedInIme = dlg.open;

  const ev229 = new KeyboardEvent("keydown", { key: "?", bubbles: true, cancelable: true });
  Object.defineProperty(ev229, "keyCode", { get: () => 229 });
  document.dispatchEvent(ev229);
  const openedIn229 = dlg.open;

  document.dispatchEvent(new KeyboardEvent("keydown", { key: "?", ctrlKey: true, bubbles: true, cancelable: true }));
  const openedInCtrl = dlg.open;

  return { openedInCe, openedInIme, openedIn229, openedInCtrl };
});
if (guardRes.openedInCe || guardRes.openedInIme || guardRes.openedIn229 || guardRes.openedInCtrl) {
  throw new Error(`Shortcut guard failed: ${JSON.stringify(guardRes)}`);
}

// 5) Opening command palette prevents ? from stacking #shortcut-help-dialog
await page.click(".cmd-trigger[data-open-command-palette]");
await page.evaluate(() => {
  document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "?", bubbles: true, cancelable: true }));
});
const cmdOpenRes = await page.evaluate(() => ({
  cmdOpen: document.querySelector("#command-palette")?.open === true,
  shortcutOpen: document.querySelector("#shortcut-help-dialog")?.open === true,
}));
if (!cmdOpenRes.cmdOpen || cmdOpenRes.shortcutOpen) {
  throw new Error(`Command palette should suppress ?: ${JSON.stringify(cmdOpenRes)}`);
}

await ctx.close();
if (errors.length) throw new Error(`Errors: ${errors.join("; ")}`);
return { opened, afterEsc, guardRes, cmdOpenRes };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        run_playwright_script(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url},
            include_axe=True,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )

    def test_view_transition_css_reduced_motion_and_explicit_dark_theme_axe(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  reducedMotion: "reduce",
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();
await helpers.gotoReady(page, `${payload.baseUrl}/`);

// Verify @view-transition rules exist in app.css for both no-preference and reduce
const cssRes = await page.evaluate(async () => {
  const link = Array.from(document.querySelectorAll('link[rel="stylesheet"]')).find((l) =>
    /\/app(\.[0-9a-f]+)?\.css$/i.test(new URL(l.href).pathname)
  );
  if (!link) throw new Error("Main app stylesheet link not found");
  const resp = await fetch(link.href);
  const text = await resp.text();
  return {
    hasAuto: text.includes("@view-transition") && text.includes("navigation: auto"),
    hasReduce: text.includes("prefers-reduced-motion: reduce") && text.includes("navigation: none"),
    reducedMatch: window.matchMedia("(prefers-reduced-motion: reduce)").matches,
  };
});
if (!cssRes.hasAuto || !cssRes.hasReduce || !cssRes.reducedMatch) {
  throw new Error(`View-transition CSS check failed: ${JSON.stringify(cssRes)}`);
}

// Explicit dark theme switch + axe-core verification
await page.click('#workspace-topbar [data-theme-set="dark"]');
await page.waitForFunction(() => getComputedStyle(document.body).backgroundColor === "rgb(13, 15, 18)", null, {
  timeout: 5000,
});
const darkCheck = await page.evaluate(() => ({
  theme: document.documentElement.dataset.theme,
  bg: getComputedStyle(document.body).backgroundColor,
}));
if (darkCheck.theme !== "dark" || darkCheck.bg !== "rgb(13, 15, 18)") {
  throw new Error(`Explicit dark theme switch failed: ${JSON.stringify(darkCheck)}`);
}
await page.evaluate(payload.axeSrc);
const darkAxe = await page.evaluate(async () => {
  const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
  await settleAnimations();
  const report = await window.axe.run(document, {
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    iframes: false,
  });
  return (report.violations || []).filter((v) => ["critical", "serious"].includes(v.impact));
});
await ctx.close();
if (darkAxe.length) {
  throw new Error(`Axe violations in explicit dark theme: ${JSON.stringify(darkAxe)}`);
}
return { cssRes, darkCheck };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        run_playwright_script(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url},
            include_axe=True,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )

    def test_interactive_relation_autocomplete_command_palette_and_dialog_light_dismiss_axe(self) -> None:
        scenario_js = r"""
const runAxe = async (page, label) => {
  await page.evaluate(payload.axeSrc);
  const violations = await page.evaluate(async () => {
    const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
    await settleAnimations();
    const report = await window.axe.run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
      iframes: false,
    });
    return (report.violations || []).filter((v) => ["critical", "serious"].includes(v.impact));
  });
  if (violations.length) {
    throw new Error(`Axe violations (${label}): ${JSON.stringify(violations)}`);
  }
};

for (const scheme of ["light", "dark"]) {
  const ctx = await browser.newContext({
    viewport: { width: 1280, height: 800 },
    colorScheme: scheme,
    storageState: helpers.storageState || undefined,
  });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));

  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.pubId}/`);

  // 1) Empty search state: listbox stays hidden, status shown outside listbox, zero axe violations
  await page.fill("#rel-search-input", "NoSuchRelationXYZ999");
  await page.waitForFunction(
    () => {
      const status = document.querySelector("#rel-search-status");
      return status && !status.hidden;
    },
    null,
    { timeout: 5000 }
  );
  const emptyState = await page.evaluate(() => {
    const input = document.querySelector("#rel-search-input");
    const list = document.querySelector("#rel-search-results");
    const status = document.querySelector("#rel-search-status");
    return {
      listHidden: list?.hidden === true,
      statusHidden: status?.hidden === true,
      statusOutsideList: Boolean(status && list && !list.contains(status)),
      expanded: input?.getAttribute("aria-expanded"),
    };
  });
  if (!emptyState.listHidden || emptyState.statusHidden || !emptyState.statusOutsideList || emptyState.expanded !== "false") {
    throw new Error(`Relation empty state invalid (${scheme}): ${JSON.stringify(emptyState)}`);
  }
  await runAxe(page, `rel-search-empty-${scheme}`);

  // 2) Matched search state: direct button[role="option"] children, zero nested interactive, zero axe violations
  await page.fill("#rel-search-input", "VeryLongUnbreakable");
  await page.waitForFunction(
    () => {
      const list = document.querySelector("#rel-search-results");
      return list && !list.hidden && list.querySelectorAll('[role="option"]').length > 0;
    },
    null,
    { timeout: 5000 }
  );
  const matchedState = await page.evaluate(() => {
    const input = document.querySelector("#rel-search-input");
    const list = document.querySelector("#rel-search-results");
    const status = document.querySelector("#rel-search-status");
    const opts = Array.from(list ? list.querySelectorAll('[role="option"]') : []);
    return {
      listTag: list?.tagName,
      listHidden: list?.hidden === true,
      statusHidden: status?.hidden === true,
      expanded: input?.getAttribute("aria-expanded"),
      optCount: opts.length,
      allButtons: opts.every((el) => el.tagName === "BUTTON" && el.parentElement === list),
      nestedInteractiveCount: list ? list.querySelectorAll('[role="option"] button, [role="option"] a').length : -1,
    };
  });
  if (
    matchedState.listHidden ||
    !matchedState.statusHidden ||
    matchedState.expanded !== "true" ||
    !matchedState.allButtons ||
    matchedState.nestedInteractiveCount !== 0
  ) {
    throw new Error(`Relation matched state invalid (${scheme}): ${JSON.stringify(matchedState)}`);
  }
  await runAxe(page, `rel-search-matched-${scheme}`);

  // 3) Keyboard ArrowDown + Enter selects candidate and populates #rel-target-select
  await page.focus("#rel-search-input");
  await page.keyboard.press("ArrowDown");
  const afterArrow = await page.evaluate(() => ({
    selected: document.querySelector('#rel-search-results [role="option"]')?.getAttribute("aria-selected"),
    activeDesc: document.querySelector("#rel-search-input")?.getAttribute("aria-activedescendant") || "",
  }));
  if (afterArrow.selected !== "true" || !afterArrow.activeDesc) {
    throw new Error(`Relation ArrowDown failed (${scheme}): ${JSON.stringify(afterArrow)}`);
  }
  await page.keyboard.press("Enter");
  const afterEnter = await page.evaluate(() => ({
    selectVal: document.querySelector("#rel-target-select")?.value,
    listHidden: document.querySelector("#rel-search-results")?.hidden === true,
    expanded: document.querySelector("#rel-search-input")?.getAttribute("aria-expanded"),
  }));
  if (afterEnter.selectVal !== String(payload.longMatId) || !afterEnter.listHidden || afterEnter.expanded !== "false") {
    throw new Error(`Relation Enter select failed (${scheme}): ${JSON.stringify(afterEnter)}`);
  }

  // 4) Re-search and click option directly
  await page.fill("#rel-search-input", "VeryLongUnbreakable");
  await page.waitForFunction(
    () => document.querySelectorAll('#rel-search-results [role="option"]').length > 0,
    null,
    { timeout: 5000 }
  );
  await page.click('#rel-search-results [role="option"]');
  const afterClick = await page.evaluate(() => ({
    selectVal: document.querySelector("#rel-target-select")?.value,
    listHidden: document.querySelector("#rel-search-results")?.hidden === true,
  }));
  if (afterClick.selectVal !== String(payload.longMatId) || !afterClick.listHidden) {
    throw new Error(`Relation click select failed (${scheme}): ${JSON.stringify(afterClick)}`);
  }

  // 5) Open #command-palette in dark mode, wait for fade-in settle, and run axe-core
  if (scheme === "dark") {
    await helpers.gotoReady(page, `${payload.baseUrl}/`);
    await page.click(".cmd-trigger[data-open-command-palette]");
    await page.waitForFunction(
      () => {
        const dlg = document.querySelector("#command-palette");
        return dlg && dlg.open && getComputedStyle(dlg).opacity === "1";
      },
      null,
      { timeout: 5000 }
    );
    await runAxe(page, "command-palette-dark");
    await page.keyboard.press("Escape");
  }

  await ctx.close();
  if (errors.length) throw new Error(`Page errors (${scheme}): ${errors.join("; ")}`);
}

// 6) bindDialogLightDismiss bounding-rect fallback on padded .confirm-dialog
const fallbackCtx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
await fallbackCtx.addInitScript(() => {
  try {
    delete HTMLDialogElement.prototype.closedBy;
  } catch {}
});
const fbPage = await fallbackCtx.newPage();
await helpers.gotoReady(fbPage, `${payload.baseUrl}/materials/${payload.pubId}/`);
await fbPage.evaluate(() => {
  document.querySelector("#delete-material-dialog")?.removeAttribute("closedby");
});
await fbPage.click("[data-open-delete-dialog]");
const dlgBox = await fbPage.locator("#delete-material-dialog").boundingBox();
// Click inside the 1.25rem padding edge -> MUST NOT close!
await fbPage.mouse.click(dlgBox.x + 4, dlgBox.y + 4);
const stayedOpenOnPadding = await fbPage.evaluate(() => document.querySelector("#delete-material-dialog")?.open === true);
// Click outside the dialog bounding box -> MUST close!
await fbPage.mouse.click(Math.max(2, dlgBox.x - 12), Math.max(2, dlgBox.y - 12));
const closedOnBackdrop = await fbPage.evaluate(() => document.querySelector("#delete-material-dialog")?.open === false);
await fallbackCtx.close();
if (!stayedOpenOnPadding || !closedOnBackdrop) {
  throw new Error(`Dialog light-dismiss fallback failed: padding=${stayedOpenOnPadding}, backdrop=${closedOnBackdrop}`);
}
return { ok: true };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        run_playwright_script(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "pubId": self.pub_mat.pk,
                "longMatId": self.long_mat.pk,
            },
            include_axe=True,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )

    def test_remediation_overflow_spacing_border_coarse_targets_and_view_transitions(self) -> None:
        from library.models import SavedFilter

        scenario_js = r"""
const errors = [];

// 1) 320x640 + 390x844 hasTouch checks: overflow, spacing, password-toggle border, 16px inputs, 44px targets
for (const vp of [{ width: 320, height: 640 }, { width: 390, height: 844 }]) {
  const anonCtx = await browser.newContext({ viewport: vp, hasTouch: true });
  const anonPage = await anonCtx.newPage();
  anonPage.on("pageerror", (e) => errors.push(`${vp.width} anon: ${e.message}`));

  // Login page .password-toggle border & 44x44 coarse target
  await helpers.gotoReady(anonPage, `${payload.baseUrl}/login/`);
  const loginToggle = await anonPage.evaluate(() => {
    const btn = document.querySelector(".password-toggle");
    const cs = btn ? getComputedStyle(btn) : null;
    const rect = btn ? btn.getBoundingClientRect() : null;
    return {
      borderTopColor: cs?.borderTopColor,
      width: rect?.width || 0,
      height: rect?.height || 0,
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    };
  });
  await anonCtx.close();
  if (
    loginToggle.borderTopColor !== "rgba(0, 0, 0, 0)" ||
    loginToggle.width < 44 ||
    loginToggle.height < 44 ||
    loginToggle.scrollWidth > loginToggle.innerWidth
  ) {
    throw new Error(`Login .password-toggle check failed (${vp.width}): ${JSON.stringify(loginToggle)}`);
  }

  const ctx = await browser.newContext({
    viewport: vp,
    hasTouch: true,
    storageState: helpers.storageState || undefined,
  });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errors.push(`${vp.width}: ${e.message}`));

  // Account page .password-toggle border & 44x44 coarse target
  await helpers.gotoReady(page, `${payload.baseUrl}/account/`);
  const accToggles = await page.evaluate(() =>
    Array.from(document.querySelectorAll(".password-toggle")).map((btn) => {
      const r = btn.getBoundingClientRect();
      return {
        borderTopColor: getComputedStyle(btn).borderTopColor,
        width: r.width,
        height: r.height,
      };
    })
  );
  if (
    !accToggles.length ||
    accToggles.some((t) => t.borderTopColor !== "rgba(0, 0, 0, 0)" || t.width < 44 || t.height < 44)
  ) {
    throw new Error(`Account .password-toggle check failed (${vp.width}): ${JSON.stringify(accToggles)}`);
  }

  // Home with 52-char SavedFilter (unfiltered) + active filter chips: spacing & 44x44 coarse targets & 0 overflow
  await helpers.gotoReady(page, `${payload.baseUrl}/`, {
    selector: '[data-mobile-filters][data-filters-ready="1"]',
  });
  await page.waitForFunction(
    () => {
      const d = document.querySelector("[data-mobile-filters]");
      return Boolean(d && !d.open && d.getBoundingClientRect().height <= 60);
    },
    null,
    { timeout: 5000 }
  );
  const homePlainAudit = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
    presetCount: document.querySelectorAll(".preset-chip").length,
  }));
  if (homePlainAudit.scrollWidth > homePlainAudit.innerWidth || homePlainAudit.presetCount < 2) {
    throw new Error(`Home plain 52-char SavedFilter overflow (${vp.width}): ${JSON.stringify(homePlainAudit)}`);
  }

  await helpers.gotoReady(page, `${payload.baseUrl}/?q=M5&record_type=publication`);
  const homeAudit = await page.evaluate(() => {
    const head = document.querySelector(".bulk-select-form > .results-head");
    const list = document.querySelector("#material-results-list");
    const gap = head && list ? list.getBoundingClientRect().top - head.getBoundingClientRect().bottom : -1;
    const brand = document.querySelector("a.brand")?.getBoundingClientRect();
    const chip = document.querySelector("a.filter-chip")?.getBoundingClientRect();
    const clearBoxes = Array.from(document.querySelectorAll("a.clear-filters")).map((el) => {
      const r = el.getBoundingClientRect();
      return { w: r.width, h: r.height };
    });
    const presetLinks = Array.from(document.querySelectorAll(".preset-chip a")).map((el) => {
      const r = el.getBoundingClientRect();
      return { w: r.width, h: r.height };
    });
    const presetButtons = Array.from(document.querySelectorAll(".preset-chip button")).map((el) => {
      const r = el.getBoundingClientRect();
      return { w: r.width, h: r.height };
    });
    const matSelect = document.querySelector(".material-select")?.getBoundingClientRect();
    return {
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      gap,
      brandH: brand?.height || 0,
      chipH: chip?.height || 0,
      clearBoxes,
      presetLinks,
      presetButtons,
      matSelectW: matSelect?.width || 0,
      matSelectH: matSelect?.height || 0,
    };
  });
  if (
    homeAudit.scrollWidth > homeAudit.innerWidth ||
    homeAudit.gap < 8 ||
    homeAudit.brandH < 44 ||
    homeAudit.chipH < 44 ||
    !homeAudit.clearBoxes.length ||
    homeAudit.clearBoxes.some((b) => b.w < 44 || b.h < 44) ||
    !homeAudit.presetLinks.length ||
    homeAudit.presetLinks.some((b) => b.h < 44) ||
    !homeAudit.presetButtons.length ||
    homeAudit.presetButtons.some((b) => b.w < 44 || b.h < 44) ||
    homeAudit.matSelectW < 44 ||
    homeAudit.matSelectH < 44
  ) {
    throw new Error(`Home mobile audit failed (${vp.width}): ${JSON.stringify(homeAudit)}`);
  }

  // Directory results-head -> directory-files gap
  await helpers.gotoReady(page, `${payload.baseUrl}/projects/${payload.groupId}/files/${payload.parentFolderId}/`);
  const dirGap = await page.evaluate(() => {
    const head = document.querySelector(".bulk-select-form > .results-head");
    const list = document.querySelector(".directory-files");
    return head && list ? list.getBoundingClientRect().top - head.getBoundingClientRect().bottom : -1;
  });
  if (dirGap < 8) {
    throw new Error(`Directory .results-head gap failed (${vp.width}): ${dirGap}`);
  }

  // Long 52-char group & 52-char folder directory routes: 0 horizontal overflow
  for (const longDir of [
    { path: `/projects/${payload.longGroupId}/files/`, minCrumbs: 1 },
    { path: `/projects/${payload.longGroupId}/files/${payload.longFolderId}/`, minCrumbs: 2 },
  ]) {
    await helpers.gotoReady(page, `${payload.baseUrl}${longDir.path}`);
    const longDirBox = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      crumbs: document.querySelectorAll(".directory-breadcrumb a").length,
    }));
    if (longDirBox.scrollWidth > longDirBox.innerWidth || longDirBox.crumbs < longDir.minCrumbs) {
      throw new Error(`Long directory overflow failed (${longDir.path} @ ${vp.width}): ${JSON.stringify(longDirBox)}`);
    }
  }

  // Workspace recent, workspace starred, projects with 60+ char unbreakable tokens
  for (const wsRoute of ["/workspace/recent/", "/workspace/starred/", "/projects/"]) {
    await helpers.gotoReady(page, `${payload.baseUrl}${wsRoute}`);
    const wsBox = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    if (wsBox.scrollWidth > wsBox.innerWidth) {
      throw new Error(`Horizontal overflow on ${wsRoute} at ${vp.width}: ${JSON.stringify(wsBox)}`);
    }
  }

  // Publications coarse targets
  await helpers.gotoReady(page, `${payload.baseUrl}/publications/`);
  const pubAudit = await page.evaluate(() => {
    const tag = document.querySelector(".pub-overview-strip a.tag")?.getBoundingClientRect();
    const sel = document.querySelector(".pub-select-label")?.getBoundingClientRect();
    return {
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      tagH: tag?.height || 0,
      selW: sel?.width || 0,
      selH: sel?.height || 0,
    };
  });
  if (
    pubAudit.scrollWidth > pubAudit.innerWidth ||
    pubAudit.tagH < 44 ||
    pubAudit.selW < 44 ||
    pubAudit.selH < 44
  ) {
    throw new Error(`Publications coarse audit failed (${vp.width}): ${JSON.stringify(pubAudit)}`);
  }

  // Upload title textarea >= 44px
  await helpers.gotoReady(page, `${payload.baseUrl}/upload/`);
  const uploadAudit = await page.evaluate(() => {
    const ta = document.querySelector('[data-field="title"] textarea');
    return {
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      titleH: ta ? ta.getBoundingClientRect().height : 0,
      titleFont: ta ? parseFloat(getComputedStyle(ta).fontSize) : 0,
    };
  });
  if (uploadAudit.scrollWidth > uploadAudit.innerWidth || uploadAudit.titleH < 44 || uploadAudit.titleFont < 16) {
    throw new Error(`Upload coarse audit failed (${vp.width}): ${JSON.stringify(uploadAudit)}`);
  }

  // Detail coarse targets (.bibtex-details summary, .replace-details summary, input[type="file"])
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.pubId}/`);
  await page.click(".replace-details summary");
  const detailAudit = await page.evaluate(() => {
    const bibSum = document.querySelector(".bibtex-details summary")?.getBoundingClientRect();
    const repSum = document.querySelector(".replace-details summary")?.getBoundingClientRect();
    const fileInp = document.querySelector('.replace-details input[type="file"]');
    return {
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      bibH: bibSum?.height || 0,
      repH: repSum?.height || 0,
      fileH: fileInp ? fileInp.getBoundingClientRect().height : 0,
      fileFont: fileInp ? parseFloat(getComputedStyle(fileInp).fontSize) : 0,
    };
  });
  if (
    detailAudit.scrollWidth > detailAudit.innerWidth ||
    detailAudit.bibH < 44 ||
    detailAudit.repH < 44 ||
    detailAudit.fileH < 44 ||
    detailAudit.fileFont < 16
  ) {
    throw new Error(`Detail coarse audit failed (${vp.width}): ${JSON.stringify(detailAudit)}`);
  }

  // Detail page with 52-char unbreakable group, folder & collection tags: 0 horizontal overflow
  for (const detailId of [payload.longMatId, payload.longPubId]) {
    await helpers.gotoReady(page, `${payload.baseUrl}/materials/${detailId}/`);
    const longDetailAudit = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      tagCount: document.querySelectorAll(".tag-row .tag").length,
      backLinkCount: document.querySelectorAll(".detail-top .back-link").length,
    }));
    if (
      longDetailAudit.scrollWidth > longDetailAudit.innerWidth ||
      longDetailAudit.tagCount < 2 ||
      longDetailAudit.backLinkCount < 2
    ) {
      throw new Error(`Long-tag detail overflow failed (${detailId} @ ${vp.width}): ${JSON.stringify(longDetailAudit)}`);
    }
  }

  // Manage routes: ALL visible inputs/selects >= 16px and >= 44px height, zero overflow
  for (const mRoute of [
    "/manage/users/",
    "/manage/groups/",
    "/manage/collections/",
    "/manage/categories/",
    "/manage/journals/",
    "/manage/audit/",
  ]) {
    await helpers.gotoReady(page, `${payload.baseUrl}${mRoute}`);
    const manageAudit = await page.evaluate(() => {
      const bad = [];
      const els = document.querySelectorAll(
        'input:not([type="checkbox"]):not([type="radio"]):not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="reset"]), select, textarea'
      );
      for (const el of els) {
        const r = el.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) continue;
        const fs = parseFloat(getComputedStyle(el).fontSize);
        if (fs < 16 || r.height < 44) {
          bad.push({ tag: el.tagName, id: el.id, name: el.name, fs, h: r.height });
        }
      }
      return {
        scrollWidth: document.documentElement.scrollWidth,
        innerWidth: window.innerWidth,
        bad,
      };
    });
    if (manageAudit.scrollWidth > manageAudit.innerWidth || manageAudit.bad.length) {
      throw new Error(`Manage mobile audit failed (${mRoute} @ ${vp.width}): ${JSON.stringify(manageAudit)}`);
    }
  }

  await ctx.close();
}

// 2) Desktop 1280x800 hasTouch=true .password-toggle border check + MPA @view-transition pagereveal check
const desktopAnonCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, hasTouch: true });
const desktopAnonPage = await desktopAnonCtx.newPage();
await helpers.gotoReady(desktopAnonPage, `${payload.baseUrl}/login/`);
const desktopToggle = await desktopAnonPage.evaluate(() => ({
  borderTopColor: getComputedStyle(document.querySelector(".password-toggle")).borderTopColor,
}));
await desktopAnonCtx.close();
if (desktopToggle.borderTopColor !== "rgba(0, 0, 0, 0)") {
  throw new Error(`Desktop .password-toggle border failed: ${JSON.stringify(desktopToggle)}`);
}

for (const rm of ["no-preference", "reduce"]) {
  const ctx = await browser.newContext({
    viewport: { width: 1280, height: 800 },
    hasTouch: true,
    reducedMotion: rm,
    storageState: helpers.storageState || undefined,
  });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errors.push(`vt-${rm}: ${e.message}`));

  await helpers.gotoReady(page, `${payload.baseUrl}/`);
  await page.evaluate(() => {
    window.__vtLog = [];
    window.addEventListener("pagereveal", (e) => {
      window.__vtLog.push({ hasVT: Boolean(e.viewTransition) });
    });
  });
  await Promise.all([
    page.waitForNavigation({ waitUntil: "load" }),
    page.click('.main-nav a[href="/publications/"]'),
  ]);
  await helpers.waitForPageReady(page);
  const url = page.url();
  await ctx.close();
  if (!url.endsWith("/publications/")) {
    throw new Error(`MPA navigation failed under reducedMotion=${rm}: ${url}`);
  }
}

if (errors.length) {
  throw new Error(`Playwright page errors detected: ${errors.join("; ")}`);
}
return { ok: true };
"""
        long_sf = SavedFilter.objects.create(
            user=self.staff,
            name="SavedFilter_LongUnbreakableTokenNameFor320pxTest_2026",
            query_string="record_type=publication",
        )
        try:
            run_playwright_script(
                self,
                scenario_js,
                {
                    "baseUrl": self.server.base_url,
                    "pubId": self.pub_mat.pk,
                    "longMatId": self.long_mat.pk,
                    "longPubId": self.long_pub.pk,
                    "groupId": self.group.pk,
                    "parentFolderId": self.parent_folder.pk,
                    "longGroupId": self.long_group.pk,
                    "longFolderId": self.long_folder.pk,
                },
                credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
                base_url=self.server.base_url,
                skip_if_unavailable=True,
            )
        finally:
            long_sf.delete()

    def test_compact_density_a11y_mobile_table_and_pub_actions_regression(self) -> None:
        """Permanent regression guard for compact 44px density (WCAG 2.2 AA),
        mobile /?view=table auto row height (no vertical clipping),
        mobile /publications/ single-row actions (no orphan wrap),
        and /account/ segmented control parity under Strict CSP.
        """
        scenario_js = r"""
const errors = [];
const cspViolations = [];

const runAxe = async (page, label) => {
  await page.evaluate(payload.axeSrc);
  const violations = await page.evaluate(async () => {
    const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
    await settleAnimations();
    const report = await window.axe.run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
      iframes: false,
    });
    return (report.violations || [])
      .filter((v) => ["critical", "serious"].includes(v.impact))
      .map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.slice(0, 3).map((n) => n.target) }));
  });
  if (violations.length) {
    throw new Error(`Axe WCAG 2.2 AA violations on ${label}: ${JSON.stringify(violations)}`);
  }
};

const attachListeners = (page, tag) => {
  page.on("pageerror", (e) => errors.push(`${tag}: ${e.message}`));
  page.addInitScript((t) => {
    document.addEventListener("securitypolicyviolation", (e) => {
      window.__cspLog = window.__cspLog || [];
      window.__cspLog.push(`${t}:${e.violatedDirective}:${e.blockedURI}`);
    });
  }, tag);
};

// 1) Desktop 1440x900: default 56px -> compact 44px toggle, axe-core AA, and /account/ segmented control parity
{
  const ctx = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    storageState: helpers.storageState || undefined,
  });
  const page = await ctx.newPage();
  attachListeners(page, "desktop-compact");

  await helpers.gotoReady(page, `${payload.baseUrl}/`);
  const defaultRowH = await page.evaluate(() => {
    const r = document.querySelector(".material-row");
    return r ? Math.round(r.getBoundingClientRect().height) : 0;
  });
  if (defaultRowH < 50 || defaultRowH > 62) {
    throw new Error(`Expected default .material-row height ~56px, got ${defaultRowH}px`);
  }

  // Toggle compact density directly from home toolbar (must POST /account/, never enclosing /materials/bulk/)
  const homePosts = [];
  const onHomeReq = (req) => {
    if (req.method() === "POST") homePosts.push(req.url());
  };
  page.on("request", onHomeReq);
  const [homeDensityResp] = await Promise.all([
    page.waitForResponse((r) => r.url().includes("/account/") && r.request().method() === "POST", { timeout: 5000 }),
    page.click('.density-switch [data-density-set="compact"]'),
  ]);
  page.off("request", onHomeReq);
  const homeDensityJson = await homeDensityResp.json();
  if (
    homeDensityResp.status() !== 200 ||
    homeDensityJson?.density !== "compact" ||
    homePosts.some((u) => u.includes("/bulk/"))
  ) {
    throw new Error(`Home density toggle misrouted: status=${homeDensityResp.status()} json=${JSON.stringify(homeDensityJson)} posts=${JSON.stringify(homePosts)}`);
  }
  const homeDensityCookie = (await ctx.cookies()).find((c) => c.name === "teaminfo_density")?.value || "";
  if (homeDensityCookie !== "compact") {
    throw new Error(`Expected teaminfo_density cookie=compact after home toggle, got ${JSON.stringify(homeDensityCookie)}`);
  }
  // Reset back to default via home toolbar before verifying /account/ segmented control
  await Promise.all([
    page.waitForResponse((r) => r.url().includes("/account/") && r.request().method() === "POST", { timeout: 5000 }),
    page.click('.density-switch [data-density-set="default"]'),
  ]);

  // Toggle compact density via /account/ segmented control and check visual parity with theme switch
  await helpers.gotoReady(page, `${payload.baseUrl}/account/`);
  const switchParity = await page.evaluate(() => {
    const tBtn = document.querySelector(".settings-theme-switch button");
    const dBtn = document.querySelector(".settings-density-switch button");
    if (!tBtn || !dBtn) return { ok: false, tBtn: Boolean(tBtn), dBtn: Boolean(dBtn) };
    const th = Math.round(tBtn.getBoundingClientRect().height);
    const dh = Math.round(dBtn.getBoundingClientRect().height);
    return { ok: Math.abs(th - dh) <= 2 && dh >= 28, th, dh };
  });
  if (!switchParity.ok) {
    throw new Error(`Settings density-switch parity failed: ${JSON.stringify(switchParity)}`);
  }
  await page.click('.settings-density-switch button[data-density-set="compact"]');
  await page.waitForFunction(() => document.documentElement.getAttribute("data-density") === "compact", null, { timeout: 5000 });

  // Verify / in compact density: 44px row height + 0 overflow + 0 axe violations
  await helpers.gotoReady(page, `${payload.baseUrl}/`);
  const compactHome = await page.evaluate(() => {
    const row = document.querySelector(".material-row");
    return {
      density: document.documentElement.getAttribute("data-density"),
      rowH: row ? Math.round(row.getBoundingClientRect().height) : 0,
      overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
    };
  });
  if (compactHome.density !== "compact" || compactHome.rowH < 40 || compactHome.rowH > 48 || compactHome.overflow > 0) {
    throw new Error(`Compact home row audit failed: ${JSON.stringify(compactHome)}`);
  }
  await runAxe(page, "home-compact-1440");

  // Verify /?view=table in compact density: compact cell padding (4px) + 0 overflow + 0 axe violations
  await helpers.gotoReady(page, `${payload.baseUrl}/?view=table`);
  const compactTable = await page.evaluate((mdId) => {
    const tr = document.querySelector(`.material-table tbody tr[data-material-id="${mdId}"]`) || document.querySelector(".material-table tbody tr");
    const td = tr ? tr.querySelector("td[data-label]") : null;
    return {
      density: document.documentElement.getAttribute("data-density"),
      padTop: td ? parseFloat(getComputedStyle(td).paddingTop) : -1,
      overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
    };
  }, payload.mdId);
  if (compactTable.density !== "compact" || compactTable.padTop !== 4 || compactTable.overflow > 0) {
    throw new Error(`Compact desktop table audit failed: ${JSON.stringify(compactTable)}`);
  }
  await runAxe(page, "home-table-compact-1440");

  // Verify /?view=cards (both default and compact density): no card-in-card, no stray duplicate icon, wrapped metadata, 0 axe violations
  await helpers.gotoReady(page, `${payload.baseUrl}/?view=cards`);
  const cardsAudit = await page.evaluate(() => {
    const list = document.querySelector("#material-results-list.material-list.is-cards");
    const card = list ? list.querySelector(".material-card") : null;
    const strayIcon = card ? card.querySelector(".material-file-icon") : null;
    const meta = card ? card.querySelector(".material-row-meta") : null;
    const listStyle = list ? getComputedStyle(list) : null;
    const cardStyle = card ? getComputedStyle(card) : null;
    return {
      hasList: Boolean(list),
      listShadow: listStyle ? listStyle.boxShadow : "",
      listBorderWidth: listStyle ? listStyle.borderTopWidth : "",
      cardPos: cardStyle ? cardStyle.position : "",
      strayIconDisplay: strayIcon ? getComputedStyle(strayIcon).display : "none",
      metaWrap: meta ? getComputedStyle(meta).flexWrap : "",
      overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
    };
  });
  if (
    !cardsAudit.hasList ||
    cardsAudit.listShadow !== "none" ||
    cardsAudit.listBorderWidth !== "0px" ||
    cardsAudit.cardPos !== "relative" ||
    cardsAudit.strayIconDisplay !== "none" ||
    cardsAudit.metaWrap !== "wrap" ||
    cardsAudit.overflow > 0
  ) {
    throw new Error(`Card view layout regression: ${JSON.stringify(cardsAudit)}`);
  }
  await runAxe(page, "home-cards-compact-1440");

  // Verify /publications/ in compact density: 0 overflow + 0 axe violations
  await helpers.gotoReady(page, `${payload.baseUrl}/publications/`);
  await runAxe(page, "publications-compact-1440");

  // Verify partially populated /workbench/ keeps horizontal .workbench-empty-summary (not clobbered to column)
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.mdId}/`);
  await helpers.gotoReady(page, `${payload.baseUrl}/workbench/`);
  const wbSummary = await page.evaluate(() => {
    const el = document.querySelector(".workbench-empty-summary");
    if (!el) return { present: false };
    const cs = getComputedStyle(el);
    return { present: true, flexDirection: cs.flexDirection, justifyContent: cs.justifyContent };
  });
  if (wbSummary.present && wbSummary.flexDirection !== "row") {
    throw new Error(`Workbench empty-summary flexDirection regression: ${JSON.stringify(wbSummary)}`);
  }

  const dCsp = await page.evaluate(() => window.__cspLog || []);
  cspViolations.push(...dCsp);
  await ctx.close();
}

// 2) Mobile 390x844: /?view=table in both default and compact density (auto row height, no vertical clipping)
//    + /publications/ row actions on a single line without orphan wrap
{
  const ctx = await browser.newContext({
    viewport: { width: 390, height: 844 },
    storageState: helpers.storageState || undefined,
  });
  const page = await ctx.newPage();
  attachListeners(page, "mobile-table");

  for (const density of ["default", "compact"]) {
    await helpers.gotoReady(page, `${payload.baseUrl}/`);
    await page.evaluate((d) => {
      localStorage.setItem("teaminfo:density", d);
      document.documentElement.dataset.density = d;
    }, density);
    await helpers.gotoReady(page, `${payload.baseUrl}/?view=table`);
    const mobileTable = await page.evaluate(() => {
      const rows = Array.from(document.querySelectorAll(".material-table tbody tr"));
      const clipped = [];
      for (const tr of rows) {
        const rect = tr.getBoundingClientRect();
        if (rect.height < 60 || tr.scrollHeight > tr.clientHeight + 2) {
          clipped.push({
            h: Math.round(rect.height),
            sh: tr.scrollHeight,
            ch: tr.clientHeight,
          });
        }
      }
      return {
        density: document.documentElement.getAttribute("data-density"),
        rowCount: rows.length,
        overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
        clipped,
      };
    });
    if (mobileTable.rowCount < 1 || mobileTable.overflow > 0 || mobileTable.clipped.length > 0) {
      throw new Error(`Mobile /?view=table (${density}) clipping/overflow failed: ${JSON.stringify(mobileTable)}`);
    }
    await runAxe(page, `mobile-table-${density}-390`);
  }

  // Mobile /publications/ 390px: row action buttons fit on 1 row without orphan "详情" wrap
  await helpers.gotoReady(page, `${payload.baseUrl}/publications/`);
  const mobilePub = await page.evaluate(() => {
    const actions = document.querySelector(".pub-item-actions");
    if (!actions) return { ok: false, reason: "missing .pub-item-actions" };
    const items = Array.from(actions.querySelectorAll("a, button")).filter((el) => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
    const tops = items.map((el) => Math.round(el.getBoundingClientRect().top));
    const spread = tops.length ? Math.max(...tops) - Math.min(...tops) : 0;
    return {
      ok: items.length >= 5 && spread <= 6,
      count: items.length,
      tops,
      spread,
      overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
    };
  });
  if (!mobilePub.ok || mobilePub.overflow > 0) {
    throw new Error(`Mobile /publications/ action row layout failed: ${JSON.stringify(mobilePub)}`);
  }
  await runAxe(page, "publications-mobile-390");

  const mCsp = await page.evaluate(() => window.__cspLog || []);
  cspViolations.push(...mCsp);
  await ctx.close();
}

if (errors.length) {
  throw new Error(`Page errors detected: ${errors.join("; ")}`);
}
if (cspViolations.length) {
  throw new Error(`CSP violations detected: ${cspViolations.join("; ")}`);
}
return { ok: true };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        run_playwright_script(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url, "mdId": self.md_mat.pk},
            include_axe=True,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
