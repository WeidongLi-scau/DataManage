"""A small synthetic file takes the resumable path by lowering the page's preflight threshold."""

import unittest

from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class FilingRecoveryBrowserTests(unittest.TestCase):
    def setUp(self):
        from library.models import UserAccountState

        self.server = LiveE2EServer(isolated=True).start()
        self.addCleanup(self.server.stop)
        self.owner = SeedFactory.create_user("filing-operator")
        UserAccountState.objects.filter(user=self.owner).update(onboarding_dismissed=True)
        self.group = SeedFactory.create_group("视觉实验组", managers=[self.owner], members=[self.owner])
        self.folder = SeedFactory.create_folder(self.group, "实验记录", created_by=self.owner)

    def scenario(self, source, **data):
        run_playwright_script(
            self,
            source,
            payload={"baseUrl": self.server.base_url, "folder": self.folder.pk, "group": self.group.pk, **data},
            credentials=(self.owner.username, DEFAULT_E2E_PASSWORD),
        )

    def test_resume_verifies_file_and_preserves_quota_guidance(self):
        from library.models import Material

        self.scenario(
            r"""
const ctx = await browser.newContext({baseURL:payload.baseUrl, storageState:helpers.storageState});
try {
  const p = await ctx.newPage();
  p.setDefaultTimeout(6000);
  const attempts = [];
  let resumed = false;
  await p.route('**/upload/chunked/init/', async route => {
    attempts.push(route.request().postDataJSON());
    await route.fulfill({status:429,json:{ok:false,code:'QUOTA_EXCEEDED',error:'Quota exceeded'}});
  });
  await p.route('**/upload/chunked/old/status/', route => route.fulfill({json:{
    status:'active',upload_id:'old', filename:'data.bin', total_size:4, received_bytes:2,
    expected_sha256:'b'.repeat(64), folder_id:payload.folder, group_id:payload.group,
    missing_chunks:[],urls:{complete_url:'/upload/chunked/old/complete/'},
  }}));
  await p.route('**/upload/chunked/old/complete/', async route => {
    resumed = true;
    await route.fulfill({status:400, json:{error:'Wrong file'}});
  });
  await p.goto('/upload/?folder='+payload.folder);
  await p.evaluate(() => {
    const form = document.querySelector('form.upload-layout'), api = window.TeamInfoUploadChunked;
    document.querySelector('#upload-drop-zone').dataset.singleRequestMaxBytes='2';
    const file = new File(['aaaa'],'data.bin',{lastModified:100});
    api.persistChunkSession(form,{file},{upload_id:'old',urls:{status_url:'/upload/chunked/old/status/'}},
      api.getFormDestination(form,document.querySelector('#upload-folder')));
    const transfer = new DataTransfer();
    transfer.items.add(file);
    const input = document.querySelector('#id_files');
    input.files = transfer.files;
    input.dispatchEvent(new Event('change',{bubbles:true}));
  });
  await p.locator('.file-row-status').filter({hasText:'断点会话'}).waitFor();
  await p.locator('#upload-submit-btn').click();
  await p.locator('[data-upload-alert]').waitFor();
  if(resumed) throw Error('Reused server chunks from a different file');
  const digest = await p.evaluate(async () =>
    Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode('aaaa'))),
    b => b.toString(16).padStart(2,'0')).join(''));
  if (attempts.length!==1 || attempts[0].expected_sha256!==digest) throw Error('Missing file identity');
  if (!(await p.locator('[data-upload-alert]').innerText()).includes('配额不足')) throw Error('Lost quota error');
} finally { await ctx.close(); }
return {ok:true};
"""
        )
        self.assertFalse(Material.objects.exists())

    def test_folder_first_screen_and_tools_on_touch_and_nojs(self):
        from library.models import FolderTemplate

        template = FolderTemplate.objects.create(
            name="归档要求",
            group=self.group,
            structure_json=[{"name": self.folder.name, "required": True}, {"name": "分析结果", "required": True}],
        )
        self.folder.template = template
        self.folder.save(update_fields=["template"])
        SeedFactory.create_folder(self.group, "标定记录", parent=self.folder, created_by=self.owner)
        self.scenario(
            r"""
for (const js of [true,false]) {
  const ctx = await browser.newContext({baseURL:payload.baseUrl, storageState:helpers.storageState,
    hasTouch:true, viewport:{width:320,height:640}, javaScriptEnabled:js});
  try {
    const p = await ctx.newPage();
    p.setDefaultTimeout(6000);
    await p.goto('/projects/'+payload.group+'/files/'+payload.folder+'/');
    const upload = p.getByRole('link',{name:'上传到此目录',exact:true});
    const box = await upload.boundingBox();
    if(box.width<44 || box.height<44) throw Error('Short target: '+JSON.stringify(box));
    const dir = await p.locator('.directory-folders a').first().boundingBox();
    if(dir.y+dir.height>640) throw Error('First folder below the fold: '+JSON.stringify(dir));
    if(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth)) throw Error('Overflow');
    await p.locator('.template-governance-head').tap();
    await p.getByRole('button',{name:'预览匹配与缺口'}).tap();
    await p.getByRole('region',{name:'模板应用预览'}).waitFor();
    await p.locator('.directory-options > summary').tap();
    await p.locator('#directory-query').fill('标定');
    await p.locator('form.directory-search button[type=submit]').tap();
    await p.locator('#directory-query').waitFor();
    await upload.tap();
    await p.locator('#id_files').waitFor({state:'attached'});
    if(await p.locator('#upload-folder').inputValue()!==String(payload.folder)) throw Error('Lost folder');
    await p.goto('/publications/');
    const filter = await p.locator('.pub-filters-summary').boundingBox();
    if (filter.height<44) throw Error('Short filter: '+JSON.stringify(filter));
  } finally { await ctx.close(); }
}
return {ok:true};
"""
        )

    def test_real_resume_after_refresh_only_sends_missing_part(self):
        self._resume_after_refresh("", "")

    def test_legacy_session_resumes_for_the_same_relative_path(self):
        self._resume_after_refresh("A/data.txt", "A/data.txt")

    def test_identical_file_under_another_path_starts_a_separate_upload(self):
        self._resume_after_refresh("A/data.txt", "B/data.txt")

    def _resume_after_refresh(self, saved_path, selected_path):
        import hashlib

        from library.models import ChunkedUploadSession, Material

        self.scenario(
            r"""
const ctx = await browser.newContext({baseURL:payload.baseUrl, storageState:helpers.storageState});
try {
  const p = await ctx.newPage();
  p.setDefaultTimeout(8000);
  await p.goto('/upload/?folder='+payload.folder);
  const missing = await p.evaluate(async ({folder, savedPath}) => {
    const form = document.querySelector('form.upload-layout'), api = window.TeamInfoUploadChunked;
    const file = new File(['abcxyz'],'data.txt',{lastModified:123});
    const expected_sha256 = await window.TeamInfoUploadHasher.computeSha256Hex(file);
    const options = {headers:{'X-CSRFToken':form.querySelector('[name=csrfmiddlewaretoken]').value}};
    const response = await fetch(form.dataset.chunkedInitUrl, {method:'POST',
      headers:{...options.headers,'Content-Type':'application/json'},
      body:JSON.stringify({folder_id:folder, filename:file.name, total_size:6, chunk_size:3, expected_sha256,
        metadata:{relative_path:savedPath}})});
    const session = await response.json();
    if(!response.ok) throw Error(JSON.stringify(session));
    const part = await fetch(session.urls.part_url_template.replace('{chunk_index}','0'),
      {method:'PUT', ...options, body:file.slice(0,3)});
    if (!part.ok) throw Error('Failed to submit first part');
    // A legacy browser key included the basename even when uploading a whole directory.
    api.persistChunkSession(form,{file},session,api.getFormDestination(form,document.querySelector('#upload-folder')));
    return new URL(session.urls.part_url_template.replace('{chunk_index}','1'),location.href).href;
  }, payload);
  const puts = [];
  p.on('request', r => { if(r.method()==='PUT') puts.push(r.url()); });
  await p.reload();
  await p.evaluate(selectedPath => {
    document.querySelector('#upload-drop-zone').dataset.singleRequestMaxBytes='2';
    const dt = new DataTransfer();
    const file = new File(['abcxyz'],'data.txt',{lastModified:123});
    Object.defineProperty(file,'webkitRelativePath',{value:selectedPath});
    dt.items.add(file);
    const input = document.querySelector('#id_files');
    input.files = dt.files;
    input.dispatchEvent(new Event('change',{bubbles:true}));
  }, payload.selectedPath);
  if (payload.selectedPath) await p.getByRole('heading',{name:payload.selectedPath}).waitFor();
  await p.locator('.file-row-status').filter({hasText:'断点会话'}).waitFor();
  await p.locator('#upload-submit-btn').click();
  await p.waitForURL(u=>/^\/(batches|materials)\/\d+\//.test(u.pathname));
  const shouldResume = payload.savedPath === payload.selectedPath;
  if (puts.length!==1 || (puts[0]===missing)!==shouldResume) throw Error('Unexpected chunk sequence '+JSON.stringify(puts));
} finally { await ctx.close(); }
return {ok:true};
""",
            savedPath=saved_path,
            selectedPath=selected_path,
        )
        self.assertEqual(ChunkedUploadSession.objects.filter(status="completed").count(), 1)
        self.assertEqual(ChunkedUploadSession.objects.filter(status="active").count(), int(saved_path != selected_path))
        item = Material.objects.get()
        if selected_path:
            self.assertEqual(item.folder.parent_id, self.folder.pk)
            self.assertEqual(item.folder.name, selected_path.split("/")[0])
        else:
            self.assertEqual(item.folder_id, self.folder.pk)
        self.assertEqual(item.current_version.sha256, hashlib.sha256(b"abcxyz").hexdigest())

    def test_completed_legacy_upload_requires_review_before_resubmission(self):
        self.scenario(
            r"""
const ctx = await browser.newContext({baseURL:payload.baseUrl, storageState:helpers.storageState});
try {
  const p = await ctx.newPage();
  p.setDefaultTimeout(6000);
  let initialized = false;
  await p.route('**/upload/chunked/init/', async route => {
    initialized = true;
    await route.fulfill({status:400,json:{ok:false,error:'Unexpected second transfer'}});
  });
  await p.route('**/upload/chunked/old/status/', route => route.fulfill({json:{
    status:'completed',upload_id:'old', filename:'data.bin', total_size:4, expected_sha256:'',
    folder_id:payload.folder, group_id:payload.group, material_id:18,
  }}));
  await p.goto('/upload/?folder='+payload.folder);
  await p.evaluate(() => {
    const form = document.querySelector('form.upload-layout'), api = window.TeamInfoUploadChunked;
    document.querySelector('#upload-drop-zone').dataset.singleRequestMaxBytes='2';
    const file = new File(['aaaa'],'data.bin',{lastModified:100});
    api.persistChunkSession(form,{file},{upload_id:'old',urls:{status_url:'/upload/chunked/old/status/'}},
      api.getFormDestination(form,document.querySelector('#upload-folder')));
    const dt = new DataTransfer();
    dt.items.add(file);
    const input = document.querySelector('#id_files');
    input.files = dt.files;
    input.dispatchEvent(new Event('change',{bubbles:true}));
  });
  await p.locator('.file-row-status').filter({hasText:'断点会话'}).waitFor();
  await p.locator('#upload-submit-btn').click();
  const alert = p.locator('[data-upload-alert]');
  await alert.waitFor();
  if (initialized || !(await alert.innerText()).includes('我的上传')) {
    throw Error('Legacy completed file was resubmitted without review');
  }
} finally { await ctx.close(); }
return {ok:true};
"""
        )
