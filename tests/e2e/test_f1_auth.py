"""Opaque-box E2E tests for Feature F1: Authentication, Forced Password Change & Account Profile."""

from __future__ import annotations

import html
import re
import unittest

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
)

ensure_e2e_django()

from django.contrib.auth import get_user_model  # noqa: E402
from library.models import AuditLog, UserAccountState  # noqa: E402


class F1AuthAndProfileTests(unittest.TestCase):
    """Tier 1 & Tier 2 opaque-box tests for login, logout, password change, and profile."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.member = SeedFactory.create_user(
            "f1_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="伟",
            last_name="张",
            email="member@example.test",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "f1_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="Admin",
            last_name="Staff",
            email="staff@example.test",
            must_change_password=False,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1: Category-Partition Tests (>= 5)
    # ------------------------------------------------------------------

    def test_f1_t1_valid_member_and_staff_login_and_logout(self) -> None:
        member_client = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            login_page = member_client.get("/login/")
            self.assertEqual(login_page.status_code, 200)
            cache_ctrl = login_page.headers.get("Cache-Control", "").lower()
            self.assertIn("no-store", cache_ctrl)
            self.assertIn('name="csrfmiddlewaretoken"', login_page.text)

            login_resp = member_client.post(
                "/login/",
                data={"username": self.member.username, "password": DEFAULT_E2E_PASSWORD},
                allow_redirects=False,
                csrf_from=None,
            )
            self.assertEqual(login_resp.status_code, 302)
            self.assertEqual(login_resp.headers.get("Location"), "/")

            home_resp = member_client.get("/", allow_redirects=False)
            self.assertEqual(home_resp.status_code, 200)
            self.assertIn("资料检索", home_resp.text)
            self.assertIn('<nav class="main-nav"', home_resp.text)
            self.assertNotIn('href="/manage/"', home_resp.text)

            already_logged_in = member_client.get("/login/", allow_redirects=False)
            self.assertEqual(already_logged_in.status_code, 302)
            self.assertEqual(already_logged_in.headers.get("Location"), "/")

            logout_resp = member_client.logout(allow_redirects=False)
            self.assertEqual(logout_resp.status_code, 302)
            self.assertEqual(logout_resp.headers.get("Location"), "/login/")

            after_logout = member_client.get("/", allow_redirects=False)
            self.assertEqual(after_logout.status_code, 302)
            self.assertEqual(after_logout.headers.get("Location"), "/login/?next=/")

            # Staff login sees management navigation
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            staff_home = staff_client.get("/", allow_redirects=False)
            self.assertEqual(staff_home.status_code, 200)
            self.assertIn("资料检索", staff_home.text)
            self.assertIn('href="/manage/"', staff_home.text)
            self.assertIn("系统管理", staff_home.text)
        finally:
            member_client.close()
            staff_client.close()

    def test_f1_t1_forced_initial_password_change_on_last_login_none(self) -> None:
        user_model = get_user_model()
        initial_pw = "InitialPass#2026"
        new_pw = "UpdatedStrongPass!2026"
        user = user_model.objects.create_user(
            username="f1_first_login_user",
            password=initial_pw,
            email="first@example.test",
        )
        # Intentionally NO UserAccountState row yet; last_login is None.
        self.assertIsNone(user.last_login)
        self.assertFalse(UserAccountState.objects.filter(user=user).exists())

        client = self.server.make_client()
        try:
            login_resp = client.login(user.username, initial_pw, allow_redirects=False)
            self.assertEqual(login_resp.status_code, 302)
            self.assertEqual(login_resp.headers.get("Location"), "/password/change/")

            change_resp = client.change_initial_password(initial_pw, new_pw, allow_redirects=False)
            self.assertEqual(change_resp.status_code, 302)
            self.assertEqual(change_resp.headers.get("Location"), "/")

            # Session stays authenticated after password change
            home_resp = client.get("/", allow_redirects=False)
            self.assertEqual(home_resp.status_code, 200)
            self.assertIn("资料检索", home_resp.text)
            self.assertNotIn("/login/", home_resp.url)

            # Visiting /password/change/ once cleared redirects home
            revisit = client.get("/password/change/", allow_redirects=False)
            self.assertEqual(revisit.status_code, 302)
            self.assertEqual(revisit.headers.get("Location"), "/")

            user.refresh_from_db()
            state = UserAccountState.objects.get(user=user)
            self.assertIsNotNone(user.last_login)
            self.assertFalse(state.must_change_password)
            self.assertTrue(
                AuditLog.objects.filter(actor=user, action="account.initial_password.changed").exists()
            )

            # Old password rejected, new password accepted
            client.logout()
            old_try = client.login(user.username, initial_pw, allow_redirects=False)
            self.assertEqual(old_try.status_code, 200)
            self.assertIn("用户名或密码不正确", old_try.text)

            new_try = client.login(user.username, new_pw, allow_redirects=False)
            self.assertEqual(new_try.status_code, 302)
            self.assertEqual(new_try.headers.get("Location"), "/")
        finally:
            client.close()

    def test_f1_t1_admin_reset_forces_password_change_and_invalidates_sessions(self) -> None:
        target = SeedFactory.create_user(
            "f1_reset_target",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        existing_client = self.server.make_client()
        staff_client = self.server.make_client()
        target_client = self.server.make_client()
        try:
            existing_client.login(target.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            existing_home = existing_client.get("/", allow_redirects=False)
            self.assertEqual(existing_home.status_code, 200)
            self.assertIn("资料检索", existing_home.text)
            self.assertNotIn("/login/", existing_home.url)

            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            reset_confirm_page = staff_client.get(
                f"/manage/users/{target.pk}/reset-password/",
                allow_redirects=False,
            )
            self.assertEqual(reset_confirm_page.status_code, 200)
            self.assertIn(target.username, reset_confirm_page.text)

            reset_resp = staff_client.post(f"/manage/users/{target.pk}/reset-password/", data={})
            self.assertEqual(reset_resp.status_code, 200)
            self.assertIn("no-store", reset_resp.headers.get("Cache-Control", "").lower())
            match = re.search(r"初始密码：([^\n<]+)", reset_resp.text)
            self.assertIsNotNone(match, "Generated password must appear in reset confirmation HTML")
            assert match is not None
            generated_pw = html.unescape(match.group(1).strip())
            self.assertGreaterEqual(len(generated_pw), 24)

            # Existing session invalidated
            stale = existing_client.get("/", allow_redirects=False)
            self.assertEqual(stale.status_code, 302)
            self.assertEqual(stale.headers.get("Location"), "/login/?next=/")

            # Target logs in with generated password -> forced to /password/change/
            login_resp = target_client.login(target.username, generated_pw, allow_redirects=False)
            self.assertEqual(login_resp.status_code, 302)
            self.assertEqual(login_resp.headers.get("Location"), "/password/change/")

            final_pw = "AfterResetStrong!2026"
            changed = target_client.change_initial_password(generated_pw, final_pw, allow_redirects=False)
            self.assertEqual(changed.status_code, 302)
            self.assertEqual(changed.headers.get("Location"), "/")
            target_home = target_client.get("/", allow_redirects=False)
            self.assertEqual(target_home.status_code, 200)
            self.assertIn("资料检索", target_home.text)
            self.assertNotIn("/login/", target_home.url)

            state = UserAccountState.objects.get(user=target)
            self.assertFalse(state.must_change_password)
        finally:
            existing_client.close()
            staff_client.close()
            target_client.close()

    def test_f1_t1_account_profile_update_and_cjk_vs_latin_display_name(self) -> None:
        profile_user = SeedFactory.create_user(
            "f1_profile_user",
            password=DEFAULT_E2E_PASSWORD,
            first_name="Old",
            last_name="Name",
            email="old@example.test",
            must_change_password=False,
        )
        latin_user = SeedFactory.create_user(
            "f1_latin_user",
            password=DEFAULT_E2E_PASSWORD,
            first_name="Alice",
            last_name="Smith",
            must_change_password=False,
        )
        blank_user = SeedFactory.create_user(
            "f1_blank_user",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        client = self.server.make_client()
        latin_client = self.server.make_client()
        blank_client = self.server.make_client()
        try:
            client.login(profile_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            acc_page = client.get("/account/", allow_redirects=False)
            self.assertEqual(acc_page.status_code, 200)
            self.assertIn("no-store", acc_page.headers.get("Cache-Control", "").lower())
            self.assertNotIn("/login/", acc_page.url)

            # Update to CJK name while also passing disallowed privilege fields
            update_resp = client.post(
                "/account/",
                data={
                    "section": "profile",
                    "last_name": "王",
                    "first_name": "小明",
                    "email": "wang@example.test",
                    "username": "hijacked_username",
                    "is_staff": "on",
                    "is_superuser": "on",
                },
                allow_redirects=False,
            )
            self.assertEqual(update_resp.status_code, 302)
            self.assertEqual(update_resp.headers.get("Location"), "/account/")

            after_page = client.get("/account/", allow_redirects=False)
            self.assertEqual(after_page.status_code, 200)
            self.assertIn("王小明", after_page.text)
            self.assertNotIn("小明 王", after_page.text)

            profile_user.refresh_from_db()
            self.assertEqual(profile_user.email, "wang@example.test")
            self.assertEqual(profile_user.username, "f1_profile_user")
            self.assertFalse(profile_user.is_staff)
            self.assertFalse(profile_user.is_superuser)

            # Invalid email rejected cleanly without persisting
            bad_email = client.post(
                "/account/",
                data={
                    "section": "profile",
                    "last_name": "王",
                    "first_name": "小明",
                    "email": "not-an-email",
                },
            )
            self.assertEqual(bad_email.status_code, 200)
            self.assertIn("field-error", bad_email.text)
            profile_user.refresh_from_db()
            self.assertEqual(profile_user.email, "wang@example.test")

            # Latin display name uses "First Last"
            latin_client.login(latin_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            latin_home = latin_client.get("/", allow_redirects=False)
            self.assertEqual(latin_home.status_code, 200)
            self.assertIn("Alice Smith", latin_home.text)

            # Blank name falls back to username
            blank_client.login(blank_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            blank_home = blank_client.get("/", allow_redirects=False)
            self.assertEqual(blank_home.status_code, 200)
            self.assertIn("f1_blank_user", blank_home.text)
        finally:
            client.close()
            latin_client.close()
            blank_client.close()

    def test_f1_t1_voluntary_password_change_preserves_session_invalidates_other(self) -> None:
        user = SeedFactory.create_user(
            "f1_voluntary_pw_user",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        new_pw = "VoluntaryNewPass!2026"
        client_a = self.server.make_client()
        client_b = self.server.make_client()
        client_c = self.server.make_client()
        try:
            client_a.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            client_b.login(user.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            acc_before = client_a.get("/account/", allow_redirects=False)
            self.assertEqual(acc_before.status_code, 200)
            resp = client_a.post(
                "/account/",
                data={
                    "section": "password",
                    "old_password": DEFAULT_E2E_PASSWORD,
                    "new_password1": new_pw,
                    "new_password2": new_pw,
                },
                allow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers.get("Location"), "/account/")

            # Active session preserved (must NOT redirect to /login/)
            active_home = client_a.get("/", allow_redirects=False)
            self.assertEqual(active_home.status_code, 200)
            self.assertIn("资料检索", active_home.text)
            self.assertNotIn("/login/", active_home.url)
            # Other session invalidated
            other_check = client_b.get("/", allow_redirects=False)
            self.assertEqual(other_check.status_code, 302)
            self.assertEqual(other_check.headers.get("Location"), "/login/?next=/")

            # Old password rejected, new password accepted
            bad_login = client_c.login(user.username, DEFAULT_E2E_PASSWORD, allow_redirects=False)
            self.assertEqual(bad_login.status_code, 200)
            good_login = client_c.login(user.username, new_pw, allow_redirects=False)
            self.assertEqual(good_login.status_code, 302)
            self.assertEqual(good_login.headers.get("Location"), "/")
        finally:
            client_a.close()
            client_b.close()
            client_c.close()

    # ------------------------------------------------------------------
    # Tier 2: Boundary Value Analysis & Error Paths (>= 5 total with F1ThrottlingTests)
    # ------------------------------------------------------------------

    def test_f1_t2_wrong_password_and_deactivated_user_rejected(self) -> None:
        deactivated = SeedFactory.create_user(
            "f1_deactivated_user",
            password=DEFAULT_E2E_PASSWORD,
            is_active=False,
            must_change_password=False,
        )
        client = self.server.make_client()
        try:
            wrong_resp = client.login(self.member.username, "WrongPassword!999", allow_redirects=False)
            self.assertEqual(wrong_resp.status_code, 200)
            self.assertIn("用户名或密码不正确，或账户已停用。", wrong_resp.text)
            self.assertTrue(
                AuditLog.objects.filter(
                    action="login.failure",
                    details__username=self.member.username,
                ).exists()
            )
            self.assertEqual(client.get("/", allow_redirects=False).status_code, 302)

            inactive_resp = client.login(deactivated.username, DEFAULT_E2E_PASSWORD, allow_redirects=False)
            self.assertEqual(inactive_resp.status_code, 200)
            self.assertIn("用户名或密码不正确，或账户已停用。", inactive_resp.text)
            self.assertEqual(client.get("/", allow_redirects=False).status_code, 302)
        finally:
            client.close()

    def test_f1_t2_unauthenticated_redirect_and_open_redirect_next_blocking(self) -> None:
        client = self.server.make_client()
        try:
            anon_home = client.get("/", allow_redirects=False)
            self.assertEqual(anon_home.status_code, 302)
            self.assertEqual(anon_home.headers.get("Location"), "/login/?next=/")

            anon_acc = client.get("/account/", allow_redirects=False)
            self.assertEqual(anon_acc.status_code, 302)
            self.assertEqual(anon_acc.headers.get("Location"), "/login/?next=/account/")

            anon_manage = client.get("/manage/", allow_redirects=False)
            self.assertEqual(anon_manage.status_code, 302)
            self.assertEqual(anon_manage.headers.get("Location"), "/login/")

            # Safe internal next=
            safe_resp = client.login(
                self.member.username,
                DEFAULT_E2E_PASSWORD,
                next_url="/account/",
                allow_redirects=False,
            )
            self.assertEqual(safe_resp.status_code, 302)
            self.assertEqual(safe_resp.headers.get("Location"), "/account/")
            client.logout()

            # Open redirect payloads must all fall back to /
            for unsafe_next in (
                "https://evil.example/phish",
                "//evil.example/phish",
                "///evil.example/phish",
                "javascript:alert(1)",
            ):
                resp = client.login(
                    self.member.username,
                    DEFAULT_E2E_PASSWORD,
                    next_url=unsafe_next,
                    allow_redirects=False,
                )
                self.assertEqual(resp.status_code, 302, f"Expected 302 for next={unsafe_next!r}")
                self.assertEqual(resp.headers.get("Location"), "/", f"Open redirect leaked for {unsafe_next!r}")
                client.logout()
        finally:
            client.close()

    def test_f1_t2_middleware_route_lock_and_nav_suppression(self) -> None:
        forced_staff = SeedFactory.create_user(
            "f1_forced_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            must_change_password=True,
        )
        client = self.server.make_client()
        try:
            login_resp = client.login(forced_staff.username, DEFAULT_E2E_PASSWORD, allow_redirects=False)
            self.assertEqual(login_resp.status_code, 302)
            self.assertEqual(login_resp.headers.get("Location"), "/password/change/")

            for locked_path in ("/", "/account/", "/manage/", "/projects/", "/upload/", "/system/"):
                resp = client.get(locked_path, allow_redirects=False)
                self.assertEqual(resp.status_code, 302, f"Expected route lock redirect on {locked_path}")
                self.assertEqual(resp.headers.get("Location"), "/password/change/")

            health_resp = client.get("/health/", allow_redirects=False)
            self.assertEqual(health_resp.status_code, 200)
            self.assertEqual(health_resp.json(), {"status": "ok", "database": "ok"})

            pw_page = client.get("/password/change/", allow_redirects=False)
            self.assertEqual(pw_page.status_code, 200)
            self.assertNotIn('<nav class="main-nav"', pw_page.text)
            self.assertNotIn('<a class="brand"', pw_page.text)
            self.assertNotIn('href="/account/"', pw_page.text)
            self.assertIn('action="/logout/"', pw_page.text)

            logout_resp = client.logout(allow_redirects=False)
            self.assertEqual(logout_resp.status_code, 302)
            self.assertEqual(logout_resp.headers.get("Location"), "/login/")
        finally:
            client.close()

    def test_f1_t2_password_validation_csrf_and_logout_get_405(self) -> None:
        forced_user = SeedFactory.create_user(
            "f1_pw_rules_user",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=True,
        )
        client = self.server.make_client()
        anon_client = self.server.make_client()
        try:
            # Missing CSRF on POST /login/ -> 403
            no_csrf_login = anon_client.post(
                "/login/",
                data={"username": self.member.username, "password": DEFAULT_E2E_PASSWORD},
                omit_csrf=True,
                allow_redirects=False,
            )
            self.assertEqual(no_csrf_login.status_code, 403)

            client.login(forced_user.username, DEFAULT_E2E_PASSWORD)

            # Authenticated GET /logout/ -> 405 Method Not Allowed
            get_logout = client.get("/logout/", allow_redirects=False)
            self.assertEqual(get_logout.status_code, 405)

            # Missing CSRF on POST /logout/ -> 403
            no_csrf_logout = client.post("/logout/", data={}, omit_csrf=True, allow_redirects=False)
            self.assertEqual(no_csrf_logout.status_code, 403)

            invalid_cases = [
                ("WrongOldPass!2026", "ValidStrong!2026", "ValidStrong!2026"),
                (DEFAULT_E2E_PASSWORD, "ValidStrong!2026", "MismatchStrong!2026"),
                (DEFAULT_E2E_PASSWORD, "short1!", "short1!"),
                (DEFAULT_E2E_PASSWORD, "12345678", "12345678"),
                (DEFAULT_E2E_PASSWORD, "password123", "password123"),
                (DEFAULT_E2E_PASSWORD, "f1_pw_rules_user!", "f1_pw_rules_user!"),
            ]
            for old_pw, new1, new2 in invalid_cases:
                resp = client.change_initial_password(old_pw, new1, new2, allow_redirects=False)
                self.assertEqual(resp.status_code, 200, f"Expected form error for ({old_pw}, {new1}, {new2})")
                self.assertIn("field-error", resp.text)

            state = UserAccountState.objects.get(user=forced_user)
            self.assertTrue(state.must_change_password)

            # Complete forced change, then verify /account/ password validation also rejects weak inputs
            ok_change = client.change_initial_password(DEFAULT_E2E_PASSWORD, "StrongTemp!2026", allow_redirects=False)
            self.assertEqual(ok_change.status_code, 302)

            acc_ok = client.get("/account/", allow_redirects=False)
            self.assertEqual(acc_ok.status_code, 200)
            bad_acc_pw = client.post(
                "/account/",
                data={
                    "section": "password",
                    "old_password": "StrongTemp!2026",
                    "new_password1": "12345678",
                    "new_password2": "12345678",
                },
                allow_redirects=False,
            )
            self.assertEqual(bad_acc_pw.status_code, 200)
            self.assertIn("field-error", bad_acc_pw.text)
        finally:
            client.close()
            anon_client.close()


class F1ThrottlingTests(unittest.TestCase):
    """Isolated Tier 2 login throttling & proxy header tests."""

    def test_f1_t2_login_throttling_per_user_and_trusted_vs_untrusted_proxy(self) -> None:
        # Part A: Trusted proxy CIDR honors rightmost untrusted X-Forwarded-For IP
        with LiveE2EServer(isolated=True, trusted_proxy_cidrs=["127.0.0.1/32"]) as srv:
            victim = SeedFactory.create_user("f1_throttle_victim", must_change_password=False)
            bystander = SeedFactory.create_user("f1_throttle_bystander", must_change_password=False)
            client = srv.make_client()
            other_ip_client = srv.make_client()
            try:
                attacker_headers = {"X-Forwarded-For": "198.51.100.10"}
                for attempt in range(5):
                    client.get("/login/", headers=attacker_headers)
                    resp = client.post(
                        "/login/",
                        data={"username": victim.username, "password": f"bad-{attempt}"},
                        headers=attacker_headers,
                        allow_redirects=False,
                        csrf_from=None,
                    )
                    self.assertEqual(resp.status_code, 200)

                # Attempt #6 with the RIGHT password from attacker IP is throttled with 429
                client.get("/login/", headers=attacker_headers)
                blocked = client.post(
                    "/login/",
                    data={"username": victim.username, "password": DEFAULT_E2E_PASSWORD},
                    headers=attacker_headers,
                    allow_redirects=False,
                    csrf_from=None,
                )
                self.assertEqual(blocked.status_code, 429)
                self.assertIn("登录尝试过于频繁", blocked.text)

                # Different username from same attacker IP still succeeds
                client.get("/login/", headers=attacker_headers)
                bystander_ok = client.post(
                    "/login/",
                    data={"username": bystander.username, "password": DEFAULT_E2E_PASSWORD},
                    headers=attacker_headers,
                    allow_redirects=False,
                    csrf_from=None,
                )
                self.assertEqual(bystander_ok.status_code, 302)
                self.assertEqual(bystander_ok.headers.get("Location"), "/")

                # Same victim from a different client IP still succeeds AND does not clear attacker IP's block
                clean_headers = {"X-Forwarded-For": "198.51.100.11"}
                other_ip_client.get("/login/", headers=clean_headers)
                victim_other_ip = other_ip_client.post(
                    "/login/",
                    data={"username": victim.username, "password": DEFAULT_E2E_PASSWORD},
                    headers=clean_headers,
                    allow_redirects=False,
                    csrf_from=None,
                )
                self.assertEqual(victim_other_ip.status_code, 302)

                client.logout()
                client.get("/login/", headers=attacker_headers)
                still_blocked = client.post(
                    "/login/",
                    data={"username": victim.username, "password": DEFAULT_E2E_PASSWORD},
                    headers=attacker_headers,
                    allow_redirects=False,
                    csrf_from=None,
                )
                self.assertEqual(still_blocked.status_code, 429)
            finally:
                client.close()
                other_ip_client.close()

        # Part B: Untrusted proxy ignores spoofed X-Forwarded-For and throttles by REMOTE_ADDR
        with LiveE2EServer(isolated=True, trusted_proxy_cidrs=[]) as srv_untrusted:
            target = SeedFactory.create_user("f1_untrusted_xff_user", must_change_password=False)
            client = srv_untrusted.make_client()
            try:
                for i in range(5):
                    hdrs = {"X-Forwarded-For": f"203.0.113.{10 + i}"}
                    client.get("/login/", headers=hdrs)
                    r = client.post(
                        "/login/",
                        data={"username": target.username, "password": f"wrong-{i}"},
                        headers=hdrs,
                        allow_redirects=False,
                        csrf_from=None,
                    )
                    self.assertEqual(r.status_code, 200)

                spoof_hdr = {"X-Forwarded-For": "203.0.113.99"}
                client.get("/login/", headers=spoof_hdr)
                blocked = client.post(
                    "/login/",
                    data={"username": target.username, "password": DEFAULT_E2E_PASSWORD},
                    headers=spoof_hdr,
                    allow_redirects=False,
                    csrf_from=None,
                )
                self.assertEqual(blocked.status_code, 429)
            finally:
                client.close()

    def test_f1_t2_login_throttle_reset_on_success_and_ip_cap_subprocess(self) -> None:
        with IsolatedSubprocessServer(
            isolated=True,
            login_throttle_limit=2,
            trusted_proxy_cidrs=["127.0.0.1/32"],
            extra_env={"LOGIN_THROTTLE_IP_LIMIT": "4"},
        ) as srv:
            user = SeedFactory.create_user("f1_reset_throttle_user", must_change_password=False)
            other_users = [
                SeedFactory.create_user(f"f1_ip_cap_{i}", must_change_password=False)
                for i in range(5)
            ]
            client = srv.make_client()
            try:
                ip_reset = {"X-Forwarded-For": "198.51.100.20"}
                # 1 failure -> 1 success resets consecutive counter
                client.get("/login/", headers=ip_reset)
                self.assertEqual(
                    client.post(
                        "/login/",
                        data={"username": user.username, "password": "wrong-1"},
                        headers=ip_reset,
                        allow_redirects=False,
                        csrf_from=None,
                    ).status_code,
                    200,
                )
                client.get("/login/", headers=ip_reset)
                ok_login = client.post(
                    "/login/",
                    data={"username": user.username, "password": DEFAULT_E2E_PASSWORD},
                    headers=ip_reset,
                    allow_redirects=False,
                    csrf_from=None,
                )
                self.assertEqual(ok_login.status_code, 302)
                client.logout()

                # Since consecutive failures reset, 2 new failures are allowed before 3rd hits 429
                for idx in range(2):
                    client.get("/login/", headers=ip_reset)
                    r = client.post(
                        "/login/",
                        data={"username": user.username, "password": f"wrong-after-{idx}"},
                        headers=ip_reset,
                        allow_redirects=False,
                        csrf_from=None,
                    )
                    self.assertEqual(r.status_code, 200)
                client.get("/login/", headers=ip_reset)
                throttled = client.post(
                    "/login/",
                    data={"username": user.username, "password": DEFAULT_E2E_PASSWORD},
                    headers=ip_reset,
                    allow_redirects=False,
                    csrf_from=None,
                )
                self.assertEqual(throttled.status_code, 429)

                # IP-wide cap = 4 across distinct usernames from 198.51.100.30
                ip_cap_hdr = {"X-Forwarded-For": "198.51.100.30"}
                for i in range(4):
                    client.get("/login/", headers=ip_cap_hdr)
                    r = client.post(
                        "/login/",
                        data={"username": other_users[i].username, "password": "bad-password"},
                        headers=ip_cap_hdr,
                        allow_redirects=False,
                        csrf_from=None,
                    )
                    self.assertEqual(r.status_code, 200)

                client.get("/login/", headers=ip_cap_hdr)
                ip_blocked = client.post(
                    "/login/",
                    data={"username": other_users[4].username, "password": DEFAULT_E2E_PASSWORD},
                    headers=ip_cap_hdr,
                    allow_redirects=False,
                    csrf_from=None,
                )
                self.assertEqual(ip_blocked.status_code, 429)
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
