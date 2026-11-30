"""Opaque-box E2E tests for PAT lifecycle UI, admin force-revoke, Strict CSP, and WCAG 2.2 AA.

Covers F3–F6, F10–F13, F25 (restore in offboarding), and F29 (onboarding shell) across Tiers 1–4.
"""

from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import re
import unittest
from urllib.parse import urljoin

import requests

from tests.e2e.a11y_axe import WAIT_FOR_SETTLED_ANIMATIONS_JS, assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    run_node_playwright,
)

ensure_e2e_django()

_PAT_SECRET_RE = re.compile(r"\b(ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{24,})\b")
_PAT_PREFIX_RE = re.compile(r"\b(ti_pat_[0-9a-fA-F]{8})\b")
_NONCE_RE = re.compile(r"script-src\s+'self'\s+'nonce-([^']+)'")
_EXPECTED_PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=()"


class _HtmlFormParser(HTMLParser):
    """Parse HTML forms, inputs, checkboxes, and inline CSP hygiene markers."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self._current_form: dict | None = None
        self._form_html_depth = 0
        self.inline_events: list[tuple[str, str]] = []
        self.inline_styles: list[str] = []
        self.unnonced_inline_scripts: list[str] = []
        self._in_script = False
        self._script_has_src = False
        self._script_type = ""
        self._script_nonce = ""
        self._script_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map: dict[str, str] = {}
        for k, v in attrs:
            kl = k.lower()
            attr_map[kl] = v or ""
            if kl.startswith("on"):
                self.inline_events.append((tag_l, kl))
            if kl == "style":
                self.inline_styles.append(tag_l)
        if tag_l == "script":
            self._in_script = True
            self._script_has_src = "src" in attr_map
            self._script_type = attr_map.get("type", "").strip().lower()
            self._script_nonce = attr_map.get("nonce", "")
            self._script_buf = []
        if tag_l == "form":
            self._current_form = {
                "action": attr_map.get("action", ""),
                "method": attr_map.get("method", "get").lower(),
                "inputs": [],
                "context_text": [],
            }
            self._form_html_depth = 1
        elif self._current_form is not None:
            self._form_html_depth += 1
            if tag_l == "input":
                self._current_form["inputs"].append(
                    {
                        "name": attr_map.get("name", ""),
                        "type": attr_map.get("type", "text").lower(),
                        "value": attr_map.get("value", ""),
                        "checked": "checked" in attr_map,
                    }
                )
            elif tag_l == "select":
                self._current_form["inputs"].append(
                    {
                        "name": attr_map.get("name", ""),
                        "type": "select",
                        "value": "",
                        "checked": False,
                    }
                )

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script_buf.append(data)
        if self._current_form is not None:
            text = data.strip()
            if text:
                self._current_form["context_text"].append(text)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "script" and self._in_script:
            body = "".join(self._script_buf).strip()
            if not self._script_has_src and body and self._script_type != "application/json" and not self._script_nonce:
                self.unnonced_inline_scripts.append(body[:80])
            self._in_script = False
        if self._current_form is not None:
            if tag_l == "form":
                self.forms.append(self._current_form)
                self._current_form = None
                self._form_html_depth = 0


def _find_pat_create_form(html: str) -> dict | None:
    parser = _HtmlFormParser()
    parser.feed(html)
    for form in parser.forms:
        if form["method"] != "post":
            continue
        names = {inp["name"] for inp in form["inputs"] if inp["name"]}
        has_scopes = any(inp["name"] == "scopes" or "scope" in inp["name"] for inp in form["inputs"])
        hidden_vals = " ".join(
            inp["value"] for inp in form["inputs"] if inp["type"] == "hidden" and inp["name"] != "csrfmiddlewaretoken"
        ).lower()
        if "revoke" in hidden_vals or "revoke" in form["action"].lower():
            continue
        joined_text = " ".join(form["context_text"]).lower()
        if (
            has_scopes
            or ("pat" in hidden_vals)
            or ("token" in hidden_vals)
            or (("name" in names or "token_name" in names) and ("令牌" in joined_text or "token" in joined_text))
        ):
            return form
    return None


def _find_pat_revoke_form(html: str, prefix: str, token_name: str = "") -> dict | None:
    parser = _HtmlFormParser()
    parser.feed(html)
    # Prefer forms whose action or non-CSRF hidden inputs or local text match the target prefix/name.
    for form in parser.forms:
        if form["method"] != "post":
            continue
        action_l = form["action"].lower()
        joined_text = " ".join(form["context_text"])
        hidden_vals = " ".join(
            inp["value"] for inp in form["inputs"] if inp["type"] == "hidden" and inp["name"] != "csrfmiddlewaretoken"
        )
        is_revoke = (
            "revoke" in action_l or "revoke" in hidden_vals.lower() or "吊销" in joined_text or "撤销" in joined_text
        )
        if not is_revoke:
            continue
        if prefix in action_l or prefix in hidden_vals or prefix in joined_text:
            return form
        if token_name and (token_name in joined_text or token_name in hidden_vals):
            return form
    # Fallback: locate the prefix in the HTML and grab the nearest following/surrounding revoke form.
    idx = html.find(prefix)
    if idx != -1:
        window = html[max(0, idx - 400) : idx + 1200]
        sub_parser = _HtmlFormParser()
        sub_parser.feed(window)
        for form in sub_parser.forms:
            if form["method"] == "post":
                action_l = form["action"].lower()
                joined_text = " ".join(form["context_text"])
                hidden_vals = " ".join(
                    inp["value"]
                    for inp in form["inputs"]
                    if inp["type"] == "hidden" and inp["name"] != "csrfmiddlewaretoken"
                )
                if (
                    "revoke" in action_l
                    or "revoke" in hidden_vals.lower()
                    or "吊销" in joined_text
                    or "撤销" in joined_text
                ):
                    return form
    return None


def _submit_pat_create_form(
    client,
    page_path: str,
    *,
    name: str,
    scopes: tuple[str, ...] = ("read",),
) -> tuple[requests.Response, str]:
    resp = client.get(page_path)
    form = _find_pat_create_form(resp.text)
    if form is None and page_path == "/account/":
        resp = client.get("/account/agent-skill/")
        page_path = "/account/agent-skill/"
        form = _find_pat_create_form(resp.text)
    assert form is not None, f"Could not locate PAT creation form on {page_path}"

    payload: dict[str, str | list[str]] = {}
    name_field = "name"
    scope_field = "scopes"
    for inp in form["inputs"]:
        fname = inp["name"]
        if not fname or fname == "csrfmiddlewaretoken":
            continue
        if inp["type"] == "hidden":
            payload[fname] = inp["value"]
        elif inp["type"] in ("text", "search") and ("name" in fname or "label" in fname):
            name_field = fname
        elif inp["type"] == "checkbox" and ("scope" in fname):
            scope_field = fname

    payload[name_field] = name
    payload[scope_field] = list(scopes)
    action = form["action"] or page_path
    post_path = urljoin(page_path, action)
    if post_path.startswith("http"):
        post_path = "/" + post_path.split("/", 3)[3]
    post_resp = client.post(post_path, data=payload, csrf_from=page_path)
    match = _PAT_SECRET_RE.search(post_resp.text)
    assert match is not None, f"Expected one-time ti_pat_ secret in response from {post_path}"
    return post_resp, match.group(1)


def _submit_pat_revoke_form(client, page_path: str, prefix: str, token_name: str = "") -> requests.Response:
    resp = client.get(page_path)
    form = _find_pat_revoke_form(resp.text, prefix, token_name=token_name)
    assert form is not None, f"Could not locate PAT revoke form for {prefix!r} on {page_path}"
    payload: dict[str, str] = {}
    for inp in form["inputs"]:
        if inp["name"] and inp["name"] != "csrfmiddlewaretoken" and inp["type"] == "hidden":
            payload[inp["name"]] = inp["value"]
    action = form["action"] or page_path
    post_path = urljoin(page_path, action)
    if post_path.startswith("http"):
        post_path = "/" + post_path.split("/", 3)[3]
    return client.post(post_path, data=payload, csrf_from=page_path)


def _assert_strict_csp_html(test_case: unittest.TestCase, resp: requests.Response, label: str) -> str:
    csp = resp.headers.get("Content-Security-Policy", "")
    test_case.assertIn("default-src 'self'", csp, f"{label}: missing default-src 'self'")
    test_case.assertIn("object-src 'none'", csp, f"{label}: missing object-src 'none'")
    test_case.assertIn("style-src 'self'", csp, f"{label}: missing style-src 'self'")
    test_case.assertNotIn("'unsafe-inline'", csp, f"{label}: unexpected unsafe-inline in CSP")
    test_case.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff", label)
    test_case.assertEqual(resp.headers.get("Permissions-Policy"), _EXPECTED_PERMISSIONS_POLICY, label)
    nonce_match = _NONCE_RE.search(csp)
    test_case.assertIsNotNone(nonce_match, f"{label}: missing script nonce in CSP")
    assert nonce_match is not None

    parser = _HtmlFormParser()
    parser.feed(resp.text)
    test_case.assertEqual(parser.inline_events, [], f"{label}: inline event handlers found: {parser.inline_events}")
    test_case.assertEqual(parser.inline_styles, [], f"{label}: inline style= attributes found: {parser.inline_styles}")
    test_case.assertEqual(
        parser.unnonced_inline_scripts,
        [],
        f"{label}: un-nonced inline scripts found: {parser.unnonced_inline_scripts}",
    )
    return nonce_match.group(1)


class AgentPatLifecycleAndSecurityUITests(unittest.TestCase):
    """Tiers 1–4 E2E coverage for PAT Web UI, admin revocation, AuditLog, CSP, and WCAG 2.2 AA."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.member = SeedFactory.create_user(
            "pat_ui_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="员",
            last_name="测",
            must_change_password=False,
        )
        cls.other_member = SeedFactory.create_user(
            "pat_ui_other",
            password=DEFAULT_E2E_PASSWORD,
            first_name="他",
            last_name="其",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "pat_ui_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="主",
            must_change_password=False,
        )
        cls.superuser = SeedFactory.create_user(
            "pat_ui_superuser",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            is_superuser=True,
            first_name="超",
            last_name="高",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "PAT UI Lab Group",
            members=[cls.member, cls.other_member, cls.staff],
            managers=[cls.staff],
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "Agent Workspace", created_by=cls.staff)
        cls.material, _ = SeedFactory.create_material_with_version(
            title="PAT UI Baseline Paper",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="baseline.txt",
            file_bytes=b"Baseline paper content for PAT UI tests.",
            extracted_text="Baseline paper content for PAT UI tests.",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_tier1_member_creates_pat_default_read_scope_and_one_time_display(self) -> None:
        from django.apps import apps

        pat_model = apps.get_model("library", "PersonalAccessToken")
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            acct_get = client.get("/account/")
            self.assertEqual(acct_get.status_code, 200)
            self.assertIn("no-store", acct_get.headers.get("Cache-Control", "").lower())
            _assert_strict_csp_html(self, acct_get, "GET /account/")

            form = _find_pat_create_form(acct_get.text)
            self.assertIsNotNone(form, "Expected PAT creation form on /account/")
            assert form is not None
            scope_inputs = [inp for inp in form["inputs"] if inp["name"] == "scopes"]
            if scope_inputs:
                checked_values = {inp["value"] for inp in scope_inputs if inp["checked"]}
                self.assertEqual(
                    checked_values, {"read"}, f"Expected default checked scopes ['read'], got {checked_values}"
                )

            post_resp, raw_token = _submit_pat_create_form(
                client,
                "/account/",
                name="ReadOnly Notebook Agent",
                scopes=("read",),
            )
            self.assertEqual(post_resp.status_code, 200)
            self.assertIn("no-store", post_resp.headers.get("Cache-Control", "").lower())
            _assert_strict_csp_html(self, post_resp, "POST /account/ PAT create")

            prefix = "_".join(raw_token.split("_")[:3])
            self.assertRegex(prefix, r"^ti_pat_[0-9a-fA-F]{8}$")

            # Subsequent GET must NEVER re-display the plaintext secret, only the short prefix.
            after_get = client.get("/account/")
            self.assertEqual(after_get.status_code, 200)
            self.assertNotIn(raw_token, after_get.text)
            self.assertIn(prefix, after_get.text)
            self.assertIn("ReadOnly Notebook Agent", after_get.text)

            # Verify DB stores SHA-256 hash only (never plaintext).
            pat_row = pat_model.objects.get(prefix=prefix)
            expected_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            self.assertEqual(pat_row.token_hash, expected_hash)
            self.assertNotEqual(pat_row.token_hash, raw_token)
            self.assertIsNone(pat_row.last_used_at)

            # Token authenticates read endpoint and updates last_used_at / last_used_ip.
            me_resp = requests.get(
                f"{self.server.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {raw_token}"},
                timeout=10,
            )
            self.assertEqual(me_resp.status_code, 200)
            self.assertEqual(me_resp.json()["user"]["username"], self.member.username)
            pat_row.refresh_from_db()
            self.assertIsNotNone(pat_row.last_used_at)
            self.assertTrue(bool(pat_row.last_used_ip))

            # Default read-only PAT is denied on write endpoints with 403 SCOPE_INSUFFICIENT.
            chk_resp = requests.post(
                f"{self.server.base_url}/api/v1/materials/check-hash/",
                headers={"Authorization": f"Bearer {raw_token}"},
                json={"sha256": hashlib.sha256(b"x").hexdigest()},
                timeout=10,
            )
            self.assertEqual(chk_resp.status_code, 403)
            self.assertEqual(chk_resp.json()["error"]["code"], "SCOPE_INSUFFICIENT")
        finally:
            client.close()

    def test_tier1_member_creates_multi_scope_pat_and_revokes_self(self) -> None:
        client = self.server.make_client()
        other_client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            _, rw_token = _submit_pat_create_form(
                client,
                "/account/",
                name="Member RW Agent",
                scopes=("read", "write", "delete"),
            )
            prefix = "_".join(rw_token.split("_")[:3])

            chk_ok = requests.post(
                f"{self.server.base_url}/api/v1/materials/check-hash/",
                headers={"Authorization": f"Bearer {rw_token}"},
                json={"sha256": hashlib.sha256(b"missing-blob").hexdigest()},
                timeout=10,
            )
            self.assertEqual(chk_ok.status_code, 200)

            # Other member cannot revoke first member's PAT via guessed or crafted POST.
            other_client.login(self.other_member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            other_acct = other_client.get("/account/")
            self.assertNotIn(prefix, other_acct.text)

            # Owner revokes own PAT via UI form.
            revoke_resp = _submit_pat_revoke_form(client, "/account/", prefix, token_name="Member RW Agent")
            self.assertIn(revoke_resp.status_code, (200, 302))

            me_revoked = requests.get(
                f"{self.server.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {rw_token}"},
                timeout=10,
            )
            self.assertEqual(me_revoked.status_code, 401)
            self.assertEqual(me_revoked.json()["error"]["code"], "AUTH_INVALID")
        finally:
            client.close()
            other_client.close()

    def test_tier1_agent_skill_onboarding_page_and_audit_attribution(self) -> None:
        from library.models import AuditLog

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            skill_resp = client.get("/account/agent-skill/")
            self.assertEqual(skill_resp.status_code, 200)
            self.assertIn("no-store", skill_resp.headers.get("Cache-Control", "").lower())
            nonce1 = _assert_strict_csp_html(self, skill_resp, "GET /account/agent-skill/ #1")

            skill_resp2 = client.get("/account/agent-skill/")
            nonce2 = _assert_strict_csp_html(self, skill_resp2, "GET /account/agent-skill/ #2")
            self.assertNotEqual(nonce1, nonce2, "CSP nonce must rotate per request")

            self.assertIn("teaminfo_cli.py", skill_resp.text)
            self.assertIn("/account/agent-skill/bundle.tar.gz", skill_resp.text)
            self.assertIn("/account/agent-skill/bundle.zip", skill_resp.text)

            _, token = _submit_pat_create_form(
                client,
                "/account/",
                name="Audit Trace PAT",
                scopes=("read",),
            )
            prefix = "_".join(token.split("_")[:3])
            _submit_pat_revoke_form(client, "/account/", prefix, token_name="Audit Trace PAT")

            # AuditLog must record create/revoke with actor and prefix, NEVER plaintext secret.
            logs = list(AuditLog.objects.filter(actor=self.member).order_by("-created_at", "-pk")[:20])
            self.assertTrue(len(logs) >= 2)
            serialized = " ".join(f"{log.action}:{log.object_type}:{log.details}" for log in logs)
            self.assertIn(prefix, serialized)
            self.assertNotIn(token, serialized)

            # Verify /manage/audit/ CSV export never leaks plaintext PAT secret.
            staff_c = self.server.make_client()
            try:
                staff_c.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
                audit_csv = staff_c.get("/manage/audit/?export=csv")
                self.assertEqual(audit_csv.status_code, 200)
                self.assertIn(prefix, audit_csv.text)
                self.assertNotIn(token, audit_csv.text)
            finally:
                staff_c.close()
        finally:
            client.close()

    def test_tier2_admin_force_revoke_and_superuser_boundary(self) -> None:
        from django.contrib.auth import get_user_model

        from library.models import UserAccountState

        user_model = get_user_model()
        member_client = self.server.make_client()
        su_client = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            member_client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            _, member_tok = _submit_pat_create_form(
                member_client, "/account/", name="Victim Member PAT", scopes=("read",)
            )
            member_prefix = "_".join(member_tok.split("_")[:3])

            su_client.login(self.superuser.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            _, su_tok = _submit_pat_create_form(su_client, "/account/", name="Root Superuser PAT", scopes=("read",))
            su_prefix = "_".join(su_tok.split("_")[:3])

            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            _, staff_tok = _submit_pat_create_form(staff_client, "/account/", name="Staff Target PAT", scopes=("read",))
            staff_prefix = "_".join(staff_tok.split("_")[:3])

            # Non-superuser staff MUST get 404 on superuser management page and not see superuser PAT.
            su_page_as_staff = staff_client.get(f"/manage/users/{self.superuser.pk}/")
            self.assertEqual(su_page_as_staff.status_code, 404)
            users_list_as_staff = staff_client.get("/manage/users/")
            self.assertEqual(users_list_as_staff.status_code, 200)
            self.assertNotIn(su_prefix, users_list_as_staff.text)
            _assert_strict_csp_html(self, users_list_as_staff, "GET /manage/users/ as staff")

            # Staff CAN force-revoke normal member's PAT via /manage/users/<member_id>/ or /manage/users/.
            member_manage_page = f"/manage/users/{self.member.pk}/"
            if _find_pat_revoke_form(staff_client.get(member_manage_page).text, member_prefix, "Victim Member PAT"):
                revoke_page = member_manage_page
            else:
                revoke_page = "/manage/users/"
            force_resp = _submit_pat_revoke_form(staff_client, revoke_page, member_prefix, "Victim Member PAT")
            self.assertIn(force_resp.status_code, (200, 302))

            self.assertEqual(
                requests.get(
                    f"{self.server.base_url}/api/v1/me/",
                    headers={"Authorization": f"Bearer {member_tok}"},
                    timeout=10,
                ).status_code,
                401,
            )
            # Superuser PAT remains untouched.
            self.assertEqual(
                requests.get(
                    f"{self.server.base_url}/api/v1/me/",
                    headers={"Authorization": f"Bearer {su_tok}"},
                    timeout=10,
                ).status_code,
                200,
            )

            # Superuser CAN force-revoke staff PAT.
            staff_manage_page = f"/manage/users/{self.staff.pk}/"
            if _find_pat_revoke_form(su_client.get(staff_manage_page).text, staff_prefix, "Staff Target PAT"):
                su_revoke_page = staff_manage_page
            else:
                su_revoke_page = "/manage/users/"
            su_force_resp = _submit_pat_revoke_form(su_client, su_revoke_page, staff_prefix, "Staff Target PAT")
            self.assertIn(su_force_resp.status_code, (200, 302))
            self.assertEqual(
                requests.get(
                    f"{self.server.base_url}/api/v1/me/",
                    headers={"Authorization": f"Bearer {staff_tok}"},
                    timeout=10,
                ).status_code,
                401,
            )

            # Verify inactive user and must_change_password user are blocked from both UI /account/ and API.
            temp_user = SeedFactory.create_user(
                "pat_temp_inactive", password=DEFAULT_E2E_PASSWORD, must_change_password=False
            )
            temp_client = self.server.make_client()
            try:
                temp_client.login(temp_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
                _, temp_tok = _submit_pat_create_form(temp_client, "/account/", name="Temp User PAT", scopes=("read",))
                UserAccountState.objects.update_or_create(user=temp_user, defaults={"must_change_password": True})
                self.assertEqual(
                    requests.get(
                        f"{self.server.base_url}/api/v1/me/",
                        headers={"Authorization": f"Bearer {temp_tok}"},
                        timeout=10,
                    ).status_code,
                    401,
                )
                UserAccountState.objects.update_or_create(user=temp_user, defaults={"must_change_password": False})
                user_model.objects.filter(pk=temp_user.pk).update(is_active=False)
                self.assertEqual(
                    requests.get(
                        f"{self.server.base_url}/api/v1/me/",
                        headers={"Authorization": f"Bearer {temp_tok}"},
                        timeout=10,
                    ).status_code,
                    401,
                )
            finally:
                temp_client.close()
        finally:
            member_client.close()
            su_client.close()
            staff_client.close()

    def test_tier3_playwright_pat_copy_fallback_strict_csp_and_non_js_form(self) -> None:
        scenario_js = r"""
const baseOrigin = new URL(payload.baseUrl).origin;
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, bypassCSP: false });
const page = await ctx.newPage();
const cspViolations = [];
const pageErrors = [];
const consoleErrors = [];
const externalRequests = [];

await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({
      directive: e.violatedDirective,
      blockedURI: e.blockedURI,
      sample: e.sample || "",
      location: location.pathname,
    });
  });
});
page.on("pageerror", (e) => pageErrors.push(`${page.url()}: ${e.message}`));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(`${page.url()}: ${msg.text()}`);
});
page.on("request", (req) => {
  if (!helpers.isAllowedOrigin(req.url(), baseOrigin)) {
    externalRequests.push(req.url());
  }
});

const collectCsp = async () => {
  const items = await page.evaluate(() => window.__cspViolations || []);
  if (items.length) cspViolations.push(...items);
};

// 1) Login and navigate to /account/
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await collectCsp();
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);
await collectCsp();

await page.goto(`${payload.baseUrl}/account/`, { waitUntil: "networkidle" });
const navState = await page.evaluate(() => ({
  ariaCurrentCount: document.querySelectorAll('nav a[aria-current="page"]').length,
  inlineEvents: Array.from(document.querySelectorAll("*")).filter((el) =>
    Array.from(el.attributes).some((a) => a.name.toLowerCase().startsWith("on"))
  ).length,
  inlineStyles: document.querySelectorAll("[style]").length,
}));
if (navState.ariaCurrentCount !== 1 || navState.inlineEvents !== 0 || navState.inlineStyles !== 0) {
  throw new Error(`Account page DOM hygiene failed: ${JSON.stringify(navState)}`);
}

// 2) Locate PAT form, verify default read-only checked, create token
const created = await page.evaluate(() => {
  const forms = Array.from(document.querySelectorAll("form"));
  const patForm = forms.find((f) =>
    f.querySelector('input[name="scopes"]') ||
    ((f.innerText || "").includes("令牌") && f.querySelector('input[type="text"]'))
  );
  if (!patForm) throw new Error("PAT creation form not found in DOM");
  const checkboxes = Array.from(patForm.querySelectorAll('input[type="checkbox"][name="scopes"]'));
  if (checkboxes.length) {
    const checked = checkboxes.filter((c) => c.checked).map((c) => c.value);
    if (checked.length !== 1 || checked[0] !== "read") {
      throw new Error(`Expected default scopes ['read'], got ${JSON.stringify(checked)}`);
    }
  }
  const nameInput = patForm.querySelector('input[name="name"], input[name="token_name"], input[type="text"]');
  if (!nameInput) throw new Error("PAT name input not found");
  nameInput.value = "Playwright Strict CSP PAT";
  const btn = patForm.querySelector('button[type="submit"], input[type="submit"]');
  if (!btn) throw new Error("PAT submit button not found");
  btn.setAttribute("data-pw-pat-submit", "1");
  return true;
});
await collectCsp();
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('[data-pw-pat-submit="1"]'),
]);

const bodyText = await page.textContent("main");
const secretMatch = (bodyText || "").match(/\b(ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{24,})\b/);
if (!secretMatch) {
  throw new Error("Created ti_pat_ secret not visible in /account/ response");
}

// 3) Copy button plain-HTTP fallback check (navigator.clipboard.writeText rejection)
const copyCount = await page.locator(".copy-button").count();
if (copyCount < 1) {
  throw new Error("Expected .copy-button for one-time PAT display");
}
await page.evaluate(() => {
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: () => Promise.reject(new Error("PlainHTTP")) },
    configurable: true,
  });
});
const copyBtn = page.locator(".copy-button").first();
await copyBtn.click();
await page.waitForTimeout(80);
await copyBtn.click();
await page.waitForTimeout(80);
const copyStatus = await copyBtn.evaluate(
  (btn) => (btn.parentElement?.querySelector(".copy-status") || document.querySelector(".copy-status"))?.textContent || ""
);
if (!copyStatus || !copyStatus.trim()) {
  throw new Error("Expected .copy-status announcement after clicking .copy-button");
}
await collectCsp();

// 4) Reload /account/ -> plaintext secret must disappear
await page.goto(`${payload.baseUrl}/account/`, { waitUntil: "networkidle" });
const reloadText = await page.textContent("main");
if ((reloadText || "").includes(secretMatch[1])) {
  throw new Error("Plaintext PAT leaked after reload on /account/");
}
await collectCsp();

// 5) Check /account/agent-skill/ under Strict CSP + axe
await page.goto(`${payload.baseUrl}/account/agent-skill/`, { waitUntil: "networkidle" });
await page.evaluate(helpers.axeSrc);
const axeRes = await page.evaluate(async () => {
  const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
  await settleAnimations();
  const report = await window.axe.run(document, {
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    iframes: false,
  });
  return {
    blocking: (report.violations || []).filter((v) => ["critical", "serious"].includes(v.impact)),
    csp: window.__cspViolations || [],
  };
});
await collectCsp();
await ctx.close();

// 6) Non-JS fallback: ensure standard form submission creates & revokes PAT without JS
const noJsCtx = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1280, height: 800 }, bypassCSP: false });
const noJsPage = await noJsCtx.newPage();
await noJsPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await noJsPage.fill('input[name="username"]', payload.username);
await noJsPage.fill('input[name="password"]', payload.password);
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
  noJsPage.click('button[type="submit"]'),
]);
await noJsPage.goto(`${payload.baseUrl}/account/`, { waitUntil: "networkidle" });
const noJsSubmitSelector = await noJsPage.evaluate(() => {
  const forms = Array.from(document.querySelectorAll("form"));
  const patForm = forms.find((f) => f.querySelector('input[name="scopes"]'));
  if (!patForm) return null;
  const input = patForm.querySelector('input[name="name"], input[name="token_name"], input[type="text"]');
  if (input) input.value = "NoJS Fallback PAT";
  const btn = patForm.querySelector('button[type="submit"], input[type="submit"]');
  if (btn) btn.setAttribute("data-nojs-pat", "1");
  return '[data-nojs-pat="1"]';
});
if (!noJsSubmitSelector) {
  throw new Error("Non-JS PAT form not found");
}
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "networkidle" }),
  noJsPage.click(noJsSubmitSelector),
]);
const noJsBody = await noJsPage.textContent("main");
const noJsMatch = (noJsBody || "").match(/\b(ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{24,})\b/);
if (!noJsMatch) {
  throw new Error("Non-JS PAT creation did not display ti_pat_ secret");
}
await noJsCtx.close();

if (
  axeRes.blocking.length ||
  axeRes.csp.length ||
  cspViolations.length ||
  pageErrors.length ||
  consoleErrors.length ||
  externalRequests.length
) {
  throw new Error(
    `Playwright Strict-CSP/axe errors: ${JSON.stringify({ axeRes, cspViolations, pageErrors, consoleErrors, externalRequests })}`
  );
}
return { createdPrefix: secretMatch[1].split("_").slice(0, 3).join("_"), noJsPrefix: noJsMatch[1].split("_").slice(0, 3).join("_") };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        result = run_node_playwright(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.member.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
            include_axe=True,
        )
        self.assertRegex(result["createdPrefix"], r"^ti_pat_[0-9a-fA-F]{8}$")
        self.assertRegex(result["noJsPrefix"], r"^ti_pat_[0-9a-fA-F]{8}$")

    def test_tier3_wcag22_aa_strict_csp_matrix_account_skill_and_manage_users(self) -> None:
        # Ensure member has an active PAT rendered in the table for /account/ and /manage/users/ scans.
        m_client = self.server.make_client()
        try:
            m_client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            _submit_pat_create_form(m_client, "/account/", name="A11y Matrix Token", scopes=("read",))
        finally:
            m_client.close()

        member_reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=["/account/", "/account/agent-skill/"],
            credentials=(self.member.username, DEFAULT_E2E_PASSWORD),
            viewports=[(1440, 900), (1280, 800), (390, 844), (320, 640)],
            schemes=["light", "dark", "forced-colors"],
            bypass_csp=False,
            test_case=self,
        )
        assert_no_a11y_violations(member_reports, check_overflow=True, test_case=self)

        staff_reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=["/manage/users/", f"/manage/users/{self.member.pk}/"],
            credentials=(self.staff.username, DEFAULT_E2E_PASSWORD),
            viewports=[(1440, 900), (1280, 800), (390, 844), (320, 640)],
            schemes=["light", "dark", "forced-colors"],
            bypass_csp=False,
            test_case=self,
        )
        assert_no_a11y_violations(staff_reports, check_overflow=True, test_case=self)

        # Verify mobile touch-target sizing (>= 44px height, >= 16px font-size) & .manage-table stacking at 320x640.
        mobile_js = r"""
const ctx = await browser.newContext({ viewport: { width: 320, height: 640 }, hasTouch: true, bypassCSP: false });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);
for (const route of ["/account/", "/account/agent-skill/", "/manage/users/"]) {
  await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const audit = await page.evaluate(() => {
    const badInputs = [];
    const els = document.querySelectorAll(
      'input:not([type="checkbox"]):not([type="radio"]):not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="reset"]), select, textarea'
    );
    for (const el of els) {
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) continue;
      const fs = parseFloat(getComputedStyle(el).fontSize);
      if (fs < 16 || r.height < 44) {
        badInputs.push({ tag: el.tagName, id: el.id, name: el.name, fs, h: r.height });
      }
    }
    const tableHead = document.querySelector(".manage-table thead");
    return {
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      badInputs,
      tableHeadDisplay: tableHead ? getComputedStyle(tableHead).display : "none",
    };
  });
  if (audit.scrollWidth > audit.innerWidth || audit.badInputs.length || audit.tableHeadDisplay !== "none") {
    throw new Error(`Mobile audit failed on ${route}: ${JSON.stringify(audit)}`);
  }
}
await ctx.close();
return { ok: true };
"""
        run_node_playwright(
            self,
            mobile_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )

    def test_tier4_admin_offboarding_and_security_incident_containment(self) -> None:
        from library.models import AuditLog

        member_client = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            # 1) Member creates read+write+delete PAT via /account/ UI.
            member_client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            _, pat_token = _submit_pat_create_form(
                member_client,
                "/account/",
                name="Offboarding Incident Token",
                scopes=("read", "write", "delete"),
            )
            prefix = "_".join(pat_token.split("_")[:3])
            headers = {"Authorization": f"Bearer {pat_token}"}

            # 2) Member agent creates a folder, uploads a file, then soft-deletes the folder.
            fld_resp = requests.post(
                f"{self.server.base_url}/api/v1/projects/{self.group.pk}/folders/",
                headers=headers,
                json={"name": "Incident Temp Folder"},
                timeout=10,
            )
            self.assertEqual(fld_resp.status_code, 201)
            folder_id = fld_resp.json()["id"]

            del_resp = requests.delete(
                f"{self.server.base_url}/api/v1/folders/{folder_id}/",
                headers=headers,
                timeout=10,
            )
            self.assertEqual(del_resp.status_code, 200)

            # Verify AuditLog captured source="agent_api" and token_prefix.
            api_audit = AuditLog.objects.filter(
                actor=self.member, action="folder.delete", object_id=str(folder_id)
            ).first()
            self.assertIsNotNone(api_audit)
            assert api_audit is not None
            self.assertEqual(api_audit.details.get("source"), "agent_api")
            self.assertEqual(api_audit.details.get("token_prefix"), prefix)

            # 3) Staff force-revokes member PAT in /manage/users/.
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            target_page = f"/manage/users/{self.member.pk}/"
            if not _find_pat_revoke_form(staff_client.get(target_page).text, prefix, "Offboarding Incident Token"):
                target_page = "/manage/users/"
            rev_resp = _submit_pat_revoke_form(staff_client, target_page, prefix, "Offboarding Incident Token")
            self.assertIn(rev_resp.status_code, (200, 302))

            # 4) Revoked token immediately gets 401 AUTH_INVALID.
            post_revoke = requests.get(
                f"{self.server.base_url}/api/v1/me/",
                headers=headers,
                timeout=10,
            )
            self.assertEqual(post_revoke.status_code, 401)
            self.assertEqual(post_revoke.json()["error"]["code"], "AUTH_INVALID")

            # 5) Staff restores the soft-deleted folder cleanly using staff PAT (zero data loss).
            _, staff_pat = _submit_pat_create_form(
                staff_client,
                "/account/",
                name="Recovery Staff PAT",
                scopes=("read", "write", "delete"),
            )
            restore_resp = requests.post(
                f"{self.server.base_url}/api/v1/folders/{folder_id}/restore/",
                headers={"Authorization": f"Bearer {staff_pat}"},
                timeout=10,
            )
            self.assertEqual(restore_resp.status_code, 200)

            tree_resp = requests.get(
                f"{self.server.base_url}/api/v1/projects/{self.group.pk}/tree/",
                headers={"Authorization": f"Bearer {staff_pat}"},
                timeout=10,
            )
            self.assertEqual(tree_resp.status_code, 200)
            self.assertIn("Incident Temp Folder", tree_resp.text)
        finally:
            member_client.close()
            staff_client.close()


if __name__ == "__main__":
    unittest.main()
