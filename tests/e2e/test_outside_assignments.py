"""Follow one former member's work even when another has the same name and assignments."""

import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class OutsideAssignmentBrowserTests(unittest.TestCase):
    def test_reassign_one_of_two_departed_members(self):
        from django.utils import timezone

        from library.models import (
            AuditLog,
            Material,
            MeetingTask,
            Notification,
            ReadingMeeting,
            ResearchHandover,
            UserAccountState,
        )

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        lead = SeedFactory.create_user("team_lead", first_name="陈老师")
        new = SeedFactory.create_user("recipient", first_name="孟同学")
        former = SeedFactory.create_user("lin_" + "acoustics_" * 12, first_name="林同学")
        other = SeedFactory.create_user("lin_other", first_name="林同学")
        UserAccountState.objects.filter(user=lead).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("声场测量", managers=[lead], members=[new])
        source, version = SeedFactory.create_material_with_version(title="测量记录", uploaded_by=new, groups=[group])
        ticket = ResearchHandover.objects.create(
            group=group,
            owner=former,
            recipient=new,
            manager=lead,
            state="completed",
            manifest=[[source.pk, version.pk, source.lifecycle_status, None]],
        )
        today = timezone.localdate()
        meeting = ReadingMeeting.objects.create(
            group=group,
            version=version,
            title="准备会",
            date=today,
            presenter=lead,
            organizer=lead,
            closed_at=timezone.now(),
        )

        def assign(person):
            task = MeetingTask.objects.create(meeting=meeting, assignee=person, description="测量声压", deadline=today)
            item, report = SeedFactory.create_material_with_version(
                title="测量结果_" + "Calibration_" * 11, uploaded_by=lead, groups=[group]
            )
            Material.objects.filter(pk=item.pk).update(lifecycle_status="in_review", assigned_reviewer=person)
            return task.pk, item.pk, report.pk

        task, item, report = assign(former)
        second_task, second_item, second_report = assign(other)
        handover = f"/research/handover/?group={group.pk}"
        dashboard = f"/projects/dashboard/?project={group.pk}&queue="
        credentials = (lead.username, DEFAULT_E2E_PASSWORD)
        for run, js in enumerate((False, True), start=1):
            if js:
                MeetingTask.objects.filter(pk=task).update(assignee=former)
                Material.objects.filter(pk=item).update(assigned_reviewer=former)
                scans = audit_routes_matrix(
                    base_url=server.base_url,
                    credentials=credentials,
                    test_case=self,
                    bypass_csp=False,
                    routes=[
                        handover,
                        dashboard + "outside_tasks",
                        dashboard + f"outside_reviews&member={former.pk}",
                    ],
                )
                assert_no_a11y_violations(scans, test_case=self)
            run_playwright_script(
                self,
                r"""
                const ctx=await browser.newContext({
                  baseURL:payload.baseUrl,storageState:helpers.storageState,javaScriptEnabled:payload.js,
                  viewport:payload.js?{width:1280,height:800}:{width:320,height:640}
                });
                try {
                  const p=await ctx.newPage(), errors=[];
                  p.setDefaultTimeout(7000);
                  p.on('pageerror',e=>errors.push(e.message));
                  p.on('response',r=>{if(r.status()>=400)errors.push([r.status(),new URL(r.url()).pathname]);});
                  const main=p.getByRole('main'), panel=main.locator('.pd-results');
                  const rows=panel.locator('li.pd-item'), choice=panel.locator('select[name=member]');
                  const link=name=>main.getByRole('link',{name});
                  const go=el=>Promise.all([p.waitForNavigation({waitUntil:'load'}),el.click()]);
                  const ensure=(condition,why)=>{if(!condition)throw Error(why);};
                  async function reassign(scope,selector,save){
                    if(payload.js){
                      await scope.locator('.ui-select-wrap:has('+selector+') .ui-select-trigger').click();
                      await p.getByRole('option',{name:'孟同学',exact:true}).click();
                    }else await scope.locator(selector).selectOption(payload.recipient);
                    await go(scope.getByRole('button',{name:save}));
                  }
                  for(const [queue,label,id] of [
                    ['outside_tasks','1 条未完成组会任务',payload.task],
                    ['outside_reviews','1 条待审任务',payload.item]
                  ]){
                    await p.goto(payload.dashboard+queue);
                    const text=await rows.allInnerTexts();
                    for(const name of [payload.name,payload.other]){
                      ensure(text.filter(s=>s.includes('@'+name)).length===1,'Missing identity in '+queue);
                    }
                    await choice.selectOption(payload.otherId);
                    await go(panel.getByRole('button',{name:'搜索'}));
                    ensure(await rows.count()===1&&(await rows.innerText()).includes('@'+payload.other),
                           'Cannot isolate the member without a ticket');
                    await go(link('毕业交接'));
                    await go(link(label));
                    ensure(await choice.inputValue()===payload.former,'Lost handover owner');
                    await panel.locator('input[name=q]').fill('测量');
                    await panel.locator('input[name=q]').press('Enter');
                    await p.waitForURL(url=>url.searchParams.get('q')==='测量');
                    ensure(await rows.count()===1&&(await rows.innerText()).includes('@'+payload.name),
                           'Search crossed owners');
                    const row=rows.getByRole('link',{name:queue==='outside_tasks'?'测量声压':'测量结果'});
                    if(queue==='outside_tasks')ensure((await rows.innerText()).includes('任务 #'+id),'No task number');
                    await go(row);
                    await go(link('返回驾驶舱明细'));
                    ensure(await p.evaluate(()=>document.activeElement.id)==='pd-item-'+id,'Lost original focus');
                    await go(row);
                    if(queue==='outside_tasks'){
                      ensure(new URL(p.url()).hash==='#task-'+id,'Wrong meeting task');
                      const action=main.locator('#task-'+id);
                      ensure((await action.innerText()).includes('任务 #'+id),'Cannot verify the meeting task number');
                      await action.locator('summary').click();
                      await reassign(action,'select[name=assignee]','确认保存任务');
                    }else{
                      ensure(new URL(p.url()).pathname==='/materials/'+id+'/','Wrong review');
                      await p.getByText('设置审阅人 / 截止日期',{exact:true}).click();
                      await reassign(main,'#id_review_assignee','保存审阅设置');
                    }
                    await go(link('返回驾驶舱明细'));
                    const {hash,searchParams:params}=new URL(p.url());
                    ensure(params.get('queue')===queue&&params.get('member')===payload.former&&params.get('q')==='测量',
                           'Lost filters on return');
                    ensure(!hash.startsWith('#pd-item-')&&await rows.count()===0,'Jumped to a different member');
                    ensure((await panel.innerText()).includes('已无可见'),'No explanation after final reassignment');
                    ensure(!(await panel.innerText()).includes('@'+payload.name),'Obsolete identity in empty results');
                    ensure(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Overflow');
                  }
                  await go(link('毕业交接'));
                  const ticket=await main.locator('article').innerText();
                  ensure(ticket.includes('0 条待审任务')&&ticket.includes('0 条未完成组会任务'),'Stale counts');
                  ensure(!errors.length,JSON.stringify(errors));
                } finally { await ctx.close(); }
                """,
                dict(
                    baseUrl=server.base_url,
                    dashboard=dashboard,
                    js=js,
                    task=task,
                    item=item,
                    name=former.username,
                    former=str(former.pk),
                    other=other.username,
                    otherId=str(other.pk),
                    recipient=str(new.pk),
                ),
                credentials=credentials,
            )
            for user, task_id, item_id, version_id in [
                (new, task, item, report),
                (other, second_task, second_item, second_report),
            ]:
                self.assertEqual(MeetingTask.objects.get(pk=task_id).assignee, user)
                self.assertTrue(
                    Material.objects.filter(pk=item_id, assigned_reviewer=user, current_version_id=version_id).exists()
                )
            self.assertTrue(ResearchHandover.objects.filter(pk=ticket.pk, state="completed").exists())
            self.assertEqual(Notification.objects.filter(recipient=new).count(), 2 * run)
            for event in ("research.task", "material.reviewer.assign"):
                self.assertEqual(AuditLog.objects.filter(action=event).count(), run)
