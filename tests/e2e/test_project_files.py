"""Directory, inventory, detail, and batch move with and without scripting."""

import unittest

from tests.e2e.a11y_axe import assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class ProjectFilesBrowserTests(unittest.TestCase):
    def test_inventory_roundtrip_and_move(self):
        from library.models import Material, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        user = SeedFactory.create_user("files-contributor")
        UserAccountState.objects.filter(user=user).update(onboarding_dismissed=True)
        group = SeedFactory.create_group("视觉实验组", members=[user])
        parent = SeedFactory.create_folder(group, "采集与标定", created_by=user)
        sub = SeedFactory.create_folder(group, "标定原始数据" + "sensor_data_" * 6, parent=parent, created_by=user)
        target = SeedFactory.create_folder(group, "复核归档", created_by=user)
        ids = []
        for i in range(3):
            record = SeedFactory.create_material_with_version(
                title=f"标定实验步骤 {i}",
                groups=[group],
                folder=sub if i < 2 else parent,
                uploaded_by=user,
                file_name=f"setup-{i}.txt",
                file_bytes=f"protocol {i}".encode(),
            )[0]
            ids.append(record.pk)
        path = f"/projects/{group.pk}/files/"
        reports = audit_routes_matrix(
            base_url=server.base_url,
            credentials=(user.username, DEFAULT_E2E_PASSWORD),
            routes=[path + "list/", path + "list/?location=inbox", path + f"list/?folder={parent.pk}"],
            test_case=self,
        )
        assert_no_a11y_violations(reports, test_case=self)
        run_playwright_script(
            self,
            r"""
for (const [width,js] of [[320,true],[1440,true],[320,false]]) {
  const ctx = await browser.newContext({
    storageState: helpers.storageState, javaScriptEnabled: js, baseURL: payload.baseUrl,
    viewport: {width, height:800}, hasTouch: width === 320,
  });
  try {
    const page = await ctx.newPage();
    page.setDefaultTimeout(6000);
    const main = page.getByRole('main');
    const rows = main.locator('.inventory-row');
    const check = async (n) => {
      await main.getByRole('heading',{name:'文件清单',level:1}).waitFor();
      await main.getByRole('link',{name:'视觉实验组',exact:true}).waitFor();
      if (await rows.count() !== n) throw Error('Wrong scope at ' + page.url());
      if (await page.evaluate(() => document.documentElement.scrollWidth > innerWidth))
        throw Error('Overflow on ' + page.url());
    };
    await page.goto(payload.path + payload.parent + "/");
    await main.getByRole('link',{name:'文件清单',exact:true}).click();
    await check(3);
    if (await main.locator('[name=folder]').inputValue() !== String(payload.parent))
      throw Error('Current directory not preselected');
    if (js && width === 320) {
      if ((await rows.first().boundingBox()).y > 600) throw Error('File list below the fold');
      await main.locator('summary').click();
    }
    await main.locator('input[name=q]').fill('sensor_data');
    await main.locator('select[name=sort]').selectOption('title');
    await main.getByRole('button',{name:'查找',exact:true}).click();
    await check(2);
    await rows.first().locator('.inventory-title').click();
    await main.getByRole('link',{name:'返回文件清单'}).click();
    await check(2);
    if (!page.url().endsWith('#file-' + payload.id) || await main.locator('input[name=q]').inputValue() !== 'sensor_data')
      throw Error('Lost filters or row anchor on return');
    if (js) {
      await main.locator('[data-select-page]').check();
      await main.getByText('已选 2 项', {exact:true}).waitFor();
      await main.getByRole('button',{name:'清除选择'}).click();
      if (await rows.locator(':checked').count()) throw Error('Selection not cleared');
      await rows.first().locator('[data-quick-preview]').click();
      await page.getByRole('dialog').waitFor();
      await page.keyboard.press('Escape');
      continue;
    }
    await rows.locator('input[name=materials]').first().check();
    await rows.locator('input[name=materials]').last().check();
    await main.getByRole('button',{name:'移动所选资料'}).click();
    if (await main.locator('input[name^=expected_updated_at_]').count() !== 2)
      throw Error('Confirmation lost item snapshots');
    await main.locator('#move-target').selectOption(String(payload.target));
    await main.getByRole('button',{name:'确认移动资料'}).click();
    await page.waitForURL(url=>url.pathname === payload.path + payload.target + '/');
  } finally { await ctx.close(); }
}
return {ok:true};
""",
            payload={
                "baseUrl": server.base_url,
                "path": path,
                "parent": parent.pk,
                "target": target.pk,
                "id": ids[0],
            },
            credentials=(user.username, DEFAULT_E2E_PASSWORD),
        )
        self.assertCountEqual(Material.objects.filter(folder=target).values_list("pk", flat=True), ids[:2])
        self.assertTrue(Material.objects.filter(pk=ids[2], folder=parent).exists())
