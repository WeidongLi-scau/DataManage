from datetime import timedelta
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from library.api.auth import ERROR_STATUS_MAP, agent_api_endpoint, api_error, api_json_response
from library.models import (
    PAT_TOKEN_RE,
    ArchiveGroup,
    AuditLog,
    PersonalAccessToken,
    UserAccountState,
    hash_pat_token,
    parse_pat_prefix,
)
from library.services.audit import audit_agent_api, describe_audit_action

User = get_user_model()


@agent_api_endpoint(scope="write")
@require_POST
def _dummy_write_view(request):
    return api_json_response({"ok": True, "user": request.agent_user.username})


@agent_api_endpoint(scope="delete")
@require_POST
def _dummy_delete_view(request):
    return api_json_response({"ok": True, "scope": "delete"})


class PersonalAccessTokenModelTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="pat_model_user", password="Password123!")

    def test_create_token_hashes_secret_and_never_persists_plaintext(self):
        token, raw_token = PersonalAccessToken.create_token(
            user=self.user,
            name="  Lab CLI  ",
            scopes=["read"],
        )
        self.assertRegex(raw_token, PAT_TOKEN_RE)
        self.assertEqual(token.name, "Lab CLI")
        self.assertEqual(token.prefix, parse_pat_prefix(raw_token))
        self.assertEqual(len(token.prefix), 15)
        self.assertEqual(token.token_hash, hash_pat_token(raw_token))
        self.assertEqual(len(token.token_hash), 64)
        self.assertNotIn(raw_token, token.token_hash)
        self.assertNotIn(raw_token, str(token))
        self.assertNotIn(raw_token, repr(token))
        self.assertTrue(token.verify_token(raw_token))
        self.assertFalse(token.verify_token(raw_token + "x"))
        self.assertTrue(token.is_active())

    def test_scope_and_name_validation_and_revocation(self):
        with self.assertRaises(ValidationError):
            PersonalAccessToken.create_token(user=self.user, name="   ", scopes=["read"])
        with self.assertRaises(ValidationError):
            PersonalAccessToken.create_token(user=self.user, name="EmptyScopes", scopes=[])
        with self.assertRaises(ValidationError):
            PersonalAccessToken.create_token(user=self.user, name="BadScope", scopes=["admin"])

        token, _ = PersonalAccessToken.create_token(
            user=self.user,
            name="DedupScopes",
            scopes=["read", "write", "read"],
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.assertEqual(token.scopes, ["read", "write"])
        self.assertTrue(token.is_expired())
        self.assertFalse(token.is_active())
        self.assertTrue(token.has_scope("read"))
        self.assertTrue(token.has_scope("write"))
        self.assertFalse(token.has_scope("delete"))

        self.assertTrue(token.revoke())
        self.assertTrue(token.is_revoked)
        self.assertFalse(token.revoke())

    def test_makemigrations_has_no_pending_changes(self):
        call_command("makemigrations", check=True, dry_run=True)


class AgentAPIErrorEnvelopeTests(TestCase):
    def test_all_error_codes_and_security_headers(self):
        expected_codes = {
            "AUTH_INVALID": 401,
            "SCOPE_INSUFFICIENT": 403,
            "PERMISSION_DENIED": 403,
            "NOT_FOUND": 404,
            "VALIDATION_ERROR": 400,
            "CONFLICT_OPTIMISTIC_LOCK": 409,
            "HASH_DUPLICATE": 409,
            "PAYLOAD_TOO_LARGE": 413,
            "RATE_LIMITED": 429,
        }
        self.assertEqual(ERROR_STATUS_MAP, expected_codes)
        for code, expected_status in expected_codes.items():
            resp = api_error(code, f"msg-{code}", details={"code": code})
            self.assertEqual(resp.status_code, expected_status)
            self.assertEqual(resp["Cache-Control"], "private, no-store")
            self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
            payload = resp.json() if hasattr(resp, "json") else None
            if payload is None:
                import json

                payload = json.loads(resp.content.decode("utf-8"))
            self.assertEqual(
                payload,
                {"error": {"code": code, "message": f"msg-{code}", "details": {"code": code}}},
            )


class AgentAPIBearerAuthTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="api_member", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.token, self.raw_token = PersonalAccessToken.create_token(
            user=self.user,
            name="Member Read",
            scopes=["read"],
        )

    def _assert_auth_invalid(self, response, expected_reason=None):
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        body = response.json()
        self.assertEqual(body["error"]["code"], "AUTH_INVALID")
        if expected_reason is not None:
            self.assertEqual(body["error"]["details"].get("reason"), expected_reason)

    def test_missing_and_malformed_bearer_headers_rejected(self):
        me_url = reverse("agent_api:me")
        self._assert_auth_invalid(self.client.get(me_url), "missing_bearer_token")
        self._assert_auth_invalid(self.client.get(me_url, HTTP_AUTHORIZATION="Basic abc"), "invalid_auth_header")
        self._assert_auth_invalid(self.client.get(me_url, HTTP_AUTHORIZATION="Bearer"), "invalid_auth_header")
        self._assert_auth_invalid(self.client.get(me_url, HTTP_AUTHORIZATION="Bearer bad_format"), "invalid_token")
        wrong_secret = f"{self.token.prefix}_" + ("A" * 40)
        self._assert_auth_invalid(
            self.client.get(me_url, HTTP_AUTHORIZATION=f"Bearer {wrong_secret}"),
            "invalid_token",
        )

    def test_query_param_tokens_forbidden_even_with_valid_bearer(self):
        me_url = reverse("agent_api:me")
        for param in ("token", "access_token", "api_key"):
            resp = self.client.get(
                f"{me_url}?{param}={self.raw_token}",
                HTTP_AUTHORIZATION=f"Bearer {self.raw_token}",
            )
            self._assert_auth_invalid(resp, "query_token_forbidden")

    def test_session_cookie_never_used_as_fallback(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("agent_api:me"))
        self._assert_auth_invalid(resp, "missing_bearer_token")

    def test_cross_user_forced_pw_session_does_not_hijack_valid_bearer(self):
        pw_user = User.objects.create_user(username="pw_forced", password="Password123!")
        UserAccountState.objects.create(user=pw_user, must_change_password=True)
        self.client.force_login(pw_user)
        resp = self.client.get(reverse("agent_api:me"), HTTP_AUTHORIZATION=f"Bearer {self.raw_token}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["user"]["username"], self.user.username)

    def test_revoked_expired_inactive_and_must_change_password_rejected(self):
        me_url = reverse("agent_api:me")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.raw_token}"}

        # Future expiry succeeds
        self.token.expires_at = timezone.now() + timedelta(hours=1)
        self.token.save(update_fields=["expires_at"])
        self.assertEqual(self.client.get(me_url, **headers).status_code, 200)

        # must_change_password=True returns 401 JSON, never 302 redirect
        UserAccountState.objects.filter(user=self.user).update(must_change_password=True)
        self._assert_auth_invalid(self.client.get(me_url, **headers), "password_change_required")
        UserAccountState.objects.filter(user=self.user).update(must_change_password=False)

        # inactive user returns 401
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self._assert_auth_invalid(self.client.get(me_url, **headers), "user_inactive")
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])

        # expired token returns 401
        self.token.expires_at = timezone.now() - timedelta(seconds=1)
        self.token.save(update_fields=["expires_at"])
        self._assert_auth_invalid(self.client.get(me_url, **headers), "token_expired")
        self.token.expires_at = None
        self.token.save(update_fields=["expires_at"])

        # revoked token returns 401
        self.token.revoke()
        self._assert_auth_invalid(self.client.get(me_url, **headers), "token_revoked")


class AgentAPIScopeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.rf = RequestFactory()
        self.user = User.objects.create_user(username="scope_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.read_token, self.read_raw = PersonalAccessToken.create_token(
            user=self.user, name="ReadOnly", scopes=["read"]
        )
        self.full_token, self.full_raw = PersonalAccessToken.create_token(
            user=self.user, name="FullScope", scopes=["read", "write", "delete"]
        )

    def test_scope_enforcement_and_csrf_exemption(self):
        req_write_fail = self.rf.post("/api/v1/dummy/", HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
        resp_fail = _dummy_write_view(req_write_fail)
        self.assertEqual(resp_fail.status_code, 403)
        self.assertEqual(resp_fail["Cache-Control"], "private, no-store")
        self.assertEqual(resp_fail["X-Content-Type-Options"], "nosniff")
        import json

        body = json.loads(resp_fail.content.decode("utf-8"))
        self.assertEqual(body["error"]["code"], "SCOPE_INSUFFICIENT")
        self.assertEqual(body["error"]["details"]["required_scope"], "write")

        req_del_fail = self.rf.post("/api/v1/dummy-del/", HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
        resp_del_fail = _dummy_delete_view(req_del_fail)
        self.assertEqual(resp_del_fail.status_code, 403)

        req_write_ok = self.rf.post("/api/v1/dummy/", HTTP_AUTHORIZATION=f"Bearer {self.full_raw}")
        resp_ok = _dummy_write_view(req_write_ok)
        self.assertEqual(resp_ok.status_code, 200)

        req_del_ok = self.rf.post("/api/v1/dummy-del/", HTTP_AUTHORIZATION=f"Bearer {self.full_raw}")
        resp_del_ok = _dummy_delete_view(req_del_ok)
        self.assertEqual(resp_del_ok.status_code, 200)

    def test_invalid_decorator_scope_raises(self):
        with self.assertRaises(ValueError):

            @agent_api_endpoint(scope="superuser")
            def _invalid(request):
                return api_json_response({})


class AgentAPICidrAndRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="cidr_rl_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.token1, self.raw1 = PersonalAccessToken.create_token(user=self.user, name="T1", scopes=["read"])
        self.token2, self.raw2 = PersonalAccessToken.create_token(user=self.user, name="T2", scopes=["read"])

    def test_cidr_allowlist_and_trusted_proxy_resolution(self):
        me_url = reverse("agent_api:me")
        with override_settings(AGENT_API_ALLOWED_CIDRS=["10.20.0.0/16"], TRUSTED_PROXY_CIDRS=["127.0.0.1/32"]):
            # Direct match allowed
            ok_direct = self.client.get(
                me_url,
                HTTP_AUTHORIZATION=f"Bearer {self.raw1}",
                REMOTE_ADDR="10.20.1.5",
            )
            self.assertEqual(ok_direct.status_code, 200)

            # Spoofed X-Forwarded-For from untrusted REMOTE_ADDR rejected
            spoofed = self.client.get(
                me_url,
                HTTP_AUTHORIZATION=f"Bearer {self.raw1}",
                REMOTE_ADDR="192.0.2.50",
                HTTP_X_FORWARDED_FOR="10.20.1.5",
            )
            self.assertEqual(spoofed.status_code, 401)
            self.assertEqual(spoofed.json()["error"]["details"]["reason"], "cidr_not_allowed")

            # Trusted proxy forwarding allowed IP succeeds and records resolved IP
            ok_proxied = self.client.get(
                me_url,
                HTTP_AUTHORIZATION=f"Bearer {self.raw1}",
                REMOTE_ADDR="127.0.0.1",
                HTTP_X_FORWARDED_FOR="10.20.3.4, 127.0.0.1",
            )
            self.assertEqual(ok_proxied.status_code, 200)
            self.token1.refresh_from_db()
            self.assertEqual(self.token1.last_used_ip, "10.20.3.4")

        # Invalid CIDR config fails closed
        with override_settings(AGENT_API_ALLOWED_CIDRS=["not-a-cidr"]):
            fail_closed = self.client.get(
                me_url,
                HTTP_AUTHORIZATION=f"Bearer {self.raw1}",
                REMOTE_ADDR="10.20.1.5",
            )
            self.assertEqual(fail_closed.status_code, 401)
            self.assertEqual(fail_closed.json()["error"]["details"]["reason"], "cidr_not_allowed")

    def test_ipv4_mapped_ipv6_cidr_and_trusted_proxy_matching(self):
        me_url = reverse("agent_api:me")
        with override_settings(AGENT_API_ALLOWED_CIDRS=["10.20.0.0/16"], TRUSTED_PROXY_CIDRS=["127.0.0.1/32"]):
            ok_direct = self.client.get(
                me_url,
                HTTP_AUTHORIZATION=f"Bearer {self.raw1}",
                REMOTE_ADDR="::ffff:10.20.1.5",
            )
            self.assertEqual(ok_direct.status_code, 200)
            self.token1.refresh_from_db()
            self.assertEqual(self.token1.last_used_ip, "10.20.1.5")

            denied_direct = self.client.get(
                me_url,
                HTTP_AUTHORIZATION=f"Bearer {self.raw1}",
                REMOTE_ADDR="::ffff:192.0.2.50",
            )
            self.assertEqual(denied_direct.status_code, 401)
            self.assertEqual(denied_direct.json()["error"]["details"]["reason"], "cidr_not_allowed")

            ok_proxied = self.client.get(
                me_url,
                HTTP_AUTHORIZATION=f"Bearer {self.raw1}",
                REMOTE_ADDR="::ffff:127.0.0.1",
                HTTP_X_FORWARDED_FOR="::ffff:10.20.3.4, ::ffff:127.0.0.1",
            )
            self.assertEqual(ok_proxied.status_code, 200)
            self.token1.refresh_from_db()
            self.assertEqual(self.token1.last_used_ip, "10.20.3.4")

            denied_proxied = self.client.get(
                me_url,
                HTTP_AUTHORIZATION=f"Bearer {self.raw1}",
                REMOTE_ADDR="::ffff:127.0.0.1",
                HTTP_X_FORWARDED_FOR="::ffff:198.51.100.8",
            )
            self.assertEqual(denied_proxied.status_code, 401)
            self.assertEqual(denied_proxied.json()["error"]["details"]["reason"], "cidr_not_allowed")

    def test_disallowed_cidr_rejects_before_token_lookup_with_zero_queries(self):
        me_url = reverse("agent_api:me")
        revoked_token, revoked_raw = PersonalAccessToken.create_token(
            user=self.user,
            name="RevokedCidr",
            scopes=["read"],
        )
        revoked_token.revoke()
        _, expired_raw = PersonalAccessToken.create_token(
            user=self.user,
            name="ExpiredCidr",
            scopes=["read"],
            expires_at=timezone.now() - timedelta(minutes=5),
        )
        invalid_raw = f"{self.token1.prefix}_" + ("Z" * 40)

        cases = [
            ("valid", {"HTTP_AUTHORIZATION": f"Bearer {self.raw1}"}),
            ("revoked", {"HTTP_AUTHORIZATION": f"Bearer {revoked_raw}"}),
            ("expired", {"HTTP_AUTHORIZATION": f"Bearer {expired_raw}"}),
            ("invalid_secret", {"HTTP_AUTHORIZATION": f"Bearer {invalid_raw}"}),
            ("missing_header", {}),
        ]
        with override_settings(AGENT_API_ALLOWED_CIDRS=["10.20.0.0/16"], TRUSTED_PROXY_CIDRS=["127.0.0.1/32"]):
            for label, extra_headers in cases:
                with self.subTest(case=label):
                    before_audit_count = AuditLog.objects.filter(action="api.auth.denied").count()
                    with CaptureQueriesContext(connection) as queries:
                        resp = self.client.get(me_url, REMOTE_ADDR="198.51.100.42", **extra_headers)
                    self.assertEqual(resp.status_code, 401)
                    self.assertEqual(resp["Cache-Control"], "private, no-store")
                    self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
                    self.assertEqual(resp.json()["error"]["code"], "AUTH_INVALID")
                    self.assertEqual(resp.json()["error"]["details"], {"reason": "cidr_not_allowed"})
                    lookup_queries = [
                        q["sql"]
                        for q in queries
                        if "library_personalaccesstoken" in q["sql"].lower() or "auth_user" in q["sql"].lower()
                    ]
                    self.assertEqual(lookup_queries, [])
                    self.assertEqual(len(queries), 1)
                    self.assertIn("library_auditlog", queries[0]["sql"].lower())
                    self.assertEqual(AuditLog.objects.filter(action="api.auth.denied").count(), before_audit_count + 1)
                    latest_log = AuditLog.objects.filter(action="api.auth.denied").order_by("-pk").first()
                    self.assertIsNotNone(latest_log)
                    self.assertIsNone(latest_log.actor)
                    self.assertEqual(latest_log.details.get("reason"), "cidr_not_allowed")
                    serialized_details = str(latest_log.details)
                    for secret in (self.raw1, revoked_raw, expired_raw, invalid_raw):
                        self.assertNotIn(secret, serialized_details)

        self.token1.refresh_from_db()
        self.assertIsNone(self.token1.last_used_at)

    def test_per_token_rate_limit_and_cache_fail_open(self):
        me_url = reverse("agent_api:me")
        with override_settings(AGENT_API_RATE_LIMIT=2, AGENT_API_RATE_WINDOW_SECONDS=60):
            with patch("library.api.auth.time.time", return_value=1_700_000_000.0):
                self.assertEqual(self.client.get(me_url, HTTP_AUTHORIZATION=f"Bearer {self.raw1}").status_code, 200)
                self.assertEqual(self.client.get(me_url, HTTP_AUTHORIZATION=f"Bearer {self.raw1}").status_code, 200)
                limited = self.client.get(me_url, HTTP_AUTHORIZATION=f"Bearer {self.raw1}")
                self.assertEqual(limited.status_code, 429)
                self.assertEqual(limited.json()["error"]["code"], "RATE_LIMITED")
                self.assertGreaterEqual(int(limited["Retry-After"]), 1)
                self.assertEqual(limited["Cache-Control"], "private, no-store")
                self.assertEqual(limited["X-Content-Type-Options"], "nosniff")

                # Second token has independent bucket
                self.assertEqual(self.client.get(me_url, HTTP_AUTHORIZATION=f"Bearer {self.raw2}").status_code, 200)

            # Advancing across >= 60s window boundary resets rate limit
            with patch("library.api.auth.time.time", return_value=1_700_000_061.0):
                self.assertEqual(self.client.get(me_url, HTTP_AUTHORIZATION=f"Bearer {self.raw1}").status_code, 200)

        with patch("library.api.auth.cache.add", side_effect=RuntimeError("redis down")):
            resp = self.client.get(me_url, HTTP_AUTHORIZATION=f"Bearer {self.raw2}")
            self.assertEqual(resp.status_code, 200)


class AgentAPIDiscoveryAndAuditTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="me_user", password="Password123!", first_name="伟", last_name="张"
        )
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.public_group = ArchiveGroup.objects.create(name="公共组", is_public=True, is_active=True)
        self.member_group = ArchiveGroup.objects.create(name="课题组A", is_public=False, is_active=True)
        self.private_group = ArchiveGroup.objects.create(name="未授权组B", is_public=False, is_active=True)
        self.member_group.members.add(self.user)
        self.token, self.raw_token = PersonalAccessToken.create_token(
            user=self.user, name="DiscoveryToken", scopes=["read"]
        )

    def test_me_endpoint_returns_only_accessible_groups_and_updates_usage(self):
        resp = self.client.get(
            reverse("agent_api:me"),
            HTTP_AUTHORIZATION=f"Bearer {self.raw_token}",
            REMOTE_ADDR="198.51.100.7",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Cache-Control"], "private, no-store")
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        data = resp.json()
        self.assertEqual(data["user"]["username"], "me_user")
        self.assertEqual(data["token"]["prefix"], self.token.prefix)
        self.assertEqual(data["token"]["scopes"], ["read"])
        self.assertIsNotNone(data["token"]["last_used_at"])
        group_names = {g["name"] for g in data["accessible_groups"]}
        self.assertEqual(group_names, {"公共组", "课题组A"})

        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.last_used_at)
        self.assertEqual(self.token.last_used_ip, "198.51.100.7")

    def test_audit_agent_api_attribution_and_labels(self):
        rf = RequestFactory()
        req = rf.post("/api/v1/materials/", REMOTE_ADDR="192.0.2.9")
        req.agent_user = self.user
        req.agent_token = self.token
        req.agent_client_ip = "192.0.2.9"
        log = audit_agent_api(
            req,
            "material.upload",
            self.member_group,
            details={"title": "Demo", "token": self.raw_token, "password": "secret"},
        )
        self.assertEqual(log.actor, self.user)
        self.assertEqual(log.details["source"], "agent_api")
        self.assertEqual(log.details["token_prefix"], self.token.prefix)
        self.assertEqual(log.details["remote_ip"], "192.0.2.9")
        self.assertEqual(log.details["title"], "Demo")
        self.assertNotIn("token", log.details)
        self.assertNotIn("password", log.details)

        for action in ("token.create", "token.revoke", "token.force_revoke"):
            grp_label, act_label = describe_audit_action(action)
            self.assertEqual(grp_label, "访问令牌 (PAT)")
            self.assertNotEqual(act_label, action)

    def test_audit_agent_api_strips_sensitive_keys_recursively(self):
        rf = RequestFactory()
        req = rf.post("/api/v1/materials/", REMOTE_ADDR="192.0.2.15")
        req.agent_user = self.user
        req.agent_token = self.token
        req.agent_client_ip = "192.0.2.15"

        original_details = {
            "title": "Nested Scrub Test",
            "token": "top-secret",
            "Authorization": "Bearer abc",
            "nested": {
                "raw_token": self.raw_token,
                "token_hash": "deadbeef",
                "safe_field": "kept",
                "deeper": {
                    "SECRET": "s3cr3t",
                    "count": 3,
                },
            },
            "items": [
                {"id": 1, "password": "pw1", "bearer": "b1"},
                [{"secret": "nested-in-list", "ok": True}],
                "plain-string",
            ],
        }

        log = audit_agent_api(req, "material.update", self.member_group, details=original_details)
        self.assertNotIn("token", log.details)
        self.assertNotIn("Authorization", log.details)
        self.assertEqual(log.details["title"], "Nested Scrub Test")
        self.assertEqual(log.details["nested"], {"safe_field": "kept", "deeper": {"count": 3}})
        self.assertEqual(log.details["items"], [{"id": 1}, [{"ok": True}], "plain-string"])
        # Original input dict is not mutated
        self.assertIn("token", original_details)
        self.assertIn("raw_token", original_details["nested"])


class PatWebUITests(TestCase):
    def setUp(self):
        cache.clear()
        self.superuser = User.objects.create_user(
            username="pat_super", password="Password123!", is_staff=True, is_superuser=True
        )
        self.staff = User.objects.create_user(
            username="pat_staff", password="Password123!", is_staff=True, is_superuser=False
        )
        self.member = User.objects.create_user(username="pat_member", password="Password123!")
        self.other = User.objects.create_user(username="pat_other", password="Password123!")
        for usr in (self.superuser, self.staff, self.member, self.other):
            UserAccountState.objects.create(user=usr, must_change_password=False)

    def _assert_nav_aria_current_unique(self, html: str, expected_href: str):
        panel_match = re.search(
            r'<div class="workspace-nav-panel"[^>]*>(.*?)<main\b',
            html,
            flags=re.S,
        )
        self.assertIsNotNone(panel_match)
        panel_html = panel_match.group(1)
        nav_blocks = re.findall(r"<nav\b[^>]*>(.*?)</nav>", panel_html, flags=re.S)
        self.assertGreaterEqual(len(nav_blocks), 1)
        panel_nav_html = "\n".join(nav_blocks)
        active_links = re.findall(r'<a\b[^>]*href="([^"]+)"[^>]*aria-current="page"', panel_nav_html)
        if not active_links:
            active_links = re.findall(r'<a\b[^>]*aria-current="page"[^>]*href="([^"]+)"', panel_nav_html)
        self.assertEqual(len(active_links), 1, f"Expected 1 aria-current='page' in nav panel, got {active_links}")
        self.assertEqual(active_links[0], expected_href)
        all_current_page = re.findall(r'aria-current="page"', html)
        self.assertEqual(len(all_current_page), 1, f"Expected 1 total aria-current='page', got {len(all_current_page)}")

    def test_account_and_agent_skill_pat_create_list_revoke_and_csp(self):
        self.client.force_login(self.member)

        # GET /account/ defaults to only read checked
        acc_get = self.client.get(reverse("personal_settings"))
        self.assertEqual(acc_get.status_code, 200)
        acc_html = acc_get.content.decode("utf-8")
        self.assertEqual(acc_html.count("app-core.js"), 1)
        self.assertNotIn("workflows.js", acc_html)
        self._assert_nav_aria_current_unique(acc_html, reverse("personal_settings"))
        self.assertIn('value="read" id="id_scopes_0" checked', acc_html)
        self.assertNotIn('value="write" id="id_scopes_1" checked', acc_html)
        self.assertNotIn('value="delete" id="id_scopes_2" checked', acc_html)

        # GET /account/agent-skill/
        skill_get = self.client.get(reverse("agent_skill"))
        self.assertEqual(skill_get.status_code, 200)
        skill_html = skill_get.content.decode("utf-8")
        self.assertEqual(skill_html.count("app-core.js"), 1)
        self.assertNotIn("workflows.js", skill_html)
        self._assert_nav_aria_current_unique(skill_html, reverse("agent_skill"))
        self.assertIn("default-src 'self'", skill_get["Content-Security-Policy"])

        # POST pat_create on /account/agent-skill/
        create_resp = self.client.post(
            reverse("agent_skill"),
            {"section": "pat_create", "name": "Claude Code", "scopes": ["read", "write"], "expires_in_days": "30"},
        )
        self.assertEqual(create_resp.status_code, 200)
        self.assertIn("private", create_resp["Cache-Control"])
        self.assertIn("no-store", create_resp["Cache-Control"])
        create_html = create_resp.content.decode("utf-8")
        created_tok = PersonalAccessToken.objects.get(user=self.member, name="Claude Code")
        match = re.search(
            r'<textarea id="skill-created-pat-token"[^>]*>([^<]+)</textarea>',
            create_html,
        )
        self.assertIsNotNone(match)
        raw_plaintext = match.group(1).strip()
        self.assertTrue(created_tok.verify_token(raw_plaintext))

        # Subsequent GET never displays plaintext
        after_get = self.client.get(reverse("agent_skill")).content.decode("utf-8")
        self.assertNotIn(raw_plaintext, after_get)
        self.assertIn(created_tok.prefix, after_get)

        # Audit log created for token.create
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.member,
                action="token.create",
                object_id=str(created_tok.pk),
            ).exists()
        )

        # Other user cannot revoke member's token
        self.client.force_login(self.other)
        forbidden_revoke = self.client.post(
            reverse("personal_settings"),
            {"section": "pat_revoke", "token_id": str(created_tok.pk)},
        )
        self.assertEqual(forbidden_revoke.status_code, 404)
        created_tok.refresh_from_db()
        self.assertFalse(created_tok.is_revoked)

        # Owner revokes on /account/
        self.client.force_login(self.member)
        revoke_resp = self.client.post(
            reverse("personal_settings"),
            {"section": "pat_revoke", "token_id": str(created_tok.pk)},
        )
        self.assertEqual(revoke_resp.status_code, 302)
        created_tok.refresh_from_db()
        self.assertTrue(created_tok.is_revoked)
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.member,
                action="token.revoke",
                object_id=str(created_tok.pk),
            ).exists()
        )

    def test_manage_users_query_budget_and_admin_force_revoke_boundaries(self):
        member_tok1, _ = PersonalAccessToken.create_token(user=self.member, name="M1", scopes=["read"])
        member_tok2, _ = PersonalAccessToken.create_token(user=self.member, name="M2", scopes=["read", "write"])
        super_tok, _ = PersonalAccessToken.create_token(user=self.superuser, name="Sup1", scopes=["read"])

        # Non-staff member gets 404 on revoke_member_tokens
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.post(reverse("revoke_member_tokens", args=[self.member.pk])).status_code,
            404,
        )

        # Staff views manage_users within <= 10 queries
        self.client.force_login(self.staff)
        with CaptureQueriesContext(connection) as ctx:
            list_resp = self.client.get(reverse("manage_users"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertLessEqual(len(ctx), 10, f"manage_users queries={len(ctx)}")
        list_html = list_resp.content.decode("utf-8")
        self.assertIn(member_tok1.prefix, list_html)
        self.assertIn(member_tok2.prefix, list_html)
        self.assertNotIn(super_tok.prefix, list_html)

        # Non-superuser staff CANNOT force-revoke superuser tokens (404)
        self.assertEqual(
            self.client.post(reverse("revoke_member_tokens", args=[self.superuser.pk])).status_code,
            404,
        )
        super_tok.refresh_from_db()
        self.assertFalse(super_tok.is_revoked)

        # Staff force-revokes all active tokens of member
        revoke_all = self.client.post(reverse("revoke_member_tokens", args=[self.member.pk]))
        self.assertEqual(revoke_all.status_code, 302)
        member_tok1.refresh_from_db()
        member_tok2.refresh_from_db()
        self.assertTrue(member_tok1.is_revoked)
        self.assertTrue(member_tok2.is_revoked)
        audit_entry = AuditLog.objects.filter(
            actor=self.staff,
            action="token.force_revoke",
            object_id=str(self.member.pk),
        ).first()
        self.assertIsNotNone(audit_entry)
        self.assertEqual(audit_entry.details["revoked_count"], 2)
        self.assertEqual(audit_entry.details["reason"], "admin_force_revoke")

        # Superuser CAN force-revoke superuser/own token by token_id
        self.client.force_login(self.superuser)
        revoke_sup = self.client.post(
            reverse("revoke_member_tokens", args=[self.superuser.pk]),
            {"token_id": str(super_tok.pk)},
        )
        self.assertEqual(revoke_sup.status_code, 302)
        super_tok.refresh_from_db()
        self.assertTrue(super_tok.is_revoked)
