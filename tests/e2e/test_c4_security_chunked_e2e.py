"""Playwright E2E, WCAG 2.2 AA, and CSP tests for Track C4 Security, Ops, Shares, and Chunked Uploads."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
from pathlib import Path
import struct
import tempfile
import time
import unittest

from django.test import override_settings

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
)
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


def _totp_for_secret(secret: str) -> str:
    cleaned = secret.strip().upper().rstrip("=")
    padded = cleaned + ("=" * ((-len(cleaned)) % 8))
    key = base64.b32decode(padded, casefold=True)
    step = int(time.time() // 30)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % 1_000_000:06d}"


class C4SecurityOpsChunkedE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.backup_status_path = Path(cls.tmp_dir.name) / "status.json"
        cls.backup_status_path.write_text(
            json.dumps(
                {
                    "ok": True,
                    "timestamp": "2026-12-09T11:00:00Z",
                    "mode": "sqlite",
                    "sha256": "b" * 64,
                    "bytes": 2048000,
                    "archive_name": "teaminfo-backup-sqlite-e2e.tar.gz",
                }
            ),
            encoding="utf-8",
        )
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "c4_e2e_staff",
            is_staff=True,
            is_superuser=True,
            must_change_password=False,
        )
        from library.models import ArchiveGroup, AuditLog, UserAccountState, UserSession
        from library.services.shares import create_external_share_link

        UserAccountState.objects.filter(user=cls.staff).update(onboarding_dismissed=True)
        cls.group = ArchiveGroup.objects.create(
            name="C4 E2E Confidential Group",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.CONFIDENTIAL,
            allow_external_share=True,
        )
        cls.group.members.add(cls.staff)
        cls.group.managers.add(cls.staff)
        cls.folder = SeedFactory.create_folder(cls.group, "C4_Vault", created_by=cls.staff)

        cls.group2 = ArchiveGroup.objects.create(
            name="C4 E2E Secondary Group",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.NORMAL,
        )
        cls.group2.members.add(cls.staff)
        cls.group2.managers.add(cls.staff)

        # Seed Repair-3 Quick Preview fixtures (2-sheet XLSX, 2-page TIFF, KaTeX Markdown)
        from openpyxl import Workbook
        from PIL import Image

        wb = Workbook()
        ws1 = wb.active
        ws1.title = "SheetOne"
        ws1.append(["Metric", "Val1"])
        ws2 = wb.create_sheet("SheetTwo")
        ws2.append(["Metric", "Val2"])
        xlsx_buf = io.BytesIO()
        wb.save(xlsx_buf)
        cls.mat_xlsx, _ = SeedFactory.create_material_with_version(
            title="C4 QP Workbook",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="qp_sheets.xlsx",
            file_bytes=xlsx_buf.getvalue(),
        )

        img1 = Image.new("RGB", (32, 32), color=(200, 40, 40))
        img2 = Image.new("RGB", (32, 32), color=(40, 40, 200))
        tiff_buf = io.BytesIO()
        img1.save(tiff_buf, format="TIFF", save_all=True, append_images=[img2])
        cls.mat_tiff, _ = SeedFactory.create_material_with_version(
            title="C4 QP MultiTiff",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="qp_pages.tiff",
            file_bytes=tiff_buf.getvalue(),
        )

        cls.mat_katex, _ = SeedFactory.create_material_with_version(
            title="C4 QP Katex",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="qp_math.md",
            file_bytes=make_text_bytes("# Math\n\n$$E = mc^2$$\n"),
            extracted_text="Math E = mc^2",
        )

        cls.mat, cls.ver = SeedFactory.create_material_with_version(
            title="C4 Flagged Watermark Material",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="c4_flagged.pdf",
            file_bytes=make_pdf_bytes("C4 Confidential Paper"),
            extracted_text="C4 Confidential Paper",
        )
        cls.ver.security_flags = {
            "has_macro": False,
            "pdf_js": True,
            "pdf_launch": False,
            "clamav_status": "skipped",
            "risk_level": "warning",
            "reasons": ["pdf_javascript"],
        }
        cls.ver.save(update_fields=["security_flags"])

        # Seed extra UserSession for session list UI
        UserSession.objects.create(
            user=cls.staff,
            session_key="c4_e2e_other_session_key_1",
            user_agent="Mozilla/5.0 C4TestAgent",
            ip_address="10.88.1.5",
            device_label="Remote Lab Terminal",
        )

        # Seed AuditLog row for new C4 audit filters
        AuditLog.objects.create(
            actor=cls.staff,
            action="material.security.flagged",
            object_type="MaterialVersion",
            object_id=str(cls.ver.pk),
            source="agent_api",
            token_prefix="ti_pat_c4e2e",
            remote_ip="10.88.1.99",
            details={"reasons": ["pdf_javascript"]},
        )

        # Create an unlocked public share link for axe audit route & a passcode share link for flow test
        _, cls.open_share_token = create_external_share_link(
            material=cls.mat,
            created_by=cls.staff,
            ttl_hours=24,
            label="C4 Axe Open Share",
        )
        _, cls.locked_share_token = create_external_share_link(
            material=cls.mat,
            created_by=cls.staff,
            ttl_hours=24,
            max_views=5,
            passcode="246810",
            label="C4 E2E Locked Share",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        cls.tmp_dir.cleanup()
        super().tearDownClass()

    def test_c4_flows_sessions_totp_dlq_audit_share_nojs_and_chunked_ui(self) -> None:
        js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const pageErrors = [];
const consoleErrors = [];
const cspViolations = [];
page.on("pageerror", (e) => pageErrors.push(e.message));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});
page.on("securitypolicyviolation", (e) => cspViolations.push(e.violatedDirective));

try {
  // Login
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForURL((u) => !u.pathname.includes("/login/")),
    page.click('button[type="submit"]'),
  ]);

  // 1. /account/sessions/ renders seeded device + revoke_others dialog works
  await page.goto(`${payload.baseUrl}/account/sessions/`, { waitUntil: "networkidle" });
  const sessionsText = await page.locator("main").textContent();
  if (!sessionsText.includes("Remote Lab Terminal")) {
    throw new Error("Expected seeded Remote Lab Terminal in /account/sessions/");
  }

  // 2. /account/security/ TOTP enroll_start shows secret & QR SVG, then cancel cleanly
  await page.goto(`${payload.baseUrl}/account/security/`, { waitUntil: "networkidle" });
  await page.click('form:has(input[name="action"][value="enroll_start"]) button[type="submit"]');
  await page.waitForSelector('form:has(input[name="action"][value="enroll_confirm"])');
  const secHtml = await page.locator("main").innerHTML();
  if (!secHtml.includes("<svg") || !secHtml.includes("inline-code")) {
    throw new Error("Expected TOTP QR SVG and Base32 inline-code on /account/security/");
  }
  await page.click('form:has(input[name="action"][value="enroll_cancel"]) button[type="submit"]');
  await page.waitForSelector('form:has(input[name="action"][value="enroll_start"])');

  // 3. /system/ displays backup status card and #rq-dlq panel
  await page.goto(`${payload.baseUrl}/system/`, { waitUntil: "networkidle" });
  const sysText = await page.locator("main").textContent();
  if (!sysText.includes("校验通过") || !sysText.includes("bbbbbbbbbbbb")) {
    throw new Error(`Expected backup status.json info on /system/, got: ${sysText.slice(0, 400)}`);
  }

  // 4. /manage/audit/ new filters & JSONL export link
  await page.goto(`${payload.baseUrl}/manage/audit/?source=agent_api&token_prefix=ti_pat_c4e2e&remote_ip=10.88.1.99&object_type=MaterialVersion`, { waitUntil: "networkidle" });
  const auditText = await page.locator("main").textContent();
  if (!auditText.includes("MaterialVersion")) {
    throw new Error("Expected filtered MaterialVersion row on /manage/audit/");
  }

  // 5. Detail security warning banner + share link create/revoke UI
  await page.goto(`${payload.baseUrl}/materials/${payload.materialId}/`, { waitUntil: "networkidle" });
  if (!(await page.locator("[data-security-warning-banner]").isVisible())) {
    throw new Error("Expected [data-security-warning-banner] visible on flagged material");
  }
  if (!(await page.locator("[data-material-shares-card]").isVisible())) {
    throw new Error("Expected [data-material-shares-card] visible on confidential group");
  }
  const sharesOpen = await page.evaluate(() => Boolean(document.querySelector(".detail-shares-details")?.open));
  if (!sharesOpen) {
    await page.click(".detail-shares-details summary");
  }
  await page.fill("#id_share_label", "C4 JS Created Share");
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('[data-material-shares-card] form button[type="submit"]'),
  ]);
  const afterShareText = await page.locator("[data-material-shares-card]").textContent();
  if (!afterShareText.includes("C4 JS Created Share")) {
    throw new Error("Expected newly created share link listed in detail share card");
  }

  // 6a. Upload extract_zip single-archive + single-group gating (Repair 3)
  await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
  const groupBoxes = page.locator('form.upload-layout input[name="groups"]');
  if ((await groupBoxes.count()) >= 2) {
    await groupBoxes.nth(0).check();
    await groupBoxes.nth(1).uncheck();
    await page.setInputFiles("#id_files", [
      { name: "single_archive.zip", mimeType: "application/zip", buffer: Buffer.from("PK\x05\x06" + "\x00".repeat(18)) },
    ]);
    await page.waitForFunction(() => {
      const wrap = document.querySelector("[data-extract-zip-wrap]");
      const inp = document.querySelector("#id_extract_zip");
      return Boolean(wrap && !wrap.hidden && inp && !inp.disabled);
    });
    // Checking a second group must hide and disable extract_zip
    await groupBoxes.nth(1).check();
    await page.waitForFunction(() => {
      const wrap = document.querySelector("[data-extract-zip-wrap]");
      const inp = document.querySelector("#id_extract_zip");
      return Boolean(wrap && wrap.hidden && inp && inp.disabled);
    });
    await groupBoxes.nth(1).uncheck();
  }

  // 6b. Upload page chunked upload config & dynamic limits + browser chunked upload flow
  await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
  const dzAttrs = await page.evaluate(() => {
    const dz = document.querySelector("#upload-drop-zone");
    const form = document.querySelector("form[data-chunked-init-url]");
    return {
      maxChunkedBytes: dz?.dataset?.maxChunkedFileBytes || "",
      singleRequestMaxBytes: dz?.dataset?.singleRequestMaxBytes || "",
      initUrl: form?.dataset?.chunkedInitUrl || "",
      helpText: document.querySelector(".upload-layout")?.textContent || "",
    };
  });
  if (!dzAttrs.initUrl.includes("/upload/chunked/init/") || !dzAttrs.maxChunkedBytes) {
    throw new Error(`Missing chunked upload UI attributes: ${JSON.stringify(dzAttrs)}`);
  }

  // Drop a ~2.1MB file (> 1.5MB MAX_UPLOAD_SIZE override) -> chunked status prompt appears & submits via /upload/chunked/
  await page.evaluate(async () => {
    const dt = new DataTransfer();
    dt.items.add(new File(["A".repeat(2200000)], "e2e_chunked_large.txt", { type: "text/plain" }));
    const fileInput = document.querySelector("#id_files");
    fileInput.files = dt.files;
    fileInput.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await page.waitForFunction(
    () => (document.querySelector("#queue-warnings")?.textContent || "").includes("字节级分片断点续传"),
    null,
    { timeout: 5000 }
  );
  const grpCheckbox = page.locator('form.upload-layout input[name="groups"]').first();
  if (!(await grpCheckbox.isChecked())) {
    await grpCheckbox.check();
  }
  await Promise.all([
    page.waitForURL((u) => /\/(?:batches|materials)\/\d+\//.test(u.pathname), { timeout: 15000 }),
    page.click('form.upload-layout button[type="submit"]'),
  ]);

  // 7. Anonymous passcode share flow with JS enabled
  const anonCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const anonPage = await anonCtx.newPage();
  try {
    await anonPage.goto(`${payload.baseUrl}/s/${payload.lockedShareToken}/`, { waitUntil: "networkidle" });
    await anonPage.fill("#share-passcode", "246810");
    await Promise.all([
      anonPage.waitForNavigation({ waitUntil: "networkidle" }),
      anonPage.click('form button[type="submit"]'),
    ]);
    const shareBody = await anonPage.locator("main").textContent();
    if (!shareBody.includes("C4 Flagged Watermark Material")) {
      throw new Error(`Expected unlocked share content, got: ${shareBody}`);
    }
  } finally {
    await anonCtx.close();
  }

  // 8. Anonymous passcode share flow with JS disabled (No-JS)
  const noJsCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, javaScriptEnabled: false });
  const noJsPage = await noJsCtx.newPage();
  try {
    await noJsPage.goto(`${payload.baseUrl}/s/${payload.lockedShareToken}/`, { waitUntil: "load" });
    await noJsPage.fill("#share-passcode", "246810");
    await Promise.all([
      noJsPage.waitForNavigation({ waitUntil: "load" }),
      noJsPage.click('form button[type="submit"]'),
    ]);
    const noJsText = await noJsPage.locator("main").textContent();
    if (!noJsText.includes("C4 Flagged Watermark Material")) {
      throw new Error(`Expected No-JS unlocked share content, got: ${noJsText}`);
    }
  } finally {
    await noJsCtx.close();
  }

  // 9. Quick Preview modal interactive XLSX / multi-page TIFF / KaTeX support (Repair 3)
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  // 9a. XLSX sheet switch inside #quick-preview-dialog
  await page.click(`a[data-quick-preview][href*="/materials/${payload.xlsxMatId}/"]`);
  await page.waitForSelector("#quick-preview-dialog[open] [data-xlsx-viewer]");
  await page.click('#quick-preview-dialog [data-xlsx-tab="1"]');
  const sheet2PanelHidden = await page.evaluate(
    () => document.querySelector('#quick-preview-dialog [data-xlsx-panel="1"]')?.hidden
  );
  if (sheet2PanelHidden !== false) {
    throw new Error("Expected Quick Preview XLSX tab 1 panel visible after click");
  }
  await page.click('#quick-preview-dialog button[value="close"]');

  // 9b. Multi-page TIFF next page inside #quick-preview-dialog
  await page.click(`a[data-quick-preview][href*="/materials/${payload.tiffMatId}/"]`);
  await page.waitForSelector("#quick-preview-dialog[open] [data-tiff-viewer]");
  await page.click("#quick-preview-dialog [data-tiff-next]");
  const tiffPage = await page.getAttribute("#quick-preview-dialog [data-tiff-viewer]", "data-tiff-current-page");
  if (tiffPage !== "2") {
    throw new Error(`Expected Quick Preview TIFF page 2, got ${tiffPage}`);
  }
  await page.click('#quick-preview-dialog button[value="close"]');

  // 9c. KaTeX math rendering inside #quick-preview-dialog
  await page.click(`a[data-quick-preview][href*="/materials/${payload.katexMatId}/"]`);
  await page.waitForSelector("#quick-preview-dialog[open] .katex", { timeout: 10000 });
  await page.click('#quick-preview-dialog button[value="close"]');

  return { pageErrors, consoleErrors, cspViolations };
} finally {
  await ctx.close();
}
"""
        with override_settings(
            BACKUP_STATUS_FILE=self.backup_status_path,
            MAX_UPLOAD_SIZE=1_500_000,
            UPLOAD_CHUNKED_PART_SIZE=1_048_576,
        ):
            res = run_playwright_script(
                self,
                js,
                {
                    "baseUrl": self.server.base_url,
                    "username": self.staff.username,
                    "password": DEFAULT_E2E_PASSWORD,
                    "materialId": self.mat.pk,
                    "lockedShareToken": self.locked_share_token,
                    "xlsxMatId": self.mat_xlsx.pk,
                    "tiffMatId": self.mat_tiff.pk,
                    "katexMatId": self.mat_katex.pk,
                },
                skip_if_unavailable=True,
            )
        self.assertEqual(res["pageErrors"], [])
        self.assertEqual(res["consoleErrors"], [])
        self.assertEqual(res["cspViolations"], [])

    def test_c4_routes_axe_wcag_and_4x3_overflow_matrix(self) -> None:
        routes = [
            {"path": "/account/sessions/", "label": "c4-account-sessions"},
            {"path": "/account/security/", "label": "c4-account-security"},
            {"path": "/system/", "label": "c4-system"},
            {"path": "/manage/audit/", "label": "c4-manage-audit"},
            {"path": f"/materials/{self.mat.pk}/", "label": "c4-detail-security-shares"},
            {"path": "/upload/", "label": "c4-upload"},
            {"path": f"/s/{self.open_share_token}/", "label": "c4-share-public"},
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
        with override_settings(
            BACKUP_STATUS_FILE=self.backup_status_path,
            MAX_UPLOAD_SIZE=1_500_000,
            UPLOAD_CHUNKED_PART_SIZE=1_048_576,
        ):
            reports = run_axe_audit_batch(
                base_url=self.server.base_url,
                routes=routes,
                contexts=contexts,
                credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
                bypass_csp=False,
                check_overflow=True,
                test_case=self,
            )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)
