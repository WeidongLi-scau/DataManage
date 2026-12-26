"""The member list exposes three independent queues without granting reassignment rights."""

import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class MemberResponsibilityBrowserTests(unittest.TestCase):
    def test_remove_with_assignments(self):
        from django.utils import timezone

        from library.models import (
            AuditLog,
            GroupMembership,
            Material,
            MeetingTask,
            Notification,
            ProjectTask,
            ReadingMeeting,
            UserAccountState,
        )

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        lead = SeedFactory.create_user("group_manager", first_name="陈老师")
        student = SeedFactory.create_user("no_uploads_" + "identifier_" * 11, first_name="周同学")
        UserAccountState.objects.filter(user__in=[lead, student]).update(onboarding_dismissed=True)
        other = SeedFactory.create_group("共享项目", members=[student])
        today = timezone.localdate()
        credentials = (lead.username, DEFAULT_E2E_PASSWORD)
        for index, js in enumerate((False, True), start=1):
            group = SeedFactory.create_group(f"测量组{index}", members=[student], managers=[lead])
            for user, role in ((lead, "manager"), (student, "contributor")):
                GroupMembership.objects.update_or_create(group=group, user=user, defaults={"role": role})
            item, version = SeedFactory.create_material_with_version(
                title="声速测试记录", uploaded_by=lead, groups=[group, other]
            )
            item.lifecycle_status = "in_review"
            item.assigned_reviewer = student
            item.save()
            meeting = ReadingMeeting.objects.create(
                group=group,
                title="数据复查",
                version=version,
                date=today,
                organizer=lead,
                presenter=lead,
                closed_at=timezone.now(),
            )
            action = MeetingTask.objects.create(
                meeting=meeting, assignee=student, description="跟进仪器", deadline=today
            )
            task = ProjectTask.objects.create(
                group=group, title="项目记录", assignee=student, start_date=today, deadline=today
            )
            path = f"/projects/{group.pk}/members/"
            if js:
                scans = audit_routes_matrix(
                    base_url=server.base_url,
                    credentials=credentials,
                    test_case=self,
                    bypass_csp=False,
                    routes=[
                        path,
                        dict(
                            path=path,
                            actionJs="document.querySelector('tr:has(#role-select-"
                            + str(student.pk)
                            + ") [data-confirm-trigger]').click()",
                        ),
                    ],
                )
                assert_no_a11y_violations(scans, test_case=self)
            run_playwright_script(
                self,
                r"""
                const ctx = await browser.newContext({
                  storageState:helpers.storageState, baseURL:payload.baseUrl, javaScriptEnabled:payload.js,
                  viewport:payload.js?{width:1280,height:800}:{width:320,height:640}
                });
                try {
                  const p=await ctx.newPage(), errors=[]; p.setDefaultTimeout(6000);
                  p.on('pageerror',e=>errors.push(String(e)));
                  p.on('console',m=>{if(m.type()==='error') errors.push(m.text());});
                  p.on('response',r=>{if(r.status()>=400) errors.push(r.status()+' '+r.url());});
                  const main=p.getByRole('main'), row=main.locator('tr:has(#role-select-'+payload.id+')');
                  const click=el=>Promise.all([p.waitForNavigation({waitUntil:'load'}),el.click()]);
                  const checkWidth=async()=>{
                    const overflow=await p.evaluate(()=>[
                      document.documentElement,document.querySelector('.member-table').parentElement,
                      document.querySelector('#confirm-action-dialog')
                    ].filter(el=>el.scrollWidth>el.clientWidth).map(el=>el.id||el.className||el.tagName));
                    if(overflow.length) throw Error('Page overflow: '+overflow.join(', '));
                  };
                  const inspect=async(scope,href,title)=>{
                    await click(scope.locator('a[href*="'+href+'"]'));
                    await main.getByRole('link',{name:title,exact:true}).waitFor();
                    await p.goto(payload.path);
                  };
                  await p.goto(payload.path);
                  await checkWidth();
                  await inspect(row,'view=responsibilities','项目记录');
                  await inspect(row,'queue=person_tasks','跟进仪器');
                  await inspect(row,'queue=person_reviews','声速测试记录');
                  const trigger=row.locator(payload.js?'[data-confirm-trigger]':'summary');
                  const dialog=payload.js?p.locator('#confirm-action-dialog'):row.locator('.confirm-inline-box');
                  const open=async()=>{
                    await trigger.focus(); await p.keyboard.press('Enter');
                    await dialog.waitFor();
                    const text=await dialog.innerText();
                    if(!text.includes('@'+payload.username)||!text.includes('项目任务 1 项、组会任务 1 项、待审资料 1 份'))
                      throw Error('Incorrect confirmation: '+text);
                    await checkWidth();
                  };
                  await open();
                  if (payload.js) await p.keyboard.press('Escape'); else await trigger.click();
                  await dialog.waitFor({state:'hidden'});
                  await p.reload(); await open();
                  await click(dialog.getByRole('button',{name:'确认移出'}));
                  if(await row.count())throw Error('Member still present');
                  await main.getByRole('link',{name:/待改派 1 项/}).waitFor();
                  await checkWidth();
                  await inspect(main,'view=responsibilities','项目记录');
                  await inspect(main,'queue=outside_tasks','跟进仪器');
                  await inspect(main,'queue=outside_reviews','声速测试记录');
                  if(errors.length) throw Error(errors.join('\n'));
                } finally { await ctx.close(); }
                """,
                dict(baseUrl=server.base_url, path=path, id=student.pk, username=student.username, js=js),
                credentials=credentials,
            )
            if js:
                scans = audit_routes_matrix(
                    base_url=server.base_url, credentials=credentials, test_case=self, bypass_csp=False, routes=[path]
                )
                assert_no_a11y_violations(scans, test_case=self)
            self.assertFalse(group.members.filter(pk=student.pk).exists())
            self.assertFalse(GroupMembership.objects.filter(user=student, group=group).exists())
            self.assertTrue(other.members.filter(pk=student.pk).exists())
            self.assertTrue(Material.objects.filter(pk=item.pk, assigned_reviewer=student, uploaded_by=lead).exists())
            self.assertTrue(ProjectTask.objects.filter(pk=task.pk, assignee=student).exists())
            self.assertTrue(MeetingTask.objects.filter(pk=action.pk, assignee=student).exists())
            self.assertEqual(AuditLog.objects.filter(action="group.membership.update").count(), index)
            self.assertFalse(Notification.objects.exists())
