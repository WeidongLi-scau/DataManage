"""Opaque-box E2E and Playwright tests for multi-group / cross-group ACL non-leakage."""

from __future__ import annotations

import csv
import io
import unittest
from xml.etree import ElementTree
import zipfile

from tests.e2e.a11y_axe import WAIT_FOR_SETTLED_ANIMATIONS_JS
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    E2EHttpClient,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_text_bytes,
    run_node_playwright,
)

ensure_e2e_django()


class MultiGroupAclLeakE2ETests(unittest.TestCase):
    """Verify multi-group materials and cross-group collections never leak unauthorized labels."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from library.models import RecentMaterialAccess, StarredMaterial

        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "e2e_acl_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="张",
            must_change_password=False,
        )
        cls.outsider = SeedFactory.create_user(
            "e2e_acl_outsider",
            password=DEFAULT_E2E_PASSWORD,
            first_name="外",
            last_name="李",
            must_change_password=False,
        )
        cls.mgr = SeedFactory.create_user(
            "e2e_acl_mgr",
            password=DEFAULT_E2E_PASSWORD,
            first_name="负",
            last_name="王",
            must_change_password=False,
        )

        cls.public_group = SeedFactory.seed_public_group("E2E 公共资料")
        cls.managed_group = SeedFactory.create_group(
            "E2E 受管科研组",
            members=[cls.mgr],
            managers=[cls.mgr],
            created_by=cls.staff,
        )
        cls.secret_group = SeedFactory.create_group(
            "E2E 绝密私有组_LEAK",
            members=[cls.staff],
            created_by=cls.staff,
        )
        cls.inactive_group = SeedFactory.create_group(
            "E2E 停用分组_LEAK",
            is_active=False,
            members=[cls.staff],
            created_by=cls.staff,
        )

        cls.col_pub = SeedFactory.create_collection(
            "E2E 公开合集",
            groups=[cls.public_group],
            created_by=cls.staff,
        )
        cls.col_cross = SeedFactory.create_collection(
            "E2E 跨组受管合集",
            groups=[cls.managed_group, cls.secret_group, cls.inactive_group],
            created_by=cls.staff,
        )
        cls.col_secret = SeedFactory.create_collection(
            "E2E 绝密合集_LEAK",
            groups=[cls.secret_group],
            created_by=cls.staff,
        )
        cls.col_inactive = SeedFactory.create_collection(
            "E2E 停用合集_LEAK",
            groups=[cls.public_group],
            created_by=cls.staff,
            is_active=False,
        )

        cls.secret_folder = SeedFactory.create_folder(
            cls.secret_group,
            "E2E 绝密目录_LEAK",
            created_by=cls.staff,
        )
        cls.cross_pub, _ = SeedFactory.create_material_with_version(
            title="E2E 跨组共享论文",
            description="用于验证跨组权限隔离的端到端测试论文。",
            uploaded_by=cls.staff,
            groups=[cls.public_group, cls.secret_group, cls.inactive_group],
            folder=cls.secret_folder,
            file_name="e2e_cross_pub.txt",
            file_bytes=make_text_bytes("E2E multi-group ACL test document.\n"),
            record_type="publication",
            collections=[cls.col_pub, cls.col_cross, cls.col_secret, cls.col_inactive],
            pub_kwargs={
                "authors": "Wang, Fang",
                "publication_year": 2026,
                "journal_name": "E2E ACL Journal",
                "doi": "10.1000/e2e-acl",
            },
        )
        StarredMaterial.objects.create(user=cls.outsider, material=cls.cross_pub)
        RecentMaterialAccess.objects.create(user=cls.staff, material=cls.cross_pub)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_http_web_and_exports_hide_unauthorized_groups_and_collections(self) -> None:
        forbidden = (
            "E2E 绝密私有组_LEAK",
            "E2E 停用分组_LEAK",
            "E2E 绝密目录_LEAK",
            "E2E 绝密合集_LEAK",
            "E2E 停用合集_LEAK",
        )
        client = E2EHttpClient(self.server.base_url)
        client.login(self.outsider.username, DEFAULT_E2E_PASSWORD, expect_success=True)

        for path in (
            "/",
            f"/materials/{self.cross_pub.pk}/",
            "/workspace/starred/",
            "/workspace/recent/?tab=team",
        ):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 200, msg=f"{path} returned {resp.status_code}")
            self.assertIn(self.public_group.name, resp.text)
            for marker in forbidden:
                self.assertNotIn(marker, resp.text, msg=f"Leaked {marker!r} at {path}")

        detail_resp = client.get(f"/materials/{self.cross_pub.pk}/")
        self.assertIn(self.col_pub.name, detail_resp.text)
        self.assertNotIn(self.col_cross.name, detail_resp.text)

        bulk_resp = client.post("/materials/bulk/", data={"materials": [str(self.cross_pub.pk)]})
        self.assertEqual(bulk_resp.status_code, 200)
        self.assertIn(self.public_group.name, bulk_resp.text)
        for marker in forbidden:
            self.assertNotIn(marker, bulk_resp.text)

        for probe_path in (
            f"/?group={self.secret_group.pk}",
            f"/?collection={self.col_secret.pk}",
            f"/?collection={self.col_cross.pk}",
        ):
            probe = client.get(probe_path)
            self.assertEqual(probe.status_code, 200)
            self.assertNotIn(self.cross_pub.title, probe.text)
            for marker in forbidden:
                self.assertNotIn(marker, probe.text)

        csv_resp = client.get("/publications/?format=csv")
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.content.decode("utf-8-sig")
        csv_rows = list(csv.reader(io.StringIO(csv_text)))
        self.assertEqual(csv_rows[0][-1], "项目组")
        self.assertEqual(csv_rows[1][-1], self.public_group.name)
        self.assertNotIn("E2E 绝密私有组_LEAK", csv_text)
        self.assertNotIn("E2E 停用分组_LEAK", csv_text)

        xlsx_resp = client.get("/publications/?format=xlsx")
        self.assertEqual(xlsx_resp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(xlsx_resp.content)) as archive:
            sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
            sheet_text = " ".join(sheet.itertext())
        self.assertIn(self.public_group.name, sheet_text)
        self.assertNotIn("E2E 绝密私有组_LEAK", sheet_text)
        self.assertNotIn("E2E 停用分组_LEAK", sheet_text)

        mgr_client = E2EHttpClient(self.server.base_url)
        mgr_client.login(self.mgr.username, DEFAULT_E2E_PASSWORD, expect_success=True)
        col_list = mgr_client.get("/manage/collections/")
        self.assertEqual(col_list.status_code, 200)
        self.assertIn(self.col_cross.name, col_list.text)
        self.assertIn(self.managed_group.name, col_list.text)
        self.assertNotIn("E2E 绝密私有组_LEAK", col_list.text)
        self.assertNotIn("E2E 停用分组_LEAK", col_list.text)

        col_probe = mgr_client.get(f"/manage/collections/?q={self.secret_group.name}")
        self.assertEqual(col_probe.status_code, 200)
        self.assertNotIn(self.col_cross.name, col_probe.text)

    def test_playwright_rendered_pages_csp_overflow_and_axe_clean(self) -> None:
        scenario_js = r"""
const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const pageErrors = [];
page.on("pageerror", (err) => pageErrors.push(err.message));

async function loginAs(username, password) {
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', username);
  await page.fill('input[name="password"]', password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);
}

async function auditCurrentPage(label, mustContain, mustExclude) {
  await page.evaluate(settleAnimations);
  const check = await page.evaluate((axeSrc) => {
    const inlineStyles = document.querySelectorAll("[style]").length;
    const overflow = document.documentElement.scrollWidth > window.innerWidth + 1;
    const text = document.body.innerText;
    if (typeof window.axe === "undefined" && axeSrc) {
      eval(axeSrc);
    }
    return { inlineStyles, overflow, text };
  }, helpers.axeSrc || "");
  if (check.inlineStyles !== 0) {
    throw new Error(`${label}: expected 0 [style] elements, got ${check.inlineStyles}`);
  }
  if (check.overflow) {
    throw new Error(`${label}: horizontal overflow detected`);
  }
  for (const expected of mustContain) {
    if (!check.text.includes(expected)) {
      throw new Error(`${label}: expected text ${JSON.stringify(expected)} missing`);
    }
  }
  for (const forbidden of mustExclude) {
    if (check.text.includes(forbidden)) {
      throw new Error(`${label}: leaked forbidden text ${JSON.stringify(forbidden)}`);
    }
  }
  const axeResult = await page.evaluate(async () => {
    const res = await window.axe.run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    });
    return res.violations.filter((v) => v.impact === "critical" || v.impact === "serious");
  });
  if (axeResult.length > 0) {
    throw new Error(`${label}: axe violations: ${JSON.stringify(axeResult.map((v) => v.id))}`);
  }
}

try {
  await loginAs(payload.outsiderUsername, payload.password);
  for (const item of [
    { url: "/", label: "home", mustContain: [payload.publicGroup, payload.pubTitle], mustExclude: payload.forbidden },
    {
      url: `/materials/${payload.pubId}/`,
      label: "detail",
      mustContain: [payload.publicGroup, payload.pubCol],
      mustExclude: [...payload.forbidden, payload.crossCol],
    },
    { url: "/workspace/starred/", label: "starred", mustContain: [payload.publicGroup, payload.pubTitle], mustExclude: payload.forbidden },
    { url: "/workspace/recent/?tab=team", label: "recent-team", mustContain: [payload.publicGroup, payload.pubTitle], mustExclude: payload.forbidden },
  ]) {
    await page.goto(`${payload.baseUrl}${item.url}`, { waitUntil: "networkidle" });
    await auditCurrentPage(item.label, item.mustContain, item.mustExclude);
  }

  // Submit bulk materials form from / via UI
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
  await page.check(`input[name="materials"][value="${payload.pubId}"]`);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('.bulk-selection-toolbar button[type="submit"]'),
  ]);
  await auditCurrentPage("bulk-materials", [payload.publicGroup, payload.pubTitle], payload.forbidden);

  // Logout and login as partial manager for /manage/collections/
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('form[action="/logout/"] button[type="submit"]'),
  ]);
  await loginAs(payload.mgrUsername, payload.password);
  await page.goto(`${payload.baseUrl}/manage/collections/`, { waitUntil: "networkidle" });
  await auditCurrentPage("manage-collections", [payload.managedGroup, payload.crossCol], payload.forbidden);

  if (pageErrors.length > 0) {
    throw new Error(`Page errors: ${pageErrors.join("; ")}`);
  }
  return { ok: true };
} finally {
  await ctx.close();
}
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)

        result = run_node_playwright(
            self,
            scenario_js,
            payload={
                "baseUrl": self.server.base_url,
                "outsiderUsername": self.outsider.username,
                "mgrUsername": self.mgr.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pubId": self.cross_pub.pk,
                "pubTitle": self.cross_pub.title,
                "publicGroup": self.public_group.name,
                "managedGroup": self.managed_group.name,
                "pubCol": self.col_pub.name,
                "crossCol": self.col_cross.name,
                "forbidden": [
                    self.secret_group.name,
                    self.inactive_group.name,
                    self.secret_folder.name,
                    self.col_secret.name,
                    self.col_inactive.name,
                ],
            },
            include_axe=True,
        )
        self.assertTrue(result.get("ok"))
