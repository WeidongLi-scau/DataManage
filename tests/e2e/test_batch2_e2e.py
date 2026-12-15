"""Opaque-box E2E + Playwright + axe-core tests for Batch 2 governance & security flows."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from tests.e2e.a11y_axe import AXE_MIN_JS_PATH, WAIT_FOR_SETTLED_ANIMATIONS_JS
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
)
from tests.e2e.test_system_adaptation_e2e import run_node_playwright

ensure_e2e_django()


class Batch2GovernanceE2ETests(unittest.TestCase):
    """End-to-end verification of Manager Option 1, boundaries, is_staff guard, confirm_public, and audit diffs."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.superuser = SeedFactory.create_user(
            "b2_e2e_su",
            password=DEFAULT_E2E_PASSWORD,
            is_superuser=True,
            first_name="超",
            last_name="王",
            must_change_password=False,
        )
        cls.staff_a = SeedFactory.create_user(
            "b2_e2e_staff_a",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="甲",
            last_name="管",
            must_change_password=False,
        )
        cls.staff_b = SeedFactory.create_user(
            "b2_e2e_staff_b",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="乙",
            last_name="管",
            must_change_password=False,
        )
        cls.mgr_only = SeedFactory.create_user(
            "b2_e2e_mgr_only",
            password=DEFAULT_E2E_PASSWORD,
            first_name="人",
            last_name="负",
            must_change_password=False,
        )
        cls.member_a = SeedFactory.create_user(
            "b2_e2e_member_a",
            password=DEFAULT_E2E_PASSWORD,
            first_name="员",
            last_name="成",
            must_change_password=False,
        )

        cls.group_a = SeedFactory.create_group(
            "B2 E2E 课题组甲",
            members=[cls.member_a],
            managers=[cls.mgr_only],
        )
        cls.group_b = SeedFactory.create_group(
            "B2 E2E 课题组乙",
            members=[cls.member_a],
        )
        cls.pub_group = SeedFactory.seed_public_group("B2 E2E 公共资料")

        cls.folder_same = SeedFactory.create_folder(cls.group_a, "B2_SameFolder", created_by=cls.member_a)
        cls.mat_same, _ = SeedFactory.create_material_with_version(
            title="B2 E2E Same Group Doc",
            uploaded_by=cls.member_a,
            groups=[cls.group_a],
            folder=cls.folder_same,
            file_name="same.pdf",
            file_bytes=make_pdf_bytes("B2 Same Group"),
        )
        cls.mat_cross, _ = SeedFactory.create_material_with_version(
            title="B2 E2E Cross Group Doc",
            uploaded_by=cls.member_a,
            groups=[cls.group_a, cls.group_b],
            file_name="cross.pdf",
            file_bytes=make_pdf_bytes("B2 Cross Group"),
        )
        cls.mat_private, _ = SeedFactory.create_material_with_version(
            title="B2 E2E Private For Public Confirm",
            uploaded_by=cls.mgr_only,
            groups=[cls.group_a],
            file_name="priv_confirm.pdf",
            file_bytes=make_pdf_bytes("B2 Private Confirm"),
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_http_governance_boundaries_and_staff_horizontal_guard(self) -> None:
        from django.utils import timezone

        from library.models import ArchiveGroup, AuditLog, Folder, Material

        staff_client = self.server.make_client()
        mgr_client = self.server.make_client()
        member_client = self.server.make_client()
        try:
            staff_client.login(self.staff_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            mgr_client.login(self.mgr_only.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            member_client.login(self.member_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # 1) /manage/users/ shows 负责人 badge, searches managers, shows 同级管理员 guard on staff_b
            users_resp = staff_client.get("/manage/users/", params={"q": "B2 E2E 课题组甲"})
            self.assertEqual(users_resp.status_code, 200)
            self.assertIn(self.mgr_only.username, users_resp.text)
            self.assertIn("负责人", users_resp.text)

            all_users_resp = staff_client.get("/manage/users/")
            self.assertIn(self.staff_b.username, all_users_resp.text)
            self.assertIn("同级管理员（仅超管可改）", all_users_resp.text)
            self.assertNotIn(f"/manage/users/{self.staff_b.pk}/", all_users_resp.text)
            self.assertEqual(
                staff_client.get(f"/manage/users/{self.staff_b.pk}/", allow_redirects=False).status_code, 404
            )
            self.assertEqual(
                staff_client.post(
                    f"/manage/users/{self.staff_b.pk}/reset-password/",
                    data={},
                    allow_redirects=False,
                    csrf_from="/manage/users/",
                ).status_code,
                404,
            )

            # 2) Public group metadata editable while keeping is_public/is_active/members/managers protected
            pub_res = staff_client.post(
                f"/manage/groups/{self.pub_group.pk}/",
                data={"name": "B2 公共资料已更名", "description": "公开说明", "is_active": ""},
                allow_redirects=False,
                csrf_from=f"/manage/groups/{self.pub_group.pk}/",
            )
            self.assertEqual(pub_res.status_code, 302)
            self.pub_group.refresh_from_db()
            self.assertEqual(self.pub_group.name, "B2 公共资料已更名")
            self.assertTrue(self.pub_group.is_public)
            self.assertTrue(self.pub_group.is_active)

            # Option 1 group creation via /manage/groups/
            opt1_res = staff_client.post(
                "/manage/groups/",
                data={
                    "name": "B2 E2E Option1 Group",
                    "members": [str(self.member_a.pk)],
                    "managers": [str(self.mgr_only.pk)],
                    "is_active": "on",
                },
                allow_redirects=False,
                csrf_from="/manage/groups/",
            )
            self.assertEqual(opt1_res.status_code, 302)
            opt1_g = ArchiveGroup.objects.get(name="B2 E2E Option1 Group")
            self.assertFalse(opt1_g.members.filter(pk=self.mgr_only.pk).exists())
            self.assertTrue(opt1_g.managers.filter(pk=self.mgr_only.pk).exists())

            # 3) Regular member & manager recycle-bin + folder_restore + cross-group isolation
            self.assertIn('href="/recycle-bin/"', member_client.get("/").text)
            rb_member = member_client.get("/recycle-bin/")
            self.assertEqual(rb_member.status_code, 200)
            self.assertNotIn('value="purge_folder"', rb_member.text)
            self.assertNotIn('value="purge_materials"', rb_member.text)
            self.assertEqual(
                member_client.post(
                    "/recycle-bin/batch/",
                    data={"operation": "purge_materials", "materials": [str(self.mat_same.pk)]},
                    allow_redirects=False,
                    csrf_from="/recycle-bin/",
                ).status_code,
                404,
            )
            self.assertIn('href="/recycle-bin/"', mgr_client.get("/").text)

            del_folder = mgr_client.post(
                f"/projects/{self.group_a.pk}/folders/{self.folder_same.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/projects/{self.group_a.pk}/files/{self.folder_same.pk}/",
            )
            self.assertEqual(del_folder.status_code, 302)
            self.folder_same.refresh_from_db()
            self.assertIsNotNone(self.folder_same.deleted_at)

            # Simulate staff soft-deleting cross-group doc
            self.mat_cross.deleted_at = timezone.now()
            self.mat_cross.deleted_by = self.staff_a
            self.mat_cross.save(update_fields=["deleted_at", "deleted_by"])

            rb_mgr = mgr_client.get("/recycle-bin/")
            self.assertEqual(rb_mgr.status_code, 200)
            self.assertIn("B2_SameFolder", rb_mgr.text)
            self.assertNotIn("B2 E2E Cross Group Doc", rb_mgr.text)
            self.assertNotIn('value="purge_folder"', rb_mgr.text)
            self.assertNotIn('value="purge_materials"', rb_mgr.text)

            self.assertEqual(
                mgr_client.post(
                    f"/materials/{self.mat_cross.pk}/restore/",
                    data={},
                    allow_redirects=False,
                    csrf_from="/recycle-bin/",
                ).status_code,
                404,
            )
            self.assertEqual(
                mgr_client.post(
                    f"/folders/{self.folder_same.pk}/restore/",
                    data={},
                    allow_redirects=False,
                    csrf_from="/recycle-bin/",
                ).status_code,
                302,
            )
            self.folder_same.refresh_from_db()
            self.assertIsNone(self.folder_same.deleted_at)

            # Audit log records group.managers.update
            self.assertTrue(AuditLog.objects.filter(action="group.managers.update", object_id=str(opt1_g.pk)).exists())
            # Clean up temporary deleted marker
            self.mat_cross.deleted_at = None
            self.mat_cross.deleted_by = None
            self.mat_cross.save(update_fields=["deleted_at", "deleted_by"])
            Folder.objects.filter(pk=self.folder_same.pk).update(deleted_at=None)
            Material.objects.filter(pk=self.mat_same.pk).update(deleted_at=None)
        finally:
            staff_client.close()
            mgr_client.close()
            member_client.close()

    def test_playwright_nojs_js_queue_csp_axe_and_mobile_overflow(self) -> None:
        from library.models import Material

        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        tmp_pdf = Path(tmp_dir.name) / "b2_e2e_queue.pdf"
        tmp_pdf.write_bytes(make_pdf_bytes("Playwright Batch2 Queue Upload"))
        tmp_js_pdf = Path(tmp_dir.name) / "b2_e2e_js_queue.pdf"
        tmp_js_pdf.write_bytes(make_pdf_bytes("Playwright Batch2 JS Queue Upload Unique"))
        mat_bulk_nojs, _ = SeedFactory.create_material_with_version(
            title="B2 E2E Bulk Private NoJS",
            uploaded_by=self.mgr_only,
            groups=[self.group_a],
            file_name="bulk_priv_nojs.pdf",
            file_bytes=make_pdf_bytes("B2 Bulk Private NoJS"),
        )
        mat_bulk_axe, _ = SeedFactory.create_material_with_version(
            title="B2 E2E Bulk Private Axe",
            uploaded_by=self.mgr_only,
            groups=[self.group_a],
            file_name="bulk_priv_axe.pdf",
            file_bytes=make_pdf_bytes("B2 Bulk Private Axe"),
        )

        script = (
            r"""
const fs = require("fs");
const axeSrc = fs.readFileSync(payload.axePath, "utf8");
const waitSettled = """
            + WAIT_FOR_SETTLED_ANIMATIONS_JS
            + r""";
const runChecks = async (page, label) => {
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

// 1) No-JS progressive enhancement: upload + edit_material confirm_public works with JS disabled
const noJsCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, javaScriptEnabled: false });
const noJsPage = await noJsCtx.newPage();
await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await noJsPage.fill("#id_username", payload.mgrUsername);
await noJsPage.fill("#id_password", payload.password);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('button[type="submit"]')]);

await noJsPage.goto(`${payload.baseUrl}/upload/`, { waitUntil: "load" });
await noJsPage.setInputFiles("#id_files", payload.pdfPath);
if (await noJsPage.locator("details.upload-more-details:not([open]) > summary").count()) {
  await noJsPage.click("details.upload-more-details:not([open]) > summary");
}
await noJsPage.fill("#id_title", "B2 NoJS Public Upload");
await noJsPage.check(`input[name="groups"][value="${payload.pubGroupId}"]`);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('form.upload-layout button[type="submit"]')]);
const noJsUploadWarn = await noJsPage.locator("#public-confirm-box").isVisible();
if (!noJsUploadWarn) {
  throw new Error("No-JS upload did not show #public-confirm-box");
}
const preservedTitle = await noJsPage.inputValue("#id_title");
if (preservedTitle !== "B2 NoJS Public Upload") {
  throw new Error(`No-JS upload lost preserved title: ${preservedTitle}`);
}
await noJsPage.setInputFiles("#id_files", payload.pdfPath);
await noJsPage.check("#id_confirm_public");
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('form.upload-layout button[type="submit"]')]);
if (!noJsPage.url().includes("/batches/") && !noJsPage.url().endsWith("/")) {
  throw new Error(`No-JS confirmed upload unexpected URL: ${noJsPage.url()}`);
}

await noJsPage.goto(`${payload.baseUrl}/materials/${payload.privMatId}/edit/`, { waitUntil: "load" });
await noJsPage.check(`input[name="groups"][value="${payload.pubGroupId}"]`);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('form.material-fields-form button[type="submit"]')]);
const noJsEditAlert = await noJsPage.locator('#public-confirm-box[role="alert"]').isVisible();
if (!noJsEditAlert) {
  throw new Error("No-JS edit_material did not show #public-confirm-box");
}
await noJsPage.check("#id_confirm_public");
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('form.material-fields-form button[type="submit"]')]);
if (!noJsPage.url().includes(`/materials/${payload.privMatId}/`)) {
  throw new Error(`No-JS confirmed edit unexpected URL: ${noJsPage.url()}`);
}

// 1b) No-JS bulk_materials confirm_public: blocked without checkbox, succeeds with checkbox
await noJsPage.goto(`${payload.baseUrl}/?q=B2+E2E+Bulk+Private+NoJS`, { waitUntil: "load" });
await noJsPage.check(`input[name="materials"][value="${payload.bulkNoJsMatId}"]`);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('form.bulk-select-form button[type="submit"]')]);
await noJsPage.selectOption("#id_groups_mode", "add");
await noJsPage.check(`input[name="group_ids"][value="${payload.pubGroupId}"]`);
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.bulk-organize-form button[type="submit"]'),
]);
if (!(await noJsPage.locator("#id_confirm_public").isVisible())) {
  throw new Error("No-JS bulk_materials confirm screen did not render #id_confirm_public");
}
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('form button.button.primary[type="submit"]')]);
if (!(await noJsPage.locator('.alert.error[role="alert"]').isVisible()) || !(await noJsPage.locator("#id_confirm_public").isVisible())) {
  throw new Error("No-JS bulk_materials allowed confirmed=yes without confirm_public=yes");
}
await noJsPage.check("#id_confirm_public");
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('form button.button.primary[type="submit"]')]);
if (!noJsPage.url().endsWith("/")) {
  throw new Error(`No-JS bulk_materials confirmed unexpected URL: ${noJsPage.url()}`);
}
await noJsCtx.close();

// 2) JS-enabled Chromium: queue-preserving upload confirmation + staff pages axe & mobile 390x844
const mgrCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const mgrPage = await mgrCtx.newPage();
mgrPage.on("pageerror", (e) => errors.push(e.message));
mgrPage.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });

await mgrPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await mgrPage.fill("#id_username", payload.mgrUsername);
await mgrPage.fill("#id_password", payload.password);
await Promise.all([mgrPage.waitForNavigation({ waitUntil: "load" }), mgrPage.click('button[type="submit"]')]);

await mgrPage.goto(`${payload.baseUrl}/upload/`, { waitUntil: "load" });
await mgrPage.setInputFiles("#id_files", payload.jsPdfPath);
await mgrPage.waitForSelector('.file-metadata-row [data-file-field="title"]');
await mgrPage.fill('.file-metadata-row [data-file-field="title"]', "B2 JS Queue Public Upload");
await mgrPage.check(`input[name="groups"][value="${payload.pubGroupId}"]`);
await mgrPage.waitForSelector("#public-confirm-box:not([hidden])");
await mgrPage.click('form.upload-layout button[type="submit"]');
await mgrPage.waitForSelector('#public-confirm-box [data-server-field-error="1"]');
const queuedCount = await mgrPage.locator("#per-file-metadata .file-metadata-row").count();
if (queuedCount !== 1) {
  throw new Error(`Expected queued file to be preserved on confirm_public block, got ${queuedCount}`);
}
await runChecks(mgrPage, "upload-public-confirm-desktop");

// Check confirm_public and submit cleanly WITHOUT re-selecting the file
await mgrPage.check("#id_confirm_public");
await Promise.all([mgrPage.waitForNavigation({ waitUntil: "load" }), mgrPage.click('form.upload-layout button[type="submit"]')]);
if (!mgrPage.url().includes("/batches/") && !mgrPage.url().endsWith("/")) {
  throw new Error(`JS queue upload failed to complete: ${mgrPage.url()}`);
}

await mgrPage.goto(`${payload.baseUrl}/publications/import-bib/`, { waitUntil: "load" });
await runChecks(mgrPage, "import-bib-desktop");
await mgrPage.goto(`${payload.baseUrl}/recycle-bin/`, { waitUntil: "load" });
await runChecks(mgrPage, "recycle-bin-manager-desktop");

// Verify bulk_materials confirm_public checkbox screen against Strict CSP, axe-core, and 390x844 mobile overflow
await mgrPage.goto(`${payload.baseUrl}/?q=B2+E2E+Bulk+Private+Axe`, { waitUntil: "load" });
await mgrPage.check(`input[name="materials"][value="${payload.bulkAxeMatId}"]`);
await Promise.all([mgrPage.waitForNavigation({ waitUntil: "load" }), mgrPage.click('form.bulk-select-form button[type="submit"]')]);
await mgrPage.selectOption("#id_groups_mode", "add");
await mgrPage.check(`input[name="group_ids"][value="${payload.pubGroupId}"]`);
await Promise.all([
  mgrPage.waitForNavigation({ waitUntil: "load" }),
  mgrPage.click('form.bulk-organize-form button[type="submit"]'),
]);
await mgrPage.waitForSelector("#id_confirm_public");
await runChecks(mgrPage, "bulk-public-confirm-desktop");
await mgrPage.setViewportSize({ width: 390, height: 844 });
await runChecks(mgrPage, "bulk-public-confirm-mobile");
await mgrCtx.close();

// 3) Staff pages across Light desktop, Dark desktop, and 390x844 mobile
for (const cfg of [
  { name: "light-desktop", viewport: { width: 1280, height: 800 }, scheme: "light" },
  { name: "dark-desktop", viewport: { width: 1280, height: 800 }, scheme: "dark" },
  { name: "mobile-light", viewport: { width: 390, height: 844 }, scheme: "light" },
  { name: "mobile-dark", viewport: { width: 390, height: 844 }, scheme: "dark" },
]) {
  const ctx = await browser.newContext({ viewport: cfg.viewport, colorScheme: cfg.scheme });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });

  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
  await page.fill("#id_username", payload.staffUsername);
  await page.fill("#id_password", payload.password);
  await Promise.all([page.waitForNavigation({ waitUntil: "load" }), page.click('button[type="submit"]')]);

  for (const [slug, path] of [
    ["manage-users", "/manage/users/"],
    ["manage-groups", "/manage/groups/"],
    ["manage-group-public", `/manage/groups/${payload.pubGroupId}/`],
    ["manage-audit", "/manage/audit/"],
    ["recycle-bin", "/recycle-bin/"],
    ["material-edit", `/materials/${payload.privMatId}/edit/`],
  ]) {
    await page.goto(`${payload.baseUrl}${path}`, { waitUntil: "load" });
    await runChecks(page, `${slug}-${cfg.name}`);
  }
  await ctx.close();
}

if (errors.length) {
  throw new Error(`Console/page errors: ${errors.join(" | ")}`);
}
return { ok: true };
"""
        )

        res = run_node_playwright(
            self,
            script,
            {
                "baseUrl": self.server.base_url,
                "mgrUsername": self.mgr_only.username,
                "staffUsername": self.staff_a.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pubGroupId": self.pub_group.pk,
                "privMatId": self.mat_private.pk,
                "bulkNoJsMatId": mat_bulk_nojs.pk,
                "bulkAxeMatId": mat_bulk_axe.pk,
                "pdfPath": str(tmp_pdf),
                "jsPdfPath": str(tmp_js_pdf),
                "axePath": str(AXE_MIN_JS_PATH),
            },
            timeout=180,
        )
        self.assertTrue(res.get("ok"))
        self.assertTrue(Material.objects.filter(title="B2 NoJS Public Upload").exists())
        self.assertTrue(Material.objects.filter(title="B2 JS Queue Public Upload").exists())
        mat_bulk_nojs.refresh_from_db()
        self.assertTrue(mat_bulk_nojs.groups.filter(pk=self.pub_group.pk).exists())


if __name__ == "__main__":
    unittest.main()
