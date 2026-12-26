"""Check scoped project navigation and overdue reviews with and without scripting."""

from datetime import timedelta
import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class ProjectDashboardBrowserTests(unittest.TestCase):
    def test_switch_projects_and_open_overdue_reviews(self):
        from django.utils import timezone

        from library.models import ProjectTask, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        manager = SeedFactory.create_user("dashboard_manager", is_staff=True)
        UserAccountState.objects.filter(user=manager).update(onboarding_dismissed=True)
        former = SeedFactory.create_user("dashboard_former")
        projects = []
        today = timezone.localdate()
        for name, title in (("传感器标定", "传感器误差分析"), ("海洋观测", "近岸潮位观测记录")):
            group = SeedFactory.create_group(name, managers=[manager])
            item, _ = SeedFactory.create_material_with_version(
                title=title + " · " + "calibration_data_" * 5, groups=[group], uploaded_by=manager
            )
            item.lifecycle_status = "in_review"
            item.due_date = today - timedelta(days=2)
            item.save()
            upcoming, _ = SeedFactory.create_material_with_version(
                title=f"{name}下周计划", groups=[group], uploaded_by=manager
            )
            upcoming.lifecycle_status = "in_review"
            upcoming.due_date = today + timedelta(days=7)
            upcoming.save()
            for user in (manager, former):
                ProjectTask.objects.create(
                    group=group, title=f"{name} · {user.username}", assignee=user, start_date=today, deadline=today
                )
            projects.append({"id": str(group.pk), "title": title, "upcoming": upcoming.title, "name": name})

        path = f"/projects/dashboard/?project={projects[0]['id']}"
        reports = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(manager.username, DEFAULT_E2E_PASSWORD),
            routes=[path, f"{path}&queue=overdue"],
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)

        for js in (False, True):
            with self.subTest(javascript=js):
                run_node_playwright(
                    self,
                    r"""
                    const ctx = await browser.newContext({
                      baseURL: payload.baseUrl, javaScriptEnabled: payload.js,
                      viewport: {width: 320, height: 640}, hasTouch: true,
                    });
                    try {
                      const page = await ctx.newPage();
                      page.setDefaultTimeout(7000);
                      await page.goto('/login/');
                      await page.fill('input[name=username]', payload.user);
                      await page.fill('input[name=password]', payload.password);
                      await Promise.all([
                        page.waitForURL(url => !url.pathname.includes('/login/')),
                        page.click('button[type=submit]'),
                      ]);
                      await page.goto(payload.path);
                      const main = page.getByRole('main');
                      const select = main.locator('select[name=project]');
                      const checkPage = async (project, other, queue = null) => {
                        await page.waitForURL(url => url.pathname === '/projects/dashboard/' &&
                          url.searchParams.get('project') === project.id && url.searchParams.get('queue') === queue);
                        await main.getByRole('heading', {name:'项目驾驶舱', level:1}).waitFor();
                        const text = await main.textContent();
                        if (text.includes(other.title) || text.includes(other.upcoming))
                          throw Error('Unexpected record from project ' + other.id);
                        if (await page.evaluate(() => document.documentElement.scrollWidth > innerWidth))
                          throw Error('Horizontal overflow on ' + page.url());
                      };
                      for (const [index, project] of payload.projects.entries()) {
                        const other = payload.projects[1 - index];
                        if (index) {
                          await select.selectOption(project.id);
                          await main.getByRole('button', {name:'切换项目'}).click();
                        }
                        await checkPage(project, other);
                        if (await select.inputValue() !== project.id) throw Error('Wrong project selected');
                        const dispatch = main.getByRole('link', {name:'审阅调度'});
                        await dispatch.waitFor();
                        const url = new URL(await dispatch.getAttribute('href'), page.url());
                        if (url.pathname !== '/workbench/dispatch/' || url.searchParams.get('project') !== project.id)
                          throw Error('Dispatch lost the project scope: ' + url);
                        const team = main.getByRole('link', {name:'负载', exact:true});
                        await team.focus();
                        await page.keyboard.press('Enter');
                        await page.waitForURL(url => url.hash === '#team');
                        const plan = "/projects/" + project.id + "/plan/";
                        await main.getByRole('link', {name: payload.user + ' 项目任务 1', exact:true}).click();
                        await page.waitForURL(url => url.pathname === plan && url.searchParams.get('due') === 'open'
                          && url.searchParams.get('member') === payload.member);
                        await main.getByText(project.name + ' · ' + payload.user, {exact:true}).waitFor();
                        if (await main.getByText(project.name + ' · ' + payload.former, {exact:true}).count())
                          throw Error('Removed member task included in current workload');
                        await page.goBack();
                        await checkPage(project, other);
                        await main.getByRole('link', {name:'待改派 1 项'}).click();
                        await page.waitForURL(url => url.pathname === plan && url.searchParams.get('view') === 'responsibilities');
                        await main.getByText(project.name + ' · ' + payload.former, {exact:true}).waitFor();
                        await page.goBack();
                        await checkPage(project, other);
                        const overdue = main.locator('[data-queue=overdue]');
                        await overdue.focus();
                        await page.keyboard.press('Enter');
                        await checkPage(project, other, 'overdue');
                        await main.getByRole('heading', {name:'已逾期的审阅', level:2}).waitFor();
                        const results = main.locator('.pd-results');
                        await results.getByText(project.title).waitFor();
                        if ((await results.textContent()).includes(project.upcoming))
                          throw Error('Upcoming record in overdue reviews');
                        const search = main.getByRole('searchbox', {name: '搜索当前明细'});
                        await search.fill(project.title);
                        await search.press('Enter');
                        await page.waitForURL(url => url.searchParams.get('q') === project.title);
                        await results.getByText(project.title).click();
                        await main.getByRole('link', {name:'返回驾驶舱明细'}).click();
                        await checkPage(project, other, 'overdue');
                        if (await search.inputValue() !== project.title || !new URL(page.url()).hash.startsWith('#pd-item-'))
                          throw Error('Lost dashboard search or row after viewing material');
                        await main.getByRole('link', {name:'返回总览'}).click();
                        await checkPage(project, other);
                        if (await main.locator('.pd-results').count()) throw Error('Detail still open after return');
                      }
                    } finally {
                      await ctx.close();
                    }
                    """,
                    {
                        "baseUrl": server.base_url,
                        "path": path,
                        "projects": projects,
                        "js": js,
                        "user": manager.username,
                        "member": str(manager.pk),
                        "former": former.username,
                        "password": DEFAULT_E2E_PASSWORD,
                    },
                )
