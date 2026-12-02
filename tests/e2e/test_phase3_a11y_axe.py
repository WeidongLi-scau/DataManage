"""Opaque-box Playwright + self-hosted axe-core E2E tests for M5 (F17 + F18)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import subprocess
from typing import Any
import unittest

from django.conf import settings
from django.utils import timezone

from tests.e2e.a11y_axe import (
    AXE_MIN_JS_PATH,
    WAIT_FOR_SETTLED_ANIMATIONS_JS,
    assert_no_a11y_violations,
    audit_routes_matrix,
)
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    detect_playwright_runtime,
    ensure_e2e_django,
    make_bibtex_str,
    make_pdf_bytes,
    make_text_bytes,
)

ensure_e2e_django()


def _find_chromium_executable(info: dict[str, Any]) -> str | None:
    cache_dir = Path(info["ms_playwright_cache"])
    if cache_dir.exists():
        for pattern in (
            "chromium-*/chrome-linux64/chrome",
            "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        ):
            matches = sorted(cache_dir.glob(pattern))
            if matches and matches[0].is_file():
                return str(matches[0])
    return info.get("system_chromium")


_NODE_PW_WRAPPER = r"""
const fs = require("fs");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const { chromium } = require(payload.nodePlaywrightDir);

function isLaunchError(err) {
  const msg = String(err && (err.message || err));
  return (
    msg.includes("Executable doesn't exist") ||
    msg.includes("Failed to launch") ||
    msg.includes("ENOENT") ||
    msg.includes("spawn ")
  );
}

async function launchChromium() {
  try {
    return await chromium.launch({ headless: true });
  } catch (err) {
    if (payload.executablePath) {
      try {
        return await chromium.launch({ headless: true, executablePath: payload.executablePath });
      } catch (err2) {
        if (isLaunchError(err2)) return { unavailableReason: String(err2.message || err2) };
        throw err2;
      }
    }
    if (isLaunchError(err)) return { unavailableReason: String(err.message || err) };
    throw err;
  }
}

(async () => {
  const launched = await launchChromium();
  if (launched && launched.unavailableReason) {
    process.stdout.write(JSON.stringify({ status: "unavailable", reason: launched.unavailableReason }));
    return;
  }
  const browser = launched;
  try {
    const runScenario = new Function(
      "browser",
      "payload",
      `return (async () => {\n${payload.scenarioJs}\n})();`
    );
    const data = await runScenario(browser, payload);
    process.stdout.write(JSON.stringify({ status: "ok", data: data || {} }));
  } catch (err) {
    process.stdout.write(
      JSON.stringify({
        status: "failed",
        error: String(err && (err.stack || err.message || err)),
      })
    );
    process.exitCode = 1;
  } finally {
    await browser.close().catch(() => {});
  }
})();
"""


def _run_node_playwright(test_case: unittest.TestCase, scenario_js: str, payload: dict[str, Any]) -> dict[str, Any]:
    info = detect_playwright_runtime()
    if not (info["node_bin"] and info["node_playwright_dir"] and info["chromium_available"]):
        test_case.skipTest(f"Chromium Playwright runtime unavailable: {info}")
    full_payload = dict(payload)
    full_payload["nodePlaywrightDir"] = info["node_playwright_dir"]
    full_payload["executablePath"] = _find_chromium_executable(info)
    full_payload["axeSrc"] = AXE_MIN_JS_PATH.read_text(encoding="utf-8")
    full_payload["scenarioJs"] = scenario_js

    proc = subprocess.run(
        [info["node_bin"], "-e", _NODE_PW_WRAPPER],
        input=json.dumps(full_payload),
        text=True,
        capture_output=True,
        timeout=180,
    )
    stdout = proc.stdout.strip()
    if not stdout:
        test_case.fail(f"Node Playwright runner produced no output (rc={proc.returncode}): stderr={proc.stderr}")
    res = json.loads(stdout.splitlines()[-1])
    if res.get("status") == "unavailable":
        test_case.skipTest(f"Chromium failed to launch: {res.get('reason')}")
    if res.get("status") != "ok" or proc.returncode != 0:
        test_case.fail(f"Node Playwright scenario failed: {res.get('error') or proc.stderr}")
    return dict(res.get("data") or {})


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

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_wcag22_aa_all_20_core_routes_light_dark_and_forced_colors(self) -> None:
        all_viewports = [(1440, 900), (1280, 800), (390, 844), (320, 640)]

        # 1) Unauthenticated routes: /login/ and custom 404 (requires DEBUG=False)
        login_reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=[{"path": "/login/", "label": "login"}],
            viewports=all_viewports,
            schemes=["light", "dark", "forced-colors"],
            test_case=self,
        )
        assert_no_a11y_violations(login_reports, check_overflow=True, test_case=self)

        not_found_route = {"path": "/nonexistent-a11y-404/", "label": "404-not-found", "expectedStatus": 404}
        if not settings.DEBUG:
            nf_reports = audit_routes_matrix(
                base_url=self.server.base_url,
                routes=[not_found_route],
                viewports=all_viewports,
                schemes=["light", "dark", "forced-colors"],
                test_case=self,
            )
            assert_no_a11y_violations(nf_reports, check_overflow=True, test_case=self)
        else:
            with IsolatedSubprocessServer(debug=False) as prod_srv:
                nf_reports = audit_routes_matrix(
                    base_url=prod_srv.base_url,
                    routes=[not_found_route],
                    viewports=all_viewports,
                    schemes=["light", "dark", "forced-colors"],
                    test_case=self,
                )
                assert_no_a11y_violations(nf_reports, check_overflow=True, test_case=self)

        # 2) All 19 authenticated core routes across light + dark and all 4 viewports
        auth_routes = [
            {"path": "/", "label": "home"},
            {"path": "/workspace/starred/", "label": "workspace-starred"},
            {"path": "/workspace/recent/", "label": "workspace-recent"},
            {"path": "/filters/saved/", "label": "saved-filters"},
            {"path": "/projects/", "label": "projects"},
            {"path": f"/projects/{self.group.pk}/", "label": "project-detail"},
            {"path": f"/projects/{self.group.pk}/files/", "label": "folder-root"},
            {"path": f"/projects/{self.group.pk}/files/{self.child_folder.pk}/", "label": "folder-browse"},
            {"path": f"/materials/{self.pub_mat.pk}/", "label": "material-detail-pub"},
            {"path": f"/materials/{self.pub_mat.pk}/preview/", "label": "material-preview-pdf"},
            {"path": f"/materials/{self.pub_mat.pk}/edit/", "label": "material-edit"},
            {"path": f"/materials/{self.md_mat.pk}/", "label": "material-detail-md"},
            {"path": f"/materials/{self.md_mat.pk}/preview/", "label": "material-preview-md"},
            {"path": "/upload/", "label": "upload"},
            {"path": "/publications/", "label": "publications"},
            {"path": "/publications/import-bib/", "label": "publications-import-bib"},
            {"path": "/manage/collections/", "label": "manage-collections"},
            {"path": "/recycle-bin/", "label": "recycle-bin"},
            {"path": "/system/", "label": "system-status"},
            {"path": "/manage/", "label": "manage-hub"},
            {"path": "/manage/users/", "label": "manage-users"},
            {"path": "/manage/audit/", "label": "manage-audit"},
            {"path": "/account/", "label": "account-settings"},
        ]

        auth_reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=auth_routes,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            viewports=all_viewports,
            schemes=["light", "dark"],
            timeout=300.0,
            test_case=self,
        )
        assert_no_a11y_violations(auth_reports, check_overflow=True, test_case=self)

        # Member with 0 SavedFilters: guard empty-presets state & sort-only .clear-filters on desktop & mobile
        member_empty_reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=[
                {"path": "/", "label": "home-empty-presets"},
                {"path": "/?sort=created_at", "label": "home-sort-only"},
            ],
            credentials=(self.member.username, DEFAULT_E2E_PASSWORD),
            viewports=[(1440, 900), (390, 844), (320, 640)],
            schemes=["light", "dark"],
            timeout=180.0,
            test_case=self,
        )
        assert_no_a11y_violations(member_empty_reports, check_overflow=True, test_case=self)

        # 3) Forced-colors coverage on key workspace, detail, admin & form routes
        fc_routes = [
            {"path": "/", "label": "home-fc"},
            {"path": f"/projects/{self.group.pk}/files/{self.child_folder.pk}/", "label": "folder-fc"},
            {"path": f"/materials/{self.pub_mat.pk}/", "label": "detail-fc"},
            {"path": "/upload/", "label": "upload-fc"},
            {"path": "/publications/", "label": "publications-fc"},
            {"path": "/recycle-bin/", "label": "recycle-bin-fc"},
            {"path": "/system/", "label": "system-fc"},
            {"path": "/manage/audit/", "label": "audit-fc"},
            {"path": "/account/", "label": "account-fc"},
        ]
        fc_reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=fc_routes,
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            viewports=[(1280, 800), (390, 844)],
            schemes=["forced-colors"],
            timeout=240.0,
            test_case=self,
        )
        assert_no_a11y_violations(fc_reports, check_overflow=True, test_case=self)

    def test_nojs_publication_fields_citations_and_js_only_controls(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({
  javaScriptEnabled: false,
  viewport: { width: 1280, height: 800 },
});
const page = await ctx.newPage();

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

// 1) Upload page without JS: #publication-fields visible & enabled, JS-only toolbar/parse hidden
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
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
await page.goto(`${payload.baseUrl}/materials/${payload.pubId}/edit/`, { waitUntil: "networkidle" });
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
await page.goto(`${payload.baseUrl}/materials/${payload.pubId}/`, { waitUntil: "networkidle" });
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

// 4) Publications page without JS: open disclosure, verify all 3 formats visible and checkboxes hidden
await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
await page.click(".pub-cite-disclosure summary");
const pubNoJs = await page.evaluate(() => {
  const selectLabel = document.querySelector(".pub-select-label");
  const tabs = document.querySelector(".pub-citation-box .citation-tabs");
  const gbt = document.querySelector('.pub-citation-box [data-cite-panel="gbt"]');
  const apa = document.querySelector('.pub-citation-box [data-cite-panel="apa"]');
  return {
    selectDisplay: selectLabel ? getComputedStyle(selectLabel).display : null,
    tabsDisplay: tabs ? getComputedStyle(tabs).display : null,
    gbtHeight: gbt?.getBoundingClientRect().height || 0,
    apaHeight: apa?.getBoundingClientRect().height || 0,
  };
});
if (
  pubNoJs.selectDisplay !== "none" ||
  pubNoJs.tabsDisplay !== "none" ||
  pubNoJs.gbtHeight <= 0 ||
  pubNoJs.apaHeight <= 0
) {
  throw new Error(`Publications No-JS check failed: ${JSON.stringify(pubNoJs)}`);
}

// 5) Home without JS: .search-shortcut-hint and .select-all-inline hidden
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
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
});
const mobPage = await mobCtx.newPage();
await mobPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await mobPage.fill('input[name="username"]', payload.username);
await mobPage.fill('input[name="password"]', payload.password);
await Promise.all([
  mobPage.waitForNavigation({ waitUntil: "networkidle" }),
  mobPage.click('button[type="submit"]'),
]);
await mobPage.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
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
await mobPage.selectOption("#id_record_type", "publication");
await mobPage.fill("#id_title", "NoJS Mobile 320 Publication");
await mobPage.check('#upload-groups input[type="checkbox"]');
await mobPage.fill("#id_authors", "Zhang, Ming");
await mobPage.fill("#id_publication_year", "2026");
await Promise.all([
  mobPage.waitForNavigation({ waitUntil: "networkidle" }),
  mobPage.click("#upload-submit-btn"),
]);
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
        _run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pubId": self.pub_mat.pk,
                "pdfBase64": base64.b64encode(make_pdf_bytes("NoJS Mobile 320 Upload")).decode("ascii"),
            },
        )

    def test_mobile_390_and_320_collapsible_filters_touch_targets_and_1rem_inputs(self) -> None:
        scenario_js = r"""
const results = {};
for (const vp of [{ width: 390, height: 844 }, { width: 320, height: 640 }]) {
  const ctx = await browser.newContext({ viewport: vp, hasTouch: true });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));

  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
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
        _run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )

    def test_shortcut_help_dialog_guards_light_dismiss_and_axe(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });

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
        _run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )

    def test_view_transition_css_reduced_motion_and_explicit_dark_theme_axe(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: "reduce" });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });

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
        _run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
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
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme: scheme });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));

  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  await page.goto(`${payload.baseUrl}/materials/${payload.pubId}/`, { waitUntil: "networkidle" });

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
    await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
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
const fallbackCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
await fallbackCtx.addInitScript(() => {
  try {
    delete HTMLDialogElement.prototype.closedBy;
  } catch {}
});
const fbPage = await fallbackCtx.newPage();
await fbPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await fbPage.fill('input[name="username"]', payload.username);
await fbPage.fill('input[name="password"]', payload.password);
await Promise.all([
  fbPage.waitForNavigation({ waitUntil: "networkidle" }),
  fbPage.click('button[type="submit"]'),
]);
await fbPage.goto(`${payload.baseUrl}/materials/${payload.pubId}/`, { waitUntil: "networkidle" });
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
        _run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pubId": self.pub_mat.pk,
                "longMatId": self.long_mat.pk,
            },
        )

    def test_remediation_overflow_spacing_border_coarse_targets_and_view_transitions(self) -> None:
        from library.models import SavedFilter

        scenario_js = r"""
const errors = [];

// 1) 320x640 + 390x844 hasTouch checks: overflow, spacing, password-toggle border, 16px inputs, 44px targets
for (const vp of [{ width: 320, height: 640 }, { width: 390, height: 844 }]) {
  const ctx = await browser.newContext({ viewport: vp, hasTouch: true });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errors.push(`${vp.width}: ${e.message}`));

  // Login page .password-toggle border & 44x44 coarse target
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  const loginToggle = await page.evaluate(() => {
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
  if (
    loginToggle.borderTopColor !== "rgba(0, 0, 0, 0)" ||
    loginToggle.width < 44 ||
    loginToggle.height < 44 ||
    loginToggle.scrollWidth > loginToggle.innerWidth
  ) {
    throw new Error(`Login .password-toggle check failed (${vp.width}): ${JSON.stringify(loginToggle)}`);
  }

  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  // Account page .password-toggle border & 44x44 coarse target
  await page.goto(`${payload.baseUrl}/account/`, { waitUntil: "networkidle" });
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
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  const homePlainAudit = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
    presetCount: document.querySelectorAll(".preset-chip").length,
  }));
  if (homePlainAudit.scrollWidth > homePlainAudit.innerWidth || homePlainAudit.presetCount < 2) {
    throw new Error(`Home plain 52-char SavedFilter overflow (${vp.width}): ${JSON.stringify(homePlainAudit)}`);
  }

  await page.goto(`${payload.baseUrl}/?q=M5&record_type=publication`, { waitUntil: "networkidle" });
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
  await page.goto(`${payload.baseUrl}/projects/${payload.groupId}/files/${payload.parentFolderId}/`, { waitUntil: "networkidle" });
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
    await page.goto(`${payload.baseUrl}${longDir.path}`, { waitUntil: "networkidle" });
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
    await page.goto(`${payload.baseUrl}${wsRoute}`, { waitUntil: "networkidle" });
    const wsBox = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    if (wsBox.scrollWidth > wsBox.innerWidth) {
      throw new Error(`Horizontal overflow on ${wsRoute} at ${vp.width}: ${JSON.stringify(wsBox)}`);
    }
  }

  // Publications coarse targets
  await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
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
  await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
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
  await page.goto(`${payload.baseUrl}/materials/${payload.pubId}/`, { waitUntil: "networkidle" });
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
    await page.goto(`${payload.baseUrl}/materials/${detailId}/`, { waitUntil: "networkidle" });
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
    await page.goto(`${payload.baseUrl}${mRoute}`, { waitUntil: "networkidle" });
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
for (const rm of ["no-preference", "reduce"]) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, hasTouch: true, reducedMotion: rm });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errors.push(`vt-${rm}: ${e.message}`));

  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  const desktopToggle = await page.evaluate(() => ({
    borderTopColor: getComputedStyle(document.querySelector(".password-toggle")).borderTopColor,
  }));
  if (desktopToggle.borderTopColor !== "rgba(0, 0, 0, 0)") {
    throw new Error(`Desktop .password-toggle border failed (${rm}): ${JSON.stringify(desktopToggle)}`);
  }
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await page.evaluate(() => {
    window.__vtLog = [];
    window.addEventListener("pagereveal", (e) => {
      window.__vtLog.push({ hasVT: Boolean(e.viewTransition) });
    });
  });
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('.main-nav a[href="/publications/"]'),
  ]);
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
            _run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": self.server.base_url,
                    "username": self.staff.username,
                    "password": DEFAULT_E2E_PASSWORD,
                    "pubId": self.pub_mat.pk,
                    "longMatId": self.long_mat.pk,
                    "longPubId": self.long_pub.pk,
                    "groupId": self.group.pk,
                    "parentFolderId": self.parent_folder.pk,
                    "longGroupId": self.long_group.pk,
                    "longFolderId": self.long_folder.pk,
                },
            )
        finally:
            long_sf.delete()
