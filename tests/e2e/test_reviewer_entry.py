"""An assigned member can submit decisions from the workbench and plain links."""

import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class ReviewerEntryBrowserTests(unittest.TestCase):
    def test_priority_and_queue_filters_with_touch_and_keyboard(self):
        from django.utils import timezone

        from library.models import Material, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        owner = SeedFactory.create_user("review_owner")
        member = SeedFactory.create_user("review_author")
        UserAccountState.objects.filter(user=owner).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("标定项目", managers=[owner], members=[member])
        for i in range(27):
            obj = Material.objects.create(
                title=f"实验校对 {i}",
                uploaded_by=member,
                lifecycle_status="in_review",
                assigned_reviewer=owner if i < 20 else None,
                due_date=timezone.localdate() if not i else None,
            )
            obj.groups.add(group)
        run_node_playwright(
            self,
            r"""
            for (const js of [false,true]) {
              const ctx=await browser.newContext({
                baseURL:payload.baseUrl, javaScriptEnabled:js, hasTouch:true,
                viewport:{width:js ? 390:320,height:js ? 844:640},
              });
              try {
                const p=await ctx.newPage();
                p.setDefaultTimeout(8000);
                const errors=[];
                p.on('pageerror',e=>errors.push(String(e)));
                p.on('console',msg=>{if(msg.type()==='error') errors.push(msg.text())});
                p.on('response',r=>{if(r.status()>=400)errors.push(r.status()+' '+r.url());});
                const main=p.getByRole('main');
                const tap=el=>Promise.all([p.waitForNavigation({waitUntil:'load'}),el.tap()]);
                await p.goto('/login/');
                await p.fill('input[name=username]',payload.user);
                await p.fill('input[name=password]',payload.password);
                await tap(p.locator('button[type=submit]'));
                await p.goto('/workbench/');
                const priorities=main.locator('.workbench-next');
                const pending=main.getByRole('link',{name:'待指派 7 份',exact:true});
                for(const el of [priorities.first(),pending,main.getByRole('link',{name:'审阅调度',exact:true})]) {
                  if(!await el.evaluate(e=>{
                    const r=e.getBoundingClientRect();
                    return r.width>=44 && r.height>=44 && r.top>=0 && r.bottom<=innerHeight;
                  })) throw Error('Not touchable in the first viewport: '+await el.innerText());
                }
                await priorities.last().focus();
                await p.keyboard.press('Tab');
                if(!await main.locator('.workbench-stat').first().evaluate(e=>e===document.activeElement))
                  throw Error('Keyboard skips overview after priorities');
                await tap(priorities.first());
                await tap(main.getByRole('link',{name:'返回队列'}));
                await main.getByRole('heading',{name:'待我审阅 · 20',exact:true}).waitFor();
                await tap(main.getByRole('link',{name:'今天截止'}));
                await main.getByRole('heading',{name:'待我审阅 · 1',exact:true}).waitFor();
                await tap(main.getByRole('link',{name:'返回工作台'}));
                await tap(pending);
                await main.locator('select[name=project]').selectOption(payload.project);
                await tap(main.getByRole('button',{name:'筛选项目'}));
                await main.locator('input[name=materials]').first().check();
                if(await main.locator('input[name=materials]').count()!==7)
                  throw Error('Unassigned queue scope changed');
                await tap(main.getByRole('link',{name:'返回工作台'}));
                await tap(main.getByRole('link',{name:/展开本页并批量指派/}));
                const panel=main.locator('#wb-unassigned-reviews');
                if(await panel.locator('input[name=materials]').count()!==7 || await panel.locator('li').count()!==7)
                  throw Error('Batch and visible rows disagree');
                if(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth)) throw Error('Queue overflow');
                if(errors.length) throw Error(errors.join('\n'));
              } finally { await ctx.close(); }
            }
            """,
            dict(baseUrl=server.base_url, user=owner.username, password=DEFAULT_E2E_PASSWORD, project=str(group.pk)),
        )

    def test_workbench_and_plain_detail(self):
        from library.models import Material, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        member = SeedFactory.create_user("review_member")
        lead = SeedFactory.create_user("review_lead")
        UserAccountState.objects.filter(user=member).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("实验室", members=[member], managers=[lead])
        direct, last, first = [
            Material.objects.create(
                title=title, uploaded_by=lead, lifecycle_status="in_review", assigned_reviewer=member
            )
            for title in ("样本说明", "汇总数据", "图表校对")
        ]
        for obj in (direct, last, first):
            obj.groups.add(group)
        queue = f"?focus=1&queue=reviews&due=none&project={group.pk}"
        reports = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(member.username, DEFAULT_E2E_PASSWORD),
            routes=[f"/materials/{direct.pk}/", f"/materials/{first.pk}/{queue}"],
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)
        for js in (False, True):
            with self.subTest(javascript=js):
                run_node_playwright(
                    self,
                    r"""
                    const ctx=await browser.newContext({
                      baseURL:payload.baseUrl, javaScriptEnabled:payload.js, hasTouch:!payload.js,
                      viewport:payload.js ? {width:1280,height:800} : {width:320,height:640},
                    });
                    try {
                      const p=await ctx.newPage();
                      p.setDefaultTimeout(7500);
                      const errors=[];
                      p.on('pageerror',e=>errors.push(String(e)));
                      p.on('response',r=>{if(r.status()>=400)errors.push(r.status()+' '+r.url());});
                      const main=p.getByRole('main');
                      const link=name=>main.getByRole('link',{name,exact:true});
                      const click=el=>Promise.all([p.waitForNavigation({waitUntil:'load'}),el.click()]);
                      const decide=async (title, status)=>{
                        await main.getByRole('heading',{level:1,name:title,exact:true}).waitFor();
                        if(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth))
                          throw Error('Horizontal overflow: '+p.url());
                        if(await main.locator('select[name=assigned_reviewer], [name=force_overwrite]').count())
                          throw Error('Unexpected editing controls');
                        await link('填写审阅结果').click();
                        const select=main.getByRole('combobox',{name:'审阅结果'});
                        await select.waitFor();
                        if(!await select.evaluate(el=>el===document.activeElement))
                          throw Error('Review shortcut did not focus the result selector');
                        await select.selectOption(status);
                        await click(main.getByRole('button',{name:'提交审阅',exact:true}));
                      };
                      await p.goto('/login/');
                      await p.fill('input[name=username]',payload.user);
                      await p.fill('input[name=password]',payload.password);
                      await click(p.locator('button[type=submit]'));
                      await p.goto('/workbench/');
                      await click(main.locator('#wb-reviews').getByRole('link',{name:'样本说明',exact:true}));
                      await decide('样本说明','approved');
                      await main.locator('.detail-hero-card .is-approved').waitFor();
                      if(await main.locator('#detail-lifecycle-select').count() || await link('填写审阅结果').count())
                        throw Error('Completed review still actionable');
                      await p.goto('/workbench/'+payload.queue);
                      await click(link('图表校对'));
                      await main.getByText('1 / 2 · 后续 1 项').waitFor();
                      await decide('图表校对','final');
                      await main.getByText('1 / 1 · 后续 0 项').waitFor();
                      await main.getByText('保存成功后返回队列。').waitFor();
                      await decide('汇总数据','draft');
                      await main.getByText('该范围内没有待审资料。').waitFor();
                      const dest=new URL(p.url());
                      for(const [key,value] of new URLSearchParams(payload.queue))
                        if(dest.searchParams.get(key)!==value)throw Error('Lost filter '+key);
                      if(errors.length)throw Error(errors.join('\n'));
                    } finally { await ctx.close(); }
                    """,
                    dict(
                        baseUrl=server.base_url,
                        user=member.username,
                        password=DEFAULT_E2E_PASSWORD,
                        js=js,
                        queue=queue,
                    ),
                )
                for item, status in [(direct, "approved"), (first, "final"), (last, "draft")]:
                    item.refresh_from_db()
                    self.assertEqual(item.lifecycle_status, status)
                    Material.objects.filter(pk=item.pk).update(
                        lifecycle_status="in_review", updated_at=direct.updated_at
                    )

    def test_editor_review_shortcut_tracks_inline_update_and_undo(self):
        from library.models import Material, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        lead = SeedFactory.create_user("editor_reviewer")
        author = SeedFactory.create_user("author_member")
        UserAccountState.objects.filter(user=lead).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("测试课题组", members=[author], managers=[lead])
        obj = Material.objects.create(
            title="复核记录", uploaded_by=author, lifecycle_status="in_review", assigned_reviewer=lead
        )
        obj.groups.add(group)
        run_node_playwright(
            self,
            r"""
            const ctx=await browser.newContext({baseURL:payload.baseUrl});
            try {
              const p=await ctx.newPage();
              p.setDefaultTimeout(6000);
              await p.goto('/login/');
              await p.fill('input[name=username]',payload.user);
              await p.fill('input[name=password]',payload.password);
              await Promise.all([p.waitForNavigation({waitUntil:'load'}),p.click('button[type=submit]')]);
              await p.goto(payload.path);
              const entry=p.getByRole('link',{name:'填写审阅结果',exact:true});
              await entry.click();
              await p.locator('#detail-lifecycle-select').selectOption('approved');
              await p.getByRole('button',{name:'更新状态',exact:true}).click();
              await p.locator('.detail-hero-card .is-approved').waitFor();
              if(await entry.isVisible())throw Error('Review shortcut still present on an approved submission');
              await p.locator('#toast-region').getByRole('button',{name:'撤销',exact:true}).click();
              await p.locator('.detail-hero-card .is-in_review').waitFor();
              await entry.waitFor();
            } finally { await ctx.close(); }
            """,
            dict(
                baseUrl=server.base_url,
                user=lead.username,
                password=DEFAULT_E2E_PASSWORD,
                path=f"/materials/{obj.pk}/",
            ),
        )
        obj.refresh_from_db()
        self.assertEqual(obj.lifecycle_status, "in_review")
