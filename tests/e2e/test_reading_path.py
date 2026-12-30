"""Keyboard and touch access to search and verifiable evidence, with and without JS."""

import unittest

from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django, run_node_playwright

ensure_e2e_django()


class ReadingPathTests(unittest.TestCase):
    def test_navigation_filters_and_verbatim_excerpt(self):
        from library.models import UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        user = SeedFactory.create_user("mobile_reader", must_change_password=False)
        UserAccountState.objects.filter(user=user).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("校准项目", members=[user], created_by=user)
        sentence = "Tactile   performance reached 92%."
        _, version = SeedFactory.create_material_with_version(
            title="校准记录",
            uploaded_by=user,
            groups=[group],
            file_name="calibration.txt",
            file_bytes=sentence.encode(),
            extracted_text=sentence,
        )
        run_node_playwright(
            self,
            r"""
for (const js of [false, true]) {
  const context = await browser.newContext({baseURL:payload.baseUrl, javaScriptEnabled:js,
    viewport:{width:js ? 390 : 320, height:js ? 844 : 640},hasTouch:true,reducedMotion:'reduce'});
  try {
    const page = await context.newPage();
    const errors=[];
    page.on('pageerror',e=>errors.push(String(e)));
    page.setDefaultTimeout(6000);
    await page.goto('/login/');
    await page.fill('input[name=username]',payload.user);
    await page.fill('input[name=password]',payload.pw);
    await Promise.all([page.waitForURL(u=>!u.pathname.includes('/login/')),page.tap('button[type=submit]')]);
    await page.goto('/?q=tactile');
    const bounds = await page.locator('#search-query').boundingBox();
    if (!bounds || bounds.y > 250) throw Error('Search below first viewport '+JSON.stringify(bounds));
    if (!js) {
      await page.locator('[href="#workspace-nav-panel"]').press("Enter");
      await page.locator('#workspace-nav-panel .main-nav').waitFor();
      await page.locator('#workspace-nav-panel a[href="#main-content"]').press("Enter");
      if(await page.locator('#workspace-nav-panel').isVisible()) throw Error("Navigation didn't collapse");
    } else {
      await page.tap('[data-mobile-drawer-toggle]');
      await page.keyboard.press("Escape");
      if (!await page.locator('[data-mobile-drawer-toggle]:focus').count()) throw Error('Focus not restored');
    }
    if(await page.locator('[data-mobile-filters][open]').count()) throw Error('Filters covering search');
    await page.tap('.search-filters-summary');
    await page.locator('.home-filter-bar').waitFor();
    await page.tap('.search-filters-summary');
    await page.tap('.search-box button[type=submit]');
    await page.locator('.material-row').first().waitFor();
    await page.goto('/research/evidence/?question=tactile');
    const excerpt = page.locator('#excerpt-1');
    if (js) {
      await page.evaluate(()=>Object.defineProperty(navigator,'clipboard',{value:{writeText:async s=>window.copied=s}}));
      await page.tap('[data-copy-target="excerpt-1"]');
      await page.waitForFunction(()=>window.copied);
      if (await page.evaluate(()=>window.copied) !== await excerpt.inputValue()) throw Error('Clipboard mismatch');
    }
    await page.getByText('手动复制摘录与出处').tap();
    await excerpt.waitFor();
    const text = await excerpt.inputValue();
    if(!text.startsWith(payload.sentence) || !text.includes('校准记录') || !text.includes('v1') ||
       !text.includes(payload.versionPath) || text.includes('question=')) throw Error(text);
    if(errors.length || await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth)) throw Error('Layout or runtime '+errors);
  } finally { await context.close(); }
}
return {ok:true};
""",
            {
                "baseUrl": server.base_url,
                "user": user.username,
                "pw": DEFAULT_E2E_PASSWORD,
                "sentence": sentence,
                "versionPath": f"/versions/{version.pk}/",
            },
        )
