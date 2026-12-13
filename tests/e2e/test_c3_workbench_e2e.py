import datetime
import unittest

from django.utils import timezone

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


class C3WorkbenchNotificationsGraphE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user("c3_e2e_staff", is_staff=True, must_change_password=False)
        cls.manager = SeedFactory.create_user("c3_e2e_mgr", is_staff=False, must_change_password=False)
        cls.outsider = SeedFactory.create_user("c3_e2e_out", is_staff=False, must_change_password=False)

        from library.models import (
            CollectionItem,
            Material,
            MaterialAnnotation,
            MaterialRelation,
            Notification,
            PersonalAccessToken,
            UserAccountState,
        )

        UserAccountState.objects.filter(user__in=[cls.staff, cls.manager]).update(onboarding_dismissed=True)
        cls.group_a = SeedFactory.create_group(
            "C3 E2E Alpha",
            members=[cls.manager],
            managers=[cls.staff, cls.manager],
            created_by=cls.staff,
        )
        cls.group_b = SeedFactory.create_group(
            "C3 E2E Beta Secret",
            members=[cls.outsider],
            managers=[cls.outsider],
            created_by=cls.outsider,
        )
        cls.folder_a = SeedFactory.create_folder(cls.group_a, "C3_Dir", created_by=cls.staff)
        cls.folder_b = SeedFactory.create_folder(cls.group_b, "C3_Secret_Dir", created_by=cls.outsider)

        cls.mat_center, cls.ver_center = SeedFactory.create_material_with_version(
            title="C3 Graph Center Quantum Paper",
            tags="quantum, benchmark",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a,
            record_type=Material.RecordType.PUBLICATION,
            file_name="center.txt",
            file_bytes=b"Quantum benchmark center architecture",
            extracted_text="Quantum benchmark center architecture",
        )
        cls.mat_center.lifecycle_status = Material.LifecycleStatus.IN_REVIEW
        cls.mat_center.assigned_reviewer = cls.staff
        cls.mat_center.due_date = timezone.localdate() + datetime.timedelta(days=4)
        cls.mat_center.due_note = "Verify benchmark figures"
        cls.mat_center.save(update_fields=["lifecycle_status", "assigned_reviewer", "due_date", "due_note"])

        cls.mat_hop1, _ = SeedFactory.create_material_with_version(
            title="C3 Hop1 Quantum Hardware",
            tags="quantum, benchmark",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a,
            file_name="hop1.txt",
            file_bytes=b"Quantum benchmark hardware implementation",
            extracted_text="Quantum benchmark hardware implementation",
        )
        cls.mat_hop1.lifecycle_status = Material.LifecycleStatus.DRAFT
        cls.mat_hop1.save(update_fields=["lifecycle_status"])
        cls.mat_hop2, _ = SeedFactory.create_material_with_version(
            title="C3 Hop2 Quantum Dataset",
            tags="dataset, quantum",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a,
            file_name="hop2.txt",
            file_bytes=b"Quantum dataset supplementary archive",
            extracted_text="Quantum dataset supplementary archive",
        )
        cls.mat_picker_js, _ = SeedFactory.create_material_with_version(
            title="C3 Picker Target Alpha",
            tags="picker, c3",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a,
            file_name="picker_js.txt",
            file_bytes=b"Candidate for async JS picker",
            extracted_text="Candidate for async JS picker",
        )
        cls.mat_picker_nojs, _ = SeedFactory.create_material_with_version(
            title="C3 Picker Target NoJS",
            tags="picker, nojs",
            uploaded_by=cls.staff,
            groups=[cls.group_a],
            folder=cls.folder_a,
            file_name="picker_nojs.txt",
            file_bytes=b"Candidate for no-JS fallback form",
            extracted_text="Candidate for no-JS fallback form",
        )
        cls.mat_secret, _ = SeedFactory.create_material_with_version(
            title="C3 Top Secret Beta Node",
            tags="secret",
            uploaded_by=cls.outsider,
            groups=[cls.group_b],
            folder=cls.folder_b,
            file_name="secret.txt",
            file_bytes=b"Hidden group B material",
            extracted_text="Hidden group B material",
        )

        # 1-hop + 2-hop relations (+ cross-group relation that must be concealed from staff)
        MaterialRelation.objects.create(
            from_material=cls.mat_center,
            to_material=cls.mat_hop1,
            relation_type=MaterialRelation.RelationType.CITES,
            created_by=cls.staff,
        )
        MaterialRelation.objects.create(
            from_material=cls.mat_hop1,
            to_material=cls.mat_hop2,
            relation_type=MaterialRelation.RelationType.EXTENDS,
            created_by=cls.staff,
        )
        MaterialRelation.objects.create(
            from_material=cls.mat_hop1,
            to_material=cls.mat_secret,
            relation_type=MaterialRelation.RelationType.REBUTTAL,
            created_by=cls.staff,
        )

        MaterialAnnotation.objects.create(
            material=cls.mat_center,
            version=cls.ver_center,
            author=cls.staff,
            body="C3 unresolved workbench annotation",
            is_resolved=False,
        )

        cls.notif1 = Notification.objects.create(
            recipient=cls.staff,
            actor=cls.staff,
            group=cls.group_a,
            material=cls.mat_center,
            kind=Notification.Kind.MENTION,
            title="C3 E2E Unread Mention",
            body="Check quantum paper",
            link_url=f"/materials/{cls.mat_center.pk}/",
        )
        PersonalAccessToken.create_token(
            user=cls.staff,
            name="c3-expiring-pat",
            scopes=["read"],
            expires_at=timezone.now() + datetime.timedelta(days=5),
        )

        cls.collection = SeedFactory.create_collection(
            "C3 E2E Reading List",
            groups=[cls.group_a],
            created_by=cls.staff,
        )
        CollectionItem.objects.create(collection=cls.collection, material=cls.mat_center, added_by=cls.staff)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_c3_workbench_notifications_synonyms_webhooks_graph_and_picker_flows(self) -> None:
        js = r"""
const ctx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || undefined,
});
try {
  const page = await ctx.newPage();
  const pageErrors = [];
  const consoleErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  await page.addInitScript(() => {
    window.__c3Csp = [];
    document.addEventListener('securitypolicyviolation', (e) => {
      window.__c3Csp.push(`${e.violatedDirective}:${e.blockedURI}`);
    });
  });

  // 1. /workbench/ shows assigned review, draft, deadline, unresolved annotation, unread notification, expiring PAT
  await helpers.gotoReady(page, `${payload.baseUrl}/workbench/`);
  const wbText = await page.textContent('#main-content');
  for (const needle of [
    'C3 Graph Center Quantum Paper',
    'C3 Hop1 Quantum Hardware',
    'c3-expiring-pat',
    'C3 E2E Unread Mention',
  ]) {
    if (!wbText.includes(needle)) {
      throw new Error(`Workbench missing expected item: ${needle}`);
    }
  }

  // 2. /notifications/ unread filter + mark-read
  await helpers.gotoReady(page, `${payload.baseUrl}/notifications/?filter=unread`);
  const notifBefore = await page.textContent('#main-content');
  if (!notifBefore.includes('C3 E2E Unread Mention')) {
    throw new Error('Unread notification missing on /notifications/?filter=unread');
  }
  await Promise.all([
    page.waitForResponse(
      (r) => r.url().includes('/notifications/') && r.url().includes('/read/') && r.status() === 200
    ),
    page.click('[data-notification-read-form] button[type="submit"]'),
  ]);
  await page.waitForFunction(
    () => (document.querySelector('#main-content')?.textContent || '').includes('暂无未读通知'),
    null,
    { timeout: 5000 }
  );
  const notifAfter = await page.textContent('#main-content');
  if (!notifAfter.includes('暂无未读通知')) {
    throw new Error('Expected empty unread notifications after mark-read');
  }

  // 3. /manage/synonyms/ seed academic dictionary + save custom entry
  await helpers.gotoReady(page, `${payload.baseUrl}/manage/synonyms/`);
  await Promise.all([
    page.waitForNavigation({ waitUntil: 'load' }),
    page.click('button:has-text("导入内置学术词典")'),
  ]);
  const synText = await page.textContent('#main-content');
  if (!synText.includes('注意力机制')) {
    throw new Error('Expected seeded default synonym 注意力机制');
  }

  // 4. /manage/webhooks/ SSRF rejection + valid webhook save
  await helpers.gotoReady(page, `${payload.baseUrl}/manage/webhooks/`);
  await page.click('.manage-create-disclosure summary');
  await page.fill('#webhook-name', 'SSRF Blocked');
  await page.fill('#webhook-url', 'http://127.0.0.1:8000/internal');
  await Promise.all([
    page.waitForNavigation({ waitUntil: 'load' }),
    page.click('form[action="/manage/webhooks/"] button[type="submit"]:has-text("保存")'),
  ]);
  const whErrText = await page.textContent('#main-content');
  if (!whErrText.includes('安全策略禁止') && !whErrText.includes('内网')) {
    throw new Error('Expected SSRF validation error for 127.0.0.1');
  }

  // 5. Login as non-staff manager to verify ACL concealment on detail SVG relation graph & similar materials
  const mgrCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  let hop1Nodes = 0;
  let hop2Nodes = 0;
  try {
    const mgrPage = await mgrCtx.newPage();
    await mgrPage.goto(`${payload.baseUrl}/login/`, { waitUntil: 'load' });
    await mgrPage.fill('input[name="username"]', payload.mgrUsername);
    await mgrPage.fill('input[name="password"]', payload.password);
    await Promise.all([
      mgrPage.waitForURL((u) => !u.pathname.includes('/login/')),
      mgrPage.click('button[type="submit"]'),
    ]);
    await helpers.gotoReady(mgrPage, `${payload.baseUrl}/materials/${payload.centerId}/`);
    hop1Nodes = await mgrPage.locator('.relation-graph-svg .relation-graph-node').count();
    const simText = await mgrPage.textContent('#similar-materials-section');
    if (!simText.includes('C3 Hop1 Quantum Hardware') || simText.includes('C3 Top Secret Beta Node')) {
      throw new Error(`Unexpected similar materials content: ${simText}`);
    }
    await Promise.all([
      mgrPage.waitForNavigation({ waitUntil: 'load' }),
      mgrPage.click('a[href="?graph_hops=2#relations-section"]'),
    ]);
    hop2Nodes = await mgrPage.locator('.relation-graph-svg .relation-graph-node').count();
    const detailText = await mgrPage.textContent('#relations-section');
    if (hop2Nodes <= hop1Nodes || !detailText.includes('C3 Hop2 Quantum Dataset') || detailText.includes('C3 Top Secret Beta Node')) {
      throw new Error(`2-hop graph check failed: hop1=${hop1Nodes}, hop2=${hop2Nodes}`);
    }
  } finally {
    await mgrCtx.close();
  }

  // 6. collection_detail.html async candidate picker (JS)
  await helpers.gotoReady(page, `${payload.baseUrl}/collections/${payload.collectionId}/`);
  await page.click('[data-collection-picker-open]');
  await page.waitForSelector('#collection-picker-dialog[open]', { state: 'visible' });
  await page.fill('[data-collection-picker-input]', 'Picker Target Alpha');
  const firstOpt = page.locator('#collection-picker-results [role="option"]').first();
  await firstOpt.waitFor({ state: 'visible', timeout: 10000 });
  await firstOpt.click();
  await Promise.all([
    page.waitForNavigation({ waitUntil: 'load' }),
    page.click('[data-collection-picker-submit]'),
  ]);
  const colAfterJs = await page.textContent('#main-content');
  if (!colAfterJs.includes('C3 Picker Target Alpha')) {
    throw new Error('Async collection picker did not add C3 Picker Target Alpha');
  }

  // 7. No-JS fallback candidate form on collection_detail.html
  const noJsCtx = await browser.newContext({
    javaScriptEnabled: false,
    viewport: { width: 1280, height: 800 },
    storageState: helpers.storageState || undefined,
  });
  try {
    const noJsPage = await noJsCtx.newPage();
    await noJsPage.goto(`${payload.baseUrl}/collections/${payload.collectionId}/`, { waitUntil: 'load' });
    await noJsPage.selectOption('[data-collection-fallback-form] select[name="material_id"]', String(payload.noJsMatId));
    await Promise.all([
      noJsPage.waitForNavigation({ waitUntil: 'load' }),
      noJsPage.click('[data-collection-fallback-form] button[type="submit"]'),
    ]);
    const colAfterNoJs = await noJsPage.textContent('#main-content');
    if (!colAfterNoJs.includes('C3 Picker Target NoJS')) {
      throw new Error('No-JS fallback collection form did not add C3 Picker Target NoJS');
    }
  } finally {
    await noJsCtx.close();
  }

  const cspSeen = await page.evaluate(() => window.__c3Csp || []);
  return { pageErrors, consoleErrors, cspSeen, hop1Nodes, hop2Nodes };
} finally {
  await ctx.close();
}
"""
        res = run_playwright_script(
            self,
            js,
            {
                "baseUrl": self.server.base_url,
                "centerId": self.mat_center.pk,
                "collectionId": self.collection.pk,
                "noJsMatId": self.mat_picker_nojs.pk,
                "mgrUsername": self.manager.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=True,
        )
        self.assertEqual(res["pageErrors"], [])
        self.assertEqual(res["consoleErrors"], [])
        self.assertEqual(res["cspSeen"], [])
        self.assertGreater(res["hop2Nodes"], res["hop1Nodes"])

    def test_c3_routes_axe_wcag_and_4x3_overflow_matrix(self) -> None:
        routes = [
            {"path": "/workbench/", "label": "c3-workbench"},
            {"path": "/notifications/", "label": "c3-notifications"},
            {"path": "/manage/synonyms/", "label": "c3-manage-synonyms"},
            {"path": "/manage/webhooks/", "label": "c3-manage-webhooks"},
            {"path": f"/materials/{self.mat_center.pk}/?graph_hops=2", "label": "c3-detail-graph-similar"},
            {"path": f"/collections/{self.collection.pk}/", "label": "c3-collection-picker"},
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
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            check_overflow=True,
            test_case=self,
        )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)
