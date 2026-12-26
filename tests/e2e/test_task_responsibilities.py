"""Recover a departed member's task from the portfolio, with and without JavaScript."""

from datetime import timedelta
import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class TaskResponsibilitiesBrowserTests(unittest.TestCase):
    def test_reassignment(self):
        from django.utils import timezone

        from library.models import ProjectTask, UserAccountState
        from library.permissions import sync_group_membership_from_m2ms

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        lead = SeedFactory.create_user("project_manager")
        former = SeedFactory.create_user("former_member", first_name="许佳")
        member = SeedFactory.create_user("new_owner", first_name="黄莹")
        UserAccountState.objects.filter(user__in=(lead, member)).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("水声设备验证", members=[member], managers=[lead])
        sync_group_membership_from_m2ms(group)
        today = timezone.localdate()
        dates = dict(start_date=today - timedelta(days=4), deadline=today - timedelta(days=1))
        task = ProjectTask.objects.create(group=group, title="校准仪器", assignee=former, **dates)
        child = ProjectTask.objects.create(group=group, title="比对结果", assignee=lead, **dates)
        child.dependencies.add(task)
        queue = f"/projects/{group.pk}/plan/?view=responsibilities"
        for js in (False, True):
            with self.subTest(javascript=js):
                ProjectTask.objects.filter(pk=task.pk).update(assignee=former)
                run_node_playwright(
                    self,
                    r"""
                    const options={baseURL:payload.baseUrl, javaScriptEnabled:payload.js,
                      viewport:{width:payload.js?1280:320,height:payload.js?800:640}};
                    const manager=await browser.newContext(options);
                    const recipient=await browser.newContext(options);
                    try {
                      const errors=[];
                      const click=(page,el)=>Promise.all([page.waitForNavigation({waitUntil:'load'}),el.click()]);
                      const login=async (context,user)=>{
                        const page=await context.newPage();
                        page.setDefaultTimeout(7000);
                        page.on('pageerror',e=>errors.push(String(e)));
                        page.on('console',m=>{if(m.type()==='error') errors.push(m.text());});
                        page.on('response',r=>{if(r.status()>=400) errors.push(r.status()+' '+r.url());});
                        await page.goto('/login/');
                        await page.fill('input[name=username]',user);
                        await page.fill('input[name=password]',payload.password);
                        await click(page,page.locator('button[type=submit]'));
                        return page;
                      };
                      const page=await login(manager,payload.lead);
                      const main=page.getByRole('main');
                      const link=name=>main.getByRole('link',{name});
                      const check=async(current=page)=>{
                        if(await current.evaluate(()=>document.documentElement.scrollWidth>innerWidth))
                          throw Error('Horizontal overflow at '+current.url());
                        if(errors.length) throw Error(errors.join('\n'));
                      };
                      await page.goto('/projects/portfolio/');
                      await check();
                      await click(page,link(/待改派 1 项/));
                      await main.getByRole('heading',{name:'责任核查'}).waitFor();
                      await main.locator('summary').filter({hasText:'后续 1 项'}).click();
                      await link('比对结果').waitFor();
                      await check();
                      await click(page,link('校准仪器'));
                      if(await main.getByRole('button',{name:/^(开始|完成)$/}).count())
                        throw Error('Invalid assignee still has progress controls');
                      await click(page,link(/待改派.*核查/));
                      await main.getByLabel('当前负责人').waitFor();
                      if(await main.getByLabel('当前负责人').inputValue()!==payload.former)
                        throw Error('Previous assignee filter missing');
                      const form=main.getByRole('form',{name:'改派 校准仪器'});
                      await form.getByLabel('新负责人').selectOption(payload.uid);
                      await click(page,form.getByRole('button',{name:'确认改派'}));
                      await main.getByText(/暂无待改派任务/).waitFor();
                      await check();
                      await click(page,link('全部未完成 2 项'));
                      await main.getByRole('article',{name:'校准仪器'}).getByText('黄莹 · @new_owner',{exact:true}).waitFor();
                      await click(page,main.getByRole('heading',{name:'比对结果'}).getByRole('link'));
                      await link('前置未完成').waitFor();
                      await check();
                      const other=await login(recipient,payload.recipient);
                      await other.goto('/workbench/agenda/');
                      await other.getByRole('link',{name:'校准仪器'}).waitFor();
                      await check(other);
                    } finally {await manager.close();await recipient.close();}
                    """,
                    dict(
                        baseUrl=server.base_url,
                        js=js,
                        lead=lead.username,
                        recipient=member.username,
                        former=str(former.pk),
                        uid=str(member.pk),
                        password=DEFAULT_E2E_PASSWORD,
                    ),
                )
                task.refresh_from_db()
                self.assertEqual(task.assignee_id, member.pk)
                self.assertTrue(child.dependencies.filter(pk=task.pk).exists())
        ProjectTask.objects.filter(pk=task.pk).update(assignee=former, title="校准记录" + "record_" * 20)
        reports = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(lead.username, DEFAULT_E2E_PASSWORD),
            routes=[
                queue,
                queue + "&scope=all",
                f"/projects/{group.pk}/plan/",
                "/projects/portfolio/",
                f"/projects/{group.pk}/members/",
                f"/research/handover/?group={group.pk}",
            ],
            bypass_csp=False,
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)
