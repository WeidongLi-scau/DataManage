"""Exercise the real research routes with no application imports beyond fixtures."""

import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class ResearchDeskBrowserTests(unittest.TestCase):
    def test_research_pages(self):
        from library.models import UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        manager = SeedFactory.create_user("desk_manager", is_staff=True, must_change_password=False)
        UserAccountState.objects.filter(user=manager).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("合作项目", members=[manager], managers=[manager], created_by=manager)
        obj, _ = SeedFactory.create_material_with_version(
            title="Sample experiment",
            uploaded_by=manager,
            groups=[group],
            file_name="experiment.txt",
            file_bytes=b"Experiment accuracy 90%",
            extracted_text="Experiment accuracy 90%",
        )
        from django.utils import timezone

        from library.models import Material, ReadingMeeting

        for i in range(2):
            review = Material.objects.create(
                title=f"Review {i}", uploaded_by=manager, lifecycle_status="in_review", assigned_reviewer=manager
            )
            review.groups.add(group)
        ReadingMeeting.objects.create(
            title="Discuss",
            group=group,
            version=obj.current_version,
            date=timezone.localdate(),
            presenter=manager,
            organizer=manager,
            follow_up="Repeat",
            closed_at=timezone.now(),
        )
        reports = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(manager.username, DEFAULT_E2E_PASSWORD),
            routes=[
                "/research/",
                f"/research/materials/{obj.pk}/",
                "/research/quality/",
                "/workbench/?queue=reviews&focus=1",
                "/research/breakdown/?kind=missing_file",
                "/research/meetings/",
                "/research/meetings/?status=mine",
                "/research/meetings/?status=tasks",
                f"/research/handover/?group={group.pk}",
                "/research/evidence/?question=accuracy",
            ],
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)
        run_node_playwright(
            self,
            r"""
        for (const js of [false,true]) {
          const ctx=await browser.newContext({baseURL:payload.baseUrl,javaScriptEnabled:js,viewport:{width:320,height:640}});
          try {
            const p=await ctx.newPage();
            p.setDefaultTimeout(6000);
            await p.goto('/login/');
            await p.fill('input[name=username]',payload.user);
            await p.fill('input[name=password]',payload.pw);
            await Promise.all([p.waitForURL(u=>!u.pathname.includes('/login/')),p.click('button[type=submit]')]);
            await p.goto('/workbench/?queue=reviews&focus=1');
            await p.locator('.rd-title').first().click();
            await p.getByRole('link',{name:'下一篇',exact:true}).click();
            await p.getByRole('link',{name:'返回队列'}).click();
            if(!p.url().includes('#review-'))throw Error('missing review anchor');
            await p.goto('/research/');
            await p.locator('.rd-mobile summary').click();
            await p.locator('.rd-mobile').getByRole('link',{name:'组会'}).click();
            await p.getByText('从纪要创建任务').click();
            await p.locator('select[name=assignee]').selectOption({index:1});
            await p.locator('input[name=deadline]').fill('2027-03-01');
            await p.getByRole('button',{name:'确认保存任务'}).click();
            await p.getByRole('link',{name:'我的任务',exact:true}).click();
            await p.locator('.task-search input[name=q]').fill('Repeat');
            // With scripts disabled a click can resolve before the new page's stylesheets load.
            await Promise.all([
              p.waitForNavigation({waitUntil:'load'}),
              p.locator('.task-search button.button.primary').click(),
            ]);
            await p.locator('.task-item').first().waitFor();
            if(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth))throw Error('task overflow');
            const [file]=await Promise.all([p.waitForEvent('download'),p.getByRole('link',{name:'导出筛选日历'}).click()]);
            if(!file.suggestedFilename().endsWith('.ics'))throw Error('calendar extension');
            await p.getByRole('button',{name:'标记完成'}).click();
            await p.getByText('当前筛选范围内没有任务。',{exact:false}).waitFor();
            await p.goto('/research/?q=Sample');
            await p.locator('select[name=status]').selectOption('missing');
            await p.locator('.rd-search').getByRole('button',{name:'搜索',exact:true}).click();
            await p.getByText('从未核对 · 首次核对').waitFor();
            if(await p.getByText('缺必交项 · 定稿文件').count()) throw Error('unchecked mislabeled as missing');
            await p.locator('.rd-row .rd-title').first().click();
            await p.getByRole('link',{name:'返回筛选结果'}).click();
            if(!p.url().includes('#record-')||!p.url().includes('status=missing')) throw Error('lost list state');
            await p.locator('.rd-row input[type=checkbox]').check();
            await p.getByText('对比所选资料',{exact:false}).click();
            await p.fill('input[name=question]','accuracy');
            await p.getByRole('button',{name:'查找证据'}).click();
            await p.locator('.rd-item blockquote').filter({hasText:'90%'}).waitFor();
            await p.getByText('查看原文上下文').first().click();
            if(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth)) throw Error('evidence overflow');
            await p.goto(payload.record);
            await p.getByText('设置本成果的必交项').click();
            await p.locator('input[name=required][value=code]').check();
            await p.getByRole('button',{name:'保存要求'}).click();
            await p.getByText('代码与环境 · 必交').waitFor();
            await p.goto('/?q=experiment');
            const tools=p.locator('.result-options');
            if(!(await tools.evaluate(el=>el.open))) await tools.locator('summary').click();
            await tools.locator('select[name=sort]').waitFor({state:'attached'});
            if(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth)) throw Error('mobile overflow');
          } finally {await ctx.close();}
        }
        return {ok:true};
        """,
            {
                "baseUrl": server.base_url,
                "user": manager.username,
                "pw": DEFAULT_E2E_PASSWORD,
                "record": f"/research/materials/{obj.pk}/",
            },
        )
