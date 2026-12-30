"""Open search hits in a fresh tab and return to page two, with and without JS."""

import unittest

from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class ResultNavigationTests(unittest.TestCase):
    def test_open_detail_and_quick_preview_then_restore_focus(self):
        from library.models import UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        user = SeedFactory.create_user("result-reader")
        UserAccountState.objects.filter(user=user).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("读者", members=[user])
        for index in range(28):
            SeedFactory.create_material_with_version(
                title=f"tactile 标定 {index:02}",
                groups=[group],
                uploaded_by=user,
                file_name=f"sensor_{index}.txt",
                file_bytes=f"measurement {index}".encode(),
            )
        run_playwright_script(
            self,
            r"""
for (const [width,height,js] of [[1440,900,true],[390,844,true],[320,640,false]]) {
  const context = await browser.newContext({
    baseURL:payload.baseUrl, storageState:helpers.storageState, javaScriptEnabled:js,
    viewport:{width,height}, hasTouch:width<500, reducedMotion:'reduce',
  });
  try {
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror",error=>errors.push(error.message));
    page.setDefaultTimeout(6000);
    await page.goto("/");
    await page.fill("#search-query","tactile");
    await page.locator(".search-box button").click();
    await page.waitForURL(url=>url.searchParams.get("q")==="tactile");
    if (new URL(page.url()).searchParams.get("sort")) throw Error("Automatic sort overridden");
    await page.getByRole("link",{name:"下一页"}).click();
    await page.waitForURL(url=>url.searchParams.get("page")==="2");
    const row = page.locator("#material-results-list .material-title").first();
    const title = await row.innerText();
    const verify = async tab=>{
      await tab.locator("a.back-link").first().click();
      await tab.waitForURL(url=>url.hash==="#result-target");
      await tab.locator("#result-target:focus").waitFor();
      const target = tab.locator("#result-target");
      const params = new URL(tab.url()).searchParams;
      const box = await target.boundingBox();
      if (params.get("q")!=="tactile" || params.get("page")!=="2" || await target.innerText()!==title ||
          box.y<0 || box.y+box.height>height ||
          !await target.evaluate(el=>{
            const r=el.getBoundingClientRect();
            return el.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2));
          })) throw Error("Incorrect search return "+tab.url()+" "+JSON.stringify(box));
    };
    const tab = await context.newPage();
    tab.setDefaultTimeout(6000);
    await tab.goto(await row.getAttribute("href"));
    if (!js) {
      await tab.getByRole("link",{name:"已提取全文", exact:true}).click();
      await tab.waitForURL(url=>url.searchParams.get("view")==="text");
      await tab.getByRole("link",{name:"原始预览", exact:true}).click();
      await tab.waitForURL(url=>url.searchParams.get("view")==="original");
    }
    await verify(tab);
    await tab.close();
    await row.click();
    await verify(page);
    if (width===1440) {
      await page.locator('[data-view-mode="cards"]').click();
      await page.locator('#material-results-list [data-quick-preview]').first().click();
      await page.locator('[data-qp-body]').getByText(/measurement/).first().waitFor();
      await page.locator('[data-qp-detail]').click();
      await verify(page);
      if (new URL(page.url()).searchParams.get("view")!=="card") throw Error("Layout not preserved");
    }
    if (errors.length) throw Error(errors.join(", "));
  } finally { await context.close(); }
}
return {ok:true};
""",
            payload={"baseUrl": server.base_url},
            credentials=(user.username, DEFAULT_E2E_PASSWORD),
        )
