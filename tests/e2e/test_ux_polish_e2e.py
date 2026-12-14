"""Opaque-box Playwright + self-hosted axe-core E2E regression suite for R1-R4 UX Polish."""

from __future__ import annotations

import datetime
import io
import unittest

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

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
)
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


def _make_pdf_with_pages_and_outline(
    page_texts: list[str],
    outline_items: list[tuple[str, int]] | None = None,
) -> bytes:
    writer = PdfWriter()
    for text in page_texts:
        page = writer.add_blank_page(width=595, height=842)
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font_dict)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 14 Tf 72 720 Td ({safe}) Tj ET".encode("latin1", errors="replace"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    for title, page_idx in outline_items or []:
        writer.add_outline_item(title, page_idx)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class UxPolishR1ToR4E2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.utils import timezone

        from library.models import (
            CollectionItem,
            ExternalShareLink,
            GroupMembership,
            Material,
            MaterialAnnotation,
            Notification,
            PublicationMetadata,
            RecentMaterialAccess,
            UserAccountState,
        )
        from library.services.search import sync_version_text_chunks

        cls.server = LiveE2EServer(isolated=True).start()
        cls.manager = SeedFactory.create_user(
            "ux_e2e_mgr",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="张",
            must_change_password=False,
        )
        cls.member = SeedFactory.create_user(
            "ux_e2e_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="研",
            last_name="李",
            must_change_password=False,
        )
        UserAccountState.objects.filter(user__in=[cls.manager, cls.member]).update(onboarding_dismissed=True)

        cls.group = SeedFactory.create_group(
            "PhotonicLab",
            members=[cls.manager, cls.member],
            managers=[cls.manager],
            created_by=cls.manager,
        )
        GroupMembership.objects.update_or_create(
            user=cls.member,
            group=cls.group,
            defaults={"role": GroupMembership.Role.CONTRIBUTOR},
        )
        cls.folder = SeedFactory.create_folder(cls.group, "SiliconPhotonics", created_by=cls.manager)
        cls.cat_paper = SeedFactory.create_category("期刊论文")
        cls.cat_report = SeedFactory.create_category("实验报告")

        pages_outline = [
            "Page 1 introduction to silicon photonics",
            "Page 2 photonic crystal waveguide simulation",
            "Page 3 fabricated coupler measurements",
            "Page 4 photonic crystal resonator Q-factor",
        ]
        cls.pdf_outline, cls.ver_outline = SeedFactory.create_material_with_version(
            title="Photonic Crystal Resonator Paper",
            description="Outline-bearing PDF for R1-R4 E2E.",
            uploaded_by=cls.manager,
            groups=[cls.group],
            folder=cls.folder,
            category=cls.cat_paper,
            tags="photonic, silicon",
            record_type=Material.RecordType.PUBLICATION,
            file_name="resonator_outline.pdf",
            file_bytes=_make_pdf_with_pages_and_outline(
                pages_outline,
                [("Chapter 1 Intro", 0), ("Chapter 2 Coupler", 2)],
            ),
            extracted_text="\n\f\n".join(pages_outline),
        )
        cls.ver_outline.extraction_meta = {"page_count": 4, "ocr_applied": False}
        cls.ver_outline._skip_text_chunk_sync = True
        try:
            cls.ver_outline.save(update_fields=["extraction_meta"])
        finally:
            cls.ver_outline._skip_text_chunk_sync = False
        sync_version_text_chunks(cls.ver_outline)
        PublicationMetadata.objects.create(
            material=cls.pdf_outline,
            citation_key="zhang2025resonator",
            authors="Zhang, San and Li, Si",
            journal_name="Optics Express",
            publication_year=2025,
            volume="33",
            issue="2",
            pages="12--24",
            doi="10.1364/OE.2025.002",
        )

        pages_plain = [
            "Page 1 plain overview",
            "Page 2 photonic filter array",
            "Page 3 concluding metrics",
        ]
        cls.pdf_plain, cls.ver_plain = SeedFactory.create_material_with_version(
            title="Photonic Filter Array Note",
            description="No-outline PDF for R2-R4 E2E.",
            uploaded_by=cls.manager,
            groups=[cls.group],
            folder=cls.folder,
            category=cls.cat_paper,
            tags="photonic, filter",
            record_type=Material.RecordType.PUBLICATION,
            file_name="filter_plain.pdf",
            file_bytes=_make_pdf_with_pages_and_outline(pages_plain, None),
            extracted_text="\n\f\n".join(pages_plain),
        )
        cls.ver_plain.extraction_meta = {"page_count": 3, "ocr_applied": False}
        cls.ver_plain._skip_text_chunk_sync = True
        try:
            cls.ver_plain.save(update_fields=["extraction_meta"])
        finally:
            cls.ver_plain._skip_text_chunk_sync = False
        sync_version_text_chunks(cls.ver_plain)
        PublicationMetadata.objects.create(
            material=cls.pdf_plain,
            citation_key="li2025filter",
            authors="Li, Si",
            journal_name="IEEE Photonics Technology Letters",
            publication_year=2025,
            volume="37",
            issue="1",
            pages="1--4",
            doi="10.1109/LPT.2025.001",
        )

        # Seed extra materials so default home first screen has >= 5 items
        cls.extra_mats = []
        for idx in range(1, 5):
            mat, _ = SeedFactory.create_material_with_version(
                title=f"Photonic Baseline Sample {idx}",
                uploaded_by=cls.manager,
                groups=[cls.group],
                folder=cls.folder,
                category=cls.cat_paper,
                file_name=f"sample_{idx}.pdf",
                file_bytes=_make_pdf_with_pages_and_outline([f"Sample {idx} page 1"]),
                extracted_text=f"Sample {idx} page 1",
            )
            cls.extra_mats.append(mat)

        cls.collection = SeedFactory.create_collection(
            "R1 精读专题",
            groups=[cls.group],
            created_by=cls.manager,
        )
        CollectionItem.objects.create(
            collection=cls.collection,
            material=cls.pdf_outline,
            position=0,
            added_by=cls.manager,
        )
        CollectionItem.objects.create(
            collection=cls.collection,
            material=cls.pdf_plain,
            position=1,
            added_by=cls.manager,
        )
        cls.pdf_outline.collections.add(cls.collection)
        cls.pdf_plain.collections.add(cls.collection)

        ExternalShareLink.objects.create(
            token_hash="e2e_share_hash_" + "0" * 49,
            token_prefix="e2esh01",
            material=cls.pdf_outline,
            created_by=cls.manager,
            label="Initial Share",
            expires_at=timezone.now() + datetime.timedelta(days=7),
        )

        cls.ann_page3 = MaterialAnnotation.objects.create(
            material=cls.pdf_outline,
            version=cls.ver_outline,
            version_number=cls.ver_outline.version_number,
            author=cls.manager,
            location_hint="第 3 页",
            body="Check coupler loss on page 3",
            is_resolved=False,
        )

        RecentMaterialAccess.record(cls.manager, cls.pdf_outline)

        cls.notif_1 = Notification.objects.create(
            recipient=cls.manager,
            actor=cls.member,
            group=cls.group,
            material=cls.pdf_outline,
            kind=Notification.Kind.MENTION,
            title="UX E2E Unread Mention 1",
            body="Mention body 1",
            link_url=f"/materials/{cls.pdf_outline.pk}/",
        )
        cls.notif_2 = Notification.objects.create(
            recipient=cls.manager,
            actor=cls.member,
            group=cls.group,
            material=cls.pdf_plain,
            kind=Notification.Kind.MENTION,
            title="UX E2E Unread Mention 2",
            body="Mention body 2",
            link_url=f"/materials/{cls.pdf_plain.pk}/",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_r1_r2_detail_quick_edit_shares_pdf_eyecare_outline_split_and_jump(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();
const pageErrors = [];
const consoleErrors = [];
page.on("pageerror", (e) => pageErrors.push(String(e)));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});
await page.addInitScript(() => {
  window.__uxCsp = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__uxCsp.push(`${e.violatedDirective}:${e.blockedURI}`);
  });
});

try {
  // 1) R1.3 Single aria-current="page" & single visible <h1> across routes including /account/
  const routesToCheck = [
    "/",
    "/?q=photonic&view=passages",
    "/workbench/",
    "/notifications/",
    `/collections/${payload.colId}/`,
    "/publications/",
    "/account/",
    "/account/security/",
    "/account/sessions/",
    `/materials/${payload.outlineMatId}/`,
  ];
  for (const r of routesToCheck) {
    await helpers.gotoReady(page, `${payload.baseUrl}${r}`);
    const navAudit = await page.evaluate(() => {
      const allCurrent = document.querySelectorAll('[aria-current="page"]').length;
      const panelCurrent = document.querySelectorAll('.workspace-nav-panel nav [aria-current="page"]').length;
      const visibleH1 = Array.from(document.querySelectorAll("h1")).filter((h) => {
        const dlg = h.closest("dialog");
        return !dlg || dlg.open;
      }).length;
      return { allCurrent, panelCurrent, visibleH1 };
    });
    if (navAudit.allCurrent !== 1 || navAudit.panelCurrent !== 1 || navAudit.visibleH1 !== 1) {
      throw new Error(`Aria-current/H1 violation on ${r}: ${JSON.stringify(navAudit)}`);
    }
  }

  // 2) R1.2 Detail structural checks (no nested .detail-card, hero single CTA, fallback bar hidden when PDF ready)
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.outlineMatId}/`);
  await page.waitForFunction(
    () => document.querySelector("[data-pdf-viewer]")?.dataset.pdfRenderState === "ready",
    null,
    { timeout: 15000 }
  );

  const detailInit = await page.evaluate((matId) => {
    const nestedCards = document.querySelectorAll(".detail-card .detail-card").length;
    const heroPreviewLinks = Array.from(document.querySelectorAll(".detail-actions a")).filter((a) =>
      (a.getAttribute("href") || "").includes(`/materials/${matId}/preview/`)
    ).length;
    const fallbackBar = document.querySelector("[data-pdf-fallback-bar]");
    const sharesDetails = document.querySelector("[data-shares-details]");
    const sharesCount = document.querySelector("[data-shares-count]")?.textContent?.trim() || "";
    const restoreBanner = document.querySelector("[data-pdf-restore-banner]");
    const outlineBtn = document.querySelector("[data-pdf-outline-toggle]");
    return {
      nestedCards,
      heroPreviewLinks,
      fallbackHidden: fallbackBar ? fallbackBar.hidden : null,
      sharesOpen: sharesDetails ? sharesDetails.open : null,
      sharesCount,
      restoreHidden: restoreBanner ? restoreBanner.hidden : null,
      outlineHidden: outlineBtn ? outlineBtn.hidden : null,
    };
  }, payload.outlineMatId);

  if (detailInit.nestedCards !== 0) throw new Error(`Found nested .detail-card: ${detailInit.nestedCards}`);
  if (detailInit.heroPreviewLinks !== 0) throw new Error(`Duplicate preview CTA in hero: ${detailInit.heroPreviewLinks}`);
  if (detailInit.fallbackHidden !== true) throw new Error("Expected [data-pdf-fallback-bar] hidden after PDF ready");
  if (detailInit.sharesOpen !== false || !detailInit.sharesCount.includes("1")) {
    throw new Error(`Unexpected shares disclosure state: ${JSON.stringify(detailInit)}`);
  }
  if (detailInit.restoreHidden !== true) throw new Error("Expected restore banner hidden on fresh page 1");
  if (detailInit.outlineHidden !== false) throw new Error("Expected outline toggle visible on outline-bearing PDF");

  // 3) R1.1 Quick-edit preserves .detail-taxonomy-group project group & collection links
  await page.click('.quick-edit-details:has([data-quick-edit-form]) summary');
  await page.fill("#id_quick_title", "Photonic Crystal Resonator Paper Updated");
  await page.selectOption("#id_quick_category", String(payload.catReportId));
  await page.fill("#id_quick_tags", "photonic, coupler");
  await Promise.all([
    page.waitForResponse((r) => r.url().includes(`/materials/${payload.outlineMatId}/`) && r.status() === 200),
    page.click('[data-quick-edit-form] button[type="submit"]'),
  ]);
  await page.waitForFunction(
    () => (document.querySelector("[data-detail-category-tag]")?.textContent || "").trim() === "实验报告",
    null,
    { timeout: 5000 }
  );
  const taxAfterEdit = await page.evaluate(() => {
    const tax = document.querySelector("[data-detail-taxonomies]");
    return {
      text: tax?.innerText || "",
      groupTags: Array.from(tax?.querySelectorAll(".group-tag") || []).map((el) => el.textContent.trim()),
      colLinks: Array.from(
        tax?.querySelectorAll('[data-taxonomy-group="collections"] a') || []
      ).map((el) => el.textContent.trim()),
      tagLinks: Array.from(
        tax?.querySelectorAll('[data-taxonomy-group="tags"] a') || []
      ).map((el) => el.textContent.trim()),
    };
  });
  if (
    !taxAfterEdit.groupTags.includes("PhotonicLab") ||
    !taxAfterEdit.colLinks.includes("R1 精读专题") ||
    !taxAfterEdit.tagLinks.includes("coupler")
  ) {
    throw new Error(`Quick edit wiped taxonomy groups: ${JSON.stringify(taxAfterEdit)}`);
  }

  // 4) R2.4 Outline drawer pure-DOM jump (0 extra network requests)
  const pdfStreamRequestsBefore = [];
  const trackReq = (req) => {
    if (req.url().includes("/preview/content/")) pdfStreamRequestsBefore.push(req.url());
  };
  page.on("request", trackReq);
  await page.click("[data-pdf-outline-toggle]");
  await page.waitForSelector("[data-pdf-outline-drawer]:not([hidden])", { timeout: 5000 });
  const firstOutlineBtn = page.locator("[data-pdf-outline-drawer] button").first();
  await firstOutlineBtn.focus();
  await page.keyboard.press("ArrowDown");
  await page.click('[data-pdf-outline-drawer] button:has-text("Chapter 2 Coupler")');
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 3 / 4 页"),
    null,
    { timeout: 10000 }
  );
  page.off("request", trackReq);
  if (pdfStreamRequestsBefore.length !== 0) {
    throw new Error(`Outline jump made unexpected requests: ${pdfStreamRequestsBefore}`);
  }

  // 5) R1.4 Single teaminfo:pdf-jump without double-render cancellation
  await page.evaluate(() => {
    window.__jumpCount = 0;
    const viewer = document.querySelector("[data-pdf-viewer]");
    viewer.addEventListener("teaminfo:pdf-jump", () => {
      window.__jumpCount += 1;
    });
    viewer.dispatchEvent(new CustomEvent("teaminfo:pdf-jump", { bubbles: true, detail: { page: 2 } }));
  });
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 2 / 4 页"),
    null,
    { timeout: 10000 }
  );
  const jumpCheck = await page.evaluate(() => window.__jumpCount);
  if (jumpCheck !== 1) throw new Error(`Expected 1 jump event, got ${jumpCheck}`);

  // 6) R2.1 Auto-restore banner on reload to page > 1 & dismiss / reset
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.outlineMatId}/`);
  await page.waitForFunction(
    () =>
      (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 2 / 4 页") &&
      document.querySelector("[data-pdf-restore-banner]")?.hidden === false,
    null,
    { timeout: 15000 }
  );
  await page.click("[data-pdf-reset-progress]");
  await page.waitForFunction(
    () =>
      (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 1 / 4 页") &&
      document.querySelector("[data-pdf-restore-banner]")?.hidden === true,
    null,
    { timeout: 10000 }
  );

  // 7) R2.2 Eyecare paper mode persistence & forced-colors override
  await page.click("[data-pdf-more-trigger]");
  await page.click("[data-pdf-sepia-toggle]");
  const eyecareState = await page.evaluate(() => ({
    hasClass: document.querySelector("[data-pdf-viewer]")?.classList.contains("is-eyecare-paper"),
    pressed: document.querySelector("[data-pdf-sepia-toggle]")?.getAttribute("aria-pressed"),
    stored: localStorage.getItem("teaminfo:pdf-paper-tone"),
  }));
  if (!eyecareState.hasClass || eyecareState.pressed !== "true" || eyecareState.stored !== "eyecare") {
    throw new Error(`Unexpected eyecare state: ${JSON.stringify(eyecareState)}`);
  }
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.outlineMatId}/`);
  await page.waitForFunction(
    () => document.querySelector("[data-pdf-viewer]")?.dataset.pdfRenderState === "ready",
    null,
    { timeout: 15000 }
  );
  const persistedClass = await page.evaluate(() =>
    document.querySelector("[data-pdf-viewer]")?.classList.contains("is-eyecare-paper")
  );
  if (!persistedClass) throw new Error("Eyecare class did not persist across reload");

  await page.emulateMedia({ forcedColors: "active" });
  const forcedFilter = await page.evaluate(() => {
    const canvas = document.querySelector(".pdf-viewer-canvas");
    return canvas ? getComputedStyle(canvas).filter : "";
  });
  if (forcedFilter !== "none") throw new Error(`Expected filter: none in forced-colors, got ${forcedFilter}`);
  await page.emulateMedia({ forcedColors: "none" });

  // 8) R2.3 >= 1200px annotate current page auto-expands split sidebar, fills 第 N 页, focuses #ann-body-input
  await page.click("[data-pdf-next]");
  await page.waitForFunction(
    () => (document.querySelector("[data-pdf-status]")?.textContent || "").includes("第 2 / 4 页"),
    null,
    { timeout: 10000 }
  );
  await page.click("[data-pdf-annotate-page]");
  const splitAnn = await page.evaluate(() => ({
    hasSplit: document.querySelector(".detail-primary")?.classList.contains("is-preview-ann-split"),
    loc: document.getElementById("ann-location-input")?.value || "",
    focused: document.activeElement?.id || "",
  }));
  if (!splitAnn.hasSplit || splitAnn.loc !== "第 2 页" || splitAnn.focused !== "ann-body-input") {
    throw new Error(`Unexpected R2.3 split annotation state: ${JSON.stringify(splitAnn)}`);
  }

  // 9) R1.2 Non-JS / standard form create share link auto-opens <details data-shares-details> after redirect
  await page.click("[data-shares-details] summary");
  await page.fill("#id_share_label", "AutoOpenShare");
  await Promise.all([
    page.waitForNavigation({ waitUntil: "load" }),
    page.click('[data-shares-details] button[type="submit"]:has-text("生成链接")'),
  ]);
  await helpers.waitForPageReady(page);
  const afterShareUrl = page.url();
  const shareOpenAfter = await page.evaluate(() => document.querySelector("[data-shares-details]")?.open === true);
  if (!afterShareUrl.includes("shares_open=1") || !shareOpenAfter) {
    throw new Error(`Share redirect did not auto-open details: url=${afterShareUrl}, open=${shareOpenAfter}`);
  }

  // 10) R2.4 No-outline PDF keeps [data-pdf-outline-toggle] hidden
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.plainMatId}/`);
  await page.waitForFunction(
    () => document.querySelector("[data-pdf-viewer]")?.dataset.pdfRenderState === "ready",
    null,
    { timeout: 15000 }
  );
  const plainOutlineHidden = await page.evaluate(() => document.querySelector("[data-pdf-outline-toggle]")?.hidden);
  if (plainOutlineHidden !== true) throw new Error("Expected outline toggle hidden for PDF without outline");

  const cspSeen = await page.evaluate(() => window.__uxCsp || []);
  const relevantConsoleErrors = consoleErrors.filter((msg) => !msg.includes("RenderingCancelled"));
  if (pageErrors.length || relevantConsoleErrors.length || cspSeen.length) {
    throw new Error(
      `Runtime errors: pageErrors=${JSON.stringify(pageErrors)}, console=${JSON.stringify(relevantConsoleErrors)}, csp=${JSON.stringify(cspSeen)}`
    );
  }
  return { ok: true };
} finally {
  await ctx.close();
}
"""
        res = run_playwright_script(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "outlineMatId": self.pdf_outline.pk,
                "plainMatId": self.pdf_plain.pk,
                "colId": self.collection.pk,
                "catReportId": self.cat_report.pk,
            },
            credentials=(self.manager.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertTrue(res["ok"])

    def test_r2_5_r3_quick_preview_pdfjs_cleanup_home_fold_passages_kbd_and_palette(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1440, height: 900 },
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();
const pageErrors = [];
const consoleErrors = [];
page.on("pageerror", (e) => pageErrors.push(String(e)));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});

try {
  // 1) R3.1 Default home: empty [data-saved-presets] hidden, 4-5 items above fold at 1440x900 & 1280x800
  await helpers.gotoReady(page, `${payload.baseUrl}/`);
  const home1440 = await page.evaluate(() => {
    const presetBar = document.querySelector("[data-saved-presets]");
    const items = Array.from(document.querySelectorAll("#material-results-list > .material-card"));
    const aboveFold = items.filter((card) => card.getBoundingClientRect().top < 900).length;
    const toggleGroup = document.querySelector('.view-toggle [aria-label="资料展示形态"]');
    const passagesBtn = document.querySelector('[data-view-mode="passages"]');
    return {
      presetHidden: presetBar ? presetBar.hidden : null,
      totalItems: items.length,
      aboveFold,
      hasToggleGroup: Boolean(toggleGroup),
      hasPassagesBtn: Boolean(passagesBtn),
    };
  });
  if (home1440.presetHidden !== true) throw new Error(`Expected empty preset-bar hidden: ${JSON.stringify(home1440)}`);
  if (home1440.aboveFold < 4) throw new Error(`Expected >= 4 items above 1440x900 fold: ${JSON.stringify(home1440)}`);
  if (!home1440.hasToggleGroup || !home1440.hasPassagesBtn) {
    throw new Error(`Missing separated view toggle groups: ${JSON.stringify(home1440)}`);
  }

  await page.setViewportSize({ width: 1280, height: 800 });
  const fold1280 = await page.evaluate(() => {
    const cards = Array.from(document.querySelectorAll("#material-results-list > .material-card"));
    return {
      aboveFold: cards.filter((card) => card.getBoundingClientRect().top < 800).length,
      tops: cards.slice(0, 5).map((c) => Math.round(c.getBoundingClientRect().top)),
    };
  });
  if (fold1280.aboveFold < 4) {
    throw new Error(`Expected >= 4 items above 1280x800 fold, got ${JSON.stringify(fold1280)}`);
  }
  await page.setViewportSize({ width: 1440, height: 900 });

  // 1b) Regression guard (first dynamic import()): auto-init skips <dialog> viewers,
  //     and first quick-preview PDF mount -> close -> reopen properly cleans up workers & listeners.
  const firstImportProbe = await page.evaluate(async () => {
    const qpDlg = document.getElementById("quick-preview-dialog");
    const viewerUrl = qpDlg?.dataset.pdfViewerSrc || "";
    if (!viewerUrl) return { error: "Missing data-pdf-viewer-src on #quick-preview-dialog" };
    const probeDlg = document.createElement("dialog");
    probeDlg.hidden = true;
    const probeViewer = document.createElement("div");
    probeViewer.setAttribute("data-pdf-viewer", "");
    probeDlg.append(probeViewer);
    document.body.append(probeDlg);
    try {
      await import(viewerUrl);
      return { mountedInsideDialogOnAutoInit: probeViewer.dataset.pdfViewerMounted || null };
    } finally {
      probeDlg.remove();
    }
  });
  if (firstImportProbe.error || firstImportProbe.mountedInsideDialogOnAutoInit !== null) {
    throw new Error(`First dynamic import auto-init dialog probe failed: ${JSON.stringify(firstImportProbe)}`);
  }

  // Open #quick-preview-dialog on / (first real PDF mount) -> close -> reopen -> verify clean jump & teardown
  await page.click('#material-results-list .material-card a[data-quick-preview]');
  await page.waitForSelector("#quick-preview-dialog[open]", { timeout: 10000 });
  await page.waitForFunction(
    () => document.querySelector("#quick-preview-dialog [data-pdf-viewer]")?.dataset.pdfRenderState === "ready",
    null,
    { timeout: 15000 }
  );
  await page.keyboard.press("Escape");
  await page.waitForFunction(
    () =>
      !document.getElementById("quick-preview-dialog")?.open &&
      document.querySelectorAll("#quick-preview-dialog [data-pdf-viewer]").length === 0,
    null,
    { timeout: 5000 }
  );
  await page.locator('#material-results-list .material-card a[data-quick-preview]').nth(1).click();
  await page.waitForSelector("#quick-preview-dialog[open]", { timeout: 10000 });
  await page.waitForFunction(
    () => document.querySelector("#quick-preview-dialog [data-pdf-viewer]")?.dataset.pdfRenderState === "ready",
    null,
    { timeout: 15000 }
  );
  await page.keyboard.press("Escape");
  await page.waitForFunction(
    () =>
      !document.getElementById("quick-preview-dialog")?.open &&
      document.querySelectorAll("#quick-preview-dialog [data-pdf-viewer]").length === 0,
    null,
    { timeout: 5000 }
  );

  // 2) R3.1 Empty-query click on 按段落 focuses #search-query & shows role="status" hint
  await page.click('[data-view-mode="passages"]');
  const emptyPassageState = await page.evaluate(() => ({
    url: window.location.pathname + window.location.search,
    focusedId: document.activeElement?.id || "",
    hintText: document.querySelector('[data-passage-empty-hint]')?.textContent?.trim() || "",
  }));
  if (
    emptyPassageState.focusedId !== "search-query" ||
    !emptyPassageState.hintText.includes("请输入关键词")
  ) {
    throw new Error(`Unexpected empty-query passages hint: ${JSON.stringify(emptyPassageState)}`);
  }

  // 3) R3.4 Command palette (Ctrl+K) shows 按段落检索“photonic”
  await page.keyboard.press("Escape");
  await page.keyboard.press("Control+k");
  await page.waitForSelector("#command-palette[open]", { timeout: 5000 });
  await page.fill("#cmd-palette-input", "photonic");
  await page.waitForSelector("#cmd-passage-search-opt", { timeout: 5000 });
  const cmdPassage = await page.evaluate(() => {
    const el = document.getElementById("cmd-passage-search-opt");
    return { text: el?.textContent || "", href: el?.getAttribute("href") || "" };
  });
  if (!cmdPassage.text.includes("按段落检索") || !cmdPassage.href.includes("view=passages")) {
    throw new Error(`Unexpected command palette passage entry: ${JSON.stringify(cmdPassage)}`);
  }
  await page.keyboard.press("Escape");

  // 4) R3.2 & R3.3 Passage view: #passage-results-list kbd nav, grouping, IME exemption, quick preview hit-page + PDF.js mount/cleanup
  await helpers.gotoReady(page, `${payload.baseUrl}/?q=photonic&view=passages`);
  await helpers.waitForPageReady(page, { selector: "#passage-results-list .passage-card" });

  const passageAudit = await page.evaluate(() => {
    const list = document.getElementById("passage-results-list");
    const cards = Array.from(list?.querySelectorAll(".passage-card") || []);
    const contCards = cards.filter((c) => c.classList.contains("is-same-doc-continuation"));
    const extBadges = cards.filter((c) => c.querySelector(".card-thumb-ext"));
    const folderLinks = cards.filter((c) => c.querySelector(".passage-folder-link"));
    return {
      hasKbdList: list?.hasAttribute("data-kbd-list"),
      hasQpScope: list?.hasAttribute("data-quick-preview-scope"),
      cardCount: cards.length,
      contCount: contCards.length,
      extBadgeCount: extBadges.length,
      folderLinkCount: folderLinks.length,
      text: list?.innerText || "",
    };
  });
  if (
    !passageAudit.hasKbdList ||
    !passageAudit.hasQpScope ||
    passageAudit.cardCount < 3 ||
    passageAudit.contCount < 1 ||
    passageAudit.extBadgeCount < 1 ||
    passageAudit.folderLinkCount < 1 ||
    !passageAudit.text.includes("本页共 3 处命中")
  ) {
    throw new Error(`Unexpected passage view audit: ${JSON.stringify(passageAudit)}`);
  }

  // IME composition exemption on #passage-results-list (j / p must be ignored when isComposing=true)
  await page.evaluate(() => {
    const ev = new KeyboardEvent("keydown", { key: "p", bubbles: true, cancelable: true });
    Object.defineProperty(ev, "isComposing", { value: true });
    document.body.dispatchEvent(ev);
  });
  await page.waitForTimeout(100);
  const dialogOpenedByIme = await page.evaluate(() => document.getElementById("quick-preview-dialog")?.open === true);
  if (dialogOpenedByIme) throw new Error("IME composing event unexpectedly opened quick preview");

  // Input exemption: typing 'j' or '?' inside #search-query must not trigger list jump or help dialog
  await page.focus("#search-query");
  await page.keyboard.type("j?");
  await page.waitForTimeout(100);
  const helpOpenedInInput = await page.evaluate(() => document.getElementById("shortcut-help-dialog")?.open === true);
  if (helpOpenedInInput) throw new Error("Shortcut ? opened while typing in #search-query");
  await page.fill("#search-query", "photonic");
  await page.evaluate(() => document.activeElement?.blur?.());

  // j -> j -> p opens #quick-preview-dialog directly on matched page with dynamic PDF.js mount
  await page.keyboard.press("j");
  await page.keyboard.press("j");
  const expectedHitPage = await page.evaluate(() => {
    const active = document.querySelector("#passage-results-list .is-kbd-active a[data-quick-preview]");
    return Number.parseInt(active?.dataset.quickPreviewPage || "0", 10);
  });
  await page.keyboard.press("p");
  await page.waitForSelector("#quick-preview-dialog[open]", { timeout: 10000 });
  await page.waitForFunction(
    () =>
      document.querySelector("#quick-preview-dialog [data-pdf-viewer]")?.dataset.pdfRenderState === "ready",
    null,
    { timeout: 15000 }
  );

  // Check hit page passthrough & ArrowLeft inside PDF viewer flips PDF page, while ] switches to next item
  const qpInitial = await page.evaluate(() => ({
    status: document.querySelector("#quick-preview-dialog [data-pdf-status]")?.textContent || "",
    detailHref: document.querySelector("#quick-preview-dialog [data-qp-detail]")?.getAttribute("href") || "",
  }));
  if (!expectedHitPage || !qpInitial.status.includes(`第 ${expectedHitPage} /`)) {
    throw new Error(`Expected quick preview to open hit page ${expectedHitPage}, got: ${JSON.stringify(qpInitial)}`);
  }

  await page.focus("#quick-preview-dialog [data-pdf-canvas-wrap]");
  await page.keyboard.press("ArrowLeft");
  await page.waitForFunction(
    (targetPage) =>
      (document.querySelector("#quick-preview-dialog [data-pdf-status]")?.textContent || "").includes(
        `第 ${targetPage} /`
      ),
    Math.max(1, expectedHitPage - 1),
    { timeout: 10000 }
  );

  // Switch to next item via ']' -> triggers cleanup() on previous PDF.js and mounts next item cleanly
  await page.keyboard.press("]");
  await page.waitForFunction(
    () =>
      (document.querySelector("#quick-preview-dialog [data-qp-counter]")?.textContent || "").startsWith("3 /") &&
      document.querySelector("#quick-preview-dialog [data-pdf-viewer]")?.dataset.pdfRenderState === "ready",
    null,
    { timeout: 15000 }
  );

  // Switch back via '['
  await page.keyboard.press("[");
  await page.waitForFunction(
    () =>
      (document.querySelector("#quick-preview-dialog [data-qp-counter]")?.textContent || "").startsWith("2 /") &&
      document.querySelector("#quick-preview-dialog [data-pdf-viewer]")?.dataset.pdfRenderState === "ready",
    null,
    { timeout: 15000 }
  );

  // Close dialog -> strict cleanup removes viewer
  await page.keyboard.press("Escape");
  await page.waitForFunction(
    () =>
      !document.getElementById("quick-preview-dialog")?.open &&
      document.querySelectorAll("#quick-preview-dialog [data-pdf-viewer]").length === 0,
    null,
    { timeout: 5000 }
  );

  // Shortcut help dialog documents [ / ] vs ← / →
  await page.keyboard.press("?");
  await page.waitForSelector("#shortcut-help-dialog[open]", { timeout: 5000 });
  const helpText = await page.textContent("#shortcut-help-dialog");
  if (!helpText.includes("[") || !helpText.includes("]")) {
    throw new Error(`Shortcut help dialog missing [ / ] documentation: ${helpText}`);
  }
  await page.keyboard.press("Escape");

  const relevantConsoleErrors = consoleErrors.filter((msg) => !msg.includes("RenderingCancelled"));
  if (pageErrors.length || relevantConsoleErrors.length) {
    throw new Error(`Errors: page=${JSON.stringify(pageErrors)}, console=${JSON.stringify(relevantConsoleErrors)}`);
  }
  return { ok: true };
} finally {
  await ctx.close();
}
"""
        res = run_playwright_script(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url},
            credentials=(self.manager.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertTrue(res["ok"])

    def test_r4_citations_bulk_bar_workbench_notifications_collection_and_nojs(self) -> None:
        scenario_js = r"""
// Part A: JS-enabled R4 flows
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (e) => pageErrors.push(String(e)));

try {
  // 1) R4.1 6-format citations on detail page
  await helpers.gotoReady(page, `${payload.baseUrl}/materials/${payload.outlineMatId}/`);
  const tabCount = await page.locator("[data-citation-box] [data-cite-tab]").count();
  if (tabCount !== 6) throw new Error(`Expected 6 citation tabs on detail page, got ${tabCount}`);
  await page.click('[data-cite-tab="ieee"]');
  const ieeeVisible = await page.locator('[data-cite-panel="ieee"]').isVisible();
  if (!ieeeVisible) throw new Error("IEEE citation panel did not become visible");
  await page.click('[data-cite-tab="csljson"]');
  const cslText = await page.textContent('[data-cite-panel="csljson"]');
  if (!cslText.includes('"zhang2025resonator"')) throw new Error(`Unexpected CSL-JSON panel: ${cslText}`);

  // 2) R4.1 Converged .pub-bulk-bar on /publications/
  await helpers.gotoReady(page, `${payload.baseUrl}/publications/`);
  await page.check("input[data-pub-select]");
  await page.click('[data-popover-trigger="pub-bulk-more-popover"]');
  await page.waitForSelector("#pub-bulk-more-popover:popover-open, #pub-bulk-more-popover.is-open", { timeout: 5000 });
  const bulkMoreCount = await page.locator("#pub-bulk-more-popover [data-pub-bulk-copy]").count();
  if (bulkMoreCount !== 5) throw new Error(`Expected 5 secondary formats in bulk popover, got ${bulkMoreCount}`);
  await page.click('[data-pub-clear-selection]');

  // 3) R4.2 Workbench KPI anchors, localStorage resume badge, empty summary, annotation page link
  await page.evaluate(
    ({ matId, verId }) => {
      localStorage.setItem(`teaminfo:pdf-pos:m${matId}:v${verId}`, JSON.stringify({ page: 3, scale: 1.25, ts: Date.now() + 5000 }));
    },
    { matId: payload.outlineMatId, verId: payload.outlineVerId }
  );
  await helpers.gotoReady(page, `${payload.baseUrl}/workbench/`);
  const wbAudit = await page.evaluate((matId) => {
    const statLinks = Array.from(document.querySelectorAll("a.workbench-stat"));
    const zeroStats = statLinks.filter((el) => el.classList.contains("is-zero"));
    const resumeBadge = document.querySelector(`[data-resume-material-id="${matId}"]`);
    const resumeLink = resumeBadge?.closest("li, .workbench-item")?.querySelector("a[data-resume-link]");
    const emptySummary = document.querySelector(".workbench-empty-summary");
    const annLink = document.querySelector(`#wb-annotations a[href*="page=3#annotation-"]`);
    return {
      statCount: statLinks.length,
      zeroCount: zeroStats.length,
      resumeHidden: resumeBadge ? resumeBadge.hidden : null,
      resumeText: resumeBadge?.textContent?.trim() || "",
      resumeHref: resumeLink?.getAttribute("href") || "",
      hasEmptySummary: Boolean(emptySummary),
      hasAnnPageLink: Boolean(annLink),
    };
  }, payload.outlineMatId);
  if (
    wbAudit.statCount !== 7 ||
    wbAudit.zeroCount < 1 ||
    wbAudit.resumeHidden !== false ||
    !wbAudit.resumeText.includes("读至第 3 页") ||
    !wbAudit.resumeHref.includes("?page=3#sec-preview") ||
    !wbAudit.hasEmptySummary ||
    !wbAudit.hasAnnPageLink
  ) {
    throw new Error(`Unexpected workbench audit: ${JSON.stringify(wbAudit)}`);
  }

  // 4) R4.3 Notifications progressive mark-read without full reload
  await helpers.gotoReady(page, `${payload.baseUrl}/notifications/`);
  const unreadBefore = await page.locator(".workflow-material-item.is-unread").count();
  if (unreadBefore < 2) throw new Error(`Expected >= 2 unread notifications, got ${unreadBefore}`);
  const badgeBefore = (await page.locator("[data-notification-badge]").first().textContent())?.trim();
  await Promise.all([
    page.waitForResponse((r) => r.url().includes("/notifications/") && r.url().includes("/read/") && r.status() === 200),
    page.click('[data-notification-read-form] button[type="submit"]'),
  ]);
  await page.waitForFunction(
    (prev) => document.querySelectorAll(".workflow-material-item.is-unread").length === prev - 1,
    unreadBefore,
    { timeout: 5000 }
  );
  const badgeAfter = (await page.locator("[data-notification-badge]").first().textContent())?.trim();
  if (badgeBefore === badgeAfter) {
    throw new Error(`Expected notification badge count to update from ${badgeBefore}, got ${badgeAfter}`);
  }

  // 5) R4.3 Collection detail reorder (move_down) & quick-preview dialog
  await helpers.gotoReady(page, `${payload.baseUrl}/collections/${payload.colId}/`);
  await page.click(".reading-items-list a[data-quick-preview]");
  await page.waitForSelector("#quick-preview-dialog[open]", { timeout: 10000 });
  await page.keyboard.press("Escape");

  const firstTitleBefore = await page.locator(".reading-items-list .reading-item-title").first().textContent();
  await Promise.all([
    page.waitForNavigation({ waitUntil: "load" }),
    page.click('.reading-items-list li:first-child button[value="move_down"], .reading-items-list li:first-child form:has(input[value="move_down"]) button[type="submit"]'),
  ]);
  await helpers.waitForPageReady(page);
  const firstTitleAfter = await page.locator(".reading-items-list .reading-item-title").first().textContent();
  if (firstTitleBefore === firstTitleAfter) {
    throw new Error(`Collection move_down did not swap first item: ${firstTitleBefore}`);
  }
} finally {
  await ctx.close();
}

// Part B: Zero-JS progressive enhancement flows (javaScriptEnabled: false)
const noJsCtx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  javaScriptEnabled: false,
});
const noJsPage = await noJsCtx.newPage();
try {
  await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
  await noJsPage.fill('input[name="username"]', payload.username);
  await noJsPage.fill('input[name="password"]', payload.password);
  await Promise.all([
    noJsPage.waitForNavigation({ waitUntil: "load" }),
    noJsPage.click('button[type="submit"]'),
  ]);

  // No-JS search -> passages
  await noJsPage.goto(`${payload.baseUrl}/?q=photonic&view=passages`, { waitUntil: "load" });
  const noJsPassages = await noJsPage.locator("#passage-results-list .passage-card").count();
  if (noJsPassages < 2) throw new Error(`No-JS passages failed: count=${noJsPassages}`);

  // No-JS detail -> 6 citation panels all visible + PDF fallback bar & iframe visible
  await noJsPage.goto(`${payload.baseUrl}/materials/${payload.outlineMatId}/`, { waitUntil: "load" });
  const noJsDetail = await noJsPage.evaluate(() => ({
    citePanelsVisible: Array.from(document.querySelectorAll("[data-cite-panel]")).filter(
      (el) => getComputedStyle(el).display !== "none"
    ).length,
    fallbackVisible: !document.querySelector("[data-pdf-fallback-bar]")?.hidden,
    iframeVisible: Boolean(document.querySelector("iframe[data-pdf-fallback]")),
  }));
  if (noJsDetail.citePanelsVisible !== 6 || !noJsDetail.fallbackVisible || !noJsDetail.iframeVisible) {
    throw new Error(`No-JS detail check failed: ${JSON.stringify(noJsDetail)}`);
  }

  // No-JS notification mark read via native POST
  await noJsPage.goto(`${payload.baseUrl}/notifications/?filter=unread`, { waitUntil: "load" });
  await Promise.all([
    noJsPage.waitForNavigation({ waitUntil: "load" }),
    noJsPage.click('[data-notification-read-form] button[type="submit"]'),
  ]);
  const noJsNotifEmpty = await noJsPage.textContent("#main-content");
  if (!noJsNotifEmpty.includes("暂无未读通知")) {
    throw new Error("No-JS notification mark-read did not clear remaining unread notification");
  }

  // No-JS collection move_down via native POST
  await noJsPage.goto(`${payload.baseUrl}/collections/${payload.colId}/`, { waitUntil: "load" });
  const noJsFirstBefore = await noJsPage.locator(".reading-items-list .reading-item-title").first().textContent();
  await Promise.all([
    noJsPage.waitForNavigation({ waitUntil: "load" }),
    noJsPage.click('.reading-items-list li:first-child button[value="move_down"], .reading-items-list li:first-child form:has(input[value="move_down"]) button[type="submit"]'),
  ]);
  const noJsFirstAfter = await noJsPage.locator(".reading-items-list .reading-item-title").first().textContent();
  if (noJsFirstBefore === noJsFirstAfter) {
    throw new Error("No-JS collection move_down did not swap items");
  }

  if (pageErrors.length) throw new Error(`Page errors: ${JSON.stringify(pageErrors)}`);
  return { ok: true };
} finally {
  await noJsCtx.close();
}
"""
        res = run_playwright_script(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "outlineMatId": self.pdf_outline.pk,
                "outlineVerId": self.ver_outline.pk,
                "colId": self.collection.pk,
                "username": self.manager.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
            credentials=(self.manager.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertTrue(res["ok"])

    def test_ux_polish_wcag22_aa_4x3_matrix_zero_overflow(self) -> None:
        routes = [
            {"path": "/", "label": "home-default", "waitForSelector": "#material-results-list"},
            {"path": "/?q=photonic&view=passages", "label": "home-passages", "waitForSelector": ".passage-card"},
            {
                "path": f"/materials/{self.pdf_outline.pk}/?q=photonic",
                "label": "detail-pdf",
                "waitForSelector": "[data-pdf-canvas]",
            },
            {"path": "/workbench/", "label": "workbench", "waitForSelector": "#wb-continue-reading"},
            {"path": "/notifications/", "label": "notifications", "waitForSelector": "#notifications-list-heading"},
            {
                "path": f"/collections/{self.collection.pk}/",
                "label": "collection-detail",
                "waitForSelector": ".reading-items-list",
            },
            {"path": "/publications/", "label": "publications", "waitForSelector": ".pub-list"},
            {"path": "/publications/stats/", "label": "publications-stats", "waitForSelector": ".stats-kpi-grid"},
            {
                "path": f"/projects/{self.group.pk}/files/",
                "label": "directory-root",
                "waitForSelector": ".directory-main",
            },
            {"path": "/manage/tags/", "label": "manage-tags", "waitForSelector": ".manage-table"},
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
        reports = run_axe_audit_batch(
            base_url=self.server.base_url,
            routes=routes,
            contexts=contexts,
            credentials=(self.manager.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            check_overflow=True,
            test_case=self,
        )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)

    def test_slimming_on_demand_citations_disclosures_and_tag_pagination(self) -> None:
        from library.models import FolderTemplate, Material

        FolderTemplate.objects.get_or_create(
            name="E2E Clean Template",
            group=self.group,
            defaults={"is_active": True, "structure_json": [{"name": "SiliconPhotonics", "required": True}]},
        )
        for idx in range(60):
            m = Material.objects.create(
                title=f"Tag Pagination E2E Doc {idx}",
                uploaded_by=self.manager,
                folder=self.folder,
                tags=f"E2ETag{idx:03d}",
            )
            m.groups.add(self.group)

        scenario_js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
});
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (e) => pageErrors.push(String(e)));

await page.addInitScript(() => {
  window.__copiedPayloads = [];
  const origNav = navigator.clipboard?.writeText?.bind(navigator.clipboard);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: {
      writeText: async (txt) => {
        window.__copiedPayloads.push(txt);
        if (origNav) {
          try { await origNav(txt); } catch {}
        }
      },
    },
  });
});

try {
  // 1) Ordinary member sees zero /system/ link on /publications/ and copies on-demand citations
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
  await page.fill('input[name="username"]', payload.memberUser);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "load" }),
    page.click('button[type="submit"]'),
  ]);
  await helpers.gotoReady(page, `${payload.baseUrl}/publications/`);
  const pubCheck = await page.evaluate(() => ({
    preCount: document.querySelectorAll("main pre").length,
    hasSystemLink: Array.from(document.querySelectorAll("main a")).some((a) =>
      (a.getAttribute("href") || "").includes("/system/")
    ),
    hasCitationsUrl: Boolean(document.querySelector(".pub-list")?.getAttribute("data-citations-url")),
    noJsLinkCount: document.querySelectorAll('a[href*="#sec-citations"]').length,
  }));
  if (pubCheck.preCount !== 0 || pubCheck.hasSystemLink || !pubCheck.hasCitationsUrl || pubCheck.noJsLinkCount < 2) {
    throw new Error(`Publications slimming check failed: ${JSON.stringify(pubCheck)}`);
  }

  // Single-row copy fetches /publications/citations/ on demand
  await Promise.all([
    page.waitForResponse((r) => r.url().includes("/publications/citations/") && r.status() === 200),
    page.click('[data-pub-row-copy="gbt"]'),
  ]);
  // Shared row citation menu copy
  await page.click('[data-popover-trigger="pub-cite-menu-shared"]');
  await page.waitForSelector("#pub-cite-menu-shared:popover-open, #pub-cite-menu-shared.is-open", { timeout: 5000 });
  await Promise.all([
    page.waitForResponse((r) => r.url().includes("/publications/citations/") && r.status() === 200),
    page.click('#pub-cite-menu-shared [data-pub-row-copy="bibtex"]'),
  ]);
  // Bulk multi-select copy via bulk more popover
  await page.click("[data-pub-select-all]");
  await page.click('[data-popover-trigger="pub-bulk-more-popover"]');
  await page.waitForSelector("#pub-bulk-more-popover:popover-open, #pub-bulk-more-popover.is-open", { timeout: 5000 });
  await Promise.all([
    page.waitForResponse((r) => r.url().includes("/publications/citations/") && r.status() === 200),
    page.click('#pub-bulk-more-popover [data-pub-bulk-copy="apa"]'),
  ]);
  const copied = await page.evaluate(() => window.__copiedPayloads || []);
  if (copied.length < 3 || !copied[1].includes("@article{") || !copied[2].includes("10.1364/OE.2025.002")) {
    throw new Error(`On-demand citation copy payloads invalid: ${JSON.stringify(copied)}`);
  }

  // 2) Home nested publication sub-filters disclosure
  await helpers.gotoReady(page, `${payload.baseUrl}/`);
  const homeDefaultSubOpen = await page.evaluate(
    () => document.querySelector("details.advanced-filters-sub")?.open
  );
  if (homeDefaultSubOpen !== false) {
    throw new Error(`Expected .advanced-filters-sub closed by default, got ${homeDefaultSubOpen}`);
  }
  await helpers.gotoReady(page, `${payload.baseUrl}/?doi=10.1364`);
  const homeActiveSubOpen = await page.evaluate(
    () => document.querySelector("details.advanced-filters-sub")?.open
  );
  if (homeActiveSubOpen !== true) {
    throw new Error("Expected .advanced-filters-sub auto-opened when doi filter active");
  }

  // 3) Stats header compile shortcut preserves group & year params
  await helpers.gotoReady(page, `${payload.baseUrl}/publications/stats/?group=${payload.groupId}&year_from=2024&year_to=2026`);
  const compileHref = await page.locator('a:has-text("打包结题汇编")').getAttribute("href");
  if (!compileHref || !compileHref.includes(`group=${payload.groupId}`) || !compileHref.includes("year_from=2024")) {
    throw new Error(`Stats compile shortcut missing query params: ${compileHref}`);
  }
} finally {
  await ctx.close();
}

// 4) Manager checks directory collapsed template disclosure, upload dropdown, and /manage/tags/ pagination
const mgrCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const mgrPage = await mgrCtx.newPage();
mgrPage.on("pageerror", (e) => pageErrors.push(String(e)));
try {
  await mgrPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
  await mgrPage.fill('input[name="username"]', payload.managerUser);
  await mgrPage.fill('input[name="password"]', payload.password);
  await Promise.all([
    mgrPage.waitForNavigation({ waitUntil: "load" }),
    mgrPage.click('button[type="submit"]'),
  ]);

  await helpers.gotoReady(mgrPage, `${payload.baseUrl}/projects/${payload.groupId}/files/`);
  const dirAudit = await mgrPage.evaluate(() => ({
    tplOpen: document.querySelector("details.template-governance-disclosure")?.open,
    hasUploadDropdown: Array.from(document.querySelectorAll("details.toolbar-disclosure summary")).some((s) =>
      (s.textContent || "").includes("批量选择上传")
    ),
    pickFilesCount: document.querySelectorAll("[data-dir-pick-files]").length,
    pickFolderCount: document.querySelectorAll("[data-dir-pick-folder]").length,
  }));
  if (
    dirAudit.tplOpen !== false ||
    !dirAudit.hasUploadDropdown ||
    dirAudit.pickFilesCount !== 1 ||
    dirAudit.pickFolderCount !== 1
  ) {
    throw new Error(`Directory disclosure audit failed: ${JSON.stringify(dirAudit)}`);
  }

  await helpers.gotoReady(mgrPage, `${payload.baseUrl}/manage/tags/`);
  const p1Rows = await mgrPage.locator(".manage-table tbody tr").count();
  if (p1Rows !== 50) throw new Error(`Expected 50 rows on /manage/tags/ page 1, got ${p1Rows}`);
  await Promise.all([
    mgrPage.waitForNavigation({ waitUntil: "load" }),
    mgrPage.click('.pagination a:has-text("下一页")'),
  ]);
  const p2Rows = await mgrPage.locator(".manage-table tbody tr").count();
  if (p2Rows < 10) throw new Error(`Expected remaining rows on /manage/tags/ page 2, got ${p2Rows}`);

  if (pageErrors.length) throw new Error(`Page errors: ${JSON.stringify(pageErrors)}`);
  return { ok: true };
} finally {
  await mgrCtx.close();
}
"""
        res = run_playwright_script(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "groupId": self.group.pk,
                "memberUser": self.member.username,
                "managerUser": self.manager.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertTrue(res["ok"])
