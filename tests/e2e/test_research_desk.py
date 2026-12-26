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
            await p.goto('/research/');
            await p.locator('.rd-row input[type=checkbox]').check();
            await p.getByText('对比所选资料',{exact:false}).click();
            await p.fill('input[name=question]','accuracy');
            await p.getByRole('button',{name:'查找证据'}).click();
            await p.locator('.rd-item blockquote').filter({hasText:'90%'}).waitFor();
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
