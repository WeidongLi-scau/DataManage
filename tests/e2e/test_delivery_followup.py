"""Exercise explicit gaps, project assignment and independent manual verification."""

import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class DeliveryFollowUpBrowserTests(unittest.TestCase):
    def test_follow_up(self):
        from django.utils import timezone

        from library.models import DeliveryCheck, GroupMembership, ProjectTask, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        manager = SeedFactory.create_user("gap_manager")
        member = SeedFactory.create_user("gap_member")
        UserAccountState.objects.filter(user__in=[manager, member]).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("观测计划", members=[member], managers=[manager])
        for user, role in [(manager, "manager"), (member, "contributor")]:
            GroupMembership.objects.update_or_create(group=group, user=user, defaults={"role": role})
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

    def test_same_title_candidate_requires_manual_verification(self):
        from django.utils import timezone

        from library.models import DeliveryCandidate, DeliveryCheck, MaterialRelation, Notification, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        lead = SeedFactory.create_user("lab_lead")
        writer = SeedFactory.create_user("lab_engineer")
        UserAccountState.objects.filter(user__in=[lead, writer]).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("标定实验", members=[writer], managers=[lead])

        def create(title, name):
            return SeedFactory.create_material_with_version(
                title=title, uploaded_by=writer, groups=[group], file_name=name, file_bytes=name.encode()
            )[0]

        first = create("标定代码", "alpha.txt")
        second = create("标定代码", "beta-" + "calibration_" * 12 + ".txt")
        for js in (False, True):
            report = create("标定报告", f"report-{int(js)}.txt")
            report.delivery_required = ["code"]
            report.save(update_fields=["delivery_required"])
            for obj in (first, second):
                MaterialRelation.objects.create(from_material=report, to_material=obj)
            record = f"/research/materials/{report.pk}/"
            payload = dict(
                baseUrl=server.base_url,
                record=record,
                js=js,
                uid=str(writer.pk),
                today=timezone.localdate().isoformat(),
                vid=str(second.current_version_id),
            )

            def visit(user, steps, payload=payload):
                run_playwright_script(
                    self,
                    r"""
                    const ctx=await browser.newContext({
                      baseURL:payload.baseUrl,storageState:helpers.storageState,javaScriptEnabled:payload.js,
                      viewport:payload.js ? {width:1280,height:800} : {width:320,height:640}
                    });
                    const p=await ctx.newPage();
                    p.setDefaultTimeout(7000);
                    const click=async el=>Promise.all([p.waitForNavigation({waitUntil:'load'}),el.click()]);
                    const row=p.locator('#delivery-code');
                    const choose=async (scope,name,option,value)=>{
                      const combo=scope.getByRole('combobox',{name});
                      if(payload.js){
                        await combo.click();
                        await p.getByRole('option',{name:option}).click();
                      } else await combo.selectOption(value);
                    };
                    const checkWidth=async()=>{
                      if(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth))
                        throw Error('Overflow at '+p.url());
                    };
                    try {
                    """
                    + steps
                    + """
                      await checkWidth();
                    } finally {await ctx.close();}
                    """,
                    payload=payload,
                    credentials=(user.username, DEFAULT_E2E_PASSWORD),
                )

            def audit(user, path):
                reports = audit_routes_matrix(
                    base_url=server.base_url,
                    credentials=(user.username, DEFAULT_E2E_PASSWORD),
                    routes=[path],
                    test_case=self,
                )
                assert_no_a11y_violations(reports, test_case=self)

            visit(
                lead,
                r"""
                await p.goto(payload.record);
                await row.getByText('登记缺项',{exact:true}).click();
                await row.getByLabel('缺项说明').fill('请补交标定脚本');
                await click(row.locator('button[value=gap]'));
                await row.getByText('创建补交任务',{exact:true}).click();
                await choose(row,'补交负责人',/lab_engineer/,payload.uid);
                await row.locator('input[name=deadline]').fill(payload.today);
                await click(row.locator('button[value=followup]'));
                await row.getByText('待补交',{exact:true}).waitFor();
                """,
            )
            follow = DeliveryCheck.objects.get(material=report).follow_up
            task_path = f"/projects/{group.pk}/plan/?task={follow.task_id}"
            if js:
                audit(writer, task_path)
            visit(
                writer,
                r"""
                await p.goto('/workbench/agenda/');
                await click(p.getByRole('link',{name:/补交 · 代码与环境/}));
                const task=p.locator('.pp-task');
                const options=await task.locator('[name=candidate] option').allTextContents();
                if(!options[1].includes('alpha.txt') || !options[2].includes('#'+payload.vid) ||
                   !options[2].includes('beta-')) throw Error('Ambiguous attachment options: '+options);
                await choose(task,/本次补交版本/,/beta-/,payload.vid);
                await checkWidth();
                await click(task.locator('button[value=finish]'));
                await task.getByText('本次补交候选',{exact:true}).waitFor();
                await p.setViewportSize({width:320,height:640});
                const links=p.getByRole('navigation',{name:'项目路径'}).getByRole('link');
                if(await links.evaluateAll(nodes=>nodes.some(el=>el.getBoundingClientRect().height<24)))
                  throw Error('Project navigation targets below 24px on narrow screens');
                if(payload.js) {
                  await p.getByRole('link',{name:'返回我的日程'}).focus();
                  // Tab back into the project path after scrolling past the mobile header.
                  await links.first().evaluate(el=>scrollBy(0,el.getBoundingClientRect().top-20));
                  for(const link of await links.all()) {
                    await p.keyboard.press('Tab');
                    await p.waitForFunction(el=>{
                      const b=el.getBoundingClientRect();
                      return el===document.activeElement && document.elementFromPoint(
                        b.left+b.width/2,b.top+b.height/2)===el;
                    },await link.elementHandle(),{timeout:3000});
                  }
                }
                """,
            )
            self.assertEqual(DeliveryCheck.objects.filter(material=report).count(), 1)
            self.assertEqual(DeliveryCandidate.objects.get(follow_up=follow).version_id, second.current_version_id)
            self.assertEqual(Notification.objects.filter(material=report, recipient=lead).count(), 1)
            if js:
                audit(writer, task_path)
                audit(lead, record + "#delivery-code")
            visit(
                lead,
                r"""
                const manifest=async()=>{
                  const body=await (await p.request.get(payload.record+'?export=manifest')).json();
                  return body.checks.find(row=>row.kind==='code');
                };
                const before=await manifest();
                if(before.valid || !before.gap || before.evidence) throw Error('Candidate auto-approved');
                await p.goto('/research/?status=recheck');
                await click(p.getByRole('link',{name:/补交待复核/}));
                await row.getByRole('link',{name:/预览.*beta-/}).waitFor();
                await row.getByText('复核补交证据').click();
                if(await row.locator('[name=evidence]').inputValue()) throw Error('Candidate preselected');
                await choose(row,'证据版本',/beta-/,payload.vid);
                await checkWidth();
                await click(row.locator('button[value=check]'));
                await row.getByText('已核对',{exact:true}).waitFor();
                const after=await manifest();
                if(!after.valid || after.gap || String(after.evidence)!==payload.vid) throw Error('Wrong version');
                """,
            )
            self.assertEqual(
                DeliveryCheck.objects.get(material=report, gap=False).evidence_id, second.current_version_id
            )
