"""Opaque-box Chromium Playwright, Strict CSP, axe-core, and No-JS E2E tests for Stage B1."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import tempfile
import unittest

from tests.e2e.a11y_axe import (
    AXE_MIN_JS_PATH,
    WAIT_FOR_SETTLED_ANIMATIONS_JS,
    assert_no_a11y_violations,
    audit_routes_matrix,
)
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
)
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class B1ParityAndFrictionE2ETests(unittest.TestCase):
    """End-to-end verification of Stage B1 user-friction, directory, recycle-bin, audit diff, and No-JS flows."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.utils import timezone

        from library.models import AuditLog, Folder, Material, PublicationMetadata, StarredMaterial

        cls.server = LiveE2EServer(isolated=True).start()
        cls.owner = SeedFactory.create_user(
            "b1_e2e_owner",
            password=DEFAULT_E2E_PASSWORD,
            first_name="张",
            last_name="伟",
            must_change_password=False,
        )
        cls.peer = SeedFactory.create_user(
            "b1_e2e_peer",
            password=DEFAULT_E2E_PASSWORD,
            first_name="李",
            last_name="敏",
            must_change_password=False,
        )
        cls.outsider = SeedFactory.create_user(
            "b1_e2e_outsider",
            password=DEFAULT_E2E_PASSWORD,
            first_name="王",
            last_name="涛",
            must_change_password=False,
        )

        cls.group_a = SeedFactory.create_group(
            "B1 E2E Group Alpha",
            members=[cls.owner, cls.peer],
        )
        cls.group_b = SeedFactory.create_group(
            "B1 E2E Group Beta",
            members=[cls.outsider],
        )

        cls.folder_alpha = Folder.objects.create(group=cls.group_a, name="Alpha Docs", created_by=cls.owner)
        cls.folder_sub = Folder.objects.create(
            group=cls.group_a, parent=cls.folder_alpha, name="Sub Docs", created_by=cls.owner
        )
        cls.folder_target = Folder.objects.create(group=cls.group_a, name="Target Dest", created_by=cls.owner)
        cls.folder_b = Folder.objects.create(group=cls.group_b, name="Beta Folder", created_by=cls.outsider)

        cls.shared_pdf = make_pdf_bytes("B1 E2E Shared Duplicate Payload")
        cls.mat_owner_dup, cls.ver_owner_dup = SeedFactory.create_material_with_version(
            title="B1 Owner Existing Benchmark",
            uploaded_by=cls.owner,
            groups=[cls.group_a],
            folder=cls.folder_alpha,
            tags="AI, Benchmark",
            record_type=Material.RecordType.PUBLICATION,
            file_name="owner_bench.pdf",
            file_bytes=cls.shared_pdf,
        )
        cls.ver_owner_dup.change_note = "Initial release"
        cls.ver_owner_dup.version_label = "v1-base"
        cls.ver_owner_dup.save(update_fields=["change_note", "version_label"])
        PublicationMetadata.objects.create(
            material=cls.mat_owner_dup,
            authors="Zhang Wei; Li Min",
            journal_name="Nature Robotics",
            publication_year=2026,
            publication_date=date(2026, 5, 1),
        )
        StarredMaterial.objects.create(user=cls.owner, material=cls.mat_owner_dup)

        # Record a material audit entry with both safe field diffs and a secret key to verify scrubbing + rendering
        AuditLog.objects.create(
            actor=cls.owner,
            action="material.edit",
            object_type="Material",
            object_id=str(cls.mat_owner_dup.pk),
            details={
                "before": {"title": "Old Benchmark Title", "tags": "AI"},
                "after": {"title": "B1 Owner Existing Benchmark", "tags": "AI, Benchmark"},
                "api_token": "tok_must_not_leak_in_ui",
            },
        )

        cls.mat_in_sub, _ = SeedFactory.create_material_with_version(
            title="B1 Subfolder Paper",
            uploaded_by=cls.owner,
            groups=[cls.group_a],
            folder=cls.folder_sub,
            tags="Subtag",
            file_name="sub_doc.pdf",
            file_bytes=make_pdf_bytes("B1 Subfolder Doc"),
        )
        cls.mat_unfiled, _ = SeedFactory.create_material_with_version(
            title="B1 Unfiled Triage Item",
            uploaded_by=cls.owner,
            groups=[cls.group_a],
            folder=None,
            tags="Unfiled",
            file_name="unfiled_item.pdf",
            file_bytes=make_pdf_bytes("B1 Unfiled Triage Item"),
        )
        cls.mat_cross, _ = SeedFactory.create_material_with_version(
            title="B1 Cross Group Shared Doc",
            uploaded_by=cls.outsider,
            groups=[cls.group_b, cls.group_a],
            folder=cls.folder_b,
            file_name="cross_shared.pdf",
            file_bytes=make_pdf_bytes("B1 Cross Group Shared"),
        )
        cls.mat_bulk_nojs, _ = SeedFactory.create_material_with_version(
            title="B1 Bulk Organize NoJS Target",
            uploaded_by=cls.owner,
            groups=[cls.group_a],
            folder=cls.folder_alpha,
            tags="InitialTag",
            file_name="bulk_nojs.pdf",
            file_bytes=make_pdf_bytes("B1 Bulk NoJS Target"),
        )
        cls.mat_deleted_owner, _ = SeedFactory.create_material_with_version(
            title="B1 Owner Deleted Item",
            uploaded_by=cls.owner,
            groups=[cls.group_a],
            folder=cls.folder_alpha,
            file_name="deleted_owner.pdf",
            file_bytes=make_pdf_bytes("B1 Owner Deleted Item"),
        )
        cls.mat_deleted_owner.deleted_at = timezone.now()
        cls.mat_deleted_owner.deleted_by = cls.owner
        cls.mat_deleted_owner.save(update_fields=["deleted_at", "deleted_by"])

        cls.mat_deleted_peer, _ = SeedFactory.create_material_with_version(
            title="B1 Peer Hidden Deleted Item",
            uploaded_by=cls.peer,
            groups=[cls.group_a],
            folder=cls.folder_alpha,
            file_name="deleted_peer.pdf",
            file_bytes=make_pdf_bytes("B1 Peer Deleted Item"),
        )
        cls.mat_deleted_peer.deleted_at = timezone.now()
        cls.mat_deleted_peer.deleted_by = cls.peer
        cls.mat_deleted_peer.save(update_fields=["deleted_at", "deleted_by"])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_b1_routes_axe_strict_csp_and_overflow_matrix(self) -> None:
        reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=[
                {"path": "/upload/", "label": "b1-upload"},
                {"path": f"/projects/{self.group_a.pk}/files/", "label": "b1-directory-unfiled"},
                {"path": "/recycle-bin/", "label": "b1-recycle-bin-member"},
                {"path": "/publications/?tags=AI&starred=1", "label": "b1-publications-filtered"},
                {"path": f"/materials/{self.mat_owner_dup.pk}/", "label": "b1-detail-audit-diff"},
            ],
            credentials=(self.owner.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            check_overflow=True,
            use_storage_state=True,
            test_case=self,
        )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)

    def test_b1_playwright_js_and_nojs_end_to_end_flows(self) -> None:
        from library.models import Material

        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        dup_pdf = Path(tmp_dir.name) / "b1_dup_payload.pdf"
        dup_pdf.write_bytes(self.shared_pdf)

        script = (
            r"""
const fs = require("fs");
const axeSrc = helpers.axeSrc || fs.readFileSync(payload.axePath, "utf8");
const waitSettled = """
            + WAIT_FOR_SETTLED_ANIMATIONS_JS
            + r""";
const runChecks = async (page, label) => {
  await helpers.waitForPageReady(page);
  await page.evaluate(axeSrc);
  await page.evaluate(waitSettled);
  const res = await page.evaluate(async () =>
    window.axe.run(document, {
      iframes: false,
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    })
  );
  const blocking = res.violations.filter((v) => ["critical", "serious"].includes(v.impact));
  if (blocking.length) {
    throw new Error(
      `Axe blocking violations on ${label}: ${JSON.stringify(
        blocking.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.slice(0, 2).map((n) => n.html) }))
      )}`
    );
  }
  const inlineViolations = await page.evaluate(() => {
    const styled = document.querySelectorAll('[style]:not([data-file-field="title"])').length;
    let onHandlers = 0;
    for (const el of document.querySelectorAll("*")) {
      for (const attr of el.attributes) {
        if (attr.name.toLowerCase().startsWith("on")) onHandlers += 1;
      }
    }
    return { styled, onHandlers };
  });
  if (inlineViolations.styled > 0 || inlineViolations.onHandlers > 0) {
    throw new Error(`Strict CSP inline violation on ${label}: ${JSON.stringify(inlineViolations)}`);
  }
  const overflow = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  if (overflow.scrollWidth > overflow.innerWidth + 1) {
    throw new Error(`Horizontal overflow on ${label}: ${JSON.stringify(overflow)}`);
  }
};

const errors = [];

// 1) No-JS progressive enhancement flows
const noJsCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, javaScriptEnabled: false });
const noJsPage = await noJsCtx.newPage();
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/login/`, { selector: "#id_username" });
await noJsPage.fill("#id_username", payload.ownerUsername);
await noJsPage.fill("#id_password", payload.password);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('button[type="submit"]')]);

// 1a) No-JS upload duplicate interstitial (3 choices, choose "separate")
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/upload/`, { selector: "#id_files" });
await noJsPage.setInputFiles("#id_files", payload.dupPdfPath);
if (await noJsPage.locator("details.upload-more-details:not([open]) > summary").count()) {
  await noJsPage.click("details.upload-more-details:not([open]) > summary");
}
await noJsPage.fill("#id_title", "B1 NoJS Dup Separate");
await noJsPage.check(`input[name="groups"][value="${payload.groupAId}"]`);
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.upload-layout button[type="submit"]'),
]);
await noJsPage.waitForSelector('.upload-duplicate-interstitial');
const hasToken = await noJsPage.locator('.upload-duplicate-interstitial input[name="pending_upload_token"]').count();
if (hasToken < 1) {
  throw new Error("No-JS duplicate interstitial missing pending_upload_token");
}
const hasMatchLink = await noJsPage
  .locator(`.upload-duplicate-match-links a[href*="/materials/${payload.ownerDupMatId}/"]`)
  .count();
if (hasMatchLink < 1) {
  throw new Error("No-JS duplicate interstitial missing match detail link");
}
const hasNewVerRadio = await noJsPage
  .locator(`input[name="file_0_duplicate_resolution"][value="new_version:${payload.ownerDupMatId}"]`)
  .count();
const hasSepRadio = await noJsPage
  .locator('input[name="file_0_duplicate_resolution"][value="separate"]')
  .count();
if (hasNewVerRadio < 1 || hasSepRadio < 1) {
  throw new Error("No-JS duplicate interstitial missing new_version or separate choice");
}
await noJsPage.check('input[name="file_0_duplicate_resolution"][value="separate"]');
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('.upload-duplicate-interstitial button[type="submit"]'),
]);
if (!noJsPage.url().includes("/batches/")) {
  throw new Error(`No-JS duplicate separate expected /batches/ redirect, got ${noJsPage.url()}`);
}

// 1b) No-JS bulk_materials organize flow
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/?q=B1+Bulk+Organize+NoJS+Target`);
await noJsPage.check(`input[name="materials"][value="${payload.bulkNoJsMatId}"]`);
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.bulk-select-form button[type="submit"]'),
]);
await noJsPage.waitForSelector("form.bulk-organize-form");
await noJsPage.selectOption("#id_tags_mode", "add");
await noJsPage.fill("#id_tags_value", "B1NoJSTag");
await noJsPage.fill("#id_document_date", "2026-06-15");
await noJsPage.selectOption("#id_folder_id", String(payload.targetFolderId));
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.bulk-organize-form button[type="submit"]'),
]);
await noJsPage.waitForSelector(".bulk-organize-summary");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.manage-form button.button.primary[type="submit"]'),
]);
if (!noJsPage.url().endsWith("/")) {
  throw new Error(`No-JS bulk_organize expected / redirect, got ${noJsPage.url()}`);
}

// 1c) No-JS directory unfiled move-to-folder & cross-group split visibility
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/projects/${payload.groupAId}/files/`);
const dirHtmlNoJs = await noJsPage.content();
if (!dirHtmlNoJs.includes("待整理资料") || !dirHtmlNoJs.includes("跨项目共享资料")) {
  throw new Error("Directory missing unfiled or cross-group shared section");
}
await noJsPage.check(`.unfiled-triage-form input[name="materials"][value="${payload.unfiledMatId}"]`);
await noJsPage.selectOption("#unfiled-target-folder", String(payload.targetFolderId));
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('.unfiled-triage-form button[type="submit"]'),
]);
if (!noJsPage.url().includes(`/projects/${payload.groupAId}/files/`)) {
  throw new Error(`No-JS unfiled move unexpected URL: ${noJsPage.url()}`);
}

// 1d) No-JS regular-user /recycle-bin/ restore + own-only isolation + no purge controls
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/recycle-bin/`);
const rbHtml = await noJsPage.content();
if (!rbHtml.includes("B1 Owner Deleted Item")) {
  throw new Error("Regular user missing own deleted item in /recycle-bin/");
}
if (rbHtml.includes("B1 Peer Hidden Deleted Item")) {
  throw new Error("Regular user leaked peer deleted item in /recycle-bin/");
}
if (rbHtml.includes('value="purge_materials"') || rbHtml.includes('value="purge_folder"')) {
  throw new Error("Regular user /recycle-bin/ exposed purge controls");
}
await noJsPage.check(`#recycle-materials-form input[name="materials"][value="${payload.deletedOwnerMatId}"]`);
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('#recycle-materials-form button[name="operation"][value="restore_materials"]'),
]);
await noJsCtx.close();

// 2) JS-enabled Chromium flows using cached storageState for owner
const ownerCtx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || payload.storageState,
});
const ownerPage = await ownerCtx.newPage();
ownerPage.on("pageerror", (e) => errors.push(`owner pageerror: ${e.message}`));
ownerPage.on("console", (m) => { if (m.type() === "error") errors.push(`owner console.error: ${m.text()}`); });

// 2a) Detail page audit diff visibility + scrubbed secret check
await helpers.gotoReady(ownerPage, `${payload.baseUrl}/materials/${payload.ownerDupMatId}/`, {
  selector: "#audit-history-section",
});
const detailHtmlOwner = await ownerPage.content();
if (!detailHtmlOwner.includes("Old Benchmark Title") || detailHtmlOwner.includes("tok_must_not_leak_in_ui")) {
  throw new Error("Detail #audit-history-section missing diff or leaked scrubbed key");
}

// 2b) Check /materials/bulk/ organize & confirm screens with axe-core + Strict CSP + mobile 390x844
await helpers.gotoReady(ownerPage, `${payload.baseUrl}/?q=B1+Bulk+Organize+NoJS+Target`);
await ownerPage.check(`input[name="materials"][value="${payload.bulkNoJsMatId}"]`);
await Promise.all([
  ownerPage.waitForNavigation({ waitUntil: "load" }),
  ownerPage.click('form.bulk-select-form button[type="submit"]'),
]);
await runChecks(ownerPage, "b1-bulk-organize-desktop");
await ownerPage.setViewportSize({ width: 390, height: 844 });
await runChecks(ownerPage, "b1-bulk-organize-mobile");
await ownerPage.setViewportSize({ width: 1280, height: 800 });

await ownerPage.selectOption("#id_tags_mode", "add");
await ownerPage.fill("#id_tags_value", "B1JSTag");
await Promise.all([
  ownerPage.waitForNavigation({ waitUntil: "load" }),
  ownerPage.click('form.bulk-organize-form button[type="submit"]'),
]);
await ownerPage.waitForSelector(".bulk-organize-summary");
await runChecks(ownerPage, "b1-bulk-confirm-desktop");

// 2c) Directory sorting + folder count badge
await helpers.gotoReady(ownerPage, `${payload.baseUrl}/projects/${payload.groupAId}/files/`);
const badgeText = await ownerPage.locator(".folder-count-badge").first().innerText();
if (!badgeText.includes("项")) {
  throw new Error(`Unexpected folder count badge: ${badgeText}`);
}
await ownerPage.selectOption("#directory-sort", "original_name");
await Promise.all([
  ownerPage.waitForNavigation({ waitUntil: "load" }),
  ownerPage.click('form.directory-search button[type="submit"]'),
]);
if (!ownerPage.url().includes("sort=original_name")) {
  throw new Error(`Directory sort failed: ${ownerPage.url()}`);
}

// 2d) JS preflight duplicate check + upgrade as new_version with change_note & version_label
await helpers.gotoReady(ownerPage, `${payload.baseUrl}/upload/`, { selector: "#id_files" });
await ownerPage.setInputFiles("#id_files", payload.dupPdfPath);
await ownerPage.waitForSelector('.file-metadata-row [data-file-field="title"]');
await ownerPage.check(`input[name="groups"][value="${payload.groupAId}"]`);
if (await ownerPage.locator("details.upload-more-details:not([open]) > summary").count()) {
  await ownerPage.click("details.upload-more-details:not([open]) > summary");
}
await ownerPage.fill("#id_change_note", "JS v2 E2E note");
await ownerPage.fill("#id_version_label", "E2E-v2");
await ownerPage.click("#upload-submit-btn");
await ownerPage.waitForSelector("#upload-duplicate-panel:not([hidden])");
await runChecks(ownerPage, "b1-upload-dup-panel-desktop");
await ownerPage.check(`#upload-duplicate-list input[type="radio"][value="new_version:${payload.ownerDupMatId}"]`);
await Promise.all([
  ownerPage.waitForNavigation({ waitUntil: "load" }),
  ownerPage.click("#upload-submit-btn"),
]);
await ownerPage.waitForFunction((mid) => window.location.pathname.includes(`/materials/${mid}/`), payload.ownerDupMatId);
const upgradedHtml = await ownerPage.content();
if (!upgradedHtml.includes("JS v2 E2E note") || !upgradedHtml.includes("E2E-v2")) {
  throw new Error("Upgraded material detail page missing change_note or version_label");
}
await ownerCtx.close();

// 3) Peer user context: detail hides #audit-history-section & duplicate upload omits new_version
const peerCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const peerPage = await peerCtx.newPage();
peerPage.on("pageerror", (e) => errors.push(`peer pageerror: ${e.message}`));
peerPage.on("console", (m) => { if (m.type() === "error") errors.push(`peer console.error: ${m.text()}`); });

await helpers.gotoReady(peerPage, `${payload.baseUrl}/login/`, { selector: "#id_username" });
await peerPage.fill("#id_username", payload.peerUsername);
await peerPage.fill("#id_password", payload.password);
await Promise.all([peerPage.waitForNavigation({ waitUntil: "load" }), peerPage.click('button[type="submit"]')]);

await helpers.gotoReady(peerPage, `${payload.baseUrl}/materials/${payload.ownerDupMatId}/`);
if ((await peerPage.locator("#audit-history-section").count()) > 0) {
  throw new Error("Non-manager peer should not see #audit-history-section");
}

await helpers.gotoReady(peerPage, `${payload.baseUrl}/upload/`, { selector: "#id_files" });
await peerPage.setInputFiles("#id_files", payload.dupPdfPath);
await peerPage.waitForSelector('.file-metadata-row [data-file-field="title"]');
await peerPage.check(`input[name="groups"][value="${payload.groupAId}"]`);
await peerPage.click("#upload-submit-btn");
await peerPage.waitForSelector("#upload-duplicate-panel:not([hidden])");
if ((await peerPage.locator(`#upload-duplicate-list input[type="radio"][value="new_version:${payload.ownerDupMatId}"]`).count()) > 0) {
  throw new Error("Non-manager peer should not see new_version option in JS duplicate panel");
}
if ((await peerPage.locator('#upload-duplicate-list input[type="radio"][value="separate"]').count()) < 1) {
  throw new Error("Non-manager peer missing separate option in JS duplicate panel");
}
await peerCtx.close();

if (errors.length) {
  throw new Error(`Console/page errors: ${errors.join(" | ")}`);
}
return { ok: true };
"""
        )

        res = run_playwright_script(
            self,
            script,
            {
                "baseUrl": self.server.base_url,
                "ownerUsername": self.owner.username,
                "peerUsername": self.peer.username,
                "password": DEFAULT_E2E_PASSWORD,
                "groupAId": self.group_a.pk,
                "targetFolderId": self.folder_target.pk,
                "ownerDupMatId": self.mat_owner_dup.pk,
                "unfiledMatId": self.mat_unfiled.pk,
                "bulkNoJsMatId": self.mat_bulk_nojs.pk,
                "deletedOwnerMatId": self.mat_deleted_owner.pk,
                "dupPdfPath": str(dup_pdf),
                "axePath": str(AXE_MIN_JS_PATH),
            },
            include_axe=True,
            credentials=(self.owner.username, DEFAULT_E2E_PASSWORD),
            use_storage_state=True,
            timeout=180.0,
        )
        self.assertTrue(res.get("ok"))

        self.mat_bulk_nojs.refresh_from_db()
        self.assertIn("B1NoJSTag", self.mat_bulk_nojs.tags)
        self.assertEqual(self.mat_bulk_nojs.folder_id, self.folder_target.pk)
        self.assertEqual(self.mat_bulk_nojs.document_date, date(2026, 6, 15))

        self.mat_unfiled.refresh_from_db()
        self.assertEqual(self.mat_unfiled.folder_id, self.folder_target.pk)

        self.mat_deleted_owner.refresh_from_db()
        self.assertIsNone(self.mat_deleted_owner.deleted_at)

        self.mat_owner_dup.refresh_from_db()
        self.assertEqual(self.mat_owner_dup.current_version.version_number, 2)
        self.assertEqual(self.mat_owner_dup.current_version.change_note, "JS v2 E2E note")
        self.assertEqual(self.mat_owner_dup.current_version.version_label, "E2E-v2")
        self.assertTrue(Material.objects.filter(title="B1 NoJS Dup Separate").exists())


if __name__ == "__main__":
    unittest.main()
