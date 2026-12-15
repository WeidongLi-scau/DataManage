"""Playwright + axe-core E2E acceptance tests for research governance, workflows, and ops UI flows."""

from __future__ import annotations

import io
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
    run_node_playwright,
)
from tests.e2e.playwright_runner import AXE_MIN_JS_PATH

ensure_e2e_django()


def _make_multipage_pdf_bytes(page_texts: list[str]) -> bytes:
    """Create a valid multi-page PDF with Helvetica text streams parseable by pypdf and PDF.js."""
    objects: list[bytes] = []
    num_pages = len(page_texts)
    kids = " ".join(f"{4 + i * 2} 0 R" for i in range(num_pages))
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {num_pages} >>\nendobj\n".encode("ascii"))
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")

    for i, text in enumerate(page_texts):
        page_id = 4 + i * 2
        content_id = page_id + 1
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream_data = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1", errors="replace")
        objects.append(
            f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>\nendobj\n".encode("ascii")
        )
        objects.append(
            f"{content_id} 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream\nendobj\n"
        )

    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return buf.getvalue()


class ResearchGovernancePlaywrightTests(unittest.TestCase):
    """Real-browser Playwright + axe-core verification across research governance, workflows, and ops UI."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.utils import timezone

        from library.models import (
            ArchiveGroup,
            Folder,
            FolderTemplate,
            Journal,
            Material,
            MaterialAnnotation,
            MaterialCollection,
            MaterialTextChunk,
            NotificationWebhook,
            PublicationMetadata,
            RecentMaterialAccess,
            StoredFile,
        )

        cls.server = LiveE2EServer(isolated=True).start()
        cls.admin = SeedFactory.create_user(
            "p1p5_e2e_admin",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="管",
            last_name="王",
            must_change_password=False,
        )
        cls.group_conf = SeedFactory.create_group(
            "P1P5 Confidential Lab",
            members=[cls.admin],
            managers=[cls.admin],
            created_by=cls.admin,
        )
        cls.group_conf.sensitivity = ArchiveGroup.Sensitivity.CONFIDENTIAL
        cls.group_conf.save(update_fields=["sensitivity"])

        cls.group_secret = SeedFactory.create_group(
            "P1P5 Top Secret Lab",
            members=[cls.admin],
            managers=[cls.admin],
            created_by=cls.admin,
        )
        cls.group_secret.sensitivity = ArchiveGroup.Sensitivity.SECRET
        cls.group_secret.allow_external_share = False
        cls.group_secret.save(update_fields=["sensitivity", "allow_external_share"])

        cls.group_mismatch = SeedFactory.create_group(
            "内部绝密测试项目组",
            members=[cls.admin],
            managers=[cls.admin],
            created_by=cls.admin,
        )

        cls.template = FolderTemplate.objects.create(
            name="P3 结题归档模板",
            is_active=True,
            created_by=cls.admin,
            structure_json=[
                {"name": "Papers", "required": True, "children": [{"name": "Final", "required": True}]},
                {"name": "Report", "required": True},
            ],
        )

        # Seed Papers folder (already exists) without Report -> backfill missing required deliverables
        cls.folder_papers = SeedFactory.create_folder(cls.group_conf, "Papers", created_by=cls.admin)
        cls.folder_papers.template = cls.template
        cls.folder_papers.save(update_fields=["template"])
        Folder.objects.create(group=cls.group_conf, parent=cls.folder_papers, name="Notes", created_by=cls.admin)

        # P1 Journals: classified Q1 Top + unclassified venue
        cls.j_tevc = Journal.objects.create(
            name="IEEE Transactions on Evolutionary Computation",
            abbreviation="IEEE TEVC",
            cas_partition="1区 Top",
            is_top=True,
            ccf_rank="A",
            impact_factor=14.3,
        )
        cls.j_unclassified = Journal.objects.create(
            name="Unclassified P1 Workshop Venue",
            cas_partition="",
            ccf_rank="",
        )

        # P1 + P4 PDF material with multi-page PDF, page chunks, annotations, and extraction_meta
        pdf_bytes = _make_multipage_pdf_bytes(
            [
                "Page one evolutionary optimization benchmark text.",
                "Page two ablation sensitivity study results.",
            ]
        )
        cls.mat_pub_pdf, cls.ver_pub_pdf = SeedFactory.create_material_with_version(
            title="P1P4 Evolutionary Paper PDF",
            description="Multi-page paper for detail, PDF.js quote-to-annotation, and stats checks.",
            uploaded_by=cls.admin,
            groups=[cls.group_conf],
            folder=cls.folder_papers,
            file_name="p1p4-paper.pdf",
            file_bytes=pdf_bytes,
            extracted_text="Page one evolutionary optimization benchmark text.\fPage two ablation sensitivity study results.",
            record_type="publication",
            pub_kwargs={
                "authors": "Wang, Guan",
                "author_role": PublicationMetadata.AuthorRole.FIRST,
                "journal": cls.j_tevc,
                "publication_year": 2025,
                "doi": "10.1109/P1P4.2025.001",
            },
        )
        cls.ver_pub_pdf.extraction_meta = {
            "source": "native_text",
            "page_count": 2,
            "ocr_attempted_pages": 0,
            "ocr_succeeded_pages": 0,
            "ocr_failed_pages": [],
        }
        cls.ver_pub_pdf.save(update_fields=["extraction_meta"])
        MaterialTextChunk.objects.filter(version=cls.ver_pub_pdf).delete()
        MaterialTextChunk.objects.create(
            version=cls.ver_pub_pdf,
            seq=0,
            page_number=1,
            content="Page one evolutionary optimization benchmark text.",
        )
        MaterialTextChunk.objects.create(
            version=cls.ver_pub_pdf,
            seq=1,
            page_number=2,
            content="Page two ablation sensitivity study results.",
        )
        MaterialAnnotation.objects.create(
            material=cls.mat_pub_pdf,
            author=cls.admin,
            body="First page baseline note",
            location_hint="第 1 页",
        )
        MaterialAnnotation.objects.create(
            material=cls.mat_pub_pdf,
            author=cls.admin,
            body="Second page ablation note",
            location_hint="第 2 页",
        )

        # Separate PDF with persisted reading progress page=2 -> /workspace/recent/ resume badge
        cls.mat_resume_pdf, cls.ver_resume_pdf = SeedFactory.create_material_with_version(
            title="P4 Resume Reading PDF",
            description="Tracked reading progress paper.",
            uploaded_by=cls.admin,
            groups=[cls.group_conf],
            folder=cls.folder_papers,
            file_name="p4-resume.pdf",
            file_bytes=pdf_bytes,
            extracted_text="Resume page 1.\fResume page 2.",
            record_type="publication",
            pub_kwargs={
                "authors": "Wang, Guan",
                "journal": cls.j_tevc,
                "publication_year": 2024,
            },
        )
        RecentMaterialAccess.record(cls.admin, cls.mat_resume_pdf, accessed_at=timezone.now())
        RecentMaterialAccess.record_reading_progress(
            cls.admin,
            cls.mat_resume_pdf,
            page=2,
            scale="page-width",
            version=cls.ver_resume_pdf,
            updated_at=timezone.now(),
        )

        # P2 Suggested metadata candidate
        cls.mat_suggested, cls.ver_suggested = SeedFactory.create_material_with_version(
            title="p2-raw-filename.pdf",
            description="",
            uploaded_by=cls.admin,
            groups=[cls.group_conf],
            folder=cls.folder_papers,
            file_name="p2-raw-filename.pdf",
            file_bytes=pdf_bytes,
            extracted_text="Suggested metadata PDF body",
            record_type="publication",
            pub_kwargs={
                "authors": "",
                "publication_year": 2025,
                "doi": "",
            },
        )
        cls.ver_suggested.suggested_metadata = {
            "title": "P2 Enriched Suggested Paper Title",
            "authors": "Zhang, Lei",
            "doi": "10.1109/SUGG.2025.99",
            "enriched_source": "crossref",
        }
        cls.ver_suggested.save(update_fields=["suggested_metadata"])

        # P3 Unassigned in_review material
        cls.mat_in_review, _ = SeedFactory.create_material_with_version(
            title="P3 Unassigned Review Material",
            description="Awaiting reviewer assignment.",
            uploaded_by=cls.admin,
            groups=[cls.group_conf],
            folder=cls.folder_papers,
            file_name="p3-review.txt",
            file_bytes=b"P3 review document text",
        )
        cls.mat_in_review.lifecycle_status = Material.LifecycleStatus.IN_REVIEW
        cls.mat_in_review.assigned_reviewer = None
        cls.mat_in_review.save(update_fields=["lifecycle_status", "assigned_reviewer"])

        # P5 Collection + Webhook
        cls.collection = MaterialCollection.objects.create(
            name="P5 Export Reading List",
            description="Collection for export-popover E2E check.",
            created_by=cls.admin,
        )
        cls.collection.groups.add(cls.group_conf)
        cls.collection.items.create(material=cls.mat_pub_pdf, added_by=cls.admin)

        cls.webhook = NotificationWebhook.objects.create(
            name="P5 E2E Webhook",
            provider=NotificationWebhook.Provider.GENERIC_JSON,
            url="https://93.184.216.34/teaminfo-p5",
            secret="super-secret-e2e-token-value",
            group=cls.group_conf,
            created_by=cls.admin,
            is_active=True,
        )
        StoredFile.objects.create(
            sha256="e" * 64,
            file=SimpleUploadedFile("p5-orphan-check.bin", b"orphan-bytes"),
            file_size=12,
            content_type="application/octet-stream",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_research_governance_browser_workflows_a11y_and_zero_errors(self) -> None:
        scenario_js = r"""
const fs = require("fs");
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
const axeSrc = fs.readFileSync(payload.axePath, "utf8");

const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const pageErrors = [];
const consoleErrors = [];
const failedResponses = [];

page.on("pageerror", (err) => pageErrors.push(err.message));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});
page.on("response", (resp) => {
  if (resp.status() >= 400 && !resp.url().includes("favicon")) {
    failedResponses.push(`${resp.status()} ${resp.url()}`);
  }
});
await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
  });
});

async function assertAxeAndOverflow(urlPath, viewports) {
  for (const vp of viewports) {
    await page.setViewportSize(vp);
    await page.goto(`${payload.baseUrl}${urlPath}`, { waitUntil: "networkidle" });
    await page.evaluate(settleAnimations);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    if (overflow > 0) {
      throw new Error(`Horizontal overflow ${overflow}px on ${urlPath} at ${vp.width}x${vp.height}`);
    }
    await page.evaluate(axeSrc);
    const axe = await page.evaluate(
      async (tags) => await window.axe.run(document, { runOnly: { type: "tag", values: tags }, iframes: false }),
      payload.wcagTags
    );
    const blocking = (axe.violations || []).filter((v) => v.impact === "critical" || v.impact === "serious");
    if (blocking.length > 0) {
      throw new Error(
        `axe critical/serious on ${urlPath} (${vp.width}x${vp.height}): ${JSON.stringify(blocking.map((v) => v.id))}`
      );
    }
  }
}

try {
  // Login
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  // ---------------- P1: Stats disclosures & drilldowns, Manage Journals, Detail badges ----------------
  await assertAxeAndOverflow("/publications/stats/", [
    { width: 1280, height: 800 },
    { width: 390, height: 844 },
  ]);
  await page.setViewportSize({ width: 1280, height: 800 });
  const statsDisclosure = page.locator("details.stats-table-disclosure").first();
  if ((await statsDisclosure.count()) === 0) {
    throw new Error("Missing details.stats-table-disclosure on /publications/stats/");
  }
  await statsDisclosure.locator("summary").click();
  if (!(await statsDisclosure.evaluate((el) => el.open))) {
    throw new Error("stats-table-disclosure did not toggle open on click");
  }
  const drillLink = page.locator('a[href*="/publications/"][href*="cas_partition="]').first();
  if ((await drillLink.count()) === 0) {
    throw new Error("Missing clickable CAS drilldown link on /publications/stats/");
  }
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    drillLink.click(),
  ]);
  if (!page.url().includes("/publications/")) {
    throw new Error(`Drilldown did not navigate to /publications/: ${page.url()}`);
  }

  await page.goto(`${payload.baseUrl}/manage/journals/?filter=unclassified`, { waitUntil: "networkidle" });
  const jText = await page.locator("main").textContent();
  if (!jText.includes("Unclassified P1 Workshop Venue")) {
    throw new Error("Unclassified filter did not show Unclassified P1 Workshop Venue");
  }
  await page.locator('details.manage-create-disclosure:has(button[value="sync_preview"]) summary').click();
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.locator('button[name="action"][value="sync_preview"]').click(),
  ]);
  if (!(await page.locator("main").textContent()).includes("同步预览")) {
    throw new Error("Sync preview card did not render on /manage/journals/");
  }

  // ---------------- P1 + P4: Material Detail (badges, extraction_summary, PDF.js quote & annBadge) ----------------
  await page.goto(`${payload.baseUrl}/materials/${payload.matPubPdfId}/`, { waitUntil: "networkidle" });
  const detailText = await page.locator("main").textContent();
  if (!detailText.includes("1区") || !detailText.includes("Top") || !detailText.includes("CCF A")) {
    throw new Error(`Expected CAS/Top/CCF badges on detail page, got: ${detailText.slice(0, 600)}`);
  }
  if ((await page.locator(`a[href*="/manage/journals/"]`).count()) === 0) {
    throw new Error("Missing edit_journal admin link on detail page");
  }
  if ((await page.locator(".extraction-summary-pill").count()) === 0 || (await page.locator("[data-reextract-submit]").count()) === 0) {
    throw new Error("Missing P4 extraction_summary or reextract button on detail page");
  }

  // Wait for PDF.js viewer initialization and text drawer quote-to-annotation
  await page.waitForSelector("[data-pdf-viewer][data-pdf-ready='1']", { timeout: 15000 }).catch(async () => {
    await page.waitForSelector("[data-pdf-text-toggle]", { timeout: 15000 });
  });
  await page.locator("[data-pdf-text-toggle]").click();
  await page.waitForSelector("[data-pdf-text-drawer]:not([hidden])", { timeout: 10000 });
  await page.waitForFunction(() => {
    const body = document.querySelector("[data-pdf-text-body]");
    return body && (body.value || "").trim().length > 0;
  }, { timeout: 15000 });
  await page.locator("[data-pdf-text-quote]").click();

  const annFormState = await page.evaluate(() => ({
    loc: document.getElementById("ann-location-input")?.value || "",
    body: document.getElementById("ann-body-input")?.value || "",
  }));
  if (!/^第\s*\d+\s*页/.test(annFormState.loc) || !annFormState.body.includes("> ")) {
    throw new Error(`Quote-to-annotation failed: ${JSON.stringify(annFormState)}`);
  }

  // Clickable annBadge page filter
  const annBadge = page.locator("[data-pdf-ann-badge]").first();
  await annBadge.waitFor({ state: "visible", timeout: 10000 });
  await annBadge.click();
  const filterState = await page.evaluate(() => {
    const badge = document.querySelector("[data-ann-page-filter-badge]");
    const label = document.querySelector("[data-ann-page-filter-label]")?.textContent || "";
    const visibleItems = Array.from(document.querySelectorAll(".annotation-list > .annotation-item")).filter(
      (el) => !el.hidden && getComputedStyle(el).display !== "none"
    ).length;
    return { badgeHidden: badge ? badge.hidden : true, label, visibleItems };
  });
  if (filterState.badgeHidden || !filterState.label.includes("第") || filterState.visibleItems !== 1) {
    throw new Error(`annBadge page filter failed: ${JSON.stringify(filterState)}`);
  }

  // P4 /workspace/recent/ resume badge
  await page.goto(`${payload.baseUrl}/workspace/recent/`, { waitUntil: "networkidle" });
  const recentHtml = await page.locator("main").textContent();
  if (!recentHtml.includes("读至第 2 页 · 续读")) {
    throw new Error(`Expected resume badge on /workspace/recent/, got: ${recentHtml.slice(0, 400)}`);
  }
  const resumeHref = await page.locator('a[data-resume-link][href*="page=2"]').first().getAttribute("href");
  if (!resumeHref || !resumeHref.includes("page=2#sec-preview")) {
    throw new Error(`Expected ?page=2#sec-preview resume link, got: ${resumeHref}`);
  }

  // ---------------- P2: Suggested Queue, Publications bulk toolbar, Compile config, Match PDFs ----------------
  await assertAxeAndOverflow("/materials/suggested-metadata/", [{ width: 1280, height: 800 }]);
  if (!(await page.locator("main").textContent()).includes("P2 Enriched Suggested Paper Title")) {
    throw new Error("Suggested metadata queue missing seeded suggestion");
  }

  await page.goto(`${payload.baseUrl}/publications/`, { waitUntil: "networkidle" });
  if ((await page.locator('button[name="action"][value="bulk_set_author_role"]').count()) === 0) {
    throw new Error("Missing bulk_set_author_role toolbar button on /publications/");
  }

  await assertAxeAndOverflow("/publications/compile/", [{ width: 1280, height: 800 }]);
  const compileFormCount = await page.locator('input#compile-title[name="bundle_title"]').count();
  const compileCheckboxes = await page.locator('input[name="include_pdfs"], input[name="include_notes"], input[name="include_stats_sheet"]').count();
  if (compileFormCount !== 1 || compileCheckboxes !== 3) {
    throw new Error(`Compile config page missing inputs: title=${compileFormCount} cbs=${compileCheckboxes}`);
  }

  await page.goto(`${payload.baseUrl}/publications/match-pdfs/?mode=replace_existing`, { waitUntil: "networkidle" });
  const replaceActive = await page.locator('a.button.is-active[aria-current="true"][href*="mode=replace_existing"]').count();
  const unattachedActive = await page.locator('a.button[aria-current="true"][href*="mode=unattached"]').count();
  if (replaceActive === 0 || unattachedActive !== 0) {
    throw new Error("Match PDFs replace_existing mode not active in UI");
  }

  // ---------------- P3: Bulk review fields, Project FolderTemplate backfill, Sensitivity badges & Mismatch ----------------
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await page.locator('input[type="checkbox"][name="materials"]').first().check();
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.locator('.bulk-selection-toolbar button[type="submit"].primary').click(),
  ]);
  if (
    (await page.locator('select[name="assigned_reviewer"], input[name="assigned_reviewer"]').count()) === 0 ||
    (await page.locator('input[name="clear_assigned_reviewer"]').count()) === 0
  ) {
    throw new Error("Bulk organize page missing assigned_reviewer governance fields");
  }

  await page.goto(`${payload.baseUrl}/projects/${payload.groupConfId}/`, { waitUntil: "networkidle" });
  const projText = await page.locator("main").textContent();
  if (!projText.includes("机密（动态水印）")) {
    throw new Error("Confidential badge missing on project detail page");
  }
  if ((await page.locator('form[action*="/templates/backfill/"]').count()) === 0) {
    throw new Error("FolderTemplate backfill form missing on project detail page");
  }

  await page.goto(`${payload.baseUrl}/projects/${payload.groupSecretId}/`, { waitUntil: "networkidle" });
  if (!(await page.locator("main").textContent()).includes("绝密（水印+禁外链）")) {
    throw new Error("Secret badge missing on secret project detail page");
  }

  await page.goto(`${payload.baseUrl}/manage/groups/`, { waitUntil: "networkidle" });
  if ((await page.locator("[data-sensitivity-mismatch-alert]").count()) === 0) {
    throw new Error("Missing sensitivity mismatch warning on /manage/groups/");
  }

  // ---------------- P5: Webhooks edit + clear_secret, System status, Collection export-popover ----------------
  await page.goto(`${payload.baseUrl}/manage/webhooks/?edit=${payload.webhookId}`, { waitUntil: "networkidle" });
  const whText = await page.locator("main").textContent();
  if (!whText.includes("作用项目组") || !whText.includes("已配置签名密钥")) {
    throw new Error("Webhooks edit form missing scope wording or configured secret hint");
  }
  await page.check("#edit-webhook-clear-secret");
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.locator('form:has(#edit-webhook-clear-secret) button[type="submit"]').click(),
  ]);
  await page.goto(`${payload.baseUrl}/manage/webhooks/?edit=${payload.webhookId}`, { waitUntil: "networkidle" });
  if ((await page.locator("main").textContent()).includes("已配置签名密钥")) {
    throw new Error("Webhook secret was not cleared by clear_secret checkbox");
  }

  await assertAxeAndOverflow("/system/", [{ width: 1280, height: 800 }]);
  const sysText = await page.locator("main").textContent();
  if (!sysText.includes("redis-cache") || !sysText.includes("存储空间分布与冗余清理")) {
    throw new Error("Missing redis-cache or storage section on /system/");
  }
  for (const label of [
    "失效文件记录",
    "冗余预览文件",
    "未关联磁盘文件",
    "冗余原件",
    "冗余缩略图",
    "冗余 TIFF 分页",
    "过期临时文件",
  ]) {
    if (!sysText.includes(label)) {
      throw new Error(`Missing orphan storage category '${label}' on /system/`);
    }
  }
  if (
    (await page.locator("#ops-confirm-gc").count()) !== 1 ||
    (await page.locator("#ops-confirm-reindex").count()) !== 1 ||
    (await page.locator("#ops-confirm-ocr").count()) !== 1
  ) {
    throw new Error("Missing double-confirm confirm_ops checkboxes on /system/");
  }
  if (sysText.includes("super-secret-e2e-token-value")) {
    throw new Error("Raw webhook secret leaked in /system/ page!");
  }

  await page.goto(`${payload.baseUrl}/collections/${payload.collectionId}/`, { waitUntil: "networkidle" });
  const expPopover = page.locator("details.export-popover").first();
  await expPopover.locator("summary").click();
  if (!(await expPopover.evaluate((el) => el.open))) {
    throw new Error("collection_detail export-popover did not open on click");
  }
  const zipLink = expPopover.locator('a[href*="include_notes=1"]');
  if (!(await zipLink.isVisible())) {
    throw new Error("Export popover menu item not visible after opening disclosure");
  }

  const cspViolations = await page.evaluate(() => window.__cspViolations || []);
  if (pageErrors.length || consoleErrors.length || cspViolations.length || failedResponses.length) {
    throw new Error(
      `Browser runtime errors detected: page=${JSON.stringify(pageErrors)} console=${JSON.stringify(consoleErrors)} csp=${JSON.stringify(cspViolations)} net=${JSON.stringify(failedResponses)}`
    );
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
                "username": self.admin.username,
                "password": DEFAULT_E2E_PASSWORD,
                "matPubPdfId": self.mat_pub_pdf.pk,
                "groupConfId": self.group_conf.pk,
                "groupSecretId": self.group_secret.pk,
                "collectionId": self.collection.pk,
                "webhookId": self.webhook.pk,
                "axePath": str(AXE_MIN_JS_PATH),
                "wcagTags": list(DEFAULT_WCAG22_AA_TAGS),
            },
            include_axe=True,
        )
        self.assertTrue(res.get("ok"))
