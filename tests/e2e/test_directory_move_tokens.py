"""Exercise the real directory move dialog and drag-and-drop from a filtered list."""

import unittest

from tests.e2e.harness import DEFAULT_E2E_PASSWORD, LiveE2EServer, SeedFactory, ensure_e2e_django
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


class DirectoryMovePlaywrightTests(unittest.TestCase):
    def test_move_from_filtered_list_then_review_stale_selection(self):
        server = LiveE2EServer(isolated=True).start()
        self.addCleanup(server.stop)
        owner = SeedFactory.create_user("directory-owner", is_staff=True, must_change_password=False)
        group = SeedFactory.create_group("资料归档", members=[owner], created_by=owner)
        source = SeedFactory.create_folder(group, "待审核", created_by=owner)
        target = SeedFactory.create_folder(group, "已归档", created_by=owner)
        files = [
            SeedFactory.create_material_with_version(
                title=f"示例文档{index}",
                groups=[group],
                uploaded_by=owner,
                folder=source,
                file_name=f"sample{index}.txt",
                file_bytes=f"Sample file {index}".encode(),
            )[0]
            for index in range(3)
        ]
        run_playwright_script(
            self,
            r"""
const ctx = await browser.newContext({ storageState: helpers.storageState, viewport: { width: 1440, height: 900 } });
try {
  const staleTab = await ctx.newPage();
  const page = await ctx.newPage();
  const errors = [];
  for (const tab of [staleTab, page]) {
    tab.on("pageerror", error => errors.push(error.message));
    tab.on("console", msg => {
      if (msg.type() === "error" && !msg.text().includes("409")) errors.push(msg.text());
    });
  }
  const [first, second, third] = payload.ids;
  const root = payload.baseUrl + "/projects/" + payload.group + "/files/";
  const doc = id => 'li[data-material-id="' + id + '"]';
  const field = id => 'input[name="expected_updated_at_' + id + '"]';
  const tree = id => '[data-drop-target-folder="' + id + '"]';
  await helpers.gotoReady(staleTab, root + payload.source + "/");
  for (const id of [first, second]) await staleTab.locator(doc(id) + ' input[name="materials"]').check();
  await staleTab.locator("[data-open-move-materials-dialog]").click();
  const dialog = staleTab.locator("#move-materials-dialog[open]");
  for (const id of [first, second]) {
    const original = await staleTab.locator(doc(id) + " " + field(id)).inputValue();
    const selected = dialog.locator(field(id));
    if (!original || await selected.count() !== 1 || await selected.inputValue() !== original) {
      throw new Error("Missing selected version in move dialog");
    }
  }
  if (await dialog.locator(field(third)).count()) throw new Error("Unexpected unselected version in move dialog");
  const search = root + "?q=sample&scope=subtree";
  await helpers.gotoReady(page, search);
  const token = await page.locator(doc(first) + " " + field(first)).inputValue();
  await page.locator(doc(first)).dragTo(page.locator(tree(payload.target)));
  await page.locator(doc(first) + ' .row-meta-path[href$="/' + payload.target + '/"]').waitFor({ timeout: 7000 });
  if (page.url() !== search || !(await page.title()).includes("项目目录")) throw new Error("Lost directory search");
  const updated = await page.locator(doc(first) + " " + field(first)).inputValue();
  if (!updated || updated === token || updated !== await page.locator(doc(first)).getAttribute("data-updated-token")) {
    throw new Error("The moved row kept a stale version");
  }
  await dialog.locator(".ui-select-wrap:has(#modal-move-materials-target) button.ui-select-trigger").click();
  await dialog.locator('.ui-select-option[data-value="' + payload.target + '"]').click();
  const [conflict] = await Promise.all([
    staleTab.waitForResponse(response => response.url().endsWith("/materials/move/") && response.request().method() === "POST"),
    dialog.getByRole("button", { name: "确认移动" }).click(),
  ]);
  if (conflict.status() !== 409) throw new Error("The stale batch must not move");
  await staleTab.getByText("本次未移动任何资料", { exact: false }).waitFor();
  const changed = staleTab.locator(".selected-materials li").filter({ has: staleTab.locator(field(first)) });
  if (!(await changed.innerText()).includes("已归档") || await changed.locator(field(first)).inputValue() !== updated) {
    throw new Error("Review form did not show the changed file's new location and version");
  }
  // Resizing during a cross-document view transition aborts Chromium's transition.
  await helpers.waitForPageReady(staleTab);
  await staleTab.waitForFunction(() => !document.activeViewTransition);
  await staleTab.setViewportSize({ width: 390, height: 844 });
  if (await staleTab.evaluate(() => document.documentElement.scrollWidth > innerWidth)) throw new Error("Mobile overflow");
  await helpers.gotoReady(page, root + payload.source + "/");
  if (await page.locator(doc(first)).count() || await page.locator(doc(second)).count() !== 1) {
    throw new Error("Stale batch partially applied");
  }
  await page.locator(doc(third) + ' input[name="materials"]').check();
  await page.locator(doc(second)).dragTo(page.locator(tree(payload.target)));
  await page.locator(doc(second)).waitFor({ state: "detached" });
  const selectPage = page.locator("#directory-materials-form [data-select-page]");
  if (!await selectPage.isChecked() || !(await selectPage.locator("..").innerText()).includes("（1）")) {
    throw new Error("Remaining selection and count were not updated");
  }
  const sourceInfo = page.locator(tree(payload.source) + " .tree-folder-count");
  if (await sourceInfo.textContent() !== "1" || !(await sourceInfo.getAttribute("title")).includes("直接 1")) {
    throw new Error("Incorrect tree count after moving the second item");
  }
  if (errors.length) throw new Error(errors.join("\n"));
  return { ok: true };
} finally {
  await ctx.close();
}
""",
            payload={
                "baseUrl": server.base_url,
                "group": group.pk,
                "source": source.pk,
                "target": target.pk,
                "ids": [item.pk for item in files],
            },
            credentials=(owner.username, DEFAULT_E2E_PASSWORD),
        )
