"""Follow personal deadlines from the workbench to the source pages and calendar."""

from datetime import timedelta
import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class AgendaBrowserTests(unittest.TestCase):
    def test_rescheduled_and_renamed_task_returns_to_current_results_without_js(self):
        from django.utils import timezone

        from library.models import ProjectTask, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        owner = SeedFactory.create_user("agenda_editor")
        UserAccountState.objects.filter(user=owner).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("项目校对", managers=[owner])
        today = timezone.localdate()
        tasks = ProjectTask.objects.bulk_create(
            [
                ProjectTask(
                    group=group,
                    title=f"校对样本 {i}",
                    assignee=owner,
                    start_date=today,
                    deadline=today + timedelta(days=1),
                )
                for i in range(21)
            ]
        )
        run_node_playwright(
            self,
            r"""
            const ctx = await browser.newContext({
              baseURL:payload.baseUrl, javaScriptEnabled:false, hasTouch:true, viewport:{width:320,height:640},
            });
            try {
              const page = await ctx.newPage();
              page.setDefaultTimeout(7000);
              const main = page.getByRole('main');
              const link = name => main.getByRole('link',{name, exact:true});
              const click = el => Promise.all([page.waitForNavigation({waitUntil:'load'}),el.click()]);
              const update = async (field, value, expectedPage, target) => {
                await click(link(payload.first));
                await click(link('编辑'));
                await main.locator('#plan-form [name='+field+']').fill(value);
                await click(main.getByRole('button',{name:'保存修改',exact:true}));
                await click(link('返回我的日程'));
                await main.getByRole('heading',{name:'我的日程',exact:true}).waitFor();
                const params=new URL(page.url()).searchParams;
                if (params.get('project')!==payload.project || params.get('q')!=='校对' ||
                    params.get('due')!=='soon' || params.get('page')!==expectedPage ||
                    !await main.locator('li:target').getByRole('link',{name:target, exact:true}).count())
                  throw Error('Wrong task or page at '+page.url());
                if (await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth))
                  throw Error('Horizontal overflow at '+page.url());
              };
              await page.goto('/login/');
              await page.fill('input[name=username]',payload.user);
              await page.fill('input[name=password]',payload.password);
              await click(page.locator('button[type=submit]'));
              await page.goto('/workbench/agenda/?due=soon&project='+payload.project+'&q=校对');
              await update('deadline',payload.later,'2',payload.first);
              await update('title','汇总记录','1',payload.last);
            } finally {await ctx.close();}
            """,
            dict(
                baseUrl=server.base_url,
                user=owner.username,
                password=DEFAULT_E2E_PASSWORD,
                project=str(group.pk),
                first=tasks[0].title,
                last=tasks[-1].title,
                later=(today + timedelta(days=2)).isoformat(),
            ),
        )

    def test_member_agenda(self):
        from django.utils import timezone

        from library.models import Material, MeetingTask, ProjectTask, ReadingMeeting, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        member = SeedFactory.create_user("agenda_member")
        other = SeedFactory.create_user("agenda_lead")
        UserAccountState.objects.filter(user=member).update(onboarding_dismissed=True)
        first = SeedFactory.create_group("声学实验", members=[member], managers=[other])
        second = SeedFactory.create_group("传感器实验", members=[member], managers=[other])
        hidden = SeedFactory.create_group("未加入的项目", managers=[other])
        today = timezone.localdate()

        def task(group, title, assignee=member):
            return ProjectTask.objects.create(
                group=group, title=title, assignee=assignee, start_date=today, deadline=today
            )

        target = task(first, "核准声学参数")
        another = task(second, "核准传感器参数")
        long_task = task(first, "校对原始记录" + "recording_" * 10)
        task(first, "他人的项目任务", other)
        task(hidden, "已失去访问权的任务")
        review, version = SeedFactory.create_material_with_version(
            title="审阅实验方案", uploaded_by=other, groups=[first, second]
        )
        review.lifecycle_status = "in_review"
        review.assigned_reviewer = member
        review.save()
        next_review = Material.objects.create(
            title="核对试验范围", uploaded_by=other, lifecycle_status="in_review", assigned_reviewer=member
        )
        next_review.groups.add(first)
        other_review = Material.objects.create(
            title="他人的资料审阅", uploaded_by=member, lifecycle_status="in_review", assigned_reviewer=other
        )
        other_review.groups.add(first)
        meeting = ReadingMeeting.objects.create(
            title="实验进展",
            group=second,
            version=version,
            date=today - timedelta(days=2),
            presenter=other,
            organizer=other,
            closed_at=timezone.now(),
        )
        action = MeetingTask.objects.create(
            meeting=meeting, description="整理上次讨论", assignee=member, deadline=today - timedelta(days=1)
        )
        MeetingTask.objects.create(meeting=meeting, description="他人的组会任务", assignee=other, deadline=today)
        agenda = "/workbench/agenda/"
        for js in (False, True):
            with self.subTest(javascript=js):
                run_node_playwright(
                    self,
                    r"""
                    const ctx = await browser.newContext({
                      baseURL:payload.baseUrl, javaScriptEnabled:payload.js, hasTouch:!payload.js,
                      viewport:payload.js ? {width:1280,height:800} : {width:320,height:640},
                    });
                    try {
                      const page = await ctx.newPage();
                      page.setDefaultTimeout(7000);
                      const errors = [];
                      page.on('pageerror', err => errors.push(String(err)));
                      page.on('console', msg => {if (msg.type()==='error') errors.push(msg.text());});
                      page.on('response', res => {if (res.status()>=400) errors.push(res.status()+' '+res.url());});
                      const main = page.getByRole('main');
                      const link = name => main.getByRole('link',{name,exact:true});
                      const click = el => Promise.all([page.waitForNavigation({waitUntil:'load'}),el.click()]);
                      const check = async title => {
                        await main.getByRole('heading',{level:1,name:title,exact:true}).waitFor();
                        if (!(await page.title()).includes(title) || !(await main.innerText()).trim())
                          throw Error('Missing content at '+page.url());
                        if (await page.evaluate(()=>document.documentElement.scrollWidth > innerWidth))
                          throw Error('Horizontal overflow at '+page.url());
                        if (errors.length) throw Error(errors.join('\n'));
                      };
                      const rows = async (...expected) => {
                        await check('我的日程');
                        if (new URL(page.url()).pathname!==payload.agenda ||
                            /他人的|未加入的项目|已失去访问权/.test(await main.textContent()))
                          throw Error('Incorrect agenda scope at '+page.url());
                        for (const title of payload.titles) {
                          const count = await link(title).count();
                          if (count!==Number(expected.includes(title)))
                            throw Error(title+' occurred '+count+' times at '+page.url());
                          if (count) await link(title).waitFor();
                        }
                      };
                      const facet = (label,count) => main.getByRole('link',{name:new RegExp(label+'\\s*'+count+'(?!\\d)')});
                      const detail = async (name,heading,path) => {
                        await click(link(name));
                        await check(heading);
                        const url = new URL(page.url());
                        if (!url.searchParams.has('agenda')) throw Error('Missing return link for '+name);
                        url.searchParams.delete('agenda');
                        if (url.href!==new URL(path,payload.baseUrl).href || !(await main.innerText()).includes(name))
                          throw Error('Wrong detail for '+name+' at '+page.url());
                      };
                      const back = async (name,...others) => {
                        await click(link('返回我的日程'));
                        await rows(name,...others);
                        if (!(await main.locator('li:target').innerText()).includes(name))
                          throw Error('Missing row target at '+page.url());
                        await click(link('重置'));
                        await rows(...payload.titles);
                      };
                      await page.goto('/login/');
                      await page.fill('input[name=username]',payload.user);
                      await page.fill('input[name=password]',payload.password);
                      await click(page.locator('button[type=submit]'));
                      await page.goto('/workbench/');
                      await check('我的工作台');
                      await click(link('我的日程'));
                      const [target,another,longTask,action,review,nextReview] = payload.titles;
                      await rows(...payload.titles);
                      await click(facet('项目任务',3));
                      await rows(target,another,longTask);
                      await click(facet('今天',3));
                      await rows(target,another,longTask);
                      await main.locator('select[name=project]').selectOption(payload.project);
                      await main.locator('input[name=q]').fill('核准');
                      await click(main.getByRole('button',{name:'筛选',exact:true}));
                      await rows(target);
                      const filters = new URL(page.url()).searchParams;
                      if (filters.get('source')!=='task' || filters.get('due')!=='today' ||
                          filters.get('q')!=='核准' || filters.get('project')!==payload.project)
                        throw Error('Lost filters at '+page.url());
                      const [download] = await Promise.all([page.waitForEvent('download'),link('导出日历').click()]);
                      if (download.suggestedFilename()!=='teaminfo-agenda.ics' || await download.failure())
                        throw Error('Calendar download failed');
                      const chunks = [];
                      for await (const chunk of await download.createReadStream()) chunks.push(chunk);
                      const ics = Buffer.concat(chunks).toString().replace(/\r\n /g,'');
                      if (ics.split('BEGIN:VEVENT').length!==2 || !ics.includes(payload.taskPath+'\r\n') ||
                          ics.includes('核准') || ics.includes('声学实验') || ics.includes('agenda='))
                        throw Error('Wrong filtered calendar');
                      await detail(target,'项目计划',payload.taskPath);
                      await back(target);
                      await click(facet('组会任务',1));
                      await rows(action);
                      await click(facet('今天',0));
                      await rows();
                      await main.getByRole('heading',{name:'没有符合筛选条件的待办'}).waitFor();
                      if (await link('导出日历').count()) throw Error('Empty filter offered calendar export');
                      await click(link('查看全部日程'));
                      await rows(...payload.titles);
                      await click(facet('已逾期',1));
                      await rows(action);
                      await detail(action,'科研协作',payload.actionPath);
                      await back(action);
                      await click(facet('资料审阅',2));
                      await rows(review,nextReview);
                      await click(facet('无期限',2));
                      await rows(review,nextReview);
                      if (await link('导出日历').count()) throw Error('Undated review offered calendar export');
                      await detail(review,review,payload.reviewPath);
                      await click(link('处理下一份'));
                      await check(nextReview);
                      await click(link('上一篇'));
                      await check(review);
                      await back(review,nextReview);
                      await click(facet('资料审阅',2));
                      await detail(review,review,payload.reviewPath);
                      await link('填写审阅结果').click();
                      await main.locator('#detail-lifecycle-select').selectOption('approved');
                      await click(main.getByRole('button',{name:'提交审阅',exact:true}));
                      await check(nextReview);
                      await click(link('返回我的日程'));
                      await rows(nextReview);
                    } finally {await ctx.close();}
                    """,
                    dict(
                        baseUrl=server.base_url,
                        js=js,
                        user=member.username,
                        password=DEFAULT_E2E_PASSWORD,
                        agenda=agenda,
                        titles=[
                            target.title,
                            another.title,
                            long_task.title,
                            action.description,
                            review.title,
                            next_review.title,
                        ],
                        project=str(first.pk),
                        taskPath=f"/projects/{first.pk}/plan/?task={target.pk}",
                        actionPath=f"/research/meetings/?meeting={meeting.pk}#task-{action.pk}",
                        reviewPath=f"/materials/{review.pk}/",
                    ),
                )
                review.refresh_from_db()
                self.assertEqual(review.lifecycle_status, "approved")
                review.lifecycle_status = "in_review"
                review.save(update_fields=["lifecycle_status"])
        reports = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(member.username, DEFAULT_E2E_PASSWORD),
            routes=[agenda, agenda + "?due=none", agenda + "?source=meeting&due=today"],
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)
