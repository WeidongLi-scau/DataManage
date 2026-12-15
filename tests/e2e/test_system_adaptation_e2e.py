"""Playwright + axe-core E2E regression tests for M1–M6 system adaptation."""

from __future__ import annotations

import io
import unittest
import zipfile

from tests.e2e.a11y_axe import AXE_MIN_JS_PATH, WAIT_FOR_SETTLED_ANIMATIONS_JS
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_text_bytes,
    run_node_playwright,
)

ensure_e2e_django()


def _make_gbk_zip_bytes() -> bytes:
    buf = io.BytesIO()
    raw_gbk = "文档/说明文件.txt".encode("gb18030")
    placeholder = ("GBK0_" + "X" * len(raw_gbk))[: len(raw_gbk)]
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ARCHIVE_README.md", "# 清洗源码包\n已剔除虚拟环境与中间数据。\n".encode())
        zf.writestr("algo/main.m", b"% UAV Path Planning\nfunction out = main(in)\nout = in;\nend\n")
        zf.writestr(placeholder, "测试说明".encode("gb18030"))
    return buf.getvalue().replace(placeholder.encode("ascii"), raw_gbk)


class SystemAdaptationPlaywrightE2ETests(unittest.TestCase):
    """End-to-end Playwright + WCAG 2.2 AA + no-JS verification for M1–M6."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from library.models import Material, MaterialCategory, MaterialCollection, MaterialRelation

        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "adapt_e2e_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="伟",
            last_name="陈",
            must_change_password=False,
        )
        cls.private_group = SeedFactory.create_group(
            "科研项目与申报（受限）",
            members=[cls.staff],
            managers=[cls.staff],
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.private_group, "2026项目", created_by=cls.staff)
        cls.cat_proj = MaterialCategory.objects.create(
            name="纵向科研项目", sort_order=30, description="国家及省市纵向科研项目"
        )
        cls.cat_code = MaterialCategory.objects.create(
            name="实验代码与源码包", sort_order=50, description="清洗后算法源码包"
        )
        cls.collection = MaterialCollection.objects.create(
            name="低空无人机路径规划专题",
            description="跨目录专题合集",
            created_by=cls.staff,
        )
        cls.collection.groups.add(cls.private_group)

        cls.project_mat, _ = SeedFactory.create_material_with_version(
            title="2026国自然面上项目申报书",
            description="无人机集群协同优化申报书",
            uploaded_by=cls.staff,
            groups=[cls.private_group],
            folder=cls.folder,
            category=cls.cat_proj,
            file_name="proposal.m",
            file_bytes=make_text_bytes("% MATLAB script\ndisp('hello');\n"),
            record_type=Material.RecordType.PROJECT,
        )
        cls.project_mat.extra_metadata = {
            "project_category": "国家自然科学基金面上项目",
            "project_code": "2026NSFC-DEMO",
            "project_year": "2026",
            "project_stage": "申报书",
            "funding_agency": "国家自然科学基金委员会",
            "cold_storage_path": "/data/Data/团队冷存储归档/2026国自然面上_历史草稿/",
            "cold_storage_sha256": "f" * 64,
            "cold_storage_size": "1.50 GiB",
        }
        cls.project_mat.collections.add(cls.collection)
        cls.project_mat.save(update_fields=["extra_metadata"])

        cls.zip_mat, _ = SeedFactory.create_material_with_version(
            title="算法清洗源码包",
            description="清洗后的 MATLAB 核心源码",
            uploaded_by=cls.staff,
            groups=[cls.private_group],
            folder=cls.folder,
            category=cls.cat_code,
            file_name="algo_clean.zip",
            file_bytes=_make_gbk_zip_bytes(),
            record_type=Material.RecordType.CODE_DATA,
        )
        cls.zip_mat.extra_metadata = {
            "code_language": "MATLAB / PlatEMO",
            "cleaned_from_size": "6.63 GiB",
        }
        cls.zip_mat.save(update_fields=["extra_metadata"])
        MaterialRelation.link(
            cls.project_mat,
            cls.zip_mat,
            relation_type=MaterialRelation.RelationType.PROJECT_DOC,
            created_by=cls.staff,
        )

        cls.switch_mat, _ = SeedFactory.create_material_with_version(
            title="类型切换验证材料",
            description="用于验证从科研项目切换为专利后不泄漏旧字段",
            uploaded_by=cls.staff,
            groups=[cls.private_group],
            folder=cls.folder,
            category=cls.cat_proj,
            file_name="switch_demo.txt",
            file_bytes=make_text_bytes("switch demo content\n"),
            record_type=Material.RecordType.PROJECT,
        )
        cls.switch_mat.extra_metadata = {
            "project_code": "OLD-PROJ-999",
            "project_year": "2026",
            "cold_storage_path": "/data/Data/团队冷存储归档/switch_keep.7z",
        }
        cls.switch_mat.save(update_fields=["extra_metadata"])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_m1_m6_browser_flows_themes_nojs_csp_and_axe(self) -> None:
        script = (
            r"""
const fs = require("fs");
const axeSrc = fs.readFileSync(payload.axePath, "utf8");
const waitSettled = """
            + WAIT_FOR_SETTLED_ANIMATIONS_JS
            + r""";
const runAxe = async (page, label) => {
  await page.evaluate(axeSrc);
  await page.evaluate(waitSettled);
  const res = await page.evaluate(async () =>
    window.axe.run(document, { iframes: false, runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] } })
  );
  const blocking = res.violations.filter((v) => ["critical", "serious"].includes(v.impact));
  if (blocking.length) {
    throw new Error(`Axe blocking violations on ${label}: ${JSON.stringify(blocking.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.slice(0, 2).map((n) => n.html) })))}`);
  }
  const inlineStyles = await page.evaluate(() => document.querySelectorAll("[style]").length);
  if (inlineStyles > 0) {
    throw new Error(`Strict CSP violation: found ${inlineStyles} inline [style] elements on ${label}`);
  }
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
  if (overflow) {
    throw new Error(`Horizontal overflow detected on ${label}`);
  }
};

// 1. JS-enabled browser checks (light + dark)
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));
page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill("#id_username", payload.username);
await page.fill("#id_password", payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

// Home filter with new record types + year + 专题合集
await page.goto(`${payload.baseUrl}/?record_type=project&year=2026`, { waitUntil: "networkidle" });
const homeCheck = await page.evaluate(() => ({
  body: document.body.innerText,
  recordOptions: Array.from(document.querySelectorAll('select[name="record_type"] option')).map((o) => o.value),
}));
if (!homeCheck.body.includes("2026国自然面上项目申报书") || !homeCheck.body.includes("专题合集")) {
  throw new Error("Home M1/M6 check failed");
}
if (homeCheck.recordOptions.length !== 8) {
  throw new Error(`Expected 8 record_type options, got ${homeCheck.recordOptions.length}`);
}
await runAxe(page, "home-light");

// Project detail: extra metadata card + .m code preview + new relation badge + copy button
await page.goto(`${payload.baseUrl}/materials/${payload.projectId}/`, { waitUntil: "networkidle" });
const projDetail = await page.evaluate(() => document.body.innerText);
if (!projDetail.includes("2026NSFC-DEMO") || !projDetail.includes("冷存储归档路径") || !projDetail.includes("uav") && !projDetail.includes("MATLAB")) {
  throw new Error("Project detail missing extra metadata or .m preview");
}
const copyBtn = page.locator(`button[data-copy-target="extra-meta-cold_storage_path-${payload.projectId}"]`);
await copyBtn.click();
await page.waitForFunction(
  (id) => {
    const btn = document.querySelector(`button[data-copy-target="extra-meta-cold_storage_path-${id}"]`);
    return btn && (btn.hasAttribute("data-copied") || btn.hasAttribute("data-failed"));
  },
  payload.projectId
);
await runAxe(page, "project-detail-light");

// Interactive Edit flow: switch PROJECT -> PATENT using custom .ui-select controls, verify no stale ghost fields on detail
await page.goto(`${payload.baseUrl}/materials/${payload.switchId}/edit/`, { waitUntil: "networkidle" });
const rtTrigger = page.locator('[data-field="record_type"] .ui-select-trigger');
await rtTrigger.click();
await page.locator('[data-field="record_type"] [role="option"]', { hasText: "专利与软著" }).click();
await page.fill("#id_extra_patent_number", "CN20268888888.8");
const legalTrigger = page.locator('[data-extra-record-type="patent"] [data-extra-field="legal_status"] .ui-select-trigger');
await legalTrigger.click();
await page.locator('[data-extra-record-type="patent"] [data-extra-field="legal_status"] [role="option"]', { hasText: "已授权" }).click();
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('.material-fields-form button[type="submit"]'),
]);
const switchedText = await page.evaluate(() => {
  const clone = document.body.cloneNode(true);
  clone.querySelector("#audit-history-section")?.remove();
  return clone.innerText;
});
if (!switchedText.includes("CN20268888888.8") || !switchedText.includes("已授权") || !switchedText.includes("switch_keep.7z")) {
  throw new Error(`Switched patent detail missing expected fields at ${page.url()}`);
}
if (switchedText.includes("OLD-PROJ-999")) {
  throw new Error("Switched patent detail leaked stale project_code ghost field");
}
await runAxe(page, "switched-patent-detail-light");

// ZIP detail: read-only Central Directory preview with decoded GBK Chinese entry
await page.goto(`${payload.baseUrl}/materials/${payload.zipId}/`, { waitUntil: "networkidle" });
const zipDetail = await page.evaluate(() => document.body.innerText);
if (!zipDetail.includes("文档/说明文件.txt") || !zipDetail.includes("algo/main.m") || !zipDetail.includes("MATLAB / PlatEMO")) {
  throw new Error(`ZIP detail missing expected directory tree entries or metadata`);
}
await runAxe(page, "zip-detail-light");

// Dark mode check on ZIP detail + upload dynamic extra metadata switch + manage groups/categories
await page.evaluate(() => {
  localStorage.setItem("teaminfo:theme", "dark");
  document.documentElement.dataset.theme = "dark";
});
await page.reload({ waitUntil: "networkidle" });
await runAxe(page, "zip-detail-dark");

await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
if (await page.locator("details.upload-more-details:not([open]) > summary").count()) {
  await page.click("details.upload-more-details:not([open]) > summary");
}
await page.selectOption("#id_record_type", "patent");
const uploadToggle = await page.evaluate(() => ({
  patentHidden: document.querySelector('[data-extra-record-type="patent"]')?.hidden,
  projectHidden: document.querySelector('[data-extra-record-type="project"]')?.hidden,
  patentInputDisabled: document.querySelector("#id_extra_patent_number")?.disabled,
  projectInputDisabled: document.querySelector("#id_extra_project_code")?.disabled,
}));
if (uploadToggle.patentHidden !== false || uploadToggle.projectHidden !== true || uploadToggle.patentInputDisabled !== false || uploadToggle.projectInputDisabled !== true) {
  throw new Error(`Upload extra_metadata toggle failed: ${JSON.stringify(uploadToggle)}`);
}
await runAxe(page, "upload-patent-dark");

await page.goto(`${payload.baseUrl}/manage/groups/`, { waitUntil: "networkidle" });
const groupsText = await page.evaluate(() => document.body.innerText);
if (!groupsText.includes("受限私有") || !groupsText.includes("资料数")) {
  throw new Error("Manage groups missing ACL badge or material count");
}
await runAxe(page, "manage-groups-dark");

await page.goto(`${payload.baseUrl}/manage/categories/`, { waitUntil: "networkidle" });
await runAxe(page, "manage-categories-dark");

// Mobile 390x844 responsive + zero horizontal overflow + axe check
await page.setViewportSize({ width: 390, height: 844 });
await page.goto(`${payload.baseUrl}/materials/${payload.zipId}/`, { waitUntil: "networkidle" });
await runAxe(page, "zip-detail-mobile-dark");
await page.goto(`${payload.baseUrl}/materials/${payload.projectId}/`, { waitUntil: "networkidle" });
await runAxe(page, "project-detail-mobile-dark");
await page.goto(`${payload.baseUrl}/manage/groups/`, { waitUntil: "networkidle" });
await runAxe(page, "manage-groups-mobile-dark");
await ctx.close();

// 2. No-JS progressive enhancement check: ZIP preview + extra_metadata fillable without JS
const noJsCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, javaScriptEnabled: false });
const noJsPage = await noJsCtx.newPage();
await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await noJsPage.fill("#id_username", payload.username);
await noJsPage.fill("#id_password", payload.password);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('button[type="submit"]')]);
await noJsPage.goto(`${payload.baseUrl}/materials/${payload.zipId}/`, { waitUntil: "load" });
const noJsZipHtml = await noJsPage.content();
if (!noJsZipHtml.includes("文档/说明文件.txt") || !noJsZipHtml.includes("zip-preview-table")) {
  throw new Error("No-JS ZIP preview failed");
}
await noJsPage.goto(`${payload.baseUrl}/upload/`, { waitUntil: "load" });
const noJsUploadHtml = await noJsPage.content();
if (!noJsUploadHtml.includes("id_extra_patent_number") || !noJsUploadHtml.includes("id_extra_cold_storage_path")) {
  throw new Error("No-JS upload extra_metadata fields missing");
}
await noJsCtx.close();

if (errors.length) {
  throw new Error(`Browser console/page errors: ${errors.join("; ")}`);
}
return { ok: true };
"""
        )
        res = run_node_playwright(
            self,
            script,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "projectId": self.project_mat.pk,
                "zipId": self.zip_mat.pk,
                "switchId": self.switch_mat.pk,
                "axePath": str(AXE_MIN_JS_PATH),
            },
        )
        self.assertTrue(res.get("ok"))
