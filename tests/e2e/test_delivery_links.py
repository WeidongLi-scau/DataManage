"""A contributor associates an existing attachment without leaving their assigned task."""

import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class DeliveryLinkBrowserTests(unittest.TestCase):
    def test_link_from_daily_agenda(self):
        from django.utils import timezone

        from library.models import (
            AuditLog,
            DeliveryCandidate,
            DeliveryCheck,
            MaterialRelation,
            Notification,
            UserAccountState,
        )

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        lead = SeedFactory.create_user("imaging_lead")
        owner = SeedFactory.create_user("optics_engineer")
        UserAccountState.objects.filter(user__in=[lead, owner]).update(onboarding_dismissed=True)

        def visit(user, steps):
            run_playwright_script(
                self,
                r"""
                const ctx = await browser.newContext({
                  baseURL:payload.baseUrl, storageState:helpers.storageState, javaScriptEnabled:payload.js,
                  viewport:payload.js ? {width:1280,height:800} : {width:320,height:640}
                });
                const p=await ctx.newPage();
                p.setDefaultTimeout(6000);
                const row=p.locator('#delivery-code');
                const next=async el=>Promise.all([p.waitForNavigation({waitUntil:'load'}),el.click()]);
                const choose=async (scope,name,label,value)=>{
                  const combo=scope.getByRole('combobox',{name});
                  if(payload.js){
                    await combo.click();
                    await p.getByRole('option',{name:label}).click();
                  } else await combo.selectOption(value);
                };
                const width=async()=>{
                  if(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth))
                    throw Error('Unexpected overflow on '+p.url());
                };
                try {
            """
                + steps
                + """
                  await width();
                } finally { await ctx.close(); }
            """,
                payload=payload,
                credentials=(user.username, DEFAULT_E2E_PASSWORD),
            )

        for js in (False, True):
            group = SeedFactory.create_group(f"成像项目 {int(js)}", members=[owner], managers=[lead])

            def create(title, name, group=group):
                return SeedFactory.create_material_with_version(
                    title=title, uploaded_by=lead, groups=[group], file_name=name, file_bytes=name.encode()
                )[0]

            report = create("标定报告", "report.txt")
            report.delivery_required = ["code"]
            report.save(update_fields=["delivery_required"])
            create("标定脚本", "alpha.txt")
            chosen = create("标定脚本", "beta-" + "calibration_" * 13 + ".txt")
            payload = dict(
                js=js,
                baseUrl=server.base_url,
                record=f"/research/materials/{report.pk}/",
                uid=str(owner.pk),
                today=timezone.localdate().isoformat(),
                vid=str(chosen.current_version_id),
            )
            visit(
                lead,
                r"""
                await p.goto(payload.record);
                await row.getByText('登记缺项',{exact:true}).click();
                await row.getByLabel('缺项说明').fill('请补交标定脚本');
                await next(row.locator('button[value=gap]'));
                await row.getByText('创建补交任务',{exact:true}).click();
                await choose(row,'补交负责人',/optics_engineer/,payload.uid);
                await row.locator('input[name=deadline]').fill(payload.today);
                await next(row.locator('button[value=followup]'));
            """,
            )
            task = DeliveryCheck.objects.get(material=report).follow_up.task
            path = f"/projects/{group.pk}/plan/?task={task.pk}"
            payload.update(path=path)
            if js:
                reports = audit_routes_matrix(
                    base_url=server.base_url,
                    credentials=(owner.username, DEFAULT_E2E_PASSWORD),
                    routes=[path + "&attachment_q=标定", path + "&attachment_q=missing"],
                    bypass_csp=False,
                    test_case=self,
                )
                assert_no_a11y_violations(reports, test_case=self)
            visit(
                owner,
                r"""
                await p.goto('/workbench/agenda/?q=补交');
                await next(p.getByRole('link',{name:/补交 · 代码与环境/}));
                const area=p.locator('#link-attachment');
                const origin=p.getByRole('link',{name:'返回我的日程'});
                if(!await origin.count()) throw Error('Lost agenda origin');
                const summary=area.locator('summary');
                await summary.focus(); await p.keyboard.press('Enter');
                const search=area.getByRole('searchbox');
                await search.focus();
                await p.keyboard.insertText('标定');
                await Promise.all([p.waitForNavigation({waitUntil:'load'}),p.keyboard.press('Enter')]);
                const text=await area.innerText();
                if(!text.includes('beta-') || !text.includes('alpha.txt') || !text.includes('#'+payload.vid))
                  throw Error('Ambiguous results: '+text);
                await width();
                const button=area.getByRole('button',{name:'建立关联 · 版本 #'+payload.vid,exact:true});
                await button.focus();
                await Promise.all([p.waitForNavigation({waitUntil:'load'}),p.keyboard.press('Enter')]);
                if(!p.url().includes(payload.path+'&agenda=') || !p.url().endsWith('#delivery-attachments'))
                  throw Error('Link did not return to agenda task: '+p.url());
                await p.waitForFunction(()=>document.activeElement.id==='delivery-attachments');
                if(await p.locator('select[name=candidate]').inputValue()) throw Error('Candidate preselected');
                if(!new URL(await origin.getAttribute('href'),p.url()).searchParams.has('q'))
                  throw Error('Agenda filters lost');
                await choose(p.locator('.pp-task'),/本次补交版本/,/beta-/,payload.vid);
                await next(p.locator('button[value=finish]'));
                await p.getByText('本次补交候选',{exact:true}).waitFor();
                await next(origin);
                if(new URL(p.url()).searchParams.get('q')!=='补交') throw Error('Wrong agenda');
            """,
            )
            edge = MaterialRelation.objects.get(from_material=report)
            self.assertEqual((edge.to_material, edge.created_by, edge.relation_type), (chosen, owner, "related"))
            self.assertEqual(AuditLog.objects.filter(action="material.relation.create", object_id=report.pk).count(), 1)
            self.assertEqual(Notification.objects.filter(material=report, recipient=lead).count(), 1)
            self.assertEqual(DeliveryCandidate.objects.get(follow_up__task=task).version_id, chosen.current_version_id)
            self.assertEqual(DeliveryCheck.objects.filter(material=report).count(), 1)
            visit(
                lead,
                r"""
                const read=async()=>{
                  const data=await (await p.request.get(payload.record+'?export=manifest')).json();
                  return data.checks.find(check=>check.kind==='code');
                };
                const before=await read();
                if(!before.gap || before.valid || before.evidence) throw Error('Premature review');
                await p.goto(payload.record+'#delivery-code');
                await row.getByRole('link',{name:/预览.*beta-/}).waitFor();
                await row.getByText('复核补交证据').click();
                await choose(row,'证据版本',/beta-/,payload.vid);
                await next(row.locator('button[value=check]'));
                const after=await read();
                if(!after.valid || after.gap || String(after.evidence)!==payload.vid) throw Error('Incorrect evidence');
            """,
            )
            self.assertEqual(
                DeliveryCheck.objects.get(material=report, gap=False).evidence_id, chosen.current_version_id
            )
