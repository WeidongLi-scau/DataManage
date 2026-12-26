"""Resolve outstanding handover assignments through their existing, separately authorized UI."""

import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class HandoverResponsibilitiesBrowserTests(unittest.TestCase):
    def test_change_assignments_from_handover(self):
        from django.utils import timezone

        from library.models import (
            AuditLog,
            GroupMembership,
            Material,
            MeetingTask,
            Notification,
            ProjectTask,
            ReadingMeeting,
            ResearchHandover,
            UserAccountState,
        )

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        manager = SeedFactory.create_user("owner_lead", first_name="陈老师")
        original = SeedFactory.create_user("owner_old", first_name="林同学")
        recipient = SeedFactory.create_user("owner_new", first_name="孟同学")
        blank = SeedFactory.create_user("no_uploads", first_name="周同学")
        people = (manager, original, recipient, blank)
        UserAccountState.objects.filter(user__in=people).update(onboarding_dismissed=True)
        groups = [
            SeedFactory.create_group(name, managers=[manager], members=people) for name in ("声场测量", "传感器开发")
        ]
        for group in groups:
            for person in people:
                GroupMembership.objects.update_or_create(
                    group=group, user=person, defaults={"role": "manager" if person == manager else "contributor"}
                )
        group = groups[0]
        today = timezone.localdate()
        source, version = SeedFactory.create_material_with_version(
            title="原始水听器记录", uploaded_by=original, groups=[group]
        )
        review, report = SeedFactory.create_material_with_version(
            title="联合测量报告-" + "Calibration_" * 13, uploaded_by=manager, groups=groups
        )
        review.lifecycle_status = "in_review"
        review.assigned_reviewer = original
        review.save()
        task = ProjectTask.objects.create(
            group=group, title="复核仪器参数", assignee=original, start_date=today, deadline=today
        )
        second = ProjectTask.objects.create(
            group=group, title="复算声压误差", assignee=blank, start_date=today, deadline=today
        )
        second.dependencies.add(task)
        meeting = ReadingMeeting.objects.create(
            title="场地准备会",
            group=group,
            version=report,
            date=today,
            presenter=manager,
            organizer=manager,
            closed_at=timezone.now(),
        )
        action = MeetingTask.objects.create(meeting=meeting, assignee=original, description="回收仪器", deadline=today)
        MeetingTask.objects.create(meeting=meeting, assignee=blank, description="询价耗材", deadline=today)
        ticket = ResearchHandover.objects.create(
            group=group,
            owner=original,
            manager=manager,
            recipient=recipient,
            manifest=[[source.pk, version.pk, source.lifecycle_status, None]],
        )
        handover = f"/research/handover/?group={group.pk}"
        url = f"/projects/dashboard/?project={group.pk}"
        scans = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(manager.username, DEFAULT_E2E_PASSWORD),
            test_case=self,
            bypass_csp=False,
            routes=[
                handover,
                f"{url}&queue=person_reviews&member={original.pk}",
                f"{url}&queue=person_tasks&member={original.pk}",
                dict(
                    path=f"/materials/{review.pk}/",
                    actionJs="document.querySelector('#id_review_assignee').closest('details').open = true",
                ),
                f"/research/meetings/?meeting={meeting.pk}#task-{action.pk}",
            ],
        )
        assert_no_a11y_violations(scans, test_case=self)
        for run, js in enumerate((False, True), start=1):
            with self.subTest(javascript=js):
                ProjectTask.objects.filter(pk=task.pk).update(assignee=original)
                MeetingTask.objects.filter(pk=action.pk).update(assignee=original)
                Material.objects.filter(pk=review.pk).update(assigned_reviewer=original)
                run_node_playwright(
                    self,
                    r"""
                    const ctxs=[], errors=[];
                    const go=(page,action)=>Promise.all([page.waitForNavigation({waitUntil:'load'}),action()]);
                    async function login(user){
                      const ctx=await browser.newContext({baseURL:payload.baseUrl,javaScriptEnabled:payload.js,
                        viewport:payload.js?{width:1280,height:800}:{width:320,height:640}});
                      ctxs.push(ctx);
                      const p=await ctx.newPage();
                      p.setDefaultTimeout(7000);
                      p.on('pageerror',e=>errors.push(e.message));
                      p.on('response',r=>{if(r.status()>=400)errors.push([r.status(),r.url()]);});
                      await p.goto('/login/');
                      await p.fill('[name=username]',user);
                      await p.fill('[name=password]',payload.password);
                      await go(p,()=>p.locator('button[type=submit]').click());
                      return p;
                    }
                    async function checkAgenda(user,count){
                      const p=await login(user);
                      await p.goto('/workbench/agenda/');
                      for(const title of ['复核仪器参数','回收仪器',payload.reviewTitle]){
                        if(await p.getByRole('link',{name:title,exact:true}).count()!==count)
                          throw Error('Agenda mismatch for '+user+' '+title);
                      }
                    }
                    try{
                      const p=await login(payload.manager);
                      const main=p.getByRole('main');
                      const link=name=>main.getByRole('link',{name});
                      const enter=async el=>{await el.focus();await go(p,()=>p.keyboard.press('Enter'));};
                      const click=el=>go(p,()=>el.click());
                      const assign=async (scope,selector)=>{
                        if(payload.js) {
                          await scope.locator('.ui-select-wrap:has('+selector+') .ui-select-trigger').click();
                          await p.getByRole('option',{name:'孟同学',exact:true}).click();
                        } else await scope.locator(selector).selectOption(payload.recipient);
                      };
                      const back=async queue=>{
                        await click(link('返回驾驶舱明细'));
                        const url=new URL(p.url());
                        if(url.searchParams.get('queue')!==queue||url.searchParams.get('member')!==payload.former||url.hash)
                          throw Error('Wrong return URL '+url);
                        await main.getByText(/没有符合条件/).waitFor();
                        await click(link('毕业交接'));
                        if(!p.url().endsWith(payload.handover))throw Error('Lost handover project');
                      };
                      await p.goto(payload.handover);
                      await enter(link('核查成员负载'));
                      await link('周同学 组会任务 1').waitFor();
                      await link('周同学 项目任务 1').waitFor();
                      if(new URL(p.url()).hash!=='#team')throw Error('Team target missing');
                      await p.goto(payload.handover);
                      await click(link('1 条未完成项目任务'));
                      const task=main.getByRole('form',{name:'改派 复核仪器参数'});
                      await task.locator('[name=assignee]').selectOption(payload.recipient);
                      await click(task.getByRole('button',{name:'确认改派'}));
                      await click(link('毕业交接'));
                      await click(link('1 条未完成组会任务'));
                      await click(link('回收仪器'));
                      const row=main.locator('#task-'+payload.action);
                      await row.locator('summary').click();
                      await assign(row,'select[name=assignee]');
                      await click(row.getByRole('button',{name:'确认保存任务'}));
                      await back('person_tasks');
                      await click(link('1 条待审任务'));
                      await click(link('联合测量报告'));
                      const settings=p.getByText('设置审阅人 / 截止日期',{exact:true});
                      await settings.click();
                      if(p.viewportSize().width<=640&&(await settings.boundingBox()).height<32)
                        throw Error('Review settings target too small');
                      await assign(main,'#id_review_assignee');
                      await click(p.getByRole('button',{name:'保存审阅设置'}));
                      await back('person_reviews');
                      const text=await main.locator('article').innerText();
                      for (const label of ['0 条待审任务','0 条未完成组会任务','0 条未完成项目任务'])
                        if(!text.includes(label))throw Error(text);
                      await click(link('跨项目核对'));
                      const load=main.locator('.pf-person').filter({hasText:payload.next});
                      await load.getByText('3 项',{exact:true}).waitFor();
                      if(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth))throw Error('overflow');
                      await checkAgenda(payload.previous,0);
                      await checkAgenda(payload.next,1);
                      if(errors.length)throw Error(JSON.stringify(errors));
                    }finally{for(const ctx of ctxs)await ctx.close();}
                    """,
                    dict(
                        baseUrl=server.base_url,
                        password=DEFAULT_E2E_PASSWORD,
                        manager=manager.username,
                        previous=original.username,
                        next=recipient.username,
                        action=action.pk,
                        former=str(original.pk),
                        recipient=str(recipient.pk),
                        reviewTitle=review.title,
                        handover=handover,
                        js=js,
                    ),
                )
                for obj in (source, review, task, action, ticket):
                    obj.refresh_from_db()
                self.assertEqual(task.assignee, recipient)
                self.assertEqual(action.assignee, recipient)
                self.assertEqual(review.assigned_reviewer, recipient)
                self.assertEqual(review.current_version, report)
                self.assertEqual(source.uploaded_by, original)
                self.assertEqual(ticket.state, "pending")
                self.assertTrue(second.dependencies.filter(pk=task.pk).exists())
                self.assertEqual(Notification.objects.filter(recipient=recipient).count(), run * 3)
                for event in ("project.task.reassign", "research.task", "material.reviewer.assign"):
                    self.assertEqual(AuditLog.objects.filter(action=event).count(), run)
