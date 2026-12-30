from __future__ import annotations

from datetime import timedelta
import io
import json
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    Folder,
    FolderTemplate,
    GroupMembership,
    Journal,
    Material,
    MaterialVersion,
    Notification,
    PersonalAccessToken,
    PublicationMetadata,
    UserAccountState,
)
from library.services.notifications import dispatch_review_deadline_alerts
from library.services.stats import build_research_stats
from library.views.search import bump_facet_catalog_version

User = get_user_model()


def _make_user(username: str, *, security_role=UserAccountState.SecurityRole.STANDARD, is_staff=False):
    user = User.objects.create_user(username=username, password="pw", is_staff=is_staff)
    UserAccountState.objects.create(user=user, must_change_password=False, security_role=security_role)
    return user


class TrackEDeadlineAlertsAndMaintenanceTests(TestCase):
    def setUp(self):
        self.uploader = _make_user("dl_uploader")
        self.reviewer = _make_user("dl_reviewer")
        self.ops = _make_user("dl_ops", security_role=UserAccountState.SecurityRole.OPS_ADMIN, is_staff=True)
        self.auditor = _make_user("dl_aud", security_role=UserAccountState.SecurityRole.AUDITOR, is_staff=True)

        self.grp_active = ArchiveGroup.objects.create(name="Active DL", is_active=True, is_public=False)
        self.grp_inactive = ArchiveGroup.objects.create(name="Inactive DL", is_active=False, is_public=False)
        for u in (self.uploader, self.reviewer, self.ops, self.auditor):
            GroupMembership.objects.create(user=u, group=self.grp_active, role=GroupMembership.Role.CONTRIBUTOR)
            self.grp_active.members.add(u)
        GroupMembership.objects.create(
            user=self.uploader, group=self.grp_inactive, role=GroupMembership.Role.CONTRIBUTOR
        )
        self.grp_inactive.members.add(self.uploader)

        self.f_active = Folder.objects.create(group=self.grp_active, name="Dir", created_by=self.uploader)
        self.f_inactive = Folder.objects.create(group=self.grp_inactive, name="InDir", created_by=self.uploader)
        self.today = timezone.localdate()

    def test_due_soon_vs_overdue_recipient_matrix_inactive_group_and_restricted_roles(self):
        # 1. Due soon with assigned_reviewer -> notifies reviewer only
        mat_soon = Material.objects.create(
            title="Soon Mat",
            folder=self.f_active,
            uploaded_by=self.uploader,
            assigned_reviewer=self.reviewer,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            due_date=self.today + timedelta(days=1),
        )
        mat_soon.groups.add(self.grp_active)

        # 2. Overdue with both reviewer & uploader -> notifies both
        mat_overdue = Material.objects.create(
            title="Overdue Mat",
            folder=self.f_active,
            uploaded_by=self.uploader,
            assigned_reviewer=self.reviewer,
            lifecycle_status=Material.LifecycleStatus.DRAFT,
            due_date=self.today - timedelta(days=2),
        )
        mat_overdue.groups.add(self.grp_active)

        # 3. Overdue in inactive group -> skipped
        mat_inact = Material.objects.create(
            title="Inactive Group Mat",
            folder=self.f_inactive,
            uploaded_by=self.uploader,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            due_date=self.today - timedelta(days=3),
        )
        mat_inact.groups.add(self.grp_inactive)

        # 4. Assigned to OPS_ADMIN -> restricted role excluded
        mat_ops = Material.objects.create(
            title="Restricted Reviewer Mat",
            folder=self.f_active,
            uploaded_by=self.ops,
            assigned_reviewer=self.ops,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            due_date=self.today + timedelta(days=1),
        )
        mat_ops.groups.add(self.grp_active)

        # 5. Already approved -> excluded
        mat_done = Material.objects.create(
            title="Approved Mat",
            folder=self.f_active,
            uploaded_by=self.uploader,
            assigned_reviewer=self.reviewer,
            lifecycle_status=Material.LifecycleStatus.APPROVED,
            due_date=self.today - timedelta(days=1),
        )
        mat_done.groups.add(self.grp_active)

        # Dry run creates 0 rows
        dry_res = dispatch_review_deadline_alerts(due_soon_days=3, dry_run=True)
        self.assertEqual(Notification.objects.count(), 0)
        self.assertEqual(dry_res["created"], 3)

        # Live run creates exactly 3 notifications (1 due_soon + 2 overdue)
        res1 = dispatch_review_deadline_alerts(due_soon_days=3, dry_run=False)
        self.assertEqual(res1["created"], 3)
        self.assertEqual(
            Notification.objects.filter(kind=Notification.Kind.REVIEW_DUE_SOON, recipient=self.reviewer).count(), 1
        )
        self.assertEqual(Notification.objects.filter(kind=Notification.Kind.REVIEW_OVERDUE).count(), 2)
        self.assertEqual(Notification.objects.filter(recipient=self.ops).count(), 0)
        self.assertFalse(Notification.objects.filter(material=mat_inact).exists())
        self.assertFalse(Notification.objects.filter(material=mat_done).exists())

        # Second run is idempotent via dedup_key
        res2 = dispatch_review_deadline_alerts(due_soon_days=3, dry_run=False)
        self.assertEqual(res2["created"], 0)
        self.assertGreaterEqual(res2["skipped"], 3)

    def test_savepoint_integrity_error_resilience_and_run_maintenance_json(self):
        mat1 = Material.objects.create(
            title="SP One",
            folder=self.f_active,
            uploaded_by=self.uploader,
            assigned_reviewer=self.reviewer,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            due_date=self.today + timedelta(days=1),
        )
        mat1.groups.add(self.grp_active)
        mat2 = Material.objects.create(
            title="SP Two",
            folder=self.f_active,
            uploaded_by=self.uploader,
            assigned_reviewer=self.reviewer,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            due_date=self.today + timedelta(days=2),
        )
        mat2.groups.add(self.grp_active)

        orig_create = Notification.objects.create
        calls = {"n": 0}

        def _flaky_create(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise IntegrityError("simulated dedup collision")
            return orig_create(*args, **kwargs)

        with patch.object(Notification.objects, "create", side_effect=_flaky_create):
            res = dispatch_review_deadline_alerts(due_soon_days=3, dry_run=False)
        self.assertEqual(res["created"], 1)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(Notification.objects.count(), 1)

        # run_maintenance --skip-deadline-alerts vs normal --json
        buf_skip = io.StringIO()
        call_command("run_maintenance", "--skip-deadline-alerts", "--json", stdout=buf_skip)
        skip_payload = json.loads(buf_skip.getvalue())
        self.assertEqual(skip_payload["review_deadline_alerts_created"], 0)
        self.assertIn("expired_user_sessions", skip_payload)

        buf_run = io.StringIO()
        call_command("run_maintenance", "--json", stdout=buf_run)
        run_payload = json.loads(buf_run.getvalue())
        self.assertEqual(run_payload["review_deadline_alerts_created"], 1)
        self.assertIn("review_deadline_alerts_skipped", run_payload)


@override_settings(MEILI_ENABLED=False)
class TrackEResearchStatsAndHtmlTests(TestCase):
    def setUp(self):
        self.user = _make_user("stats_u1")
        self.outsider = _make_user("stats_u2")
        self.tpl = FolderTemplate.objects.create(
            name="Standard Deliverable",
            structure_json=[{"name": "Deliverable", "required": True}],
            created_by=self.user,
            is_active=True,
        )
        self.groups = []
        for idx in range(13):
            g = ArchiveGroup.objects.create(name=f"Stats Group {idx:02d}", is_active=True, is_public=False)
            GroupMembership.objects.create(user=self.user, group=g, role=GroupMembership.Role.CONTRIBUTOR)
            g.members.add(self.user)
            f = Folder.objects.create(group=g, name="Deliverable", template=self.tpl, created_by=self.user)
            self.groups.append((g, f))

        self.secret_grp = ArchiveGroup.objects.create(
            name="Secret Stats Lab",
            is_active=True,
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
        )
        GroupMembership.objects.create(user=self.outsider, group=self.secret_grp, role=GroupMembership.Role.CONTRIBUTOR)
        self.secret_grp.members.add(self.outsider)
        self.secret_folder = Folder.objects.create(group=self.secret_grp, name="SecRoot", created_by=self.outsider)

        j1 = Journal.objects.create(name="Nature", cas_partition="1区", ccf_rank="A")
        j2 = Journal.objects.create(name="Sensors", cas_partition="Q3", ccf_rank="C")

        # Accessible publications across years
        m1 = Material.objects.create(
            title="Pub 2024",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.groups[0][1],
            uploaded_by=self.user,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            due_date=timezone.localdate() - timedelta(days=1),
        )
        m1.groups.add(self.groups[0][0])
        PublicationMetadata.objects.create(
            material=m1,
            authors="Alice",
            author_role=PublicationMetadata.AuthorRole.FIRST,
            journal=j1,
            publication_year=2024,
        )

        m2 = Material.objects.create(
            title="Pub 2020",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.groups[1][1],
            uploaded_by=self.user,
            lifecycle_status=Material.LifecycleStatus.DRAFT,
            due_date=timezone.localdate() + timedelta(days=1),
        )
        m2.groups.add(self.groups[1][0])
        PublicationMetadata.objects.create(
            material=m2,
            authors="Bob",
            author_role=PublicationMetadata.AuthorRole.CORRESPONDING,
            journal=j2,
            publication_year=2020,
        )

        # Secret publication that MUST NEVER enter stats for self.user
        m_sec = Material.objects.create(
            title="Secret 2024",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.secret_folder,
            uploaded_by=self.outsider,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            due_date=timezone.localdate() - timedelta(days=5),
        )
        m_sec.groups.add(self.secret_grp)
        PublicationMetadata.objects.create(
            material=m_sec,
            authors="Secret",
            author_role=PublicationMetadata.AuthorRole.FIRST,
            journal=j1,
            publication_year=2024,
        )

    def test_sql_budget_13_groups_year_scope_and_cache_invalidation(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            stats_all = build_research_stats(self.user)
        self.assertLessEqual(len(ctx.captured_queries), 12)
        self.assertEqual(len(stats_all["groups"]), 13)
        self.assertEqual(stats_all["template_completeness"]["total_groups_with_templates"], 13)
        self.assertEqual(stats_all["overview"]["total_publications"], 2)

        # year_from/year_to narrows publication totals, NOT review_sla (m1 overdue + m2 due_soon stay counted!)
        stats_2024 = build_research_stats(self.user, year_from=2024, year_to=2024)
        self.assertEqual(stats_2024["overview"]["total_publications"], 1)
        self.assertEqual(stats_2024["review_sla"]["overdue_count"], 1)
        self.assertEqual(stats_2024["review_sla"]["due_soon_count"], 1)

        # Cache hit when TESTING=False & RESEARCH_STATS_CACHE_TTL=900, invalidated by bump_facet_catalog_version
        with override_settings(TESTING=False, RESEARCH_STATS_CACHE_TTL=900):
            first = build_research_stats(self.user)
            self.assertEqual(first["overview"]["total_publications"], 2)
            with CaptureQueriesContext(connection) as cached_ctx:
                second = build_research_stats(self.user)
            self.assertEqual(len(cached_ctx.captured_queries), 0)
            self.assertEqual(second["overview"]["total_publications"], 2)

            # Add new pub and bump version -> cache miss & updated count
            m3 = Material.objects.create(
                title="Pub 2025",
                record_type=Material.RecordType.PUBLICATION,
                folder=self.groups[2][1],
                uploaded_by=self.user,
            )
            m3.groups.add(self.groups[2][0])
            PublicationMetadata.objects.create(material=m3, publication_year=2025)
            bump_facet_catalog_version()
            refreshed = build_research_stats(self.user)
            self.assertEqual(refreshed["overview"]["total_publications"], 3)

    @override_settings(TESTING=False, RESEARCH_STATS_CACHE_TTL=900)
    def test_warm_stats_do_not_cross_roles_or_token_scope(self):
        from library.services.stats import StatsGroupNotFoundError

        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        token, _ = PersonalAccessToken.create_token(
            user=self.user, name="one-project", scopes=["read"], allowed_groups=[self.groups[0][0]]
        )
        bump_facet_catalog_version()
        self.assertEqual(build_research_stats(self.user)["overview"]["total_publications"], 3)
        build_research_stats(self.user, group_id=self.secret_grp.pk)
        self.assertEqual(build_research_stats(self.user, token=token)["overview"]["total_publications"], 1)
        with self.assertRaises(StatsGroupNotFoundError):
            build_research_stats(self.user, group_id=self.secret_grp.pk, token=token)

        for staff, role in (
            (False, UserAccountState.SecurityRole.STANDARD),
            (True, UserAccountState.SecurityRole.AUDITOR),
            (True, UserAccountState.SecurityRole.OPS_ADMIN),
        ):
            with self.subTest(staff=staff, role=role):
                self.user.is_staff = staff
                self.user.save(update_fields=["is_staff"])
                UserAccountState.objects.filter(user=self.user).update(security_role=role)
                current = User.objects.get(pk=self.user.pk)
                with self.assertRaises(StatsGroupNotFoundError):
                    build_research_stats(current, group_id=self.secret_grp.pk)
                visible = build_research_stats(current)
                self.assertEqual(visible["overview"]["total_publications"], 2)
                self.assertNotIn(self.secret_grp.pk, {group["id"] for group in visible["groups"]})

    def test_stats_web_api_acl_pat_csp_and_aria_current_parity(self):
        self.client.force_login(self.user)
        stats_resp = self.client.get(reverse("research_stats"))
        self.assertEqual(stats_resp.status_code, 200)
        html = stats_resp.content.decode("utf-8")
        # Native SVG charts present with Strict CSP hygiene (no inline style="..." attrs!)
        self.assertIn("<svg", html)
        self.assertIsNone(re.search(r"<svg[^>]*\bstyle=", html, re.IGNORECASE))
        self.assertNotIn('style="width:', html)
        # Single aria-current="page" on /publications/stats/ and /publications/match-pdfs/
        self.assertEqual(html.count('aria-current="page"'), 1)

        match_resp = self.client.get(reverse("publications_match_pdfs"))
        self.assertEqual(match_resp.status_code, 200)
        self.assertEqual(match_resp.content.decode("utf-8").count('aria-current="page"'), 1)

        # Secret group returns 404 on Web
        self.assertEqual(
            self.client.get(reverse("research_stats"), {"group": str(self.secret_grp.pk)}).status_code, 404
        )

        # PAT scoped API checks
        _, raw_pat = PersonalAccessToken.create_token(
            user=self.user,
            name="stats-pat",
            scopes=["read"],
            allowed_groups=[self.groups[0][0]],
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        self.client.logout()
        auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}
        api_url = reverse("agent_api:research_stats")

        r_ok = self.client.get(api_url, **auth)
        self.assertEqual(r_ok.status_code, 200)
        # Token restricted to groups[0] -> only 1 pub visible!
        self.assertEqual(r_ok.json()["overview"]["total_publications"], 1)

        # Group outside token scope or secret group -> 404
        self.assertEqual(self.client.get(api_url, {"group": str(self.groups[1][0].pk)}, **auth).status_code, 404)
        self.assertEqual(self.client.get(api_url, {"group": str(self.secret_grp.pk)}, **auth).status_code, 404)

        # Invalid year range / non-int group -> 400
        self.assertEqual(self.client.get(api_url, {"year_from": "2025", "year_to": "2020"}, **auth).status_code, 400)
        self.assertEqual(self.client.get(api_url, {"group": "abc"}, **auth).status_code, 400)

        # Web invalid year_from > year_to renders 200 with filter_error; non-int group -> 404
        self.client.force_login(self.user)
        r_web_err = self.client.get(reverse("research_stats"), {"year_from": "2025", "year_to": "2020"})
        self.assertEqual(r_web_err.status_code, 200)
        self.assertEqual(self.client.get(reverse("research_stats"), {"group": "not-an-int"}).status_code, 404)

        # User with 0 accessible groups exercises _empty_stats_payload
        lonely = _make_user("stats_lonely")
        empty_stats = build_research_stats(lonely)
        self.assertEqual(empty_stats["overview"]["total_publications"], 0)
        self.assertEqual(empty_stats["groups"], [])

        # Direct service validation & group-not-found checks
        from library.services.stats import StatsGroupNotFoundError, StatsValidationError

        with self.assertRaises(StatsValidationError):
            build_research_stats(self.user, group_id="abc")
        with self.assertRaises(StatsValidationError):
            build_research_stats(self.user, year_from=1800)
        with self.assertRaises(StatsValidationError):
            build_research_stats(self.user, year_to=2500)
        with self.assertRaises(StatsValidationError):
            build_research_stats(self.user, year_from=2025, year_to=2020)
        with self.assertRaises(StatsGroupNotFoundError):
            build_research_stats(self.user, group_id=self.secret_grp.pk)


class TrackEOidcLdapAndArchivesEdgeTests(TestCase):
    def test_ldap_ber_filter_response_parsing_and_oidc_jwks_selection(self):
        from unittest.mock import MagicMock

        from library.services import oidc_ldap

        # BER length encoding/decoding (>127 multi-byte + errors)
        short_len = oidc_ldap._ber_len(5)
        long_len = oidc_ldap._ber_len(300)
        self.assertEqual(oidc_ldap._ber_read_len(short_len, 0), (5, 1))
        self.assertEqual(oidc_ldap._ber_read_len(long_len, 0), (300, 3))
        with self.assertRaises(oidc_ldap.LDAPAuthError):
            oidc_ldap._ber_read_len(b"\x80", 0)
        with self.assertRaises(oidc_ldap.LDAPAuthError):
            oidc_ldap._ber_read_len(b"\x84\x00", 0)

        # _recv_ldap_message across fragmented recv chunks + errors
        pkt = oidc_ldap._build_ldap_bind_request("cn=admin", "secret", message_id=1)
        chunks = [pkt[:2], pkt[2:]]
        fake_sock = MagicMock()
        fake_sock.recv.side_effect = chunks
        self.assertEqual(oidc_ldap._recv_ldap_message(fake_sock), pkt)

        long_payload = b"x" * 130
        long_pkt = oidc_ldap._ber_tlv(0x30, long_payload)
        sock_long = MagicMock()
        sock_long.recv.side_effect = [long_pkt[:3], long_pkt[3:]]
        self.assertEqual(oidc_ldap._recv_ldap_message(sock_long), long_pkt)

        sock_eof = MagicMock()
        sock_eof.recv.return_value = b""
        with self.assertRaises(oidc_ldap.LDAPAuthError):
            oidc_ldap._recv_ldap_message(sock_eof)

        sock_indef = MagicMock()
        sock_indef.recv.return_value = b"\x30\x80"
        with self.assertRaises(oidc_ldap.LDAPAuthError):
            oidc_ldap._recv_ldap_message(sock_indef)

        # Filter encoding (&, |, !, wildcard, presence, escaped hex, syntax errors)
        f_comp = oidc_ldap._encode_ldap_filter("(&(uid=alice*smith*01)(|(mail=*)(!(cn=\\5cadmin))))")
        self.assertTrue(f_comp.startswith(b"\xa0"))
        for bad_filter in ("()", "(&(a=1)", "(uid)", "(=val)", "(!(a=1)(b=2))"):
            with self.assertRaises(oidc_ldap.LDAPAuthError):
                oidc_ldap._encode_ldap_filter(bad_filter)

        # Search request + BindResponse + SearchResultEntry / Done / Ref parsing
        s_req = oidc_ldap._build_ldap_search_request("dc=example,dc=org", "(uid=alice)")
        self.assertTrue(s_req.startswith(b"\x30"))

        msg_id = oidc_ldap._ber_tlv(0x02, b"\x01")
        bind_ok = oidc_ldap._ber_tlv(0x30, msg_id + oidc_ldap._ber_tlv(0x61, oidc_ldap._ber_tlv(0x0A, b"\x00")))
        self.assertEqual(oidc_ldap._parse_ldap_bind_result(bind_ok), 0)
        with self.assertRaises(oidc_ldap.LDAPAuthError):
            oidc_ldap._parse_ldap_bind_result(b"\x30\x00")

        entry_pkt = oidc_ldap._ber_tlv(0x30, msg_id + oidc_ldap._ber_tlv(0x64, oidc_ldap._ber_tlv(0x04, b"uid=a")))
        done_pkt = oidc_ldap._ber_tlv(0x30, msg_id + oidc_ldap._ber_tlv(0x65, oidc_ldap._ber_tlv(0x0A, b"\x00")))
        ref_pkt = oidc_ldap._ber_tlv(0x30, msg_id + oidc_ldap._ber_tlv(0x73, b""))
        self.assertEqual(oidc_ldap._parse_ldap_search_response(entry_pkt), ("entry", "uid=a"))
        self.assertEqual(oidc_ldap._parse_ldap_search_response(done_pkt), ("done", 0))
        self.assertEqual(oidc_ldap._parse_ldap_search_response(ref_pkt), ("ref", ""))

        # OIDC allowed algorithms & JWKS filtering & cache
        with override_settings(OIDC_ALLOWED_ALGS="RS256, HS256, ES256"):
            self.assertEqual(oidc_ldap._allowed_oidc_algorithms(), ["RS256", "ES256"])
        with override_settings(OIDC_ALLOWED_ALGS="HS256,none"):
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap._allowed_oidc_algorithms()

        keys = [
            "not-a-dict",
            {"kty": "oct", "kid": "k1"},
            {"kty": "RSA", "use": "enc", "kid": "k1"},
            {"kty": "RSA", "use": "sig", "alg": "PS256", "kid": "k1"},
            {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": "other"},
            {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": "k1"},
        ]
        matched = oidc_ldap._select_matching_jwks(keys, kid="k1", alg="RS256")
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["kid"], "k1")

        with patch("library.services.oidc_ldap._http_json", return_value={"keys": matched}) as mock_get:
            jwks = oidc_ldap._fetch_oidc_jwks("https://idp.example.invalid/jwks.json", force_refresh=True)
            self.assertEqual(len(jwks["keys"]), 1)
            # Second call hits cache
            jwks_cached = oidc_ldap._fetch_oidc_jwks("https://idp.example.invalid/jwks.json")
            self.assertEqual(jwks_cached["keys"][0]["kid"], "k1")
            self.assertEqual(mock_get.call_count, 1)

    def test_archive_cli_reader_and_member_content_types(self):
        from pathlib import Path
        import subprocess
        from unittest.mock import MagicMock

        from library.services import archives as arc

        with self.assertRaises(ValueError):
            arc._read_cli_member_bytes(Path("/tmp/x.7z"), "7z", "bad*.txt", max_single_size=1024)

        mock_proc = MagicMock()
        mock_proc.stdout = io.BytesIO(b"hello-archive")
        mock_proc.communicate.return_value = (b"", b"")
        mock_proc.returncode = 0
        mock_proc.poll.return_value = 0
        with (
            patch("library.services.archives.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
            patch("library.services.archives.subprocess.Popen", return_value=mock_proc),
        ):
            data = arc._read_cli_member_bytes(Path("/tmp/x.7z"), "7z", "readme.txt", max_single_size=1024)
            self.assertEqual(data, b"hello-archive")

        mock_big = MagicMock()
        mock_big.stdout = io.BytesIO(b"x" * 100)
        mock_big.poll.return_value = None
        with (
            patch("library.services.archives.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
            patch("library.services.archives.subprocess.Popen", return_value=mock_big),
        ):
            with self.assertRaises(ValueError):
                arc._read_cli_member_bytes(Path("/tmp/x.7z"), "7z", "huge.txt", max_single_size=10)

        mock_nf = MagicMock()
        mock_nf.stdout = io.BytesIO(b"")
        mock_nf.communicate.return_value = (b"", b"Not found")
        mock_nf.returncode = 1
        mock_nf.poll.return_value = 0
        with (
            patch(
                "library.services.archives.shutil.which",
                side_effect=lambda name: "/usr/bin/bsdtar" if name == "bsdtar" else None,
            ),
            patch("library.services.archives.subprocess.Popen", return_value=mock_nf),
        ):
            with self.assertRaises(FileNotFoundError):
                arc._read_cli_member_bytes(Path("/tmp/x.rar"), "rar", "missing.txt", max_single_size=1024)

        mock_to = MagicMock()
        mock_to.stdout = io.BytesIO(b"")
        mock_to.communicate.side_effect = [subprocess.TimeoutExpired("7z", 1), (b"", b"")]
        mock_to.poll.return_value = 0
        with (
            patch(
                "library.services.archives.shutil.which",
                side_effect=lambda name: "/usr/bin/7z" if name == "7z" else None,
            ),
            patch("library.services.archives.subprocess.Popen", return_value=mock_to),
        ):
            with self.assertRaises(ValueError):
                arc._read_cli_member_bytes(Path("/tmp/x.7z"), "7z", "slow.txt", max_single_size=1024)

        with patch("library.services.archives.shutil.which", return_value=None):
            with self.assertRaises(ValueError):
                arc._read_cli_member_bytes(Path("/tmp/x.7z"), "7z", "a.txt", max_single_size=1024)

        # _content_type_for_member branches
        self.assertEqual(arc._content_type_for_member("a.pdf", b"%PDF-1.4", download=True), "application/octet-stream")
        self.assertEqual(arc._content_type_for_member("a.pdf", b"%PDF-1.4", download=False), "application/pdf")
        self.assertEqual(arc._content_type_for_member("a.pdf", b"notpdf", download=False), "application/octet-stream")
        self.assertEqual(
            arc._content_type_for_member("bad.png", b"corrupt", download=False), "application/octet-stream"
        )
        self.assertEqual(
            arc._content_type_for_member("app.html", b"<html/>", download=False), "text/plain; charset=utf-8"
        )

    def test_ldap_socket_bind_and_oidc_claims_userinfo_autocreate(self):
        from unittest.mock import MagicMock

        from library.models import ExternalIdentity
        from library.services import oidc_ldap

        # _open_stdlib_ldap_socket & _ldap_simple_bind
        with self.assertRaises(oidc_ldap.LDAPAuthError):
            oidc_ldap._open_stdlib_ldap_socket("http://ldap.example.invalid")

        self.assertFalse(oidc_ldap._ldap_simple_bind("ldap://ldap.example.invalid", "", "pw"))
        self.assertFalse(oidc_ldap._ldap_simple_bind("ldap://ldap.example.invalid", "uid=a", "pw\x00"))

        msg_id = oidc_ldap._ber_tlv(0x02, b"\x01")
        bind_ok_pkt = oidc_ldap._ber_tlv(0x30, msg_id + oidc_ldap._ber_tlv(0x61, oidc_ldap._ber_tlv(0x0A, b"\x00")))
        fake_sock = MagicMock()
        fake_sock.recv.return_value = bind_ok_pkt
        with (
            patch.dict("sys.modules", {"ldap3": None}),
            patch("library.services.oidc_ldap._open_stdlib_ldap_socket", return_value=(fake_sock, bytearray())),
        ):
            self.assertTrue(oidc_ldap._ldap_simple_bind("ldap://ldap.example.invalid", "uid=a", "pw"))

        # _open_stdlib_ldap_socket StartTLS failure branch
        tls_fail_pkt = oidc_ldap._ber_tlv(0x30, msg_id + oidc_ldap._ber_tlv(0x78, oidc_ldap._ber_tlv(0x0A, b"\x01")))
        tls_sock = MagicMock()
        tls_sock.recv.return_value = tls_fail_pkt
        with (
            override_settings(LDAP_STARTTLS=True),
            patch("library.services.oidc_ldap.socket.create_connection", return_value=tls_sock),
        ):
            with self.assertRaises(oidc_ldap.LDAPAuthError):
                oidc_ldap._open_stdlib_ldap_socket("ldap://ldap.example.invalid")

        # verify_and_extract_oidc_claims: nonce mismatch, userinfo sub mismatch, userinfo merge
        endpoints = {
            "issuer": "https://idp.example.invalid",
            "jwks_uri": "https://idp.example.invalid/jwks",
            "userinfo_endpoint": "https://idp.example.invalid/userinfo",
        }
        with (
            patch("library.services.oidc_ldap.get_oidc_endpoints", return_value=endpoints),
            patch(
                "library.services.oidc_ldap._verify_oidc_id_token",
                return_value={"sub": "s1", "iss": "https://idp.example.invalid", "nonce": "n1"},
            ),
        ):
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap.fetch_oidc_claims({"id_token": ""})
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap.fetch_oidc_claims(
                    {"id_token": "a.b.c", "access_token": "tok"},
                    expected_nonce="wrong",
                )
            with patch("library.services.oidc_ldap._http_json", return_value={"sub": "other"}):
                with self.assertRaises(oidc_ldap.OIDCAuthError):
                    oidc_ldap.fetch_oidc_claims(
                        {"id_token": "a.b.c", "access_token": "tok"},
                        expected_nonce="n1",
                    )
            with patch(
                "library.services.oidc_ldap._http_json",
                return_value={"sub": "s1", "name": "Alice", "email": "alice@example.org"},
            ):
                merged = oidc_ldap.fetch_oidc_claims(
                    {"id_token": "a.b.c", "access_token": "tok"},
                    expected_nonce="n1",
                )
                self.assertEqual(merged["name"], "Alice")
                self.assertEqual(merged["email"], "alice@example.org")

        # resolve_oidc_user: missing sub/iss -> None, inactive user -> None, auto-create with username collision
        self.assertIsNone(oidc_ldap.resolve_oidc_user({"sub": "", "iss": "https://idp.example.invalid"}))
        inactive = _make_user("oidc_inactive")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        ExternalIdentity.objects.create(
            provider="oidc",
            issuer="https://idp.example.invalid",
            subject="sub-inact",
            user=inactive,
        )
        self.assertIsNone(oidc_ldap.resolve_oidc_user({"sub": "sub-inact", "iss": "https://idp.example.invalid"}))

        _make_user("dup_oidc")
        with override_settings(OIDC_AUTO_CREATE_USER=True):
            created_u = oidc_ldap.resolve_oidc_user(
                {
                    "sub": "sub-new-1",
                    "iss": "https://idp.example.invalid",
                    "preferred_username": "dup_oidc",
                    "email": "new@example.org",
                }
            )
            self.assertIsNotNone(created_u)
            self.assertNotEqual(created_u.username, "dup_oidc")

    def test_material_lifecycle_and_cross_group_move_api_matrix(self):
        from library.views._helpers import _version_token

        u = _make_user("gov_api_user")
        other = _make_user("gov_api_other")
        grp1 = ArchiveGroup.objects.create(name="GovGrp1", is_active=True, is_public=False)
        grp_pub = ArchiveGroup.objects.create(name="GovGrpPub", is_active=True, is_public=True)
        grp_secret = ArchiveGroup.objects.create(name="GovGrpSecret", is_active=True, is_public=False)
        GroupMembership.objects.create(user=u, group=grp1, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=u, group=grp_pub, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=other, group=grp1, role=GroupMembership.Role.CONTRIBUTOR)
        grp1.members.add(u, other)
        grp_pub.members.add(u)
        f1 = Folder.objects.create(group=grp1, name="GovF1", created_by=u)
        f_pub = Folder.objects.create(group=grp_pub, name="GovFPub", created_by=u)
        mat = Material.objects.create(title="Gov Mat", folder=f1, uploaded_by=u)
        mat.groups.add(grp1)
        mat_ro = Material.objects.create(title="Gov RO Mat", folder=f1, uploaded_by=other, is_locked=True)
        mat_ro.groups.add(grp1)
        mat_sec = Material.objects.create(title="Gov Secret Mat", uploaded_by=other)
        mat_sec.groups.add(grp_secret)

        _, raw_pat = PersonalAccessToken.create_token(user=u, name="gov-pat", scopes=["read", "write"])
        auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}
        _, raw_other_pat = PersonalAccessToken.create_token(user=other, name="gov-other-pat", scopes=["read", "write"])
        auth_other = {"HTTP_AUTHORIZATION": f"Bearer {raw_other_pat}"}

        # material_lifecycle: 404, 400 invalid status, 403 locked (for contributor), 409 stale, 200 ok
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_lifecycle", args=[mat_sec.pk]),
                data=json.dumps({"lifecycle_status": "in_review"}),
                content_type="application/json",
                **auth,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_lifecycle", args=[mat.pk]),
                data=json.dumps({"lifecycle_status": "not_valid"}),
                content_type="application/json",
                **auth,
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_lifecycle", args=[mat_ro.pk]),
                data=json.dumps({"lifecycle_status": Material.LifecycleStatus.IN_REVIEW}),
                content_type="application/json",
                **auth_other,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_lifecycle", args=[mat.pk]),
                data=json.dumps(
                    {
                        "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                        "expected_updated_at": "1999-01-01T00:00:00+00:00",
                    }
                ),
                content_type="application/json",
                **auth,
            ).status_code,
            409,
        )
        r_lc_ok = self.client.post(
            reverse("agent_api:material_lifecycle", args=[mat.pk]),
            data=json.dumps(
                {
                    "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                    "expected_updated_at": _version_token(mat.updated_at),
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_lc_ok.status_code, 200)
        mat.refresh_from_db()

        # material_cross_group_move: 404 mat, 404 grp, 404 folder, 409 conflict, 400 confirm_public, 200 ok
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_cross_group_move", args=[mat_sec.pk]),
                data=json.dumps({"target_group_id": grp_pub.pk}),
                content_type="application/json",
                **auth,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_cross_group_move", args=[mat.pk]),
                data=json.dumps({"target_group_id": grp_secret.pk}),
                content_type="application/json",
                **auth,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_cross_group_move", args=[mat.pk]),
                data=json.dumps({"target_group_id": grp_pub.pk, "target_folder_id": f1.pk}),
                content_type="application/json",
                **auth,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_cross_group_move", args=[mat.pk]),
                data=json.dumps(
                    {
                        "target_group_id": grp_pub.pk,
                        "target_folder_id": f_pub.pk,
                        "expected_updated_at": "1999-01-01T00:00:00+00:00",
                    }
                ),
                content_type="application/json",
                **auth,
            ).status_code,
            409,
        )
        r_pub_req = self.client.post(
            reverse("agent_api:material_cross_group_move", args=[mat.pk]),
            data=json.dumps(
                {
                    "target_group_id": grp_pub.pk,
                    "target_folder_id": f_pub.pk,
                    "expected_updated_at": _version_token(mat.updated_at),
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_pub_req.status_code, 400)
        r_mv_ok = self.client.post(
            reverse("agent_api:material_cross_group_move", args=[mat.pk]),
            data=json.dumps(
                {
                    "target_group_id": grp_pub.pk,
                    "target_folder_id": f_pub.pk,
                    "confirm_public": True,
                    "expected_updated_at": _version_token(mat.updated_at),
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_mv_ok.status_code, 200)
        mat.refresh_from_db()

        # materials_bulk_metadata JSON API: 400 validation, 200 dry-run, 200 confirm, 409 conflict
        bulk_meta_url = reverse("agent_api:materials_bulk_metadata")
        self.assertEqual(
            self.client.post(
                bulk_meta_url, data=json.dumps({"rows": []}), content_type="application/json", **auth
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                bulk_meta_url, data=json.dumps({"rows": [123]}), content_type="application/json", **auth
            ).status_code,
            400,
        )
        r_bm_dry = self.client.post(
            bulk_meta_url,
            data=json.dumps({"dry_run": True, "rows": [{"material_id": mat.pk, "title": "Bulk JSON Title"}]}),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_bm_dry.status_code, 200)
        r_bm_apply = self.client.post(
            bulk_meta_url,
            data=json.dumps(
                {
                    "dry_run": False,
                    "rows": [
                        {
                            "material_id": mat.pk,
                            "title": "Bulk JSON Title",
                            "expected_updated_at": _version_token(mat.updated_at),
                        }
                    ],
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_bm_apply.status_code, 200)
        self.assertEqual(r_bm_apply.json()["updated_count"], 1)
        r_bm_conf = self.client.post(
            bulk_meta_url,
            data=json.dumps(
                {
                    "dry_run": False,
                    "rows": [
                        {
                            "material_id": mat.pk,
                            "title": "Stale Again",
                            "expected_updated_at": "1999-01-01T00:00:00+00:00",
                        }
                    ],
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_bm_conf.status_code, 409)
        mat.refresh_from_db()

        # materials_bulk_lifecycle validation + items + material_ids + notification mark read/all-read
        bulk_lc_url = reverse("agent_api:materials_bulk_lifecycle")
        self.assertEqual(
            self.client.post(bulk_lc_url, data=json.dumps({}), content_type="application/json", **auth).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                bulk_lc_url,
                data=json.dumps({"lifecycle_status": Material.LifecycleStatus.APPROVED}),
                content_type="application/json",
                **auth,
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                bulk_lc_url,
                data=json.dumps({"lifecycle_status": Material.LifecycleStatus.APPROVED, "items": []}),
                content_type="application/json",
                **auth,
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                bulk_lc_url,
                data=json.dumps({"lifecycle_status": Material.LifecycleStatus.APPROVED, "items": ["bad"]}),
                content_type="application/json",
                **auth,
            ).status_code,
            400,
        )
        r_blc_ok = self.client.post(
            bulk_lc_url,
            data=json.dumps(
                {
                    "lifecycle_status": Material.LifecycleStatus.APPROVED,
                    "items": [{"material_id": mat.pk, "expected_updated_at": _version_token(mat.updated_at)}],
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_blc_ok.status_code, 200)
        r_blc_ids = self.client.post(
            bulk_lc_url,
            data=json.dumps({"lifecycle_status": Material.LifecycleStatus.ARCHIVED, "material_ids": [mat.pk]}),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_blc_ids.status_code, 200)

        n1 = Notification.objects.create(recipient=u, title="N1", body="B1", dedup_key="api-n1")
        n2 = Notification.objects.create(recipient=u, title="N2", body="B2", dedup_key="api-n2")
        self.assertEqual(
            self.client.post(reverse("agent_api:notification_mark_read", args=[n1.pk]), **auth_other).status_code,
            404,
        )
        r_nr = self.client.post(reverse("agent_api:notification_mark_read", args=[n1.pk]), **auth)
        self.assertEqual(r_nr.status_code, 200)
        self.assertEqual(r_nr.json()["unread_count"], 1)
        r_nra = self.client.post(reverse("agent_api:notification_mark_all_read"), **auth)
        self.assertEqual(r_nra.status_code, 200)
        self.assertEqual(r_nra.json()["marked_count"], 1)
        self.assertEqual(n2.is_read, False)  # unchanged in-memory until refresh
        n2.refresh_from_db()
        self.assertTrue(n2.is_read)

        # Parameterized adopt_metadata across PUBLICATION / PROJECT / THESIS / MATERIAL record types
        sugg = {
            "title": "Adopted Title",
            "description": "Adopted Description",
            "keywords": "graph, security",
            "document_date": "2024-04-01",
            "authors": "Ada Lovelace",
            "doi": "10.1000/adopt.type",
            "arxiv_id": "2404.00001",
            "publication_year": 2024,
        }
        for rtype in (
            Material.RecordType.PUBLICATION,
            Material.RecordType.PROJECT,
            Material.RecordType.THESIS,
            Material.RecordType.MATERIAL,
        ):
            m_ad = Material.objects.create(
                title=f"raw_{rtype}",
                record_type=rtype,
                folder=f1,
                uploaded_by=u,
            )
            m_ad.groups.add(grp1)
            ver_ad = MaterialVersion.objects.create(
                material=m_ad,
                version_number=1,
                original_name=f"raw_{rtype}.pdf",
                file_size=10,
                status=MaterialVersion.Status.READY,
                suggested_metadata=sugg,
                created_by=u,
            )
            m_ad.current_version = ver_ad
            m_ad.save(update_fields=["current_version"])
            r_ad = self.client.post(
                reverse("agent_api:material_adopt_metadata", args=[m_ad.pk]),
                data=json.dumps(
                    {
                        "overwrite": True,
                        "confirm_duplicate": True,
                        "expected_updated_at": _version_token(m_ad.updated_at),
                    }
                ),
                content_type="application/json",
                **auth,
            )
            self.assertEqual(r_ad.status_code, 200)
