"""Two tabs organizing the same filtered inventory, with and without JavaScript."""

import unittest

from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class InventoryRoundTripTests(unittest.TestCase):
    def test_continue_after_cancel_and_concurrent_move(self):
        from library.models import AuditLog, Material, MaterialVersion, Notification, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        user = SeedFactory.create_user("camera-operator")
        UserAccountState.objects.filter(user=user).update(onboarding_dismissed=True)
        for scripting in (False, True):
            with self.subTest(scripting=scripting):
                group = SeedFactory.create_group(f"成像 {int(scripting)}", members=[user])
                target = SeedFactory.create_folder(group, "实验记录", created_by=user)
                other = SeedFactory.create_folder(group, "已复核", created_by=user)
                items = [
                    SeedFactory.create_material_with_version(
                        title=f"标定 {n:02}",
                        groups=[group],
                        uploaded_by=user,
                        file_name=f"sensor_{n}.txt",
                        file_bytes=f"measurement {n}".encode(),
                    )[0]
                    for n in range(1, 28)
                ]
                ids = [item.pk for item in items]
                versions = MaterialVersion.objects.filter(material_id__in=ids).order_by("pk")
                before = list(versions.values())
                moves = AuditLog.objects.filter(action="material.folder.move").count()
                run_playwright_script(
                    self,
                    r"""
const ctx = await browser.newContext({
  baseURL:payload.baseUrl, storageState:helpers.storageState, javaScriptEnabled:payload.js,
  viewport:{width:1280,height:800},
});
try {
  const p = await ctx.newPage(), stale = await ctx.newPage();
  const root = '/projects/'+payload.group+'/files/';
  const list = root+'list/?location=inbox&q=标定&sort=title&page=2';
  const button = (page,name) => page.getByRole('button',{name,exact:true});
  const link = (page,name) => page.getByRole('link',{name,exact:true});
  const rows = p.locator('.inventory-row');
  const check = async (n,anchor) => {
    await p.locator('#file-'+anchor).waitFor();
    const url = new URL(p.url()), q = url.searchParams;
    if (q.get('location')!=='inbox' || q.get('q')!=='标定' || q.get('sort')!=='title' ||
        q.get('page')!==(n===25?'1':'2') || url.hash!=='#file-'+anchor ||
        await rows.count()!==n || await rows.locator(':checked').count()) throw Error('Wrong return: '+url);
    await p.waitForFunction(id=>document.activeElement.id==='file-'+id,anchor,{timeout:3000});
  };
  const start = async (page,n=1) => {
    const boxes = page.locator('.inventory-row [name=materials]');
    for (let i=0;i<n;i++) await boxes.nth(i).check();
    await button(page,'移动所选资料').click();
  };
  const choose = async (page,id) => {
    if (payload.js) {
      await page.locator('.ui-select-wrap:has(#move-target) .ui-select-trigger').click();
      await page.locator('.ui-select-option[data-value="'+id+'"]').click();
    } else await page.locator('#move-target').selectOption(String(id));
  };
  const submit = async (page,status) => {
    const [response] = await Promise.all([
      page.waitForResponse(r=>r.url().endsWith('/materials/move/') && r.request().method()==='POST'),
      button(page,'确认移动资料').click(),
    ]);
    if (response.status()!==status) throw Error('Unexpected move status '+response.status());
  };
  const [last,first,second] = payload.ids;
  for (const page of [p,stale]) { page.setDefaultTimeout(6000); await page.goto(list); }
  await start(stale,2);
  await choose(stale,payload.other);
  if (!payload.js) {
    await button(p,'移动所选资料').click();
    await check(2,first);
  } else {
    const input = p.locator('main input[name=q]');
    await input.focus();
    await input.dispatchEvent('keydown',{key:'Enter',isComposing:true,keyCode:229});
    if (!await input.evaluate(el=>el===document.activeElement)) throw Error('IME focus moved');
  }
  await start(p);
  await link(p,'取消').press('Enter');
  await check(2,first);
  await p.keyboard.press('Tab');
  if (!await rows.first().locator('[name=materials]').evaluate(el=>document.activeElement===el))
    throw Error('Tab did not reach the returned row');
  await p.keyboard.press('Space');
  await button(p,'移动所选资料').click();
  await choose(p,payload.target);
  await submit(p,302);
  await p.waitForURL(u=>u.pathname===root+payload.target+'/');
  await p.locator('main [data-material-id="'+first+'"]').first().waitFor();
  await submit(stale,409);
  const changed = stale.locator('.selected-materials li').filter({hasText:'请核对'});
  if (await changed.count()!==1 || !(await changed.innerText()).includes('sensor_26.txt') ||
      !(await changed.innerText()).includes('实验记录')) throw Error('Conflict did not identify the current file');
  const reviewed = stale.getByRole('checkbox',{name:/我已核对/});
  if (await reviewed.isChecked() || await reviewed.evaluate(el=>el.validity.valid)) throw Error('Review not required');
  await link(p,'返回清单继续整理').click();
  await check(1,second);
  await start(p);
  await choose(p,payload.target);
  await submit(p,302);
  await link(p,'返回清单继续整理').click();
  await check(25,last);
  await reviewed.check();
  await submit(stale,409);
  if (!(await changed.innerText()).includes('sensor_27.txt') || await reviewed.isChecked())
    throw Error('A second conflict must require another review');
  await reviewed.check();
  await submit(stale,302);
  await stale.waitForURL(u=>u.pathname===root+payload.other+'/');
  await link(stale,'返回清单继续整理').click();
  await stale.locator('#file-'+last).waitFor();
  if (await stale.locator('.inventory-row').count()!==25) throw Error('Stale tab lost the filter');
} finally { await ctx.close(); }
""",
                    payload=dict(
                        baseUrl=server.base_url,
                        js=scripting,
                        group=group.pk,
                        target=target.pk,
                        other=other.pk,
                        ids=ids[-3:],
                    ),
                    credentials=(user.username, DEFAULT_E2E_PASSWORD),
                )
                self.assertCountEqual(Material.objects.filter(folder=other).values_list("pk", flat=True), ids[-2:])
                self.assertEqual(Material.objects.filter(groups=group, folder=None).count(), 25)
                self.assertEqual(list(versions.values()), before)
                self.assertEqual(AuditLog.objects.filter(action="material.folder.move").count() - moves, 4)
                self.assertFalse(Notification.objects.exists())
