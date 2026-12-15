"""Opaque-box E2E tests for Phase 3 Tier 5 Adversarial Hardening (M6-B)."""

from __future__ import annotations

import io
import re
import struct
import unittest
import zipfile
import zlib

from PIL import Image

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_jpeg_bytes,
    make_pdf_bytes,
    run_node_playwright,
    seed_in_subprocess_db,
)

ensure_e2e_django()


def _make_truncated_jpeg_after_sos() -> bytes:
    raw = make_jpeg_bytes(width=16, height=16)
    sos_idx = raw.index(b"\xff\xda")
    return raw[: sos_idx + 14]


def _make_spoofed_office_zip(entry_name: str, *, payload_bytes: int = 5_000_000, forge_crc: bool = True) -> bytes:
    payload = b"<root>" + (b"A" * payload_bytes) + b"</root>"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(entry_name, payload)
    raw = bytearray(buf.getvalue())

    c_idx = raw.rfind(b"PK\x01\x02")
    assert c_idx != -1
    assert raw[0:4] == b"PK\x03\x04"

    spoofed_size = struct.pack("<I", 10)
    raw[22:26] = spoofed_size
    raw[c_idx + 24 : c_idx + 28] = spoofed_size

    if forge_crc:
        fake_crc = struct.pack("<I", zlib.crc32(payload[:10]) & 0xFFFFFFFF)
        raw[14:18] = fake_crc
        raw[c_idx + 16 : c_idx + 20] = fake_crc

    return bytes(raw)


_SEED_CSRF_STAFF_SCRIPT = """
import json
staff = SeedFactory.create_user(
    "t5_csrf_staff",
    password=DEFAULT_E2E_PASSWORD,
    is_staff=True,
    is_superuser=True,
    first_name="明",
    last_name="张",
    must_change_password=False,
)
group = SeedFactory.create_group("T5 CSRF Test Group", members=[staff], managers=[staff])
print(json.dumps({"username": staff.username, "password": DEFAULT_E2E_PASSWORD}))
"""


class Phase3Tier5AdversarialE2ETests(unittest.TestCase):
    """Tier 5 adversarial E2E checks: 320px@24px layouts, DEBUG=0 CSRF CSP, and hostile uploads."""

    def test_t5_320x640_at_24px_zero_overflow_across_all_challenged_routes(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            staff = SeedFactory.create_user(
                "t5_resp_staff",
                is_staff=True,
                is_superuser=True,
                first_name="明",
                last_name="张",
                must_change_password=False,
            )
            group = SeedFactory.create_group("T5 Responsive Group", members=[staff], managers=[staff])
            folder = SeedFactory.create_folder(group, "T5_Folder", created_by=staff)
            journal = SeedFactory.create_journal("IEEE Transactions on Robotics", abbreviation="T-RO")
            pub_mat, _ = SeedFactory.create_material_with_version(
                title="T5 Responsive Publication Material",
                description="Publication for 320x640 24px responsive grid checks.",
                uploaded_by=staff,
                groups=[group],
                folder=folder,
                record_type="publication",
                file_name="t5_pub.pdf",
                file_bytes=make_pdf_bytes("T5 Responsive Publication"),
                pub_kwargs={
                    "authors": "Zhang, Ming and Li, Hua",
                    "journal": journal,
                    "journal_name": journal.name,
                    "publication_year": 2026,
                    "volume": "42",
                    "issue": "3",
                    "pages": "101--115",
                    "doi": "10.1109/TRO.2026.55501",
                },
            )
            SeedFactory.create_material_with_version(
                title="T5 Second Material For Relation",
                uploaded_by=staff,
                groups=[group],
                folder=folder,
                file_name="t5_rel.pdf",
                file_bytes=make_pdf_bytes("T5 Relation Target"),
            )

            sample_bib = (
                "@article{zhang2026responsive,\n"
                "  title={Responsive Layout Validation Study},\n"
                "  author={Zhang, Ming and Li, Hua},\n"
                "  journal={IEEE Transactions on Robotics},\n"
                "  year={2026},\n"
                "  volume={42},\n"
                "  number={3},\n"
                "  pages={101--115},\n"
                "  doi={10.1109/TRO.2026.99901}\n"
                "}"
            )
            pdf_b64 = make_pdf_bytes("Queue File Sample")

            import base64

            scenario_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 320, height: 640 },
  hasTouch: true,
  bypassCSP: true,
});
const page = await ctx.newPage();

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

const assertZeroOverflow = async (label) => {
  await page.addStyleTag({ content: "html { font-size: 24px !important; }" });
  await page.waitForTimeout(40);
  const audit = await page.evaluate(() => {
    const rootSize = parseFloat(getComputedStyle(document.documentElement).fontSize);
    const scrollW = document.documentElement.scrollWidth;
    const innerW = window.innerWidth;
    const clipped = [];
    for (const el of document.querySelectorAll("main button, main a.button, main input:not([type='hidden']), main select")) {
      if (el.closest("details:not([open])") || el.closest(".table-wrap")) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) continue;
      if (rect.right > innerW + 2) {
        clipped.push({
          tag: el.tagName,
          id: el.id || "",
          cls: el.className || "",
          right: Math.round(rect.right),
          innerW,
        });
      }
    }
    return { rootSize, scrollW, innerW, clipped };
  });
  if (audit.rootSize < 23.5 || audit.scrollW > audit.innerW || audit.clipped.length > 0) {
    throw new Error(`320x640@24px overflow on ${label}: ${JSON.stringify(audit)}`);
  }
  return audit;
};

const results = {};

// 1) /upload/ with queued files + publication + BibTeX preview open
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
if (await page.locator("details.upload-more-details:not([open]) > summary").count()) {
  await page.click("details.upload-more-details:not([open]) > summary");
}
await page.selectOption("#id_record_type", "publication");
await page.setInputFiles("#id_files", {
  name: "queued_sample.pdf",
  mimeType: "application/pdf",
  buffer: Buffer.from(payload.pdfBase64, "base64"),
});
await page.waitForSelector(".file-metadata-row", { state: "visible" });
await page.fill("#id_bibtex_raw", payload.sampleBib);
await page.click("[data-parse-bibtex]");
await page.waitForSelector(".bibtex-preview-grid", { state: "visible" });
results.upload_queued_and_bibtex = await assertZeroOverflow("/upload/ (queued + bibtex)");

// 2) /materials/<id>/ (publication details + relation-add-grid)
await page.goto(`${payload.baseUrl}/materials/${payload.pubId}/`, { waitUntil: "networkidle" });
results.material_detail = await assertZeroOverflow(`/materials/${payload.pubId}/`);

// 3) /publications/import-bib/ preview step (.bib-import-meta-grid)
await page.goto(`${payload.baseUrl}/publications/import-bib/`, { waitUntil: "networkidle" });
await page.fill("#bib-text-input", payload.sampleBib);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('main form button[type="submit"]'),
]);
await page.waitForSelector(".bib-import-meta-grid", { state: "visible" });
results.import_bib_preview = await assertZeroOverflow("/publications/import-bib/ (preview)");

// 4) /manage/, /system/, /account/
for (const route of ["/manage/", "/system/", "/account/"]) {
  await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  results[route] = await assertZeroOverflow(route);
}

// 5) /materials/bulk/ (.bulk-action-list)
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await page.check('input[name="materials"]');
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('.bulk-select-form button[type="submit"]'),
]);
await page.waitForSelector(".bulk-action-list", { state: "visible" });
results.bulk = await assertZeroOverflow("/materials/bulk/");

await ctx.close();
return results;
"""
            run_node_playwright(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "username": staff.username,
                    "password": DEFAULT_E2E_PASSWORD,
                    "pubId": pub_mat.pk,
                    "sampleBib": sample_bib,
                    "pdfBase64": base64.b64encode(pdf_b64).decode("ascii"),
                },
            )

    def test_t5_csrf_failure_403_debug_false_zero_csp_violations(self) -> None:
        import json

        with IsolatedSubprocessServer(debug=False) as prod_srv:
            creds = json.loads(seed_in_subprocess_db(prod_srv, _SEED_CSRF_STAFF_SCRIPT))

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
const consoleErrors = [];

await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({
      directive: e.violatedDirective,
      blockedURI: e.blockedURI,
    });
  });
});
page.on("pageerror", (e) => pageErrors.push(e.message));
page.on("console", (msg) => {
  if (msg.type() === "error") {
    const txt = msg.text();
    if (!txt.includes("status of 403")) {
      consoleErrors.push(txt);
    }
  }
});

// Login as staff
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

// Navigate to /account/ and tamper the CSRF hidden input before submitting
await page.goto(`${payload.baseUrl}/account/`, { waitUntil: "networkidle" });
await page.evaluate(() => {
  const form = document.querySelector('form[action="/account/"]') || document.querySelector("main form");
  if (!form) throw new Error("No form found on /account/");
  const tokenInput = form.querySelector('input[name="csrfmiddlewaretoken"]');
  if (!tokenInput) throw new Error("No csrfmiddlewaretoken input found");
  tokenInput.value = "tampered-invalid-csrf-token";
});

const [resp] = await Promise.all([
  page.waitForResponse((r) => r.url().includes("/account/") && r.request().method() === "POST"),
  page.locator("main form button[type='submit']").first().click(),
]);
await page.waitForLoadState("networkidle");

const audit = await page.evaluate(() => {
  const inlineStyles = document.querySelectorAll("style, [style]").length;
  const titleText = document.querySelector("#error-403-title")?.textContent?.trim() || "";
  const panel = document.querySelector(".error-state-panel");
  const panelBg = panel ? getComputedStyle(panel).backgroundColor : "";
  const bodyText = document.body.innerText || "";
  return {
    inlineStyles,
    titleText,
    panelBg,
    leaksReason: bodyText.includes("CSRF token") || bodyText.includes("CSRF cookie"),
    violations: window.__cspViolations.slice(),
  };
});

await ctx.close();
if (
  resp.status() !== 403 ||
  !audit.titleText ||
  audit.inlineStyles !== 0 ||
  audit.panelBg === "rgba(0, 0, 0, 0)" ||
  audit.leaksReason ||
  audit.violations.length > 0 ||
  pageErrors.length > 0 ||
  consoleErrors.length > 0
) {
  throw new Error(
    `CSRF 403 CSP audit failed: status=${resp.status()}, audit=${JSON.stringify(audit)}, ` +
    `pageErrors=${JSON.stringify(pageErrors)}, consoleErrors=${JSON.stringify(consoleErrors)}`
  );
}
return { status: resp.status(), audit };
"""
            run_node_playwright(self, scenario_js, {"baseUrl": prod_srv.base_url, **creds})

    def test_t5_hostile_truncated_jpeg_and_spoofed_office_bombs_fail_safely_and_mask_system_errors(self) -> None:
        from library.models import MaterialVersion, UploadBatchItem

        with LiveE2EServer(isolated=True) as srv:
            staff = SeedFactory.create_user(
                "t5_hostile_staff",
                is_staff=True,
                is_superuser=True,
                must_change_password=False,
            )
            group = SeedFactory.create_group("T5 Hostile Upload Group", members=[staff], managers=[staff])
            SeedFactory.create_folder(group, "T5_Hostile_Folder", created_by=staff)

            trunc_jpg = _make_truncated_jpeg_after_sos()
            spoof_docx = _make_spoofed_office_zip("word/document.xml", forge_crc=True)
            spoof_pptx = _make_spoofed_office_zip("ppt/presentation.xml", forge_crc=True)

            # Sanity-check our truncated JPEG has valid SOS header yet fails full decode
            with Image.open(io.BytesIO(trunc_jpg)) as im:
                im.verify()

            client = srv.make_client()
            self.addCleanup(client.close)
            client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            up_resp = client.upload_files(
                files=[
                    ("files", ("hostile_trunc.jpg", trunc_jpg, "image/jpeg")),
                    (
                        "files",
                        (
                            "hostile_spoof.docx",
                            spoof_docx,
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        ),
                    ),
                    (
                        "files",
                        (
                            "hostile_spoof.pptx",
                            spoof_pptx,
                            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                        ),
                    ),
                ],
                data={"record_type": "material", "groups": [str(group.pk)]},
                allow_redirects=False,
            )
            self.assertEqual(up_resp.status_code, 302)
            batch_loc = up_resp.headers["Location"]
            batch_id = int(re.match(r"^/batches/(\d+)/$", batch_loc).group(1))

            batch_page = client.get(batch_loc, allow_redirects=False)
            self.assertEqual(batch_page.status_code, 200)
            self.assertEqual(batch_page.text.count("processing-pill failed"), 3)

            items = list(UploadBatchItem.objects.filter(batch_id=batch_id).select_related("material__current_version"))
            self.assertEqual(len(items), 3)
            for item in items:
                self.assertEqual(item.status, MaterialVersion.Status.FAILED)
                assert item.material is not None
                ver = item.material.current_version
                assert ver is not None
                self.assertEqual(ver.status, MaterialVersion.Status.FAILED)
                self.assertFalse(bool(ver.preview_file))

                prev_resp = client.get(f"/materials/{item.material.pk}/preview/", allow_redirects=False)
                self.assertEqual(prev_resp.status_code, 302)
                cont_resp = client.get(f"/materials/{item.material.pk}/preview/content/", allow_redirects=False)
                self.assertEqual(cont_resp.status_code, 404)

            sys_resp = client.get("/system/", allow_redirects=False)
            self.assertEqual(sys_resp.status_code, 200)
            self.assertIn("hostile_trunc.jpg", sys_resp.text)
            self.assertIn("hostile_spoof.docx", sys_resp.text)
            self.assertIn("hostile_spoof.pptx", sys_resp.text)
            self.assertIn("文件解析失败", sys_resp.text)
            self.assertNotIn("ValueError", sys_resp.text)
            self.assertNotIn("BadZipFile", sys_resp.text)
            self.assertNotIn("OSError", sys_resp.text)
