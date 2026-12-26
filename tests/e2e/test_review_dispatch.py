"""Manager review scheduling on a small screen, with and without scripting."""

from datetime import timedelta
import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix, build_axe_run_options
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class ReviewDispatchBrowserTests(unittest.TestCase):
    def test_preview_and_confirm(self):
        from django.utils import timezone

        from library.models import Material, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        manager = SeedFactory.create_user("dispatch_manager", is_staff=True)
        UserAccountState.objects.filter(user=manager).update(onboarding_dismissed=True)
        busy = SeedFactory.create_user("reviewer_a")
        available = SeedFactory.create_user("reviewer_b")
        deadline = timezone.localdate() + timedelta(days=7)
        retained = deadline + timedelta(days=3)
        cases = []
        for js in (False, True):
            group = SeedFactory.create_group(
                f"多传感器实验项目 {int(js)}", members=[busy, available], managers=[manager], created_by=manager
            )
            pending = []
            for index in range(2):
                item, _ = SeedFactory.create_material_with_version(
                    title=f"标定实验 {index} · " + "sensor_calibration_" * 4,
                    groups=[group],
                    uploaded_by=manager,
                )
                item.lifecycle_status = "in_review"
                item.due_date = retained if index else None
                item.save()
                pending.append(item)
            assigned = Material.objects.create(
                title="已安排审阅", uploaded_by=manager, lifecycle_status="in_review", assigned_reviewer=busy
            )
            assigned.groups.add(group)
            cases.append((js, f"/workbench/dispatch/?project={group.pk}", pending, assigned))

        reports = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(manager.username, DEFAULT_E2E_PASSWORD),
            routes=[cases[0][1]],
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)
        for js, path, pending, assigned in cases:
            with self.subTest(javascript=js):
                result = run_node_playwright(
                    self,
                    r"""
                    const ctx = await browser.newContext({
                      baseURL: payload.baseUrl, javaScriptEnabled: payload.js,
                      viewport: {width: 320, height: 640}, hasTouch: true,
                    });
                    try {
                      const page = await ctx.newPage();
                      page.setDefaultTimeout(7000);
                      const checkWidth = async stage => {
                        if (await page.evaluate(() => document.documentElement.scrollWidth > innerWidth))
                          throw Error(stage + ' overflow');
                      };
                      await page.goto('/login/');
                      await page.fill('input[name=username]', payload.user);
                      await page.fill('input[name=password]', payload.password);
                      await Promise.all([
                        page.waitForURL(url => !url.pathname.includes('/login/')),
                        page.click('button[type=submit]'),
                      ]);
                      await page.goto(payload.path);
                      await page.getByRole('heading', {name:'审阅调度', level:1}).waitFor();
                      const selectors = 'select[name^="reviewer_"]';
                      const summary = async (...expected) => {
                        const actual = await page.locator('.dispatch-summary dd').allTextContents();
                        if (actual.join() !== expected.join()) throw Error('Batch summary: ' + actual);
                      };
                      await summary(2,1,1,0);
                      const picks = await page.locator(selectors).evaluateAll(nodes => nodes.map(n => n.value));
                      if (picks.length !== 2 || picks.some(id => !id))
                        throw Error('Expected two suggested reviewers, got ' + JSON.stringify(picks));
                      if (payload.js) {
                        await page.getByRole('button', {name:'7 天后'}).click();
                        if (await page.locator('input[name=deadline]').inputValue() !== payload.deadline)
                          throw Error('Shortcut date differs from site date');
                        await summary(2,2,0,0);
                        const replace = page.locator('[name=replace]');
                        await replace.check();
                        await page.locator('[data-date=""]').click();
                        if (await replace.isChecked() || !await replace.isDisabled())
                          throw Error('Clearing the default date should also reset overwrite');
                        await summary(2,1,1,0);
                        await page.getByRole('button', {name:'全部跳过'}).click();
                        await summary(0,0,0,2);
                        if (!await page.getByRole('button', {name:'预览分配'}).isDisabled())
                          throw Error('Empty selection allowed');
                        await page.getByRole('button', {name:'恢复建议'}).click();
                        const restored = await page.locator(selectors).evaluateAll(nodes => nodes.map(n => n.value));
                        if (restored.join() !== picks.join()) throw Error('Lost suggestions');
                        await page.locator(selectors).first().selectOption('');
                        await summary(1,0,1,1);
                        const projected = await page.locator('[data-after]').allTextContents();
                        if (projected.reduce((n, val) => n + Number(val), 0) !== 2)
                          throw Error('Wrong projected workloads');
                        await page.locator(selectors).first().selectOption(picks[0]);
                      }
                      await page.locator('input[name=deadline]').fill(payload.deadline);
                      if (payload.js) {
                        await summary(2,2,0,0);
                        await page.getByRole('link', {name:'调整截止日期'}).click();
                        if (!await page.locator('#dispatch-date').evaluate(el => document.activeElement === el))
                          throw Error('Date link did not focus the input');
                      }
                      await checkWidth('selection');
                      await page.getByRole('button', {name:'预览分配'}).click();
                      const confirm = page.getByRole('button', {name:'确认指派'});
                      await confirm.waitFor();
                      await summary(2,2,0,0);
                      await checkWidth('preview');
                      let preview = null;
                      if (payload.js) {
                        await page.evaluate(helpers.axeSrc);
                        preview = await page.evaluate(async opts => {
                          const report = await window.axe.run(document, opts);
                          return {label:'dispatch preview', violations:report.violations};
                        }, payload.axeOptions);
                      }
                      const other = await ctx.newPage();
                      await other.goto(payload.path);
                      if (await other.locator(selectors).count() !== 2)
                        throw Error('Preview changed the pending queue before confirmation');
                      await other.close();
                      await page.getByRole('button', {name:'返回调整'}).click();
                      if ((await page.locator('input[name=deadline]').inputValue()) !== payload.deadline)
                        throw Error('Lost deadline');
                      await summary(2,2,0,0);
                      await page.getByRole('button', {name:'预览分配'}).click();
                      await confirm.click();
                      await page.getByText(/已指派/).first().waitFor({state:'attached'});
                      await page.getByText('本项目剩余 0 份待指派').waitFor();
                      if (!payload.js) await page.getByRole('link', {name:/下一个项目/}).waitFor();
                      await page.goto(payload.path);
                      await page.getByRole('heading', {name:'审阅调度', level:1}).waitFor();
                      if (await page.locator(selectors).count()) throw Error('Unassigned rows after confirmation');
                      await checkWidth('empty queue');
                      return {picks, preview};
                    } finally {
                      await ctx.close();
                    }
                    """,
                    {
                        "baseUrl": server.base_url,
                        "path": path,
                        "js": js,
                        "user": manager.username,
                        "password": DEFAULT_E2E_PASSWORD,
                        "deadline": deadline.isoformat(),
                        "axeOptions": build_axe_run_options(),
                    },
                    include_axe=js,
                )
                if js:
                    assert_no_a11y_violations(result["preview"], test_case=self)
                self.assertEqual(result["picks"][0], str(available.pk))
                for item, expected in zip(pending, [deadline, retained], strict=True):
                    item.refresh_from_db()
                    self.assertEqual(item.due_date, expected)
                self.assertCountEqual(result["picks"], [str(item.assigned_reviewer_id) for item in pending])
                assigned.refresh_from_db()
                self.assertEqual(assigned.assigned_reviewer_id, busy.pk)
                self.assertIsNone(assigned.due_date)
