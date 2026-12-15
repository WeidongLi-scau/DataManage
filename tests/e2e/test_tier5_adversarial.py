"""Opaque-box E2E tests for Tier 5: Adversarial Edge Cases, Recovery & Concurrency Conflicts."""

from __future__ import annotations

import base64
import unittest

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
)
from tests.e2e.test_f8_ui_playwright import _run_chromium_scenario

ensure_e2e_django()


class Tier5AdversarialHttpTests(unittest.TestCase):
    """Tier 5 HTTP adversarial tests: cross-tab stale conflicts & malformed upload/restore payloads."""

    def test_t5_stale_material_and_malformed_upload_restore(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            staff = SeedFactory.create_user("t5_staff", is_staff=True, must_change_password=False)
            owner = SeedFactory.create_user("t5_owner", must_change_password=False)
            grp_a = SeedFactory.create_group("T5 Group A", members=[staff, owner], managers=[staff])
            grp_b = SeedFactory.create_group("T5 Group B", members=[staff, owner], managers=[staff])
            fld_a = SeedFactory.create_folder(grp_a, "T5_FolderA", created_by=owner)
            fld_b = SeedFactory.create_folder(grp_b, "T5_FolderB", created_by=owner)
            mat, _ = SeedFactory.create_material_with_version(
                title="T5 Stale Target",
                uploaded_by=owner,
                groups=[grp_a],
                folder=fld_a,
                file_name="stale.pdf",
                file_bytes=make_pdf_bytes("Stale target"),
            )

            tab1 = srv.make_client()
            tab2 = srv.make_client()
            self.addCleanup(tab1.close)
            self.addCleanup(tab2.close)
            tab1.login(owner.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            tab2.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            self.assertEqual(tab1.get(f"/materials/{mat.pk}/edit/").status_code, 200)
            self.assertEqual(tab1.get(f"/materials/{mat.pk}/").status_code, 200)
            self.assertEqual(
                tab2.post(
                    f"/materials/{mat.pk}/delete/",
                    data={},
                    csrf_from=f"/materials/{mat.pk}/",
                    allow_redirects=False,
                ).status_code,
                302,
            )

            self.assertEqual(
                tab1.post(
                    f"/materials/{mat.pk}/edit/",
                    data={"record_type": "material", "title": "After Delete", "groups": [str(grp_a.pk)]},
                    csrf_from=None,
                    allow_redirects=False,
                ).status_code,
                404,
            )
            self.assertEqual(
                tab1.post_multipart(
                    f"/materials/{mat.pk}/replace/",
                    files={"file": ("new.pdf", make_pdf_bytes("new"), "application/pdf")},
                    csrf_from=None,
                    allow_redirects=False,
                ).status_code,
                404,
            )
            self.assertEqual(
                tab1.post(
                    f"/materials/{mat.pk}/delete/",
                    data={},
                    csrf_from=None,
                    allow_redirects=False,
                ).status_code,
                404,
            )

            # Malformed upload relative_paths & file_0_document_date
            bad_json = tab1.upload_files(
                files=[("files", ("a.pdf", make_pdf_bytes("a"), "application/pdf"))],
                data={"record_type": "material", "groups": [str(grp_a.pk)], "relative_paths": "{bad-json"},
                allow_redirects=False,
            )
            self.assertEqual(bad_json.status_code, 200)
            self.assertIn("上传路径格式无效", bad_json.text)

            bad_len = tab1.upload_files(
                files=[("files", ("a.pdf", make_pdf_bytes("a"), "application/pdf"))],
                relative_paths=["a.pdf", "b.pdf"],
                data={"record_type": "material", "groups": [str(grp_a.pk)]},
                allow_redirects=False,
            )
            self.assertEqual(bad_len.status_code, 200)
            self.assertIn("上传文件与目录路径数量不一致", bad_len.text)

            bad_date = tab1.upload_files(
                files=[("files", ("a.pdf", make_pdf_bytes("a"), "application/pdf"))],
                data={"record_type": "material", "groups": [str(grp_a.pk)], "file_0_document_date": "2025-99-99"},
                allow_redirects=False,
            )
            self.assertEqual(bad_date.status_code, 200)
            self.assertIn("资料日期格式无效", bad_date.text)

            # Malformed folder_restore parent (non-int and cross-group)
            self.assertEqual(
                tab2.post(
                    f"/projects/{grp_a.pk}/folders/{fld_a.pk}/delete/",
                    data={},
                    csrf_from=f"/projects/{grp_a.pk}/files/{fld_a.pk}/",
                    allow_redirects=False,
                ).status_code,
                302,
            )
            self.assertEqual(
                tab2.post(
                    f"/folders/{fld_a.pk}/restore/",
                    data={"name": "T5_FolderA", "parent": "abc"},
                    csrf_from=f"/folders/{fld_a.pk}/restore/",
                    allow_redirects=False,
                ).status_code,
                404,
            )
            self.assertEqual(
                tab2.post(
                    f"/folders/{fld_a.pk}/restore/",
                    data={"name": "T5_FolderA", "parent": str(fld_b.pk)},
                    csrf_from=f"/folders/{fld_a.pk}/restore/",
                    allow_redirects=False,
                ).status_code,
                404,
            )


class Tier5AdversarialBrowserTests(unittest.TestCase):
    """Tier 5 Chromium tests: hidden-control bug regression, XHR 413/500/abort, copy, search-filters, non-JS delete, all 6 tables."""

    def test_t5_browser_adversarial_flows(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            staff = SeedFactory.create_user("t5_pw_staff", is_staff=True, must_change_password=False)
            grp_a = SeedFactory.create_group("T5 PW Group A", members=[staff], managers=[staff])
            grp_b = SeedFactory.create_group("T5 PW Group B", members=[staff], managers=[staff])
            fld_a = SeedFactory.create_folder(grp_a, "T5PW_A", created_by=staff)
            col_b = SeedFactory.create_collection("T5PW Col B", groups=[grp_b], created_by=staff)
            mat, _ = SeedFactory.create_material_with_version(
                title="T5PW Edit & NonJS Delete",
                uploaded_by=staff,
                groups=[grp_a],
                folder=fld_a,
                file_name="t5pw.pdf",
                file_bytes=make_pdf_bytes("T5PW"),
            )
            pdf_b64 = base64.b64encode(make_pdf_bytes("T5PW Upload")).decode("ascii")
            xhr_pdf_b64 = base64.b64encode(make_pdf_bytes("T5PW XHR Recovery Unique")).decode("ascii")

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('button[type="submit"]')]);

// 1) BUG-1 regression: invalid URL / out-of-range year in hidden #publication-fields must NOT block material upload or edit,
//    and #id_document_date must be disabled when publication is active
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles("#id_files", { name: "bug1_upload.pdf", mimeType: "application/pdf", buffer: Buffer.from(payload.pdfBase64, "base64") });
if (await page.locator("details.upload-more-details:not([open]) > summary").count()) {
  await page.click("details.upload-more-details:not([open]) > summary");
}
await page.selectOption("#id_record_type", "publication");
const pubState = await page.evaluate(() => ({
  docDateDisabled: document.querySelector("#id_document_date").disabled,
  urlDisabled: document.querySelector("#id_url").disabled,
}));
if (!pubState.docDateDisabled || pubState.urlDisabled) {
  throw new Error(`Unexpected disabled state in publication mode: ${JSON.stringify(pubState)}`);
}
await page.fill("#id_url", "not-a-valid-url");
await page.fill("#id_publication_year", "1400");
await page.selectOption("#id_record_type", "material");
const matState = await page.evaluate(() => ({
  docDateDisabled: document.querySelector("#id_document_date").disabled,
  urlDisabled: document.querySelector("#id_url").disabled,
}));
if (matState.docDateDisabled || !matState.urlDisabled) {
  throw new Error(`Unexpected disabled state in material mode: ${JSON.stringify(matState)}`);
}
await page.check(`input[name="groups"][value="${payload.grpAId}"]`);
await Promise.all([
  page.waitForURL(/\/batches\/\d+\/?$/, { timeout: 10000 }),
  page.click('.material-fields-form button[type="submit"]'),
]);
const batchPath = new URL(page.url()).pathname;

await page.goto(`${payload.baseUrl}/materials/${payload.matId}/edit/`, { waitUntil: "networkidle" });
await page.selectOption("#id_record_type", "publication");
await page.fill("#id_url", "not-a-valid-url");
await page.fill("#id_publication_year", "1400");
await page.selectOption("#id_record_type", "material");
await Promise.all([
  page.waitForURL(new RegExp(`/materials/${payload.matId}/$`), { timeout: 10000 }),
  page.click('.material-fields-form button[type="submit"]'),
]);

// 2) XHR 413/500/abort + server validation recovery keeping per-file metadata edits
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles("#id_files", { name: "xhr_keep.pdf", mimeType: "application/pdf", buffer: Buffer.from(payload.xhrPdfBase64, "base64") });
await page.fill("#id_file_0_title", "T5保留标题");
await page.check(`input[name="groups"][value="${payload.grpAId}"]`);

let mode = "413";
await page.route("**/upload/", async (route) => {
  if (route.request().method() !== "POST") return route.continue();
  if (mode === "413") return route.fulfill({ status: 413, body: "Too Large" });
  if (mode === "500") return route.fulfill({ status: 500, body: "Server Error" });
  if (mode === "abort") return route.abort("failed");
  return route.continue();
});
for (const m of ["413", "500", "abort"]) {
  mode = m;
  await page.click('.material-fields-form button[type="submit"]');
  await page.waitForSelector(".alert.error[data-upload-alert]");
  const state = await page.evaluate(() => ({
    disabled: document.querySelector('.material-fields-form button[type="submit"]').disabled,
    rows: document.querySelectorAll("#per-file-metadata .file-metadata-row").length,
    title: document.querySelector("#id_file_0_title").value,
  }));
  if (state.disabled || state.rows !== 1 || state.title !== "T5保留标题") {
    throw new Error(`XHR ${m} recovery broken: ${JSON.stringify(state)}`);
  }
}
mode = "pass";
if (await page.locator("details.upload-more-details:not([open]) > summary").count()) {
  await page.click("details.upload-more-details:not([open]) > summary");
}
await page.check(`input[name="collections"][value="${payload.colBId}"]`);
await page.click('.material-fields-form button[type="submit"]');
await page.waitForSelector("[data-server-field-error]");
await page.uncheck(`input[name="collections"][value="${payload.colBId}"]`);
await Promise.all([
  page.waitForURL(/\/batches\/\d+\/?$/, { timeout: 10000 }),
  page.click('.material-fields-form button[type="submit"]'),
]);
if (!(await page.textContent("main")).includes("T5保留标题")) {
  throw new Error("Per-file custom title lost after server validation recovery");
}

// 3) command="--copy" + fallback on /manage/users/
await page.goto(`${payload.baseUrl}/manage/users/`, { waitUntil: "networkidle" });
const createDisclosureSummary = page.locator("details.manage-create-disclosure:not([open]) > summary");
if (await createDisclosureSummary.count()) {
  await createDisclosureSummary.click();
}
await page.fill("#id_username", "t5_copy_user");
await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('.manage-form button[type="submit"]')]);
await page.evaluate(() => {
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: () => Promise.reject(new Error("PlainHTTP")) },
    configurable: true,
  });
});
await page.click(".copy-button");
await page.waitForTimeout(80);
await page.click(".copy-button");
await page.waitForTimeout(80);
const copyText = await page.textContent(".copy-status");
if (!copyText.includes("已复制账号与密码") || !copyText.includes("\u00A0")) {
  throw new Error(`Copy fallback/repeat status unexpected: ${JSON.stringify(copyText)}`);
}

// 4) search-filters.js group switch reset
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await page.selectOption("#search-group", payload.grpAId);
await page.selectOption("#search-folder", payload.fldAId);
await page.selectOption("#search-group", payload.grpBId);
const sf = await page.evaluate(() => ({
  val: document.querySelector("#search-folder").value,
  hidden: document.querySelector("#folder-filter-status").hidden,
}));
if (sf.val !== "" || sf.hidden) throw new Error(`search-filters.js reset failed: ${JSON.stringify(sf)}`);
await ctx.close();

// 5) All 6 .manage-table routes at 320x640
const mobCtx = await browser.newContext({ viewport: { width: 320, height: 640 }, hasTouch: true });
const mobPage = await mobCtx.newPage();
await mobPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await mobPage.fill('input[name="username"]', payload.username);
await mobPage.fill('input[name="password"]', payload.password);
await Promise.all([mobPage.waitForNavigation({ waitUntil: "networkidle" }), mobPage.click('button[type="submit"]')]);
for (const route of ["/manage/users/", "/manage/groups/", "/manage/collections/", "/manage/categories/", "/manage/journals/", batchPath]) {
  await mobPage.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const chk = await mobPage.evaluate(() => ({
    sw: document.documentElement.scrollWidth,
    iw: window.innerWidth,
    td: getComputedStyle(document.querySelector(".manage-table thead")).display,
  }));
  if (chk.sw > chk.iw || chk.td !== "none") throw new Error(`Mobile table failed on ${route}: ${JSON.stringify(chk)}`);
}
await mobCtx.close();

// 6) Non-JS <details data-delete-fallback> delete flow
const noJsCtx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 } });
const noJsPage = await noJsCtx.newPage();
await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await noJsPage.fill('input[name="username"]', payload.username);
await noJsPage.fill('input[name="password"]', payload.password);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "networkidle" }), noJsPage.click('button[type="submit"]')]);
await noJsPage.goto(`${payload.baseUrl}/materials/${payload.matId}/`, { waitUntil: "networkidle" });
await noJsPage.click("[data-delete-fallback] summary");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
  noJsPage.click('[data-delete-fallback] button[type="submit"]'),
]);
const afterDeletePath = new URL(noJsPage.url()).pathname;
await noJsCtx.close();
if (afterDeletePath !== "/") throw new Error(`Non-JS delete redirect unexpected: ${afterDeletePath}`);
return { ok: true };
"""
            data = _run_chromium_scenario(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "username": staff.username,
                    "password": DEFAULT_E2E_PASSWORD,
                    "grpAId": str(grp_a.pk),
                    "grpBId": str(grp_b.pk),
                    "fldAId": str(fld_a.pk),
                    "colBId": str(col_b.pk),
                    "matId": str(mat.pk),
                    "pdfBase64": pdf_b64,
                    "xhrPdfBase64": xhr_pdf_b64,
                },
                timeout=120.0,
            )
            self.assertTrue(data["ok"])
            mat.refresh_from_db()
            self.assertIsNotNone(mat.deleted_at)
