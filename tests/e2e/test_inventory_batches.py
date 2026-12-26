"""Black-box multi-page project file selection in separate tabs."""

import unittest

from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class InventoryBatchBrowserTests(unittest.TestCase):
    def test_select_on_three_pages_with_independent_tabs(self):
        from library.models import AuditLog, Material, MaterialVersion, Notification, UserAccountState

        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        owner = SeedFactory.create_user("lab-batch")
        UserAccountState.objects.filter(user=owner).update(onboarding_dismissed=True)
        for js in (True, False):
            with self.subTest(javascript=js):
                group = SeedFactory.create_group(f"标定记录 {int(js)}", members=[owner])
                target = SeedFactory.create_folder(group, "实验数据", created_by=owner)
                ids = [
                    SeedFactory.create_material_with_version(
                        title=f"标定 {n:02}",
                        uploaded_by=owner,
                        groups=[group],
                        file_name=f"sensor_{n}.txt",
                        file_bytes=f"series {n}".encode(),
                    )[0].pk
                    for n in range(1, 53)
                ]
                versions = MaterialVersion.objects.filter(material_id__in=ids).order_by("pk")
                snapshot = list(versions.values())
                wanted = [ids[i] for i in [24, 25, 50]]
                audits = AuditLog.objects.filter(action="material.folder.move").count()
                run_playwright_script(
                    self,
                    r"""
const ctx=await browser.newContext({
  baseURL:payload.baseUrl, storageState:helpers.storageState, javaScriptEnabled:payload.js,
  viewport:payload.js?{width:1280,height:800}:{width:320,height:640},
});
try {
 const p=await ctx.newPage(), q=await ctx.newPage();
 const url='/projects/'+payload.group+'/files/list/?q=标定&sort=title&location=inbox';
 const button=(page,name)=>page.getByRole('button',{name,exact:true});
 const link=(page,name)=>page.getByRole('link',{name,exact:true});
 const row=(page,id)=>page.locator('#file-'+id+' [name=materials]');
 const turn=async (page,step,first) => {
   const change=button(page,step);
   await change.focus();await change.press('Enter');
   await row(page,first).waitFor();
   if(await page.evaluate(()=>document.documentElement.scrollWidth>document.documentElement.clientWidth))
     throw Error('Overflow after paging');
 };
 const [a,b,c]=payload.selected;
 for(const tab of [p,q]) {tab.setDefaultTimeout(6500);await tab.goto(url);}
 await row(p,a).check();await turn(p,'下一页',b);
 await p.getByText('其他页已选 1 份。',{exact:true}).waitFor();
 await row(p,b).check();await turn(p,'上一页',payload.first);
 if(!await row(p,a).isChecked())throw Error('Lost first selection');
 await row(p,a).uncheck();await turn(p,'下一页',b);
 if(!await row(p,b).isChecked()||await p.locator('[data-other-page]').count())throw Error('Unexpected selection');
 await turn(p,'上一页',payload.first);await row(p,a).check();await turn(p,'下一页',b);
 await turn(p,'下一页',c);await row(p,c).check();
 if(payload.js)await p.getByText('已选 3 项',{exact:true}).waitFor();
 await row(q,payload.first).check();await turn(q,'下一页',b);
 if(await row(q,b).isChecked()||await q.locator('[data-other-page]').count()!==1)throw Error('Tabs leaked');
 await button(q,'移动所选资料').click();
 if(await q.locator('.selected-materials [name=materials]').count()!==1)throw Error('Unexpected hidden selection');
 await link(q,'取消').click();await row(q,b).waitFor();
 if(!q.url().includes('page=2')||await q.locator('[data-other-page],.inventory-row :checked').count())
    throw Error('Did not cancel to current page');
 await row(q,b).check();await turn(q,'下一页',c);await link(q,'清除选择').click();
 await q.waitForURL(u=>u.searchParams.get('page')==='3');
 if(await q.locator('[data-other-page],.inventory-row :checked').count())throw Error('Failed to clear batch');
 await button(p,'移动所选资料').click();
 const picked=await p.locator('.selected-materials [name=materials]').evaluateAll(els=>els.map(i=>Number(i.value)).sort((a,b)=>a-b));
 if(JSON.stringify(picked)!==JSON.stringify(payload.selected))throw Error('Wrong confirmation '+picked);
 if(payload.js){
    await p.locator('.ui-select-wrap:has(#move-target) .ui-select-trigger').click();
    await p.locator('.ui-select-option[data-value="'+payload.target+'"]').click();
 }else await p.locator('#move-target').selectOption(String(payload.target));
 await button(p,'确认移动资料').click();
 await link(p,'返回清单继续整理').click();await row(p,payload.last).waitFor();
 const dest=new URL(p.url());
 if(dest.searchParams.get('page')!=='2'||dest.searchParams.get('location')!=='inbox'||
    dest.searchParams.get('q')!=='标定'||dest.searchParams.get('sort')!=='title'||
    dest.hash!=='#file-'+payload.last||await p.locator('[data-other-page],.inventory-row :checked').count())
    throw Error('Wrong continuation '+dest);
}finally{await ctx.close()}
""",
                    payload=dict(
                        baseUrl=server.base_url,
                        js=js,
                        group=group.pk,
                        selected=wanted,
                        first=ids[0],
                        last=ids[-1],
                        target=target.pk,
                    ),
                    credentials=(owner.username, DEFAULT_E2E_PASSWORD),
                )
                self.assertCountEqual(Material.objects.filter(folder=target).values_list("pk", flat=True), wanted)
                self.assertEqual(Material.objects.filter(groups=group, folder=None).count(), 49)
                self.assertEqual(list(versions.values()), snapshot)
                self.assertEqual(AuditLog.objects.filter(action="material.folder.move").count(), audits + 3)
                self.assertFalse(Notification.objects.exists())
