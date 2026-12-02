"""Opaque-box E2E + Playwright + axe-core tests for Batch 3 PAT scoping, revocation, CLI, and 403 semantics."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

from tests.e2e.a11y_axe import AXE_MIN_JS_PATH, WAIT_FOR_SETTLED_ANIMATIONS_JS
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
)
from tests.e2e.test_system_adaptation_e2e import run_node_playwright

ensure_e2e_django()

from django.test.utils import override_settings  # noqa: E402

from library.models import AuditLog, MaterialCollection, MaterialRelation, PersonalAccessToken  # noqa: E402

CLI_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"


def _api_request(
    base_url: str,
    path: str,
    token: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, dict]:
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw) if raw else {}


class Batch3AgentHardeningE2ETests(unittest.TestCase):
    """End-to-end verification of Batch 3 PAT group-scoping, revocation, CLI, and UI/a11y."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff_a = SeedFactory.create_user(
            "b3_e2e_staff_a",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="甲",
            last_name="管",
            must_change_password=False,
        )
        cls.member_a = SeedFactory.create_user(
            "b3_e2e_member_a",
            password=DEFAULT_E2E_PASSWORD,
            first_name="员",
            last_name="成",
            must_change_password=False,
        )
        cls.member_reset = SeedFactory.create_user(
            "b3_e2e_member_reset",
            password=DEFAULT_E2E_PASSWORD,
            first_name="置",
            last_name="重",
            must_change_password=False,
        )

        cls.group_a = SeedFactory.create_group(
            "B3 E2E 课题组甲",
            members=[cls.staff_a, cls.member_a, cls.member_reset],
            managers=[cls.staff_a],
        )
        cls.group_b = SeedFactory.create_group(
            "B3 E2E 课题组乙",
            members=[cls.member_a],
        )
        cls.group_dead = SeedFactory.create_group(
            "B3 E2E 停用分组",
            members=[cls.staff_a],
        )
        cls.pub_group = SeedFactory.seed_public_group("B3 E2E 公共资料")

        cls.col_a = MaterialCollection.objects.create(name="B3_Col_A", created_by=cls.staff_a)
        cls.col_a.groups.add(cls.group_a)
        cls.col_b = MaterialCollection.objects.create(name="B3_Col_B", created_by=cls.member_a)
        cls.col_b.groups.add(cls.group_b)

        cls.folder_a = SeedFactory.create_folder(cls.group_a, "B3_Folder_A", created_by=cls.staff_a)
        cls.folder_b = SeedFactory.create_folder(cls.group_b, "B3_Folder_B", created_by=cls.member_a)

        cls.mat_a, _ = SeedFactory.create_material_with_version(
            title="B3 E2E Alpha Only",
            uploaded_by=cls.staff_a,
            groups=[cls.group_a],
            folder=cls.folder_a,
            file_name="alpha.pdf",
            file_bytes=make_pdf_bytes("B3 E2E Alpha PDF"),
        )
        cls.mat_a.collections.add(cls.col_a)

        cls.mat_b, _ = SeedFactory.create_material_with_version(
            title="B3 E2E Beta Secret",
            uploaded_by=cls.member_a,
            groups=[cls.group_b],
            folder=cls.folder_b,
            file_name="beta.pdf",
            file_bytes=make_pdf_bytes("B3 E2E Beta PDF"),
        )
        cls.mat_b.collections.add(cls.col_b)

        cls.mat_pub, _ = SeedFactory.create_material_with_version(
            title="B3 E2E Public Doc",
            uploaded_by=cls.staff_a,
            groups=[cls.pub_group],
            file_name="pub.pdf",
            file_bytes=make_pdf_bytes("B3 E2E Public PDF"),
        )

        cls.mat_ab, _ = SeedFactory.create_material_with_version(
            title="B3 E2E Shared AB Doc",
            uploaded_by=cls.member_a,
            groups=[cls.group_a, cls.group_b],
            folder=cls.folder_b,
            file_name="shared_ab.pdf",
            file_bytes=make_pdf_bytes("B3 E2E Shared AB PDF"),
        )
        cls.mat_ab.collections.add(cls.col_a, cls.col_b)
        MaterialRelation.link(
            cls.mat_a,
            cls.mat_b,
            relation_type=MaterialRelation.RelationType.RELATED,
            created_by=cls.staff_a,
        )

        _, cls.dead_scoped_raw = PersonalAccessToken.create_token(
            user=cls.staff_a,
            name="B3 E2E Dead Group Token",
            scopes=["read"],
            allowed_groups=[cls.group_dead],
        )
        cls.group_dead.is_active = False
        cls.group_dead.save(update_fields=["is_active"])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_scoped_staff_pat_api_fail_closed_and_cli_e2e(self) -> None:
        _, scoped_raw = PersonalAccessToken.create_token(
            user=self.staff_a,
            name="B3 E2E Scoped Staff",
            scopes=["read", "write", "delete"],
            allowed_groups=[self.group_a],
        )
        _, ro_raw = PersonalAccessToken.create_token(
            user=self.staff_a,
            name="B3 E2E Scoped ReadOnly",
            scopes=["read"],
            allowed_groups=[self.group_a],
        )
        _, full_raw = PersonalAccessToken.create_token(
            user=self.staff_a,
            name="B3 E2E Unscoped Staff",
            scopes=["read", "write", "delete"],
        )

        status, me_data = _api_request(self.server.base_url, "/api/v1/me/", scoped_raw)
        self.assertEqual(status, 200)
        self.assertTrue(me_data["token"]["is_group_scoped"])
        self.assertEqual(me_data["token"]["allowed_group_ids"], [self.group_a.pk])
        self.assertEqual([g["id"] for g in me_data["accessible_groups"]], [self.group_a.pk])
        self.assertEqual(me_data["accessible_groups"][0]["role"], "staff")
        self.assertTrue(me_data["accessible_groups"][0]["can_create"])
        self.assertTrue(me_data["accessible_groups"][0]["can_manage_folders"])
        self.assertEqual([c["id"] for c in me_data["accessible_collections"]], [self.col_a.pk])

        # Multi-group [A, B] strips B metadata and denies writes with PERMISSION_DENIED
        status, ab_data = _api_request(self.server.base_url, f"/api/v1/materials/{self.mat_ab.pk}/", scoped_raw)
        self.assertEqual(status, 200)
        self.assertEqual([g["id"] for g in ab_data["groups"]], [self.group_a.pk])
        self.assertEqual([c["id"] for c in ab_data["collections"]], [self.col_a.pk])
        self.assertIsNone(ab_data["folder"])
        self.assertFalse(ab_data["folder_accessible"])
        self.assertFalse(ab_data["can_manage"])

        status, err_perm = _api_request(
            self.server.base_url,
            f"/api/v1/materials/{self.mat_ab.pk}/",
            scoped_raw,
            method="PATCH",
            payload={"title": "Cross-group hijack"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(err_perm["error"]["code"], "PERMISSION_DENIED")

        # Missing delete scope stays SCOPE_INSUFFICIENT
        status, err_scope = _api_request(
            self.server.base_url,
            f"/api/v1/materials/{self.mat_a.pk}/",
            ro_raw,
            method="DELETE",
        )
        self.assertEqual(status, 403)
        self.assertEqual(err_scope["error"]["code"], "SCOPE_INSUFFICIENT")

        # Deactivated group PAT fails closed
        status, dead_me = _api_request(self.server.base_url, "/api/v1/me/", self.dead_scoped_raw)
        self.assertEqual(status, 200)
        self.assertTrue(dead_me["token"]["is_group_scoped"])
        self.assertEqual(dead_me["token"]["allowed_group_ids"], [])
        self.assertEqual(dead_me["accessible_groups"], [])
        status, dead_mats = _api_request(self.server.base_url, "/api/v1/materials/", self.dead_scoped_raw)
        self.assertEqual(status, 200)
        self.assertEqual(dead_mats["items"], [])

        # Live CLI execution against server: check-hash, --confirm-public, whoami, PERMISSION_DENIED exit 3
        with tempfile.TemporaryDirectory() as tmpdir:
            sample = Path(tmpdir) / "cli_live_sample.txt"
            sample.write_text("B3 live CLI E2E sample text", encoding="utf-8")
            env_scoped = {
                **os.environ,
                "TEAMINFO_URL": self.server.base_url,
                "TEAMINFO_TOKEN": scoped_raw,
                "TEAMINFO_CONFIG": str(Path(tmpdir) / "nonexistent-cfg.json"),
                "NO_COLOR": "1",
            }
            env_full = {
                **os.environ,
                "TEAMINFO_URL": self.server.base_url,
                "TEAMINFO_TOKEN": full_raw,
                "TEAMINFO_CONFIG": str(Path(tmpdir) / "nonexistent-cfg.json"),
                "NO_COLOR": "1",
            }
            who = subprocess.run(
                [sys.executable, str(CLI_SCRIPT_PATH), "--json", "whoami"],
                env=env_scoped,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(who.returncode, 0, who.stderr)
            who_json = json.loads(who.stdout)
            self.assertTrue(who_json["is_group_scoped"])
            self.assertEqual(who_json["allowed_group_ids"], [self.group_a.pk])

            chk = subprocess.run(
                [sys.executable, str(CLI_SCRIPT_PATH), "--json", "check-hash", str(sample)],
                env=env_scoped,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk.returncode, 0, chk.stderr)
            chk_json = json.loads(chk.stdout)
            self.assertFalse(chk_json["has_duplicates"])
            self.assertFalse(chk_json["results"][0]["duplicate"])

            denied = subprocess.run(
                [
                    sys.executable,
                    str(CLI_SCRIPT_PATH),
                    "update",
                    str(self.mat_ab.pk),
                    "--expected-updated-at",
                    ab_data["updated_at"],
                    "--title",
                    "Denied",
                ],
                env=env_scoped,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(denied.returncode, 3, denied.stderr)
            self.assertIn("PERMISSION_DENIED", denied.stderr)

            blocked_pub = subprocess.run(
                [
                    sys.executable,
                    str(CLI_SCRIPT_PATH),
                    "upload",
                    str(sample),
                    "--group",
                    str(self.pub_group.pk),
                    "--title",
                    "CLI Live Public Upload",
                ],
                env=env_full,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(blocked_pub.returncode, 2, blocked_pub.stderr)
            self.assertIn("--confirm-public", blocked_pub.stderr)

            ok_pub = subprocess.run(
                [
                    sys.executable,
                    str(CLI_SCRIPT_PATH),
                    "--json",
                    "upload",
                    str(sample),
                    "--group",
                    str(self.pub_group.pk),
                    "--title",
                    "CLI Live Public Upload",
                    "--confirm-public",
                ],
                env=env_full,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok_pub.returncode, 0, ok_pub.stderr)

    def test_no_js_pat_scoping_password_revocation_reset_and_a11y_csp(self) -> None:
        _, pat_keep_raw = PersonalAccessToken.create_token(
            user=self.member_a,
            name="B3 E2E Keep On Uncheck",
            scopes=["read"],
        )
        _, pat_reset_raw = PersonalAccessToken.create_token(
            user=self.member_reset,
            name="B3 E2E Revoked On Reset",
            scopes=["read"],
        )

        script = (
            r"""
const fs = require("fs");
const axeSrc = fs.readFileSync(payload.axePath, "utf8");
const waitSettled = """
            + WAIT_FOR_SETTLED_ANIMATIONS_JS
            + r""";
const runChecks = async (page, label) => {
  await page.evaluate(axeSrc);
  await page.evaluate(waitSettled);
  const res = await page.evaluate(async () =>
    window.axe.run(document, {
      iframes: false,
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    })
  );
  const blocking = res.violations.filter((v) => ["critical", "serious"].includes(v.impact));
  if (blocking.length) {
    throw new Error(
      `Axe blocking violations on ${label}: ${JSON.stringify(
        blocking.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.slice(0, 2).map((n) => n.html) }))
      )}`
    );
  }
  const inlineViolations = await page.evaluate(() => {
    const styled = document.querySelectorAll("[style]").length;
    let onHandlers = 0;
    for (const el of document.querySelectorAll("*")) {
      for (const attr of el.attributes) {
        if (attr.name.toLowerCase().startsWith("on")) onHandlers += 1;
      }
    }
    return { styled, onHandlers };
  });
  if (inlineViolations.styled > 0 || inlineViolations.onHandlers > 0) {
    throw new Error(`Strict CSP inline violation on ${label}: ${JSON.stringify(inlineViolations)}`);
  }
  const overflow = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  if (overflow.scrollWidth > overflow.innerWidth + 1) {
    throw new Error(`Horizontal overflow on ${label}: ${JSON.stringify(overflow)}`);
  }
};

const errors = [];

// 1) No-JS Staff flow: scoped PAT create on /account/agent-skill/, dead-group pill, and /manage/users/ badges
const noJsStaffCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, javaScriptEnabled: false });
const staffPage = await noJsStaffCtx.newPage();
staffPage.setDefaultTimeout(15000);
await staffPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await staffPage.fill("#id_username", payload.staffUsername);
await staffPage.fill("#id_password", payload.password);
await Promise.all([staffPage.waitForNavigation({ waitUntil: "load" }), staffPage.click('button[type="submit"]')]);

await staffPage.goto(`${payload.baseUrl}/account/agent-skill/`, { waitUntil: "load" });
const cliCmdText = await staffPage.locator("#cmd-cli-login").innerText();
if (!cliCmdText.includes("~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py")) {
  throw new Error(`Unexpected CLI path in agent_skill.html: ${cliCmdText}`);
}
await staffPage.fill('form[action="/account/agent-skill/"]:has(#id_name) #id_name', "B3 NoJS Scoped PAT");
await staffPage.check(`form[action="/account/agent-skill/"]:has(#id_name) input[name="allowed_groups"][value="${payload.groupAId}"]`);
await Promise.all([
  staffPage.waitForNavigation({ waitUntil: "load" }),
  staffPage.click('form[action="/account/agent-skill/"]:has(#id_name) button[type="submit"]'),
]);
const bannerText = await staffPage.locator(".pat-created-banner").innerText();
if (!bannerText.includes(payload.groupAName)) {
  throw new Error(`PAT created banner missing scoped group name: ${bannerText}`);
}
const createdTokenRaw = (await staffPage.locator("#skill-created-pat-token").inputValue()).trim();
const invalidPillCount = await staffPage.locator(".processing-pill.failed").count();
if (invalidPillCount < 1) {
  throw new Error("Expected invalid-group warning pill on /account/agent-skill/ for deactivated scoped group token");
}

await staffPage.goto(`${payload.baseUrl}/manage/users/`, { waitUntil: "load" });
const manageBody = await staffPage.locator("#manage-users-table").innerText();
if (!manageBody.includes(payload.groupAName)) {
  throw new Error("Expected scoped group badge on /manage/users/");
}

// Admin resets member_reset password in No-JS mode -> revokes PAT
await staffPage.goto(`${payload.baseUrl}/manage/users/${payload.memberResetId}/reset-password/`, { waitUntil: "load" });
const resetPageText = await staffPage.locator("main").innerText();
if (!resetPageText.includes("Agent 访问令牌")) {
  throw new Error("Reset password confirmation page missing PAT revocation copy");
}
await Promise.all([staffPage.waitForNavigation({ waitUntil: "load" }), staffPage.click('main form button[type="submit"]')]);
const credText = await staffPage.inputValue("#reset-credentials");
const credMatch = credText.match(/初始密码：([^\n\r]+)/);
if (!credMatch) {
  throw new Error(`Could not extract temp password from #reset-credentials: ${credText}`);
}
const tempPass = credMatch[1].trim();
await noJsStaffCtx.close();

// 2) No-JS Member flow: uncheck revoke_existing_tokens preserves PAT, checked revokes PAT
const noJsMemberCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, javaScriptEnabled: false });
const memberPage = await noJsMemberCtx.newPage();
memberPage.setDefaultTimeout(15000);
await memberPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await memberPage.fill("#id_username", payload.memberUsername);
await memberPage.fill("#id_password", payload.password);
await Promise.all([memberPage.waitForNavigation({ waitUntil: "load" }), memberPage.click('button[type="submit"]')]);

await memberPage.goto(`${payload.baseUrl}/account/`, { waitUntil: "load" });
const presentVal = await memberPage.locator('input[name="revoke_existing_tokens_present"]').getAttribute("value");
if (presentVal !== "1") {
  throw new Error(`Expected hidden revoke_existing_tokens_present=1, got ${presentVal}`);
}
const checkedByDefault = await memberPage.isChecked("#id_revoke_existing_tokens");
if (!checkedByDefault) {
  throw new Error("Expected #id_revoke_existing_tokens checked by default");
}
await memberPage.uncheck("#id_revoke_existing_tokens");
await memberPage.fill("#id_old_password", payload.password);
await memberPage.fill("#id_new_password1", "Batch3NewPass!123");
await memberPage.fill("#id_new_password2", "Batch3NewPass!123");
await Promise.all([
  memberPage.waitForNavigation({ waitUntil: "load" }),
  memberPage.click('form:has(#id_new_password1) button[type="submit"]'),
]);
await noJsMemberCtx.close();

// 3) No-JS Forced /password/change/ flow for member_reset
const resetCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, javaScriptEnabled: false });
const resetPage = await resetCtx.newPage();
resetPage.setDefaultTimeout(15000);
await resetPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await resetPage.fill("#id_username", payload.memberResetUsername);
await resetPage.fill("#id_password", tempPass);
await Promise.all([resetPage.waitForNavigation({ waitUntil: "load" }), resetPage.click('button[type="submit"]')]);
if (!resetPage.url().includes("/password/change/")) {
  throw new Error(`Expected redirect to /password/change/, got ${resetPage.url()}`);
}
const forcedPresent = await resetPage.locator('input[name="revoke_existing_tokens_present"]').count();
const forcedCheckbox = await resetPage.locator("label.checkbox-field #id_revoke_existing_tokens").count();
if (forcedPresent !== 1 || forcedCheckbox !== 1) {
  throw new Error("Forced /password/change/ missing revoke_existing_tokens checkbox or hidden marker");
}
const forcedOverflow = await resetPage.evaluate(() => ({
  scrollWidth: document.documentElement.scrollWidth,
  innerWidth: window.innerWidth,
  styled: document.querySelectorAll("[style]").length,
}));
if (forcedOverflow.styled > 0 || forcedOverflow.scrollWidth > forcedOverflow.innerWidth + 1) {
  throw new Error(`Forced /password/change/ No-JS layout/CSP issue: ${JSON.stringify(forcedOverflow)}`);
}
await resetCtx.close();

// 3b) JS axe-core + Strict CSP + mobile overflow on forced /password/change/
const resetJsCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, colorScheme: "dark" });
const resetJsPage = await resetJsCtx.newPage();
resetJsPage.setDefaultTimeout(15000);
await resetJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
await resetJsPage.fill("#id_username", payload.memberResetUsername);
await resetJsPage.fill("#id_password", tempPass);
await Promise.all([resetJsPage.waitForNavigation({ waitUntil: "load" }), resetJsPage.click('button[type="submit"]')]);
await runChecks(resetJsPage, "password-change-mobile390-dark");
await resetJsCtx.close();

// 4) JS + Light & Dark + Mobile 390x844 & 320x640 axe-core + Strict CSP + 0px overflow
const viewConfigs = [
  { name: "desktop-light", viewport: { width: 1280, height: 800 }, colorScheme: "light" },
  { name: "mobile390-dark", viewport: { width: 390, height: 844 }, colorScheme: "dark" },
  { name: "mobile320-light", viewport: { width: 320, height: 640 }, colorScheme: "light" },
];
for (const cfg of viewConfigs) {
  const ctx = await browser.newContext({ viewport: cfg.viewport, colorScheme: cfg.colorScheme });
  const page = await ctx.newPage();
  page.setDefaultTimeout(15000);
  page.on("pageerror", (err) => errors.push(`${cfg.name}:pageerror:${err.message}`));
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(`${cfg.name}:console:${msg.text()}`);
  });
  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "load" });
  await page.fill("#id_username", payload.staffUsername);
  await page.fill("#id_password", payload.password);
  await Promise.all([page.waitForNavigation({ waitUntil: "load" }), page.click('button[type="submit"]')]);
  for (const [slug, path] of [
    ["account", "/account/"],
    ["agent-skill", "/account/agent-skill/"],
    ["manage-users", "/manage/users/"],
    ["reset-password", `/manage/users/${payload.memberResetId}/reset-password/`],
  ]) {
    await page.goto(`${payload.baseUrl}${path}`, { waitUntil: "load" });
    await runChecks(page, `${slug}-${cfg.name}`);
  }
  await ctx.close();
}

if (errors.length) {
  throw new Error(`Console/page errors: ${errors.join(" | ")}`);
}
return { ok: true, createdTokenRaw };
"""
        )

        with override_settings(ALLOWED_HOSTS=["*"]):
            res = run_node_playwright(
                self,
                script,
                {
                    "baseUrl": self.server.base_url,
                    "staffUsername": self.staff_a.username,
                    "memberUsername": self.member_a.username,
                    "memberResetUsername": self.member_reset.username,
                    "memberResetId": self.member_reset.pk,
                    "password": DEFAULT_E2E_PASSWORD,
                    "groupAId": self.group_a.pk,
                    "groupAName": self.group_a.name,
                    "axePath": str(AXE_MIN_JS_PATH),
                },
                timeout=300,
            )
        self.assertTrue(res.get("ok"))

        # Verify UI-created PAT enforces group_a scoping via API
        ui_token = res["createdTokenRaw"]
        st, me = _api_request(self.server.base_url, "/api/v1/me/", ui_token)
        self.assertEqual(st, 200)
        self.assertEqual(me["token"]["allowed_group_ids"], [self.group_a.pk])
        self.assertEqual([g["id"] for g in me["accessible_groups"]], [self.group_a.pk])

        # Verify unchecked password change preserved pat_keep_raw
        st_keep, _ = _api_request(self.server.base_url, "/api/v1/me/", pat_keep_raw)
        self.assertEqual(st_keep, 200)

        # Verify admin reset revoked pat_reset_raw and recorded audit logs
        st_reset, err_reset = _api_request(self.server.base_url, "/api/v1/me/", pat_reset_raw)
        self.assertEqual(st_reset, 401)
        self.assertEqual(err_reset["error"]["code"], "AUTH_INVALID")
        self.assertTrue(
            PersonalAccessToken.objects.filter(
                user=self.member_reset,
                name="B3 E2E Revoked On Reset",
                revoked_at__isnull=False,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action="token.force_revoke",
                object_id=self.member_reset.pk,
            ).exists()
        )


if __name__ == "__main__":
    unittest.main()
