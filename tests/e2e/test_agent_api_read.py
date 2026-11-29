"""Opaque-box E2E tests for Agent API `/api/v1/` authentication, security gates, and read endpoints.

Covers F3–F10, F13–F19, and F26 across Tiers 1–3 (plus multi-group/CIDR/rate-limit perimeter checks).
"""

from __future__ import annotations

from datetime import timedelta
from html.parser import HTMLParser
import json
import os
import re
import time
import unittest
from urllib.parse import urljoin

import requests

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
    seed_in_subprocess_db,
)

ensure_e2e_django()

_PAT_SECRET_RE = re.compile(r"\b(ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{24,})\b")


def _align_rate_limit_window(window_seconds: int = 60, min_remaining_seconds: float = 15.0) -> None:
    """Sleep past an imminent fixed-window rollover so a rate-limit burst stays in one bucket."""
    while True:
        now = time.time()
        remaining = window_seconds - (now % window_seconds)
        if remaining >= min_remaining_seconds:
            return
        time.sleep(remaining + 0.2)


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self._cur: dict | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "form":
            self._cur = {"action": amap.get("action", ""), "method": amap.get("method", "get").lower(), "inputs": []}
        elif self._cur is not None and tag_l == "input":
            self._cur["inputs"].append(
                {
                    "name": amap.get("name", ""),
                    "type": amap.get("type", "text").lower(),
                    "value": amap.get("value", ""),
                }
            )

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form" and self._cur is not None:
            self.forms.append(self._cur)
            self._cur = None


def _is_pat_create_form(form: dict) -> bool:
    if form["method"] != "post":
        return False
    non_csrf_hidden = [
        i["value"].lower() for i in form["inputs"] if i["type"] == "hidden" and i["name"] != "csrfmiddlewaretoken"
    ]
    if any("revoke" in val for val in non_csrf_hidden) or "revoke" in form["action"].lower():
        return False
    return any(i["name"] == "scopes" for i in form["inputs"]) or any("pat" in val for val in non_csrf_hidden)


def _create_pat_via_ui(
    server: LiveE2EServer,
    username: str,
    *,
    name: str,
    scopes: tuple[str, ...] = ("read",),
) -> str:
    client = server.make_client()
    try:
        client.login(username, DEFAULT_E2E_PASSWORD, expect_success=True)
        page_path = "/account/"
        resp = client.get(page_path)
        parser = _FormParser()
        parser.feed(resp.text)
        pat_form = next((f for f in parser.forms if _is_pat_create_form(f)), None)
        if pat_form is None:
            page_path = "/account/agent-skill/"
            resp = client.get(page_path)
            parser = _FormParser()
            parser.feed(resp.text)
            pat_form = next((f for f in parser.forms if _is_pat_create_form(f)), None)
        assert pat_form is not None, "PAT creation form not found on /account/ or /account/agent-skill/"
        data: dict[str, str | list[str]] = {}
        name_field = "name"
        scope_field = "scopes"
        for inp in pat_form["inputs"]:
            fname = inp["name"]
            if not fname or fname == "csrfmiddlewaretoken":
                continue
            if inp["type"] == "hidden":
                data[fname] = inp["value"]
            elif inp["type"] in ("text", "search") and ("name" in fname or "label" in fname):
                name_field = fname
            elif inp["type"] == "checkbox" and "scope" in fname:
                scope_field = fname
        data[name_field] = name
        data[scope_field] = list(scopes)
        action = pat_form["action"] or page_path
        post_path = urljoin(page_path, action)
        if post_path.startswith("http"):
            post_path = "/" + post_path.split("/", 3)[3]
        post_resp = client.post(post_path, data=data, csrf_from=page_path)
        match = _PAT_SECRET_RE.search(post_resp.text)
        assert match is not None, f"Expected ti_pat_ secret in {post_path} response"
        return match.group(1)
    finally:
        client.close()


def _assert_error_envelope(
    test_case: unittest.TestCase,
    resp: requests.Response,
    *,
    expected_status: int,
    expected_code: str,
) -> dict:
    test_case.assertEqual(
        resp.status_code, expected_status, f"Expected {expected_status}, got {resp.status_code}: {resp.text[:300]}"
    )
    test_case.assertIn("application/json", resp.headers.get("Content-Type", ""))
    test_case.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
    test_case.assertIn("no-store", resp.headers.get("Cache-Control", "").lower())
    body = resp.json()
    test_case.assertIsInstance(body, dict)
    test_case.assertIn("error", body)
    err = body["error"]
    test_case.assertEqual(err.get("code"), expected_code)
    test_case.assertIsInstance(err.get("message"), str)
    test_case.assertTrue(bool(err.get("message")))
    test_case.assertIsInstance(err.get("details"), dict)
    return body


def _extract_list(payload: dict | list, *candidate_keys: str) -> list:
    if isinstance(payload, list):
        return payload
    for key in (*candidate_keys, "results", "items", "data"):
        if isinstance(payload.get(key), list):
            return payload[key]
    raise AssertionError(f"Could not find list payload under {candidate_keys} in {list(payload.keys())}")


class AgentApiAuthGateAndSecurityTests(unittest.TestCase):
    """Tiers 1–2 coverage for Bearer PAT auth, rejections, scope gate, 404 concealment, discovery & OpenAPI."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.core.cache import cache

        cache.clear()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.alice = SeedFactory.create_user("api_read_alice", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        cls.outsider = SeedFactory.create_user(
            "api_read_outsider", password=DEFAULT_E2E_PASSWORD, must_change_password=False
        )
        cls.grp_a = SeedFactory.create_group("API Group Alpha", members=[cls.alice], created_by=cls.alice)
        cls.grp_private = SeedFactory.create_group("API Group Secret", members=[cls.outsider], created_by=cls.outsider)
        cls.mat_a, _ = SeedFactory.create_material_with_version(
            title="Accessible Alpha Paper",
            uploaded_by=cls.alice,
            groups=[cls.grp_a],
            file_name="alpha.txt",
            file_bytes=b"Alpha content",
            extracted_text="Alpha content",
        )
        cls.mat_secret, _ = SeedFactory.create_material_with_version(
            title="Private Secret Paper",
            uploaded_by=cls.outsider,
            groups=[cls.grp_private],
            file_name="secret.txt",
            file_bytes=b"Secret content",
            extracted_text="Secret content",
        )
        cls.read_token = _create_pat_via_ui(cls.server, cls.alice.username, name="Read Gate Token", scopes=("read",))
        cls.write_token = _create_pat_via_ui(
            cls.server, cls.alice.username, name="Write NoDelete Token", scopes=("read", "write")
        )
        cls.full_token = _create_pat_via_ui(
            cls.server, cls.alice.username, name="Full Alice Token", scopes=("read", "write", "delete")
        )

    @classmethod
    def tearDownClass(cls) -> None:
        from django.core.cache import cache

        cls.server.stop()
        cache.clear()
        super().tearDownClass()

    def test_tier1_bearer_auth_discovery_capabilities_me_and_openapi(self) -> None:
        headers = {"Authorization": f"Bearer {self.read_token}"}
        cap = requests.get(f"{self.server.base_url}/api/v1/capabilities/", headers=headers, timeout=10)
        self.assertEqual(cap.status_code, 200)
        self.assertIn("no-store", cap.headers.get("Cache-Control", "").lower())
        self.assertEqual(cap.headers.get("X-Content-Type-Options"), "nosniff")
        cap_json = cap.json()
        self.assertIn("meilisearch", json.dumps(cap_json).lower())
        self.assertFalse(cap_json.get("meilisearch_enabled", False))
        self.assertTrue(any(k in cap_json for k in ("server_version", "version", "api_version")))
        self.assertTrue(any("skill" in k for k in cap_json))

        me = requests.get(f"{self.server.base_url}/api/v1/me/", headers=headers, timeout=10)
        self.assertEqual(me.status_code, 200)
        me_json = me.json()
        self.assertEqual(me_json["user"]["username"], self.alice.username)
        groups_data = me_json.get("groups") or me_json.get("accessible_groups") or []
        group_names = [g["name"] for g in groups_data]
        self.assertIn("API Group Alpha", group_names)
        self.assertNotIn("API Group Secret", group_names)

        openapi = requests.get(f"{self.server.base_url}/api/v1/openapi.json", headers=headers, timeout=10)
        self.assertEqual(openapi.status_code, 200)
        spec = openapi.json()
        self.assertTrue(str(spec.get("openapi", "")).startswith("3."))
        paths = spec.get("paths", {})
        for expected_fragment in ("capabilities", "me", "materials", "tree", "workspace/starred", "publications"):
            self.assertTrue(
                any(expected_fragment in p for p in paths),
                f"Expected {expected_fragment!r} in OpenAPI paths: {list(paths.keys())}",
            )
        self.assertFalse(any("purge" in p.lower() for p in paths), "Hard Purge route must NEVER exist in OpenAPI")

    def test_tier2_auth_rejections_query_token_session_cookie_expired_inactive_must_change_password(self) -> None:
        from django.apps import apps
        from django.contrib.auth import get_user_model
        from django.utils import timezone

        from library.models import UserAccountState

        pat_model = apps.get_model("library", "PersonalAccessToken")
        user_model = get_user_model()
        base = self.server.base_url

        # 1) Missing or malformed Authorization header -> 401 AUTH_INVALID
        for bad_headers in (
            {},
            {"Authorization": "Basic dXNlcjpwYXNz"},
            {"Authorization": "Bearer"},
            {"Authorization": "Bearer not_a_valid_token"},
            {"Authorization": "Bearer ti_pat_00000000_wrongsecretvalue0000000000"},
        ):
            r = requests.get(f"{base}/api/v1/me/", headers=bad_headers, timeout=10)
            _assert_error_envelope(self, r, expected_status=401, expected_code="AUTH_INVALID")

        # 2) Query-param token strictly rejected even when valid token passed via query param
        for qparam in ("token", "access_token", "api_key"):
            r_only = requests.get(f"{base}/api/v1/me/?{qparam}={self.read_token}", timeout=10)
            _assert_error_envelope(self, r_only, expected_status=401, expected_code="AUTH_INVALID")
            # Also rejected if someone tries passing token in query along with Bearer
            r_both = requests.get(
                f"{base}/api/v1/me/?{qparam}={self.read_token}",
                headers={"Authorization": f"Bearer {self.read_token}"},
                timeout=10,
            )
            _assert_error_envelope(self, r_both, expected_status=401, expected_code="AUTH_INVALID")

        # 3) Session Cookie non-fallback: logged-in E2EHttpClient must NOT authenticate /api/v1/
        cookie_client = self.server.make_client()
        try:
            cookie_client.login(self.alice.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for endpoint in ("/api/v1/me/", "/api/v1/materials/", "/api/v1/capabilities/"):
                r_cookie = cookie_client.get(endpoint, allow_redirects=False)
                _assert_error_envelope(self, r_cookie, expected_status=401, expected_code="AUTH_INVALID")
            r_post_cookie = cookie_client.session.post(
                f"{base}/api/v1/materials/check-hash/",
                json={"sha256": "0" * 64},
                headers={"X-CSRFToken": cookie_client.session.cookies.get("csrftoken", "")},
                allow_redirects=False,
                timeout=10,
            )
            _assert_error_envelope(self, r_post_cookie, expected_status=401, expected_code="AUTH_INVALID")
        finally:
            cookie_client.close()

        # 4) Expired PAT, must_change_password=True, and user.is_active=False -> 401 AUTH_INVALID
        temp_user = SeedFactory.create_user("api_state_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        exp_token = _create_pat_via_ui(self.server, temp_user.username, name="Expired PAT", scopes=("read",))
        exp_prefix = "_".join(exp_token.split("_")[:3])
        pat_model.objects.filter(prefix=exp_prefix).update(expires_at=timezone.now() - timedelta(minutes=5))
        _assert_error_envelope(
            self,
            requests.get(f"{base}/api/v1/me/", headers={"Authorization": f"Bearer {exp_token}"}, timeout=10),
            expected_status=401,
            expected_code="AUTH_INVALID",
        )

        valid_temp_token = _create_pat_via_ui(self.server, temp_user.username, name="State Check PAT", scopes=("read",))
        UserAccountState.objects.update_or_create(user=temp_user, defaults={"must_change_password": True})
        r_mcp = requests.get(
            f"{base}/api/v1/me/",
            headers={"Authorization": f"Bearer {valid_temp_token}"},
            allow_redirects=False,
            timeout=10,
        )
        _assert_error_envelope(self, r_mcp, expected_status=401, expected_code="AUTH_INVALID")

        UserAccountState.objects.update_or_create(user=temp_user, defaults={"must_change_password": False})
        user_model.objects.filter(pk=temp_user.pk).update(is_active=False)
        r_inactive = requests.get(
            f"{base}/api/v1/me/",
            headers={"Authorization": f"Bearer {valid_temp_token}"},
            timeout=10,
        )
        _assert_error_envelope(self, r_inactive, expected_status=401, expected_code="AUTH_INVALID")

    def test_tier2_scope_enforcement_and_archive_group_404_concealment(self) -> None:
        base = self.server.base_url
        read_h = {"Authorization": f"Bearer {self.read_token}"}
        write_h = {"Authorization": f"Bearer {self.write_token}"}
        full_h = {"Authorization": f"Bearer {self.full_token}"}

        # Read-only PAT rejected on write/delete operations with 403 SCOPE_INSUFFICIENT
        for method, path, body in (
            ("POST", "/api/v1/materials/check-hash/", {"sha256": "a" * 64}),
            ("PATCH", f"/api/v1/materials/{self.mat_a.pk}/", {"title": "Denied"}),
            ("POST", "/api/v1/materials/batch-organize/", {"material_ids": [self.mat_a.pk], "dry_run": True}),
            ("POST", f"/api/v1/projects/{self.grp_a.pk}/folders/", {"name": "DeniedFolder"}),
            ("POST", f"/api/v1/materials/{self.mat_a.pk}/star/", {}),
            ("POST", f"/api/v1/materials/{self.mat_a.pk}/annotations/", {"body": "Denied"}),
            ("DELETE", f"/api/v1/materials/{self.mat_a.pk}/", None),
        ):
            r = requests.request(method, f"{base}{path}", headers=read_h, json=body, timeout=10)
            _assert_error_envelope(self, r, expected_status=403, expected_code="SCOPE_INSUFFICIENT")

        # Write-without-delete PAT rejected on DELETE /materials/<id>/ with 403 SCOPE_INSUFFICIENT
        r_del_no_scope = requests.delete(f"{base}/api/v1/materials/{self.mat_a.pk}/", headers=write_h, timeout=10)
        _assert_error_envelope(self, r_del_no_scope, expected_status=403, expected_code="SCOPE_INSUFFICIENT")

        # Unauthorized ArchiveGroup endpoints MUST conceal existence via 404 NOT_FOUND
        for path in (
            f"/api/v1/materials/{self.mat_secret.pk}/",
            f"/api/v1/materials/{self.mat_secret.pk}/text/?offset=0&limit=100",
            f"/api/v1/materials/{self.mat_secret.pk}/download/",
            f"/api/v1/projects/{self.grp_private.pk}/tree/",
            "/api/v1/materials/999999999/",
        ):
            r_404 = requests.get(f"{base}{path}", headers=full_h, timeout=10)
            _assert_error_envelope(self, r_404, expected_status=404, expected_code="NOT_FOUND")


class AgentApiNetworkPerimeterAndRateLimitTests(unittest.TestCase):
    """Tier 2 coverage for AGENT_API_ALLOWED_CIDRS, TRUSTED_PROXY_CIDRS, and per-token rate limiting."""

    def test_tier2_allowed_cidrs_and_trusted_proxy_headers(self) -> None:
        debug_flag = os.environ.get("DJANGO_DEBUG", "0") == "1"
        with IsolatedSubprocessServer(
            debug=debug_flag,
            extra_env={
                "AGENT_API_ALLOWED_CIDRS": "10.99.0.0/16",
                "TRUSTED_PROXY_CIDRS": "127.0.0.1/32",
            },
        ) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
user = SeedFactory.create_user("cidr_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
print(json.dumps({"username": user.username}))
""",
                )
            )
            token = _create_pat_via_ui(srv, seeded["username"], name="CIDR Token", scopes=("read",))

            # Direct 127.0.0.1 without X-Forwarded-For is outside 10.99.0.0/16 -> 401 AUTH_INVALID
            r_direct = requests.get(
                f"{srv.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
            err_direct = _assert_error_envelope(self, r_direct, expected_status=401, expected_code="AUTH_INVALID")
            self.assertEqual(err_direct["error"]["details"].get("reason"), "cidr_not_allowed")

            # Forwarded disallowed IP -> 401
            r_bad_xff = requests.get(
                f"{srv.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": "192.168.10.5"},
                timeout=10,
            )
            _assert_error_envelope(self, r_bad_xff, expected_status=401, expected_code="AUTH_INVALID")

            # Forwarded allowed IP from trusted proxy 127.0.0.1 -> 200
            r_ok_xff = requests.get(
                f"{srv.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": "10.99.4.20"},
                timeout=10,
            )
            self.assertEqual(r_ok_xff.status_code, 200)

            # IPv4-mapped IPv6 hops in X-Forwarded-For must unwrap cleanly against IPv4 CIDRs
            r_ok_v4mapped = requests.get(
                f"{srv.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": "::ffff:10.99.4.21, ::ffff:127.0.0.1"},
                timeout=10,
            )
            self.assertEqual(r_ok_v4mapped.status_code, 200)

            r_bad_v4mapped = requests.get(
                f"{srv.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": "::ffff:192.168.10.5"},
                timeout=10,
            )
            _assert_error_envelope(self, r_bad_v4mapped, expected_status=401, expected_code="AUTH_INVALID")

        # Verify untrusted proxy cannot spoof X-Forwarded-For when TRUSTED_PROXY_CIDRS is empty
        with IsolatedSubprocessServer(
            debug=debug_flag,
            extra_env={
                "AGENT_API_ALLOWED_CIDRS": "10.99.0.0/16",
                "TRUSTED_PROXY_CIDRS": "",
            },
        ) as strict_srv:
            seeded2 = json.loads(
                seed_in_subprocess_db(
                    strict_srv,
                    """
import json
user = SeedFactory.create_user("cidr_spoof_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
print(json.dumps({"username": user.username}))
""",
                )
            )
            token2 = _create_pat_via_ui(strict_srv, seeded2["username"], name="CIDR Spoof Token", scopes=("read",))
            r_spoof = requests.get(
                f"{strict_srv.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {token2}", "X-Forwarded-For": "10.99.4.20"},
                timeout=10,
            )
            _assert_error_envelope(self, r_spoof, expected_status=401, expected_code="AUTH_INVALID")

    def test_tier2_per_token_rate_limiting_429_and_token_isolation(self) -> None:
        debug_flag = os.environ.get("DJANGO_DEBUG", "0") == "1"
        with IsolatedSubprocessServer(
            debug=debug_flag,
            extra_env={
                "AGENT_API_RATE_LIMIT": "3",
                "AGENT_API_RATE_WINDOW_SECONDS": "60",
            },
        ) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import json
user = SeedFactory.create_user("rl_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
print(json.dumps({"username": user.username}))
""",
                )
            )
            tok_a = _create_pat_via_ui(srv, seeded["username"], name="RL Token A", scopes=("read",))
            tok_b = _create_pat_via_ui(srv, seeded["username"], name="RL Token B", scopes=("read",))

            _align_rate_limit_window(window_seconds=60, min_remaining_seconds=15.0)
            for i in range(3):
                ok = requests.get(
                    f"{srv.base_url}/api/v1/me/",
                    headers={"Authorization": f"Bearer {tok_a}"},
                    timeout=10,
                )
                self.assertEqual(ok.status_code, 200, f"Request #{i + 1} for token A should pass")

            throttled = requests.get(
                f"{srv.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {tok_a}"},
                timeout=10,
            )
            _assert_error_envelope(self, throttled, expected_status=429, expected_code="RATE_LIMITED")
            retry_after = throttled.headers.get("Retry-After")
            self.assertIsNotNone(retry_after)
            assert retry_after is not None
            self.assertGreaterEqual(int(retry_after), 1)

            # Token B (same user, distinct PAT) has an independent bucket and succeeds.
            tok_b_ok = requests.get(
                f"{srv.base_url}/api/v1/me/",
                headers={"Authorization": f"Bearer {tok_b}"},
                timeout=10,
            )
            self.assertEqual(tok_b_ok.status_code, 200)
            self.assertEqual(requests.get(f"{srv.base_url}/health/", timeout=10).status_code, 200)


class AgentApiReadEndpointsTests(unittest.TestCase):
    """Tiers 1–2 coverage for search, detail, citations, text slicing, download Range/X-Accel, tree & workspace."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.core.cache import cache
        from django.utils import timezone

        from library.models import (
            MaterialAnnotation,
            MaterialRelation,
            RecentMaterialAccess,
            SavedFilter,
            StarredMaterial,
        )

        cls.server = LiveE2EServer(isolated=True).start()
        cache.clear()
        cls.user = SeedFactory.create_user("api_reader", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        cls.other_user = SeedFactory.create_user("api_other", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        cls.grp = SeedFactory.create_group("Quantum Photonics", members=[cls.user], created_by=cls.user)
        cls.priv_grp = SeedFactory.create_group("Private Vault", members=[cls.other_user], created_by=cls.other_user)
        cls.cat_paper = SeedFactory.create_category("Journal Article")
        cls.journal = SeedFactory.create_journal("Optica", abbreviation="Opt.")
        cls.col = SeedFactory.create_collection("Laser Archive", groups=[cls.grp], created_by=cls.user)

        cls.parent_folder = SeedFactory.create_folder(cls.grp, "2026 Experiments", created_by=cls.user)
        cls.child_folder = SeedFactory.create_folder(
            cls.grp, "Sub-Cavity", parent=cls.parent_folder, created_by=cls.user
        )

        cls.long_text = "".join(f"[Line {i:03d}: photon-cavity-resonance] " for i in range(180))
        cls.mat_pub, cls.mat_pub_v1 = SeedFactory.create_material_with_version(
            title="Cavity QED Nonlinearity",
            uploaded_by=cls.user,
            groups=[cls.grp],
            folder=cls.child_folder,
            file_name="cavity_qed.pdf",
            file_bytes=make_pdf_bytes("Cavity QED"),
            extracted_text=cls.long_text,
            record_type="publication",
            category=cls.cat_paper,
            tags="photon,qed,cavity",
            collections=[cls.col],
            pub_kwargs={
                "authors": "Alice Chen; Bob Lin",
                "publication_year": 2025,
                "journal": cls.journal,
                "volume": "12",
                "issue": "4",
                "pages": "101-112",
                "doi": "10.1364/OPTICA.2025.00101",
            },
        )
        cls.range_payload = b"0123456789ABCDEF" * 16  # 256 bytes
        cls.mat_bin, cls.mat_bin_v1 = SeedFactory.create_material_with_version(
            title="Oscilloscope Raw Trace",
            uploaded_by=cls.user,
            groups=[cls.grp],
            folder=cls.parent_folder,
            file_name="trace.bin",
            file_bytes=cls.range_payload,
            extracted_text="",
            tags="trace,oscilloscope",
        )
        cls.mat_secret, _ = SeedFactory.create_material_with_version(
            title="Confidential Quantum Key",
            uploaded_by=cls.other_user,
            groups=[cls.priv_grp],
            file_name="vault.txt",
            file_bytes=b"vault",
            extracted_text="vault",
            record_type="publication",
            pub_kwargs={"authors": "Secret Author", "publication_year": 2025, "doi": "10.9999/secret"},
        )
        cls.mat_deleted, _ = SeedFactory.create_material_with_version(
            title="Deleted Draft Material",
            uploaded_by=cls.user,
            groups=[cls.grp],
            file_name="deleted.txt",
            file_bytes=b"deleted",
            extracted_text="deleted",
        )
        cls.mat_deleted.deleted_at = timezone.now()
        cls.mat_deleted.save(update_fields=["deleted_at"])

        StarredMaterial.objects.create(user=cls.user, material=cls.mat_pub)
        RecentMaterialAccess.record(cls.user, cls.mat_bin)
        cls.saved_filter = SavedFilter.objects.create(
            user=cls.user,
            name="2025 Photonics",
            query_string="q=cavity&year=2025",
            query_params={"q": "cavity", "year": "2025"},
        )
        SavedFilter.objects.create(
            user=cls.other_user,
            name="Other User Private Filter",
            query_string="q=vault",
            query_params={"q": "vault"},
        )
        MaterialAnnotation.objects.create(
            material=cls.mat_pub,
            version=cls.mat_pub_v1,
            version_number=1,
            author=cls.user,
            body="Check Eq. 4 boundary term.",
        )
        # Accessible relation + unauthorized relation (must be filtered out for cls.user!)
        MaterialRelation.link(
            cls.mat_pub,
            cls.mat_bin,
            relation_type=MaterialRelation.RelationType.PAPER_DATASET,
            created_by=cls.user,
        )
        MaterialRelation.link(
            cls.mat_pub,
            cls.mat_secret,
            relation_type=MaterialRelation.RelationType.RELATED,
            created_by=cls.other_user,
        )

        cls.read_token = _create_pat_via_ui(cls.server, cls.user.username, name="Reader PAT", scopes=("read",))

    @classmethod
    def tearDownClass(cls) -> None:
        from django.core.cache import cache

        cls.server.stop()
        cache.clear()
        super().tearDownClass()

    def test_tier1_materials_search_filters_recursive_starred_sort_pagination_and_fields(self) -> None:
        base = self.server.base_url
        h = {"Authorization": f"Bearer {self.read_token}"}

        # 1) Keyword search + soft-deleted & private concealment
        r_q = requests.get(f"{base}/api/v1/materials/", headers=h, params={"q": "Cavity"}, timeout=10)
        self.assertEqual(r_q.status_code, 200)
        items = _extract_list(r_q.json(), "materials")
        ids = [m["id"] for m in items]
        self.assertIn(self.mat_pub.pk, ids)
        self.assertNotIn(self.mat_secret.pk, ids)
        self.assertNotIn(self.mat_deleted.pk, ids)

        # 2) Folder recursive=false vs recursive=true
        r_nonrec = requests.get(
            f"{base}/api/v1/materials/",
            headers=h,
            params={"group": self.grp.pk, "folder": self.parent_folder.pk, "recursive": "false"},
            timeout=10,
        )
        self.assertEqual(r_nonrec.status_code, 200)
        nonrec_ids = [m["id"] for m in _extract_list(r_nonrec.json(), "materials")]
        self.assertIn(self.mat_bin.pk, nonrec_ids)
        self.assertNotIn(self.mat_pub.pk, nonrec_ids)

        r_rec = requests.get(
            f"{base}/api/v1/materials/",
            headers=h,
            params={"group": self.grp.pk, "folder": self.parent_folder.pk, "recursive": "true"},
            timeout=10,
        )
        self.assertEqual(r_rec.status_code, 200)
        rec_ids = [m["id"] for m in _extract_list(r_rec.json(), "materials")]
        self.assertIn(self.mat_bin.pk, rec_ids)
        self.assertIn(self.mat_pub.pk, rec_ids)

        # 3) Category, collection, tag, year, file type, starred, sort, page_size, and fields projection
        r_filtered = requests.get(
            f"{base}/api/v1/materials/",
            headers=h,
            params={
                "category": self.cat_paper.pk,
                "collection": self.col.pk,
                "tag": "qed",
                "year": "2025",
                "type": "pdf",
                "starred": "true",
                "sort": "-created_at",
                "page": "1",
                "page_size": "5",
                "fields": "id,title,updated_at",
            },
            timeout=10,
        )
        self.assertEqual(r_filtered.status_code, 200)
        filtered_items = _extract_list(r_filtered.json(), "materials")
        self.assertEqual(len(filtered_items), 1)
        self.assertEqual(filtered_items[0]["id"], self.mat_pub.pk)
        self.assertEqual(filtered_items[0]["title"], "Cavity QED Nonlinearity")
        self.assertNotIn("extracted_text", filtered_items[0])

    def test_tier1_material_detail_citations_annotations_and_filtered_relations(self) -> None:
        h = {"Authorization": f"Bearer {self.read_token}"}
        resp = requests.get(f"{self.server.base_url}/api/v1/materials/{self.mat_pub.pk}/", headers=h, timeout=10)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["id"], self.mat_pub.pk)
        self.assertTrue(bool(data.get("updated_at")))
        self.assertTrue(bool(data.get("version_token")))

        # Citations: BibTeX, GB/T 7714, APA
        citations = data.get("citations") or {}
        self.assertIn("@article", citations.get("bibtex", ""))
        self.assertIn("Cavity QED Nonlinearity", citations.get("gbt7714", ""))
        self.assertIn("10.1364/OPTICA.2025.00101", citations.get("apa", ""))

        # Annotations
        annots = (
            data.get("annotations")
            or requests.get(
                f"{self.server.base_url}/api/v1/materials/{self.mat_pub.pk}/annotations/", headers=h, timeout=10
            ).json()
        )
        if isinstance(annots, dict):
            annots = _extract_list(annots, "annotations")
        self.assertTrue(any("Eq. 4" in a["body"] for a in annots))

        # Relations filtered via accessible_materials: mat_bin visible, mat_secret hidden!
        rels_data = data.get("relations")
        if rels_data is None:
            rels_resp = requests.get(
                f"{self.server.base_url}/api/v1/materials/{self.mat_pub.pk}/relations/", headers=h, timeout=10
            )
            self.assertEqual(rels_resp.status_code, 200)
            rels_data = _extract_list(rels_resp.json(), "relations")
        serialized_rels = json.dumps(rels_data)
        self.assertIn("Oscilloscope Raw Trace", serialized_rels)
        self.assertNotIn("Confidential Quantum Key", serialized_rels)
        rel_items = rels_data if isinstance(rels_data, list) else _extract_list(rels_data, "relations")
        self.assertGreaterEqual(len(rel_items), 1)
        related_material_ids: set[int] = set()
        for rel in rel_items:
            if not isinstance(rel, dict):
                continue
            found_explicit = False
            for id_key in ("material_id", "source_material_id", "target_material_id", "related_material_id"):
                val = rel.get(id_key)
                if isinstance(val, int):
                    related_material_ids.add(val)
                    found_explicit = True
            for nested_key in ("material", "source", "target", "related_material"):
                nested = rel.get(nested_key)
                if isinstance(nested, dict) and isinstance(nested.get("id"), int):
                    related_material_ids.add(nested["id"])
                    found_explicit = True
            if not found_explicit and isinstance(rel.get("id"), int):
                related_material_ids.add(rel["id"])
        self.assertNotIn(self.mat_secret.pk, related_material_ids)

    def test_tier1_and_tier2_extracted_text_slice_pagination(self) -> None:
        base = self.server.base_url
        h = {"Authorization": f"Bearer {self.read_token}"}
        url = f"{base}/api/v1/materials/{self.mat_pub.pk}/text/"

        # Tier 1: Paginate through full extracted text
        collected = []
        offset = 0
        limit = 1200
        while True:
            r = requests.get(url, headers=h, params={"offset": offset, "limit": limit}, timeout=10)
            self.assertEqual(r.status_code, 200)
            payload = r.json()
            self.assertEqual(payload["total_length"], len(self.long_text))
            self.assertIn("truncated_at_extraction", payload)
            chunk = payload["text"]
            collected.append(chunk)
            if not payload["has_more"]:
                break
            offset += len(chunk)
        self.assertEqual("".join(collected), self.long_text)

        # Tier 2: Offset >= total_length returns empty slice with has_more=false
        eof = requests.get(url, headers=h, params={"offset": len(self.long_text) + 50, "limit": 100}, timeout=10)
        self.assertEqual(eof.status_code, 200)
        self.assertEqual(eof.json()["text"], "")
        self.assertFalse(eof.json()["has_more"])

        # Tier 2: Negative offset / non-positive limit -> 400 VALIDATION_ERROR
        for bad_params in ({"offset": -1, "limit": 100}, {"offset": 0, "limit": 0}, {"offset": "abc", "limit": 10}):
            r_bad = requests.get(url, headers=h, params=bad_params, timeout=10)
            _assert_error_envelope(self, r_bad, expected_status=400, expected_code="VALIDATION_ERROR")

    def test_tier1_and_tier2_material_and_version_download_range_etag_and_x_accel(self) -> None:
        from library.models import AuditLog

        base = self.server.base_url
        h = {"Authorization": f"Bearer {self.read_token}"}
        dl_url = f"{base}/api/v1/materials/{self.mat_bin.pk}/download/"
        ver_url = f"{base}/api/v1/materials/{self.mat_bin.pk}/versions/{self.mat_bin_v1.pk}/download/"

        # Full download + ETag + Accept-Ranges + AuditLog attribution
        full = requests.get(dl_url, headers=h, timeout=10)
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.content, self.range_payload)
        self.assertEqual(full.headers.get("Accept-Ranges"), "bytes")
        etag = full.headers.get("ETag")
        self.assertTrue(bool(etag))

        ver_dl = requests.get(ver_url, headers=h, timeout=10)
        self.assertEqual(ver_dl.status_code, 200)
        self.assertEqual(ver_dl.content, self.range_payload)

        prefix = "_".join(self.read_token.split("_")[:3])
        dl_audit = AuditLog.objects.filter(
            actor=self.user, action="material.download", object_id=str(self.mat_bin.pk)
        ).first()
        self.assertIsNotNone(dl_audit)
        assert dl_audit is not None
        self.assertEqual(dl_audit.details.get("source"), "agent_api")
        self.assertEqual(dl_audit.details.get("token_prefix"), prefix)

        # Range 206 prefix + suffix + 304 ETag + If-Range mismatch 200
        r_prefix = requests.get(dl_url, headers={**h, "Range": "bytes=0-63"}, timeout=10)
        self.assertEqual(r_prefix.status_code, 206)
        self.assertEqual(r_prefix.headers.get("Content-Range"), "bytes 0-63/256")
        self.assertEqual(r_prefix.content, self.range_payload[:64])

        r_suffix = requests.get(dl_url, headers={**h, "Range": "bytes=-16"}, timeout=10)
        self.assertEqual(r_suffix.status_code, 206)
        self.assertEqual(r_suffix.headers.get("Content-Range"), "bytes 240-255/256")
        self.assertEqual(r_suffix.content, self.range_payload[-16:])

        r_304 = requests.get(dl_url, headers={**h, "If-None-Match": etag}, timeout=10)
        self.assertEqual(r_304.status_code, 304)

        r_if_range = requests.get(dl_url, headers={**h, "Range": "bytes=0-15", "If-Range": '"stale-etag"'}, timeout=10)
        self.assertEqual(r_if_range.status_code, 200)
        self.assertEqual(r_if_range.content, self.range_payload)

        # Tier 2: Invalid/unsatisfiable ranges -> 416
        for bad_range in ("bytes=999999-", "bytes=abc-def", "bytes=50-10", "bytes=-0"):
            r_416 = requests.get(dl_url, headers={**h, "Range": bad_range}, timeout=10)
            self.assertEqual(r_416.status_code, 416)
            self.assertEqual(r_416.headers.get("Content-Range"), "bytes */256")

        # X-Accel-Redirect mode via IsolatedSubprocessServer
        debug_flag = os.environ.get("DJANGO_DEBUG", "0") == "1"
        with IsolatedSubprocessServer(
            debug=debug_flag,
            extra_env={"NGINX_X_ACCEL_REDIRECT_PREFIX": "/internal-files"},
        ) as accel_srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    accel_srv,
                    """
import json
u = SeedFactory.create_user("api_accel_u", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
g = SeedFactory.create_group("API Accel Group", members=[u], created_by=u)
m, _ = SeedFactory.create_material_with_version(
    title="Accel API File",
    uploaded_by=u,
    groups=[g],
    file_name="accel.bin",
    file_bytes=b"0123456789ABCDEF" * 8,
)
print(json.dumps({"username": u.username, "mat_id": m.pk}))
""",
                )
            )
            accel_tok = _create_pat_via_ui(accel_srv, seeded["username"], name="Accel Token", scopes=("read",))
            r_accel = requests.get(
                f"{accel_srv.base_url}/api/v1/materials/{seeded['mat_id']}/download/",
                headers={"Authorization": f"Bearer {accel_tok}"},
                timeout=10,
            )
            self.assertEqual(r_accel.status_code, 200)
            self.assertEqual(r_accel.content, b"")
            self.assertTrue(r_accel.headers.get("X-Accel-Redirect", "").startswith("/internal-files/objects/"))
            self.assertEqual(r_accel.headers.get("Accept-Ranges"), "bytes")

    def test_tier1_projects_tree_workspace_starred_recent_saved_filters_and_publications(self) -> None:
        base = self.server.base_url
        h = {"Authorization": f"Bearer {self.read_token}"}

        # 1) Project tree
        tree = requests.get(f"{base}/api/v1/projects/{self.grp.pk}/tree/", headers=h, timeout=10)
        self.assertEqual(tree.status_code, 200)
        tree_text = json.dumps(tree.json(), ensure_ascii=False)
        self.assertIn("2026 Experiments", tree_text)
        self.assertIn("Sub-Cavity", tree_text)

        # 2) Workspace starred & recent
        starred = requests.get(f"{base}/api/v1/workspace/starred/", headers=h, timeout=10)
        self.assertEqual(starred.status_code, 200)
        starred_ids = [m["id"] for m in _extract_list(starred.json(), "materials")]
        self.assertIn(self.mat_pub.pk, starred_ids)
        self.assertNotIn(self.mat_bin.pk, starred_ids)

        recent = requests.get(f"{base}/api/v1/workspace/recent/", headers=h, timeout=10)
        self.assertEqual(recent.status_code, 200)
        recent_json = recent.json()
        recent_ids = [entry["material"]["id"] for entry in recent_json.get("personal_items", [])]
        self.assertIn(self.mat_bin.pk, recent_ids)
        self.assertNotIn(self.mat_secret.pk, recent_ids)
        self.assertNotIn(
            self.mat_secret.pk,
            [entry["material"]["id"] for entry in recent_json.get("team_accesses", [])],
        )
        self.assertNotIn(
            self.mat_secret.pk,
            [entry["id"] for entry in recent_json.get("team_updates", [])],
        )

        # 3) Saved filters (own only, never other_user's)
        filters = requests.get(f"{base}/api/v1/filters/saved/", headers=h, timeout=10)
        self.assertEqual(filters.status_code, 200)
        f_names = [f["name"] for f in _extract_list(filters.json(), "filters", "saved_filters")]
        self.assertIn("2025 Photonics", f_names)
        self.assertNotIn("Other User Private Filter", f_names)

        # 4) Publications + batch citation export
        pubs = requests.get(
            f"{base}/api/v1/publications/",
            headers=h,
            params={"ids": f"{self.mat_pub.pk},{self.mat_secret.pk}"},
            timeout=10,
        )
        # Either filters out unauthorized mat_secret OR returns 404 NOT_FOUND on batch ids containing concealed item;
        # either way mat_secret MUST NEVER appear in response.
        self.assertIn(pubs.status_code, (200, 404))
        self.assertNotIn("Confidential Quantum Key", pubs.text)
        self.assertNotIn("10.9999/secret", pubs.text)

        pubs_ok = requests.get(
            f"{base}/api/v1/publications/",
            headers=h,
            params={"ids": str(self.mat_pub.pk)},
            timeout=10,
        )
        self.assertEqual(pubs_ok.status_code, 200)
        self.assertIn("Cavity QED Nonlinearity", pubs_ok.text)
        self.assertIn("10.1364/OPTICA.2025.00101", pubs_ok.text)


if __name__ == "__main__":
    unittest.main()
