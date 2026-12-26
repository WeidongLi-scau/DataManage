"""Exercise the planning cycle from the dashboard using server-rendered forms."""

from datetime import timedelta
import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class ProjectPlanBrowserTests(unittest.TestCase):
    def test_plan_workflow(self):
        from django.utils import timezone

        from library.models import Material, ProjectTask, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        manager = SeedFactory.create_user("plan_manager", is_staff=True)
        UserAccountState.objects.filter(user=manager).update(onboarding_dismissed=True)
        today = timezone.localdate()
        group = SeedFactory.create_group("水声传感器标定", managers=[manager])
        result = Material.objects.create(
            title="标定数据集",
            record_type="code_data",
            document_date=today,
            uploaded_by=manager,
            lifecycle_status="final",
        )
        result.groups.add(group)
        plan = f"/projects/{group.pk}/plan/"
        for js in (False, True):
            with self.subTest(javascript=js):
                run_node_playwright(
                    self,
                    r"""
                const ctx=await browser.newContext({baseURL:payload.baseUrl,javaScriptEnabled:payload.js,
                  viewport:{width:payload.js ? 1280:320,height:payload.js?800:640}});
                try {
                  const page=await ctx.newPage();
                  page.setDefaultTimeout(7000);
                  const errors=[];
                  page.on('pageerror', e=>errors.push(String(e)));
                  page.on('console', msg=>{if(msg.type()==='error') errors.push(msg.text());});
                  page.on('response', res=>{if(res.status()>=400) errors.push(res.status()+' '+res.url());});
                  const main=page.getByRole('main');
                  const link=(name)=>main.getByRole('link',{name,exact:true}).first();
                  const button=(name)=>main.getByRole('button',{name,exact:true}).first();
                  const check=async (title='项目计划')=>{
                    await main.getByRole('heading',{level:1,name:title,exact:true}).waitFor();
                    if(!(await page.title()).includes(title) || !(await main.innerText()).trim())
                      throw Error('Missing page content at '+page.url());
                    if(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth))
                      throw Error('Horizontal overflow at '+page.url());
                    if(errors.length) throw Error(errors.join('\n'));
                  };
                  const click=async el=>Promise.all([page.waitForNavigation({waitUntil:'load'}),el.click()]);
                  await page.goto('/login/');
                  await page.fill('input[name=username]',payload.user);
                  await page.fill('input[name=password]',payload.password);
                  await click(page.locator('button[type=submit]'));
                  await page.goto('/projects/dashboard/?project='+payload.group);
                  await check('项目驾驶舱');
                  await click(link('项目计划'));
                  await check();
                  const milestone='设备验证'+payload.suffix,first='校验仪器'+payload.suffix,last='比对结果'+payload.suffix;
                  const create=async (title,task=false,dep=false)=>{
                    await check();
                    const form=main.locator('#plan-form');
                    await form.locator('[name=title]').fill(title);
                    await form.locator('[name=deadline]').fill(payload.until);
                    if(task) {
                      await form.locator('[name=assignee]').selectOption(payload.uid);
                      if(!await form.locator('[name=milestone]').inputValue())
                        throw Error('Milestone not preselected');
                      if(dep) await form.getByRole('checkbox',{name:new RegExp(first)}).check();
                    }
                    await click(button(task?'创建任务':'创建里程碑'));
                    await check();
                    await main.getByRole('heading',{name:title,exact:true}).waitFor();
                  };
                  await click(link('新建里程碑'));
                  await create(milestone);
                  await click(link('添加任务'));
                  await create(first,true);
                  await click(link('里程碑 · '+milestone));
                  await click(link('添加任务'));
                  await create(last,true,true);
                  await link('前置未完成').waitFor();
                  if(await button('开始').count() || await button('完成').count())
                    throw Error('Blocked task was actionable');
                  await click(link(first));
                  await click(button('完成'));
                  await click(link(last));
                  await click(button('开始'));
                  await check();
                  await page.goto('/workbench/');
                  await click(link(last));
                  await click(button('完成'));
                  await click(link('里程碑 · '+milestone));
                  await click(button('完成'));
                  await click(link('任务看板'));
                  await main.locator('input[name=q]').fill(last);
                  await click(button('筛选'));
                  await link(last).waitFor();
                  if(await link(first).count()) throw Error('Filter ignored');
                  await click(link('甘特图'));
                  await check();
                  await link(last).waitFor();
                  await click(link('年度成果'));
                  await main.locator('[name=code_data]').fill('1');
                  await click(button('保存目标'));
                  await check();
                  await main.getByText('已达标').first().waitFor();
                  await click(main.getByRole('link',{name:/实际 1 份.*代码与数据/}));
                  await link('标定数据集').waitFor();
                  await click(link('周月报'));
                  await check('项目周报');
                  await link(last).waitFor();
                  await main.locator('[name=period]').selectOption('month');
                  await click(button('查看报告'));
                  await check('项目月报');
                  const [download]=await Promise.all([page.waitForEvent('download'),link('导出 Markdown').click()]);
                  if(!download.suggestedFilename().endsWith('.md') || await download.failure())
                    throw Error('Report download failed');
                  await click(link('项目计划'));
                  await click(link('项目总览'));
                  await check('项目总览');
                  await main.getByText('跨项目负载',{exact:true}).first().waitFor();
                } finally {await ctx.close();}
                """,
                    dict(
                        baseUrl=server.base_url,
                        js=js,
                        suffix="甲" if js else "乙",
                        group=group.pk,
                        uid=str(manager.pk),
                        user=manager.username,
                        password=DEFAULT_E2E_PASSWORD,
                        until=(today + timedelta(days=7)).isoformat(),
                    ),
                )
        task = ProjectTask.objects.create(
            group=group,
            title="仪器精度复核" + "measurement_" * 10,
            assignee=manager,
            start_date=today - timedelta(days=4),
            deadline=today - timedelta(days=1),
        )
        reports = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(manager.username, DEFAULT_E2E_PASSWORD),
            routes=[
                plan + suffix
                for suffix in (
                    "",
                    "?view=milestones",
                    "?view=timeline",
                    "?view=archive",
                    "?view=targets",
                    "?new=task",
                    f"?task={task.pk}",
                )
            ]
            + [f"/projects/{group.pk}/report/", "/projects/portfolio/"],
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)
