"""Exercise explicit gaps, project assignment and independent manual verification."""

import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class DeliveryFollowUpBrowserTests(unittest.TestCase):
    def test_follow_up(self):
        from django.utils import timezone

        from library.models import DeliveryCheck, ProjectTask, UserAccountState
        from library.permissions import sync_group_membership_from_m2ms

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        manager = SeedFactory.create_user("gap_manager")
        member = SeedFactory.create_user("gap_member")
        UserAccountState.objects.filter(user__in=[manager, member]).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("观测计划", members=[member], managers=[manager])
        sync_group_membership_from_m2ms(group)
        for js in (False, True):
            with self.subTest(javascript=js):
                obj, _ = SeedFactory.create_material_with_version(
                    title=f"观测报告 {int(js)}",
                    uploaded_by=member,
                    groups=[group],
                    file_name="report.txt",
                    file_bytes=f"sample {int(js)}".encode(),
                )
                run_node_playwright(
                    self,
                    r"""
                    const options={baseURL:payload.baseUrl,javaScriptEnabled:payload.js,
                      viewport:{width:payload.js?1280:320,height:payload.js?800:640}};
                    const manager=await browser.newContext(options), member=await browser.newContext(options);
                    const errors=[];
                    const click=async (page,el)=>{
                      await Promise.all([page.waitForNavigation({waitUntil:'load'}),el.click()]);
                      await check(page);
                    };
                    const check=async page=>{
                      if(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth))
                        throw Error('Horizontal overflow at '+page.url());
                      if(errors.length) throw Error(errors.join('\n'));
                    };
                    const login=async (ctx,user)=>{
                      const page=await ctx.newPage();
                      page.setDefaultTimeout(7000);
                      page.on('pageerror',e=>errors.push(String(e)));
                      page.on('response',r=>{if(r.status()>=400) errors.push(r.status()+' '+r.url());});
                      await page.goto('/login/');
                      await page.fill('input[name=username]',user);
                      await page.fill('input[name=password]',payload.pw);
                      await click(page,page.locator('button[type=submit]'));
                      return page;
                    };
                    try {
                      const p=await login(manager,payload.manager);
                      const row=p.locator('#delivery-source');
                      await p.goto('/research/?status=unchecked');
                      await click(p,p.getByRole('link',{name:/首次核对/}));
                      await row.getByText('登记缺项',{exact:true}).click();
                      await row.getByLabel('缺项说明').fill('请核对原文来源');
                      await click(p,row.getByRole('button',{name:'确认登记缺项'}));
                      await row.getByText('创建补交任务',{exact:true}).click();
                      if(payload.js){
                        await row.getByRole('combobox',{name:'补交负责人'}).click();
                        await p.getByRole('option',{name:/gap_member/}).click();
                      } else {
                        await row.getByLabel('补交负责人').selectOption(payload.uid);
                      }
                      await row.locator('input[name=deadline]').fill(payload.today);
                      await check(p);
                      await click(p,row.getByRole('button',{name:'确认创建补交任务'}));
                      await row.getByText('待补交',{exact:true}).waitFor();
                      const w=await login(member,payload.member);
                      await w.goto('/workbench/agenda/');
                      await click(w,w.getByRole('link',{name:/补交 · 来源与书目/}));
                      await w.getByRole('link',{name:/查看交付要求/}).waitFor();
                      await click(w,w.getByRole('button',{name:'完成',exact:true}));
                      await p.goto('/research/?status=recheck');
                      await click(p,p.getByRole('link',{name:/补交待复核/}));
                      await row.getByText('复核补交证据').click();
                      await row.getByLabel('来源、DOI 或书目核查依据').fill('原文首页与作者名单已核验');
                      await click(p,row.getByRole('button',{name:'确认核对'}));
                      await row.getByText('已核对',{exact:true}).waitFor();
                      await click(p,p.getByRole('link',{name:'返回筛选结果'}));
                      await p.getByText('当前范围内没有符合条件的资料。').waitFor();
                    } finally {await manager.close();await member.close();}
                    """,
                    dict(
                        baseUrl=server.base_url,
                        manager=manager.username,
                        member=member.username,
                        uid=str(member.pk),
                        pw=DEFAULT_E2E_PASSWORD,
                        js=js,
                        today=timezone.localdate().isoformat(),
                    ),
                )
                self.assertEqual(DeliveryCheck.objects.filter(material=obj).count(), 2)
                self.assertFalse(obj.delivery_checks.first().gap)
                self.assertEqual(ProjectTask.objects.filter(status="done").count(), 1 + int(js))
        gap = obj.delivery_checks.get(gap=True)
        reports = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(manager.username, DEFAULT_E2E_PASSWORD),
            routes=[
                "/research/?status=recheck",
                f"/research/materials/{obj.pk}/#delivery-source",
                f"/projects/{group.pk}/plan/?task={gap.follow_up.task_id}",
            ],
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)
