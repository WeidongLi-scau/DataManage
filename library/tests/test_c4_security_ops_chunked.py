"""Black-box regression & acceptance tests for Track C4 (Ops, Security, Watermarks, Shares, Content Security, Chunked Uploads)."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.api.openapi import build_openapi_schema
from library.middleware import JsonLogFormatter
from library.models import (
    ArchiveGroup,
    AuditLog,
    ChunkedUploadSession,
    ExternalIdentity,
    ExternalShareLink,
    Folder,
    GroupMembership,
    Material,
    MaterialVersion,
    PersonalAccessToken,
    UserAccountState,
    UserSession,
    UserTOTPDevice,
)
from library.services.content_security import scan_file_content_security
from library.services.search.meili import (
    get_meili_circuit_state,
    record_meili_failure,
    reset_meili_circuit,
)
from library.services.totp import decrypt_totp_secret
from library.services.watermark import is_watermark_required_for_material
from library.views.system import _scrub_traceback

User = get_user_model()


def _make_pdf_bytes(*, text: str = "TeamInfo C4 PDF", extra_raw: bytes = b"") -> bytes:
    """Build a minimal valid single-page PDF via pypdf (or fallback minimal bytes) with optional raw trailer tokens."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=400, height=400)
    buf = io.BytesIO()
    writer.write(buf)
    data = buf.getvalue()
    if extra_raw:
        # Insert raw PDF action tokens inside a valid object/comment-safe wrapper or test bytes
        data = data + b"\n% " + extra_raw
    return data


def _make_macro_zip_bytes(ext_entry: str = "xl/vbaProject.bin") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types></Types>")
        zf.writestr(ext_entry, b"VBA-MACRO-PAYLOAD")
    return buf.getvalue()


def _totp_code_for_secret(secret: str, step_offset: int = 0) -> str:
    import base64
    import hmac
    import struct
    import time

    cleaned = secret.strip().upper().rstrip("=")
    padded = cleaned + ("=" * ((-len(cleaned)) % 8))
    key = base64.b32decode(padded, casefold=True)
    step = int(time.time() // 30) + step_offset
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % 1_000_000:06d}"


class C4HealthMetricsLoggingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="c4_probe_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=True)

    def test_health_live_ready_metrics_and_password_change_exemption(self):
        # /health/ preserved
        r_health = self.client.get("/health/")
        self.assertEqual(r_health.status_code, 200)
        self.assertEqual(r_health.json()["status"], "ok")

        # /health/live non-301 without trailing slash, DB-free
        with self.assertNumQueries(0):
            r_live = self.client.get("/health/live")
        self.assertEqual(r_live.status_code, 200)
        self.assertEqual(r_live.json(), {"status": "ok"})

        # /health/ready healthy when DB ok (DEV_SYNC_FILE_PROCESSING=True skips redis requirement)
        with override_settings(DEV_SYNC_FILE_PROCESSING=True, MEILI_ENABLED=False):
            r_ready = self.client.get("/health/ready")
        self.assertEqual(r_ready.status_code, 200)
        self.assertEqual(r_ready.json()["status"], "ok")

        # /health/ready returns 503 on DB failure
        with patch("library.views.connections") as mock_conns:
            mock_conns.__getitem__.return_value.cursor.side_effect = RuntimeError("db down")
            r_ready_fail = self.client.get("/health/ready")
        self.assertEqual(r_ready_fail.status_code, 503)
        self.assertEqual(r_ready_fail.json()["status"], "error")

        # /health/ready returns 503 on Redis failure when async mode enabled
        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                RQ_QUEUES={"default": {"URL": "redis://127.0.0.1:6399/0"}},
                MEILI_ENABLED=False,
            ),
            patch("redis.from_url", side_effect=OSError("redis unreachable")),
        ):
            r_ready_redis = self.client.get("/health/ready")
        self.assertEqual(r_ready_redis.status_code, 503)

        # /metrics fail-closed (403) without token or allowlist
        with override_settings(METRICS_BEARER_TOKEN="", METRICS_ALLOWLIST=()):
            r_metrics_403 = self.client.get("/metrics")
        self.assertEqual(r_metrics_403.status_code, 403)

        # /metrics 200 with bearer token & Prometheus 0.0.4 content type
        with override_settings(METRICS_BEARER_TOKEN="prom-secret-123", METRICS_ALLOWLIST=()):
            r_metrics_ok = self.client.get("/metrics", HTTP_AUTHORIZATION="Bearer prom-secret-123")
        self.assertEqual(r_metrics_ok.status_code, 200)
        self.assertIn("text/plain", r_metrics_ok["Content-Type"])
        self.assertIn("teaminfo_materials_total", r_metrics_ok.content.decode("utf-8"))

        # /metrics 200 via IP allowlist
        with override_settings(METRICS_BEARER_TOKEN="", METRICS_ALLOWLIST=("127.0.0.1/32",)):
            r_metrics_ip = self.client.get("/metrics", REMOTE_ADDR="127.0.0.1")
        self.assertEqual(r_metrics_ip.status_code, 200)

        # Exempt from PasswordChangeRequiredMiddleware (no 302 to /password/change/)
        self.client.force_login(self.user)
        for path in ("/health/live", "/health/ready", "/metrics"):
            resp = self.client.get(path)
            self.assertNotEqual(resp.status_code, 302, f"{path} unexpectedly redirected under must_change_password")

    def test_request_id_middleware_and_json_log_formatter(self):
        # Generated request ID
        r_gen = self.client.get("/health/live")
        self.assertTrue(r_gen.headers.get("X-Request-ID"))

        # Echoed valid request ID
        r_echo = self.client.get("/health/live", HTTP_X_REQUEST_ID="req-c4-trace-001")
        self.assertEqual(r_echo.headers.get("X-Request-ID"), "req-c4-trace-001")

        # Sanitized invalid request ID (CRLF / weird chars replaced)
        r_bad = self.client.get("/health/live", HTTP_X_REQUEST_ID="bad\nid$!")
        self.assertNotEqual(r_bad.headers.get("X-Request-ID"), "bad\nid$!")

        # JsonLogFormatter emits parseable JSON lines
        import logging

        formatter = JsonLogFormatter()
        record = logging.LogRecord(
            name="library.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello %s",
            args=("c4",),
            exc_info=None,
        )
        parsed = json.loads(formatter.format(record))
        self.assertEqual(parsed["level"], "INFO")
        self.assertEqual(parsed["message"], "hello c4")
        self.assertIn("ts", parsed)


class C4OpsDLQCircuitMaintenanceBackupTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username="c4_ops_staff", password="Password123!", is_staff=True, is_superuser=True
        )
        self.group = ArchiveGroup.objects.create(name="C4 Ops Group", is_active=True)
        self.group.members.add(self.staff)
        self.folder = Folder.objects.create(group=self.group, name="OpsDir", created_by=self.staff)

    def tearDown(self):
        reset_meili_circuit()
        cache.clear()

    def test_rq_retry_dlq_panel_circuit_breaker_maintenance_and_backup_status(self):
        # 1. Traceback scrubbing removes secrets / URLs / PATs
        scrubbed = _scrub_traceback("postgres://user:superpass@db:5432/app token=abc123 ti_pat_deadbeef_secretkey456")
        self.assertNotIn("superpass", scrubbed)
        self.assertNotIn("abc123", scrubbed)
        self.assertNotIn("secretkey456", scrubbed)

        # 2. RQ Retry(max=3, interval=[10, 60, 300]) configured on enqueue
        from library.services import tasks as task_svc

        mock_queue = MagicMock()
        with (
            override_settings(DEV_SYNC_FILE_PROCESSING=False),
            patch("django_rq.get_queue", return_value=mock_queue),
        ):
            task_svc.enqueue_process_version(123)
        self.assertTrue(mock_queue.enqueue.called)
        retry_arg = mock_queue.enqueue.call_args.kwargs.get("retry")
        self.assertIsNotNone(retry_arg)
        self.assertEqual(retry_arg.max, 3)
        self.assertEqual(retry_arg.intervals, [10, 60, 300])

        # 3. Meilisearch circuit breaker opens after consecutive failures & resets
        reset_meili_circuit()
        with override_settings(MEILI_CB_FAILURE_THRESHOLD=2, MEILI_CB_OPEN_SECONDS=60):
            record_meili_failure("timeout1")
            self.assertFalse(get_meili_circuit_state()["is_open"])
            record_meili_failure("timeout2")
            state = get_meili_circuit_state()
            self.assertTrue(state["is_open"])
            self.assertGreaterEqual(state["failure_count"], 2)

        # 4. /system/ DLQ panel renders scrubbed jobs + retry/discard POST + backup status
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            status_path = Path(tmpdir) / "status.json"
            status_path.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "timestamp": "2026-12-09T10:00:00Z",
                        "mode": "full",
                        "sha256": "a" * 64,
                        "bytes": 1048576,
                        "archive_name": "teaminfo-backup.tar.gz",
                    }
                ),
                encoding="utf-8",
            )
            fake_job = SimpleNamespace(
                id="job-dlq-001",
                func_name="library.services.tasks.process_version",
                args=[99],
                kwargs={},
                ended_at=timezone.now(),
                exc_info="RuntimeError: password=leaky_secret_pw",
            )
            fake_registry = MagicMock()
            fake_registry.count = 1
            fake_registry.get_job_ids.return_value = ["job-dlq-001"]
            fake_queue = MagicMock()
            fake_queue.count = 0
            fake_conn = MagicMock()
            fake_conn.ping.return_value = True

            self.client.force_login(self.staff)
            with (
                override_settings(
                    DEV_SYNC_FILE_PROCESSING=False,
                    RQ_QUEUES={"default": {"URL": "redis://127.0.0.1:6379/0"}},
                    BACKUP_STATUS_FILE=status_path,
                    MEILI_ENABLED=False,
                ),
                patch("redis.from_url", return_value=fake_conn),
                patch("rq.Queue", return_value=fake_queue),
                patch("rq.Worker.all", return_value=[]),
                patch("rq.registry.FailedJobRegistry", return_value=fake_registry),
                patch("rq.job.Job.fetch_many", return_value=[fake_job]),
            ):
                r_sys = self.client.get(reverse("system_status"))
                self.assertEqual(r_sys.status_code, 200)
                html = r_sys.content.decode("utf-8")
                self.assertIn("job-dlq-001", html)
                self.assertNotIn("leaky_secret_pw", html)
                self.assertIn("校验通过", html)
                self.assertIn("aaaaaaaaaaaa", html)

                r_retry = self.client.post(
                    reverse("system_status"),
                    {"action": "dlq_retry", "queue_name": "default", "job_id": "job-dlq-001"},
                )
                self.assertEqual(r_retry.status_code, 302)
                fake_registry.requeue.assert_called_once_with("job-dlq-001")
                self.assertTrue(AuditLog.objects.filter(action="system.dlq.retry").exists())

                r_discard = self.client.post(
                    reverse("system_status"),
                    {"action": "dlq_discard", "queue_name": "default", "job_id": "job-dlq-001"},
                )
                self.assertEqual(r_discard.status_code, 302)
                self.assertTrue(AuditLog.objects.filter(action="system.dlq.discard").exists())

        # 5. run_maintenance --dry-run and apply
        out_dry = io.StringIO()
        call_command("run_maintenance", "--dry-run", "--json", stdout=out_dry)
        dry_data = json.loads(out_dry.getvalue())
        self.assertTrue(dry_data["dry_run"])
        self.assertFalse(AuditLog.objects.filter(action="system.maintenance").exists())

        out_apply = io.StringIO()
        call_command("run_maintenance", "--json", stdout=out_apply)
        apply_data = json.loads(out_apply.getvalue())
        self.assertFalse(apply_data["dry_run"])
        self.assertTrue(AuditLog.objects.filter(action="system.maintenance").exists())

        # 6. backup.sh creates 0600 permissions & status.json support
        backup_script = (Path(settings.BASE_DIR) / "scripts" / "backup.sh").read_text(encoding="utf-8")
        self.assertIn("chmod 600", backup_script)
        self.assertIn("status.json", backup_script)


class C4SessionsTotpOidcLdapPatTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="c4_auth_user", password="Password123!")
        UserAccountState.objects.update_or_create(user=self.user, defaults={"must_change_password": False})

    def test_session_tracking_and_revocation_invalidates_django_session(self):
        c1 = Client()
        c2 = Client()
        r1 = c1.post(reverse("login"), {"username": self.user.username, "password": "Password123!"})
        self.assertEqual(r1.status_code, 302)
        r2 = c2.post(reverse("login"), {"username": self.user.username, "password": "Password123!"})
        self.assertEqual(r2.status_code, 302)

        self.assertEqual(UserSession.objects.filter(user=self.user, revoked_at__isnull=True).count(), 2)
        r_list = c1.get(reverse("account_sessions"))
        self.assertEqual(r_list.status_code, 200)

        # Revoke others from c1 -> c2 immediately logged out on next request
        r_rev = c1.post(reverse("account_sessions"), {"action": "revoke_others"})
        self.assertEqual(r_rev.status_code, 302)
        self.assertTrue(AuditLog.objects.filter(action="auth.session.revoke_all", actor=self.user).exists())

        r_c2_home = c2.get(reverse("home"))
        self.assertEqual(r_c2_home.status_code, 302)
        self.assertIn("/login/", r_c2_home["Location"])

        # Current session still valid -> revoke_one on self logs c1 out too
        own_sess = UserSession.objects.get(user=self.user, revoked_at__isnull=True)
        r_rev_self = c1.post(reverse("account_sessions"), {"action": "revoke_one", "session_id": own_sess.pk})
        self.assertEqual(r_rev_self.status_code, 302)
        self.assertTrue(AuditLog.objects.filter(action="auth.session.revoke", actor=self.user).exists())

    def test_totp_enrollment_anti_replay_recovery_codes_and_disable(self):
        self.client.force_login(self.user)
        # Start enrollment
        r_start = self.client.post(reverse("account_security"), {"action": "enroll_start"})
        self.assertEqual(r_start.status_code, 302)
        device = UserTOTPDevice.objects.get(user=self.user)
        self.assertFalse(device.is_confirmed)
        secret = decrypt_totp_secret(device.secret_encrypted)

        # Confirm with valid TOTP code
        code = _totp_code_for_secret(secret)
        r_confirm = self.client.post(reverse("account_security"), {"action": "enroll_confirm", "code": code})
        self.assertEqual(r_confirm.status_code, 200)
        device.refresh_from_db()
        self.assertTrue(device.is_confirmed)
        self.assertIsNotNone(device.last_verified_step)
        self.assertEqual(len(device.recovery_codes_hashes), 8)
        self.assertTrue(AuditLog.objects.filter(action="auth.totp.enable", actor=self.user).exists())

        # Extract plain recovery codes from response HTML list items
        html = r_confirm.content.decode("utf-8")
        import re

        recovery_codes = [c.strip() for c in re.findall(r'<li><code class="pat-prefix">([^<]+)</code></li>', html)]
        self.assertEqual(len(recovery_codes), 8)

        # Anti-replay: logging in and submitting the SAME TOTP step fails
        c_login = Client()
        r_pw = c_login.post(reverse("login"), {"username": self.user.username, "password": "Password123!"})
        self.assertEqual(r_pw.status_code, 302)
        self.assertIn("/login/2fa/", r_pw["Location"])

        r_replay = c_login.post(reverse("login_2fa"), {"code": code})
        self.assertEqual(r_replay.status_code, 200)
        self.assertIn("无效", r_replay.content.decode("utf-8"))

        # Single-use recovery code succeeds and is consumed
        r_rec = c_login.post(reverse("login_2fa"), {"code": recovery_codes[0]})
        self.assertEqual(r_rec.status_code, 302)
        self.assertTrue(AuditLog.objects.filter(action="auth.totp.recovery_used", actor=self.user).exists())
        device.refresh_from_db()
        self.assertEqual(len(device.recovery_codes_hashes), 7)

        # Reusing consumed recovery code fails
        c_login2 = Client()
        c_login2.post(reverse("login"), {"username": self.user.username, "password": "Password123!"})
        r_rec_reuse = c_login2.post(reverse("login_2fa"), {"code": recovery_codes[0]})
        self.assertEqual(r_rec_reuse.status_code, 200)

        # Step-up disable removes device
        r_dis = self.client.post(reverse("account_security"), {"action": "disable", "verification": "Password123!"})
        self.assertEqual(r_dis.status_code, 302)
        self.assertFalse(UserTOTPDevice.objects.filter(user=self.user).exists())
        self.assertTrue(AuditLog.objects.filter(action="auth.totp.disable", actor=self.user).exists())

    def test_oidc_ldap_adapters_and_pat_cidr_ttl_enforcement(self):
        # OIDC disabled -> 404, break-glass /login/ remains available
        self.assertEqual(self.client.get(reverse("login_oidc")).status_code, 404)
        self.assertEqual(self.client.get(reverse("login")).status_code, 200)

        # OIDC login + callback with mocked provider (PKCE + ExternalIdentity)
        ExternalIdentity.objects.create(
            provider="oidc",
            issuer="https://idp.example.edu",
            subject="sub-1",
            user=self.user,
            email_at_link="u@example.edu",
        )
        with (
            override_settings(
                AUTH_OIDC_ENABLED=True,
                OIDC_ISSUER="https://idp.example.edu",
                OIDC_AUTHORIZE_URL="https://idp.example.edu/auth",
                OIDC_TOKEN_URL="https://idp.example.edu/token",
                OIDC_USERINFO_URL="https://idp.example.edu/userinfo",
                OIDC_JWKS_URI="https://idp.example.edu/jwks",
                OIDC_CLIENT_ID="cid",
                OIDC_CLIENT_SECRET="csec",
            ),
            patch(
                "library.views.auth.exchange_oidc_code",
                return_value={"access_token": "tok123", "id_token": "hdr.pl.sig"},
            ),
            patch(
                "library.views.auth.fetch_oidc_claims",
                return_value={
                    "sub": "sub-1",
                    "iss": "https://idp.example.edu",
                    "preferred_username": self.user.username,
                    "email": "u@example.edu",
                },
            ),
        ):
            r_auth = self.client.get(reverse("login_oidc"))
            self.assertEqual(r_auth.status_code, 302)
            self.assertIn("code_challenge=", r_auth["Location"])
            self.assertIn("code_challenge_method=S256", r_auth["Location"])
            state = self.client.session["_oidc_state"]
            self.assertTrue(self.client.session.get("_oidc_code_verifier"))
            r_cb = self.client.get(reverse("login_oidc_callback"), {"code": "abc", "state": state})
            self.assertEqual(r_cb.status_code, 302)
            self.assertTrue(AuditLog.objects.filter(action="auth.oidc.login", actor=self.user).exists())

        # LDAP adapter mocked check
        from library.services.oidc_ldap import authenticate_ldap

        with (
            override_settings(
                AUTH_LDAP_ENABLED=True,
                LDAP_SERVER_URL="ldap://ldap.example.edu:389",
                LDAP_BIND_DN_TEMPLATE="uid={username},ou=users,dc=example,dc=edu",
                LDAP_AUTO_CREATE_USER=True,
            ),
            patch("library.services.oidc_ldap._ldap_simple_bind", return_value=True),
        ):
            ldap_user = authenticate_ldap("c4_ldap_user", "ldap-pass")
        self.assertIsNotNone(ldap_user)
        self.assertEqual(ldap_user.username, "c4_ldap_user")

        # PAT allowed_cidrs & MAX_PAT_TTL_DAYS
        _, raw_pat = PersonalAccessToken.create_token(
            user=self.user,
            name="CIDR Restricted",
            scopes=["read"],
            allowed_cidrs=["10.99.0.0/24"],
        )
        r_denied = self.client.get(
            "/api/v1/me/",
            HTTP_AUTHORIZATION=f"Bearer {raw_pat}",
            REMOTE_ADDR="198.51.100.12",
        )
        self.assertEqual(r_denied.status_code, 401)
        self.assertTrue(
            AuditLog.objects.filter(
                action="api.auth.denied",
                actor=self.user,
                details__reason="token_cidr_not_allowed",
            ).exists()
        )
        r_allowed = self.client.get(
            "/api/v1/me/",
            HTTP_AUTHORIZATION=f"Bearer {raw_pat}",
            REMOTE_ADDR="10.99.0.42",
        )
        self.assertEqual(r_allowed.status_code, 200)

        # MAX_PAT_TTL_DAYS form cap
        self.client.force_login(self.user)
        with override_settings(MAX_PAT_TTL_DAYS=30):
            r_ttl = self.client.post(
                reverse("personal_settings"),
                {"section": "pat_create", "name": "Too Long", "scopes": ["read"], "expires_in_days": "90"},
            )
            self.assertEqual(r_ttl.status_code, 200)
            self.assertIn("30", r_ttl.content.decode("utf-8"))
            self.assertFalse(PersonalAccessToken.objects.filter(user=self.user, name="Too Long").exists())


class C4SoDAndAuditCenterTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_user(
            username="c4_super", password="Password123!", is_staff=True, is_superuser=True
        )
        self.ops = User.objects.create_user(username="c4_ops", password="Password123!")
        UserAccountState.objects.create(
            user=self.ops,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
            must_change_password=False,
        )
        self.auditor = User.objects.create_user(username="c4_auditor", password="Password123!")
        UserAccountState.objects.create(
            user=self.auditor,
            security_role=UserAccountState.SecurityRole.AUDITOR,
            must_change_password=False,
        )

        self.secret_grp = ArchiveGroup.objects.create(
            name="Top Secret Vault",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
            allow_external_share=False,
        )
        self.secret_mat = Material.objects.create(title="Secret Formula", uploaded_by=self.superuser)
        self.secret_mat.groups.add(self.secret_grp)

    def test_sod_boundaries_and_audit_filters_jsonl_export(self):
        # SoD: ops_admin & auditor cannot be granted is_superuser or assigned to secret group via form/manage_groups
        from library.forms import ManagedUserEditForm

        form_super = ManagedUserEditForm(
            instance=self.ops,
            data={
                "first_name": "Ops",
                "last_name": "Admin",
                "email": "",
                "is_staff": True,
                "is_superuser": True,
                "is_active": True,
                "security_role": UserAccountState.SecurityRole.OPS_ADMIN,
            },
            actor=self.superuser,
        )
        self.assertFalse(form_super.is_valid())

        # Secret group membership rejected for ops_admin / auditor via Admin form & group_membership_manage view
        from library.admin import GroupMembershipAdminForm

        gm_form = GroupMembershipAdminForm(
            data={"group": self.secret_grp.pk, "user": self.ops.pk, "role": GroupMembership.Role.VIEWER}
        )
        self.assertFalse(gm_form.is_valid())
        self.client.force_login(self.superuser)
        self.client.post(
            reverse("group_membership_manage", args=[self.secret_grp.pk]),
            {"action": "add_member", "user_id": self.ops.pk, "role": GroupMembership.Role.VIEWER},
        )
        self.assertFalse(GroupMembership.objects.filter(group=self.secret_grp, user=self.ops).exists())

        # Auditor gets read-only /manage/audit/ and /system/ (200), 404 on mutating POSTs and secret material
        self.client.force_login(self.auditor)
        self.assertEqual(self.client.get(reverse("manage_audit")).status_code, 200)
        self.assertEqual(self.client.get(reverse("system_status")).status_code, 200)
        self.assertEqual(self.client.post(reverse("system_status"), {"action": "refresh_storage"}).status_code, 404)
        self.assertEqual(self.client.get(reverse("manage_users")).status_code, 404)
        self.assertEqual(self.client.get(reverse("material_detail", args=[self.secret_mat.pk])).status_code, 404)

        # Ops admin gets /system/ read/write (200/302), 404 on /manage/audit/ & secret material
        self.client.force_login(self.ops)
        self.assertEqual(self.client.get(reverse("system_status")).status_code, 200)
        self.assertEqual(self.client.get(reverse("manage_audit")).status_code, 404)
        self.assertEqual(self.client.get(reverse("material_detail", args=[self.secret_mat.pk])).status_code, 404)

        # AuditLog new filters + JSONL export + truncation banner + audit.export
        AuditLog.objects.create(
            actor=self.superuser,
            action="material.edit",
            object_type="Material",
            object_id="777",
            source="agent_api",
            token_prefix="ti_pat_dead",
            remote_ip="10.22.33.44",
            details={"field": "title"},
        )
        self.client.force_login(self.auditor)
        r_filt = self.client.get(
            reverse("manage_audit"),
            {
                "source": "agent_api",
                "token_prefix": "ti_pat_dead",
                "remote_ip": "10.22.33.44",
                "object_type": "Material",
                "object_id": "777",
            },
        )
        self.assertEqual(r_filt.status_code, 200)
        self.assertIn("Material #777", r_filt.content.decode("utf-8"))

        r_jsonl = self.client.get(
            reverse("manage_audit_export"),
            {"format": "jsonl", "source": "agent_api", "object_id": "777"},
        )
        self.assertEqual(r_jsonl.status_code, 200)
        jsonl_body = b"".join(r_jsonl.streaming_content).decode("utf-8")
        lines = [json.loads(line) for line in jsonl_body.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["object_id"], "777")
        self.assertEqual(lines[0]["source"], "agent_api")
        self.assertTrue(AuditLog.objects.filter(action="audit.export", actor=self.auditor).exists())

        # Truncation banner when total > AUDIT_EXPORT_MAX_ROWS
        with patch("library.views.management.AUDIT_EXPORT_MAX_ROWS", 0):
            r_trunc = self.client.get(reverse("manage_audit"))
        self.assertIn("截断", r_trunc.content.decode("utf-8"))


class C4WatermarkSharesContentSecurityTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="wm_cjk_owner",
            first_name="张",
            last_name="研究员",
            password="Password123!",
        )
        self.conf_grp = ArchiveGroup.objects.create(
            name="Confidential Group",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.CONFIDENTIAL,
            allow_external_share=True,
        )
        self.conf_grp.members.add(self.owner)
        self.conf_grp.managers.add(self.owner)
        self.secret_grp = ArchiveGroup.objects.create(
            name="Secret Group",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
            allow_external_share=True,
        )
        self.secret_grp.members.add(self.owner)
        self.secret_grp.managers.add(self.owner)

        pdf_bytes = _make_pdf_bytes()
        self.mat_conf = Material.objects.create(title="Confidential Report", uploaded_by=self.owner)
        self.mat_conf.groups.add(self.conf_grp)
        v = MaterialVersion.objects.create(
            material=self.mat_conf,
            version_number=1,
            original_name="conf.pdf",
            extension=".pdf",
            file_size=len(pdf_bytes),
            sha256=hashlib.sha256(pdf_bytes).hexdigest(),
            status=MaterialVersion.Status.READY,
            created_by=self.owner,
        )
        v.original_file.save("conf.pdf", SimpleUploadedFile("conf.pdf", pdf_bytes, content_type="application/pdf"))
        self.mat_conf.current_version = v
        self.mat_conf.save(update_fields=["current_version"])

        self.mat_secret = Material.objects.create(title="Secret Report", uploaded_by=self.owner)
        self.mat_secret.groups.add(self.secret_grp)
        self.mat_secret.current_version = v
        self.mat_secret.save(update_fields=["current_version"])

    def test_dynamic_pdf_watermark_bypasses_x_accel_and_etag_on_web_and_api(self):
        self.assertTrue(is_watermark_required_for_material(self.mat_conf))
        self.client.force_login(self.owner)
        _, raw_pat = PersonalAccessToken.create_token(user=self.owner, name="WM API", scopes=["read"])

        with override_settings(NGINX_ACCEL_REDIRECT=True, NGINX_ACCEL_INTERNAL_PREFIX="/_protected_media/"):
            r_web = self.client.get(reverse("download_material", args=[self.mat_conf.pk]))
            self.assertEqual(r_web.status_code, 200)
            self.assertNotIn("X-Accel-Redirect", r_web.headers)
            self.assertNotIn("ETag", r_web.headers)
            self.assertTrue(r_web.content.startswith(b"%PDF-"))

            r_prev = self.client.get(reverse("preview_content", args=[self.mat_conf.pk]))
            self.assertEqual(r_prev.status_code, 200)
            self.assertNotIn("X-Accel-Redirect", r_prev.headers)
            self.assertNotIn("ETag", r_prev.headers)

            r_api = self.client.get(
                f"/api/v1/materials/{self.mat_conf.pk}/download/",
                HTTP_AUTHORIZATION=f"Bearer {raw_pat}",
            )
            self.assertEqual(r_api.status_code, 200)
            self.assertNotIn("X-Accel-Redirect", r_api.headers)
            self.assertNotIn("ETag", r_api.headers)
            self.assertTrue(r_api.content.startswith(b"%PDF-"))

    def test_external_share_links_lifecycle_passcode_max_views_secret_block_and_watermark(self):
        self.client.force_login(self.owner)

        # Secret group share blocked
        r_sec = self.client.post(
            reverse("material_shares", args=[self.mat_secret.pk]),
            {"action": "create", "ttl_hours": "24"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_sec.status_code, 400)

        # Create share link with passcode & max_views=1 (same session landing + download counts as 1 view)
        r_create = self.client.post(
            reverse("material_shares", args=[self.mat_conf.pk]),
            {
                "action": "create",
                "label": "Lab Partner",
                "ttl_hours": "24",
                "max_views": "1",
                "passcode": "654321",
                "allow_download": "1",
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_create.status_code, 201)
        data = r_create.json()
        share_path = data["share_path"]
        link = ExternalShareLink.objects.get(pk=data["id"])
        self.assertTrue(AuditLog.objects.filter(action="share_link.create", actor=self.owner).exists())

        # Anonymous client accesses share -> needs passcode
        anon = Client()
        r_gate = anon.get(share_path)
        self.assertEqual(r_gate.status_code, 200)
        self.assertIn("提取码", r_gate.content.decode("utf-8"))

        # Rate-limit passcode failures (5 fails -> 403, 6th -> 429)
        cache.clear()
        for _ in range(5):
            r_bad = anon.post(share_path, {"passcode": "000000"})
            self.assertEqual(r_bad.status_code, 403)
        r_rl = anon.post(share_path, {"passcode": "000000"})
        self.assertEqual(r_rl.status_code, 429)

        # Unlock from another IP with right passcode
        anon2 = Client()
        r_unlock = anon2.post(share_path, {"passcode": "654321"}, REMOTE_ADDR="198.51.100.9")
        self.assertEqual(r_unlock.status_code, 302)

        # Same session: landing page + watermarked PDF download both succeed (counts as 1 view)
        r_page = anon2.get(share_path, REMOTE_ADDR="198.51.100.9")
        self.assertEqual(r_page.status_code, 200)
        r_dl = anon2.get(f"{share_path}?download=1", REMOTE_ADDR="198.51.100.9")
        self.assertEqual(r_dl.status_code, 200)
        self.assertTrue(r_dl.content.startswith(b"%PDF-"))
        self.assertNotIn("ETag", r_dl.headers)
        link.refresh_from_db()
        self.assertEqual(link.view_count, 1)

        # Second independent session exceeds max_views=1 -> 404 on passcode verify / access
        anon3 = Client()
        r_over = anon3.post(share_path, {"passcode": "654321"}, REMOTE_ADDR="198.51.100.10")
        self.assertEqual(r_over.status_code, 404)
        self.assertTrue(AuditLog.objects.filter(action="share_link.access_denied").exists())

        # Invalid token -> 404
        self.assertEqual(anon2.get("/s/ti_shr_nonexistent_token/").status_code, 404)

        # Revoke link -> 404
        link.max_views = 10
        link.save(update_fields=["max_views"])
        r_rev = self.client.post(
            reverse("material_shares", args=[self.mat_conf.pk]),
            {"action": "revoke", "link_id": link.pk},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_rev.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(action="share_link.revoke").exists())
        self.assertEqual(anon2.get(share_path, REMOTE_ADDR="198.51.100.9").status_code, 404)

    def test_upload_content_security_macro_pdf_js_launch_and_clamav_policy(self):
        # 1. OOXML vbaProject.bin macro detection (warning vs blocked)
        macro_bytes = _make_macro_zip_bytes("xl/vbaProject.bin")
        with override_settings(UPLOAD_BLOCK_MACROS=False):
            res_warn = scan_file_content_security(macro_bytes, filename="book.xlsm", extension=".xlsm")
        self.assertTrue(res_warn["has_macro"])
        self.assertEqual(res_warn["risk_level"], "warning")

        with override_settings(UPLOAD_BLOCK_MACROS=True):
            res_blk = scan_file_content_security(macro_bytes, filename="book.xlsm", extension=".xlsm")
        self.assertEqual(res_blk["risk_level"], "blocked")

        # 2. PDF /JavaScript & /Launch
        evil_pdf = b"%PDF-1.4\n1 0 obj\n<< /Type /Action /S /JavaScript /JS (app.alert(1)) >>\nendobj\n2 0 obj\n<< /S /Launch /F (cmd.exe) >>\nendobj\n%%EOF"
        with override_settings(UPLOAD_BLOCK_MACROS=False):
            res_pdf = scan_file_content_security(evil_pdf, filename="evil.pdf", extension=".pdf")
        self.assertTrue(res_pdf["pdf_js"])
        self.assertTrue(res_pdf["pdf_launch"])
        self.assertEqual(res_pdf["risk_level"], "warning")

        # 3. ClamAV mock scan blocks infected file
        with (
            override_settings(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=3310, UPLOAD_BLOCK_MALWARE=True),
            patch(
                "library.services.content_security._scan_clamav_instream", return_value=("infected", "Eicar-Signature")
            ),
        ):
            res_av = scan_file_content_security(b"X5O!P%@AP", filename="eicar.txt", extension=".txt")
        self.assertEqual(res_av["clamav_status"], "infected")
        self.assertEqual(res_av["risk_level"], "blocked")


class C4ChunkedUploadsAndDocsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="c4_chunk_u", password="Password123!")
        self.other = User.objects.create_user(username="c4_chunk_other", password="Password123!")
        self.group = ArchiveGroup.objects.create(name="Chunk Group", is_active=True)
        self.group.members.add(self.user)
        self.folder = Folder.objects.create(group=self.group, name="ChunkDir", created_by=self.user)

    def test_web_and_api_chunked_upload_out_of_order_resume_sha256_abort_acl_and_size_cap(self):
        self.client.force_login(self.user)
        payload_bytes = b"0123456789ABCDEF" * 40  # 640 bytes
        chunk_size = 256  # chunks: [0]=256, [1]=256, [2]=128
        full_sha = hashlib.sha256(payload_bytes).hexdigest()

        # 1. Web init
        r_init = self.client.post(
            reverse("chunked_upload_init"),
            data=json.dumps(
                {
                    "filename": "large_sensor_log.bin",
                    "total_size": len(payload_bytes),
                    "chunk_size": chunk_size,
                    "expected_sha256": full_sha,
                    "group_id": self.group.pk,
                    "folder_id": self.folder.pk,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(r_init.status_code, 201, r_init.content)
        init_data = r_init.json()
        upload_id = init_data["upload_id"]
        self.assertEqual(init_data["total_chunks"], 3)

        # Out-of-order upload: chunk 2 first, then chunk 0
        c2 = payload_bytes[512:640]
        r_p2 = self.client.put(
            reverse("chunked_upload_part", args=[upload_id, 2]),
            data=c2,
            content_type="application/octet-stream",
            HTTP_X_CHUNK_SHA256=hashlib.sha256(c2).hexdigest(),
        )
        self.assertEqual(r_p2.status_code, 200, r_p2.content)

        c0 = payload_bytes[0:256]
        r_p0 = self.client.put(
            reverse("chunked_upload_part", args=[upload_id, 0]),
            data=c0,
            content_type="application/octet-stream",
        )
        self.assertEqual(r_p0.status_code, 200)

        # Foreign user gets 404 on status / part / abort
        c_other = Client()
        c_other.force_login(self.other)
        self.assertEqual(c_other.get(reverse("chunked_upload_status", args=[upload_id])).status_code, 404)

        # Status shows missing chunk [1]
        r_stat = self.client.get(reverse("chunked_upload_status", args=[upload_id]))
        self.assertEqual(r_stat.status_code, 200)
        self.assertEqual(r_stat.json()["missing_chunks"], [1])

        # Resume missing chunk 1 & complete
        c1 = payload_bytes[256:512]
        r_p1 = self.client.put(
            reverse("chunked_upload_part", args=[upload_id, 1]),
            data=c1,
            content_type="application/octet-stream",
        )
        self.assertEqual(r_p1.status_code, 200)

        r_done = self.client.post(
            reverse("chunked_upload_complete", args=[upload_id]),
            data=json.dumps({"expected_sha256": full_sha}),
            content_type="application/json",
        )
        self.assertEqual(r_done.status_code, 200, r_done.content)
        mat_id = r_done.json()["material_id"]
        mat = Material.objects.get(pk=mat_id)
        self.assertEqual(mat.current_version.sha256, full_sha)
        self.assertTrue(AuditLog.objects.filter(action="upload.chunked.complete").exists())

        # 2. API chunked upload + abort + MAX_CHUNKED_FILE_SIZE enforcement
        _, raw_pat = PersonalAccessToken.create_token(user=self.user, name="Chunk API", scopes=["read", "write"])
        headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}

        with override_settings(MAX_CHUNKED_FILE_SIZE=500):
            r_too_big = self.client.post(
                "/api/v1/uploads/chunked/init/",
                data=json.dumps({"filename": "huge.bin", "total_size": 1000, "group_id": self.group.pk}),
                content_type="application/json",
                **headers,
            )
            self.assertEqual(r_too_big.status_code, 413)

        r_api_init = self.client.post(
            "/api/v1/uploads/chunked/init/",
            data=json.dumps(
                {
                    "filename": "abort_me.bin",
                    "total_size": 100,
                    "chunk_size": 50,
                    "group_id": self.group.pk,
                    "folder_id": self.folder.pk,
                }
            ),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(r_api_init.status_code, 201)
        api_uid = r_api_init.json()["upload_id"]
        r_abort = self.client.post(f"/api/v1/uploads/chunked/{api_uid}/abort/", **headers)
        self.assertEqual(r_abort.status_code, 200)
        sess = ChunkedUploadSession.objects.get(upload_id=uuid.UUID(api_uid))
        self.assertEqual(sess.status, ChunkedUploadSession.Status.ABORTED)

        # 3. Dynamic size labels on upload page (no hardcoded "100 MB")
        with override_settings(MAX_CHUNKED_FILE_SIZE=512 * 1024 * 1024, MAX_UPLOAD_SIZE=25 * 1024 * 1024):
            r_up = self.client.get(reverse("upload"))
        self.assertEqual(r_up.status_code, 200)
        up_html = r_up.content.decode("utf-8")
        self.assertIn("25 MB", up_html)
        self.assertNotIn("100 MB", up_html)

    def test_openapi_cli_mcp_chunked_support_and_license_readme(self):
        schema = build_openapi_schema()
        for path in (
            "/api/v1/uploads/chunked/init/",
            "/api/v1/uploads/chunked/{upload_id}/chunk/{chunk_index}/",
            "/api/v1/uploads/chunked/{upload_id}/status/",
            "/api/v1/uploads/chunked/{upload_id}/complete/",
            "/api/v1/uploads/chunked/{upload_id}/abort/",
        ):
            self.assertIn(path, schema["paths"], f"Missing OpenAPI path: {path}")

        import importlib.util

        mcp_path = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "scripts" / "teaminfo_mcp.py"
        spec = importlib.util.spec_from_file_location("teaminfo_mcp_c4", mcp_path)
        mcp_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mcp_mod)
        self.assertIn("teaminfo_upload_chunked", mcp_mod.TOOL_SPECS)
        cli_args, _ = mcp_mod._build_upload_chunked_args(
            {"file": "/tmp/big.bin", "group": 1, "chunk_size": 1024, "confirm": False}
        )
        self.assertEqual(cli_args[0], "upload-chunked")
        self.assertIn("--dry-run", cli_args)

        license_path = Path(settings.BASE_DIR) / "LICENSE"
        readme_path = Path(settings.BASE_DIR) / "README.md"
        self.assertTrue(license_path.is_file() and license_path.stat().st_size > 100)
        self.assertTrue(readme_path.is_file() and readme_path.stat().st_size > 500)

    def test_repair_packages_sod_zip_watermark_upload_shim_and_review_cli_mcp(self):
        from library.admin import ManagedUserAdminForm
        from library.models import CollectionItem, MaterialCollection
        from library.permissions import can_edit_material
        from library.services.material_ops import user_access_sets
        from library.services.uploads import create_material_with_initial_version
        from library.services.uploads import create_version as real_create_version

        # 1. SoD gaps closed for ops_admin / auditor even if is_staff=True
        super_u = User.objects.create_user(
            username="rep_super", password="Password123!", is_staff=True, is_superuser=True
        )
        UserAccountState.objects.create(user=super_u, must_change_password=False)

        ops_staff = User.objects.create_user(username="rep_ops_staff", password="Password123!", is_staff=True)
        UserAccountState.objects.create(
            user=ops_staff,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
            must_change_password=False,
        )
        auditor_staff = User.objects.create_user(username="rep_aud_staff", password="Password123!", is_staff=True)
        UserAccountState.objects.create(
            user=auditor_staff,
            security_role=UserAccountState.SecurityRole.AUDITOR,
            must_change_password=False,
        )

        sec_grp = ArchiveGroup.objects.create(
            name="Repair Secret", is_active=True, sensitivity=ArchiveGroup.Sensitivity.SECRET
        )
        sec_grp.members.add(super_u)
        sec_grp.managers.add(super_u)
        # Force stale M2M links directly to confirm permissions layer blocks restricted roles
        sec_grp.members.add(ops_staff)
        sec_folder = Folder.objects.create(group=sec_grp, name="SecretSub", created_by=super_u)
        sec_folder.deleted_at = timezone.now()
        sec_folder.save(update_fields=["deleted_at"])

        raw_pdf = _make_pdf_bytes()
        sec_mat = Material.objects.create(title="Secret Failed Mat", uploaded_by=super_u, folder=sec_folder)
        sec_mat.groups.add(sec_grp)
        sec_ver = MaterialVersion.objects.create(
            material=sec_mat,
            version_number=1,
            original_name="sec_fail.pdf",
            extension=".pdf",
            file_size=len(raw_pdf),
            sha256=hashlib.sha256(raw_pdf).hexdigest(),
            status=MaterialVersion.Status.FAILED,
            created_by=super_u,
        )
        sec_mat.current_version = sec_ver
        sec_mat.save(update_fields=["current_version"])

        # user_access_sets & can_edit_material reject restricted security roles
        is_unrestricted, allowed_gids, _ = user_access_sets(ops_staff)
        self.assertFalse(is_unrestricted)
        self.assertNotIn(sec_grp.pk, allowed_gids)
        self.assertFalse(can_edit_material(ops_staff, sec_mat))
        self.assertFalse(can_edit_material(auditor_staff, sec_mat))

        # manage_groups (auditor 404; ops_admin 404 on secret group & excluded from list), manage_webhooks, folder_restore
        for actor in (ops_staff, auditor_staff):
            self.client.force_login(actor)
            r_mg = self.client.get(reverse("manage_groups"))
            if actor == auditor_staff:
                self.assertEqual(r_mg.status_code, 404)
            else:
                self.assertNotIn("Repair Secret", r_mg.content.decode("utf-8"))
                self.assertEqual(self.client.get(reverse("edit_managed_group", args=[sec_grp.pk])).status_code, 404)
            self.assertEqual(self.client.get(reverse("manage_webhooks")).status_code, 404)
            self.assertEqual(self.client.post(reverse("folder_restore", args=[sec_folder.pk])).status_code, 404)

            # /api/v1/me/ excludes secret groups and does not expose staff/can_create/can_manage_folders for restricted roles
            _, raw_tok = PersonalAccessToken.create_token(user=actor, name=f"Me-{actor.username}", scopes=["read"])
            me_resp = self.client.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {raw_tok}")
            self.assertEqual(me_resp.status_code, 200)
            me_groups = me_resp.json()["accessible_groups"]
            self.assertNotIn(sec_grp.pk, [g["id"] for g in me_groups])
            self.assertTrue(
                all(
                    g.get("role") != "staff" and not g.get("can_create") and not g.get("can_manage_folders")
                    for g in me_groups
                )
            )

            # /system/ failed_versions must NOT leak secret-group failed versions
            sys_resp = self.client.get(reverse("system_status"))
            self.assertEqual(sys_resp.status_code, 200)
            self.assertNotIn("Secret Failed Mat", sys_resp.content.decode("utf-8"))

        # 2. Admin single-POST SoD rejection (is_superuser + restricted role in one form POST)
        admin_form = ManagedUserAdminForm(
            instance=ops_staff,
            data={
                "username": ops_staff.username,
                "first_name": "",
                "last_name": "",
                "email": "",
                "is_active": True,
                "is_staff": True,
                "is_superuser": True,
                "date_joined": ops_staff.date_joined,
                "account_state-0-security_role": UserAccountState.SecurityRole.OPS_ADMIN,
            },
        )
        self.assertFalse(admin_form.is_valid())

        # 3. manage_users single-POST removing secret group + assigning restricted role succeeds,
        # while keeping secret group + assigning restricted role is rejected.
        secret_member = User.objects.create_user(username="rep_sec_mem", password="Password123!", is_staff=False)
        UserAccountState.objects.create(user=secret_member, must_change_password=False)
        sec_grp.members.add(secret_member)
        self.client.force_login(super_u)
        r_sec_role = self.client.post(
            reverse("edit_managed_user", args=[secret_member.pk]),
            {
                "username": secret_member.username,
                "first_name": "S",
                "last_name": "M",
                "email": "",
                "is_active": "on",
                "archive_groups": [str(sec_grp.pk)],
                "security_role": UserAccountState.SecurityRole.AUDITOR,
            },
        )
        self.assertEqual(r_sec_role.status_code, 200)
        self.assertEqual(
            UserAccountState.objects.get(user=secret_member).security_role,
            UserAccountState.SecurityRole.STANDARD,
        )
        # Unchecking secret group + assigning ops_admin in the same single POST succeeds
        r_demote = self.client.post(
            reverse("edit_managed_user", args=[secret_member.pk]),
            {
                "username": secret_member.username,
                "first_name": "S",
                "last_name": "M",
                "email": "",
                "is_active": "on",
                "archive_groups": [],
                "security_role": UserAccountState.SecurityRole.OPS_ADMIN,
            },
        )
        self.assertEqual(r_demote.status_code, 302)
        self.assertEqual(
            UserAccountState.objects.get(user=secret_member).security_role,
            UserAccountState.SecurityRole.OPS_ADMIN,
        )

        # 4. Collection & folder ZIP exports watermark confidential PDFs
        conf_grp = ArchiveGroup.objects.create(
            name="Repair Conf ZIP", is_active=True, sensitivity=ArchiveGroup.Sensitivity.CONFIDENTIAL
        )
        conf_grp.members.add(super_u)
        conf_folder = Folder.objects.create(group=conf_grp, name="ConfSub", created_by=super_u)
        conf_mat = Material.objects.create(title="Conf Zip PDF", uploaded_by=super_u, folder=conf_folder)
        conf_mat.groups.add(conf_grp)
        conf_ver = MaterialVersion.objects.create(
            material=conf_mat,
            version_number=1,
            original_name="conf_zip.pdf",
            extension=".pdf",
            file_size=len(raw_pdf),
            sha256=hashlib.sha256(raw_pdf).hexdigest(),
            status=MaterialVersion.Status.READY,
            created_by=super_u,
        )
        conf_ver.original_file.save(
            "conf_zip.pdf", SimpleUploadedFile("conf_zip.pdf", raw_pdf, content_type="application/pdf")
        )
        conf_mat.current_version = conf_ver
        conf_mat.save(update_fields=["current_version"])

        col = MaterialCollection.objects.create(name="Rep Conf Col", created_by=super_u)
        col.groups.add(conf_grp)
        CollectionItem.objects.create(collection=col, material=conf_mat, added_by=super_u)

        self.client.force_login(super_u)
        r_col_zip = self.client.get(reverse("collection_export", args=[col.pk]))
        self.assertEqual(r_col_zip.status_code, 200)
        col_zip_bytes = b"".join(r_col_zip.streaming_content)
        with zipfile.ZipFile(io.BytesIO(col_zip_bytes), "r") as zf:
            pdf_entries = [n for n in zf.namelist() if n.endswith(".pdf")]
            self.assertTrue(pdf_entries)
            exported_pdf = zf.read(pdf_entries[0])
            self.assertTrue(exported_pdf.startswith(b"%PDF-"))
            self.assertNotEqual(exported_pdf, raw_pdf)

        r_fld_zip = self.client.get(reverse("folder_download", args=[conf_folder.pk]))
        self.assertEqual(r_fld_zip.status_code, 200)
        fld_zip_bytes = b"".join(r_fld_zip.streaming_content)
        with zipfile.ZipFile(io.BytesIO(fld_zip_bytes), "r") as zf:
            pdf_entries = [n for n in zf.namelist() if n.endswith(".pdf")]
            self.assertTrue(pdf_entries)
            exported_fld_pdf = zf.read(pdf_entries[0])
            self.assertTrue(exported_fld_pdf.startswith(b"%PDF-"))
            self.assertNotEqual(exported_fld_pdf, raw_pdf)

        # 5. create_material_with_initial_version 4-arg mock shim preserves security_flags without TypeError
        def four_arg_mock(*, material, uploaded_file, user, version_number=1):
            return real_create_version(
                material=material,
                uploaded_file=uploaded_file,
                user=user,
                version_number=version_number,
            )

        with patch("library.services.uploads.create_version", side_effect=four_arg_mock):
            shim_mat, shim_ver = create_material_with_initial_version(
                user=super_u,
                locked_groups=[conf_grp],
                target_folder=conf_folder,
                title="Four Arg Shim Mat",
                uploaded_file=SimpleUploadedFile("shim.txt", b"shim body", content_type="text/plain"),
                security_flags={"risk_level": "warning", "reasons": ["test_shim"]},
            )
        shim_ver.refresh_from_db()
        self.assertEqual(shim_ver.security_flags.get("risk_level"), "warning")

        # 6. review CLI & MCP specs
        import importlib.util

        mcp_path = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "scripts" / "teaminfo_mcp.py"
        spec_m = importlib.util.spec_from_file_location("teaminfo_mcp_rev", mcp_path)
        mcp_mod = importlib.util.module_from_spec(spec_m)
        spec_m.loader.exec_module(mcp_mod)
        self.assertIn("teaminfo_review", mcp_mod.TOOL_SPECS)
        rev_args, _ = mcp_mod._build_review_args(
            {"material_id": 42, "due_date": "2026-12-31", "due_note": "Check", "assigned_reviewer": "alice"}
        )
        self.assertEqual(rev_args[0], "review")
        self.assertIn("--due-date=2026-12-31", rev_args)
        self.assertIn("--assigned-reviewer=alice", rev_args)

        cli_path = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"
        spec_c = importlib.util.spec_from_file_location("teaminfo_cli_rev", cli_path)
        cli_mod = importlib.util.module_from_spec(spec_c)
        spec_c.loader.exec_module(cli_mod)
        parser = cli_mod.build_parser()
        parsed_rev = parser.parse_args(["review", "42", "--due-date", "2026-12-31", "--assigned-reviewer", "alice"])
        self.assertEqual(parsed_rev.material_id, 42)
        self.assertEqual(parsed_rev.due_date, "2026-12-31")
        self.assertEqual(parsed_rev.assigned_reviewer, "alice")


class C4CoverageExpansionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser("c4cov_admin", "c4adm@example.com", "StrongPass!234")
        UserAccountState.objects.create(user=self.admin, must_change_password=False, onboarding_dismissed=True)
        self.ops = User.objects.create_user("c4cov_ops", "c4ops@example.com", "StrongPass!234", is_staff=True)
        UserAccountState.objects.create(
            user=self.ops,
            must_change_password=False,
            onboarding_dismissed=True,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
        )
        self.member = User.objects.create_user("c4cov_mem", "c4mem@example.com", "StrongPass!234")
        UserAccountState.objects.create(user=self.member, must_change_password=False, onboarding_dismissed=True)

        self.std_group = ArchiveGroup.objects.create(name="C4 Cov Std", is_public=False, allow_external_share=True)
        self.conf_group = ArchiveGroup.objects.create(
            name="C4 Cov Conf",
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.CONFIDENTIAL,
            allow_external_share=True,
        )
        self.sec_group = ArchiveGroup.objects.create(
            name="C4 Cov Secret",
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
            allow_external_share=False,
        )
        self.std_group.managers.add(self.admin)
        self.std_group.members.add(self.member)
        self.conf_group.managers.add(self.admin)
        self.sec_group.managers.add(self.admin)
        GroupMembership.objects.get_or_create(
            user=self.admin, group=self.std_group, defaults={"role": GroupMembership.Role.MANAGER}
        )
        GroupMembership.objects.get_or_create(
            user=self.member, group=self.std_group, defaults={"role": GroupMembership.Role.CONTRIBUTOR}
        )
        GroupMembership.objects.get_or_create(
            user=self.admin, group=self.conf_group, defaults={"role": GroupMembership.Role.MANAGER}
        )
        GroupMembership.objects.get_or_create(
            user=self.admin, group=self.sec_group, defaults={"role": GroupMembership.Role.MANAGER}
        )

    def test_totp_qr_matrix_svg_and_crypto_error_branches(self):
        from library.services import totp as totp_svc

        secret = totp_svc.generate_totp_secret()
        uri = totp_svc.build_totp_uri("alice@teaminfo", secret)
        mat_small = totp_svc.encode_qr_matrix(uri)
        self.assertGreaterEqual(len(mat_small), 21)
        svg = totp_svc.render_totp_qr_svg(uri)
        self.assertIn("<svg", svg)
        self.assertIn("<path", svg)

        # Trigger >= version 7 (includes _version_bits and multi-block RS interleaving)
        long_payload = "https://teaminfo.example.com/otp/" + ("a1b2c3d4e5" * 16)
        mat_v7 = totp_svc.encode_qr_matrix(long_payload)
        self.assertGreaterEqual(len(mat_v7), 45)
        with self.assertRaises(ValueError):
            totp_svc.encode_qr_matrix("x" * 1000)

        # Crypto & verification error branches
        with self.assertRaises(ValueError):
            totp_svc.encrypt_totp_secret("")
        with self.assertRaises(ValueError):
            totp_svc.decrypt_totp_secret("bad-prefix")
        with self.assertRaises(ValueError):
            totp_svc.decrypt_totp_secret("v1:not-valid-b64!!!")
        with self.assertRaises(ValueError):
            totp_svc.decrypt_totp_secret("v1:AQID")
        enc = totp_svc.encrypt_totp_secret(secret)
        tampered = enc[:-2] + ("AA" if not enc.endswith("AA") else "BB")
        with self.assertRaises(ValueError):
            totp_svc.decrypt_totp_secret(tampered)
        with self.assertRaises(ValueError):
            totp_svc.hotp_code(secret, -1)
        with self.assertRaises(ValueError):
            totp_svc.hotp_code("", 1)

        self.assertEqual(totp_svc.verify_totp_code(secret, "abc"), (False, None))
        self.assertEqual(totp_svc.verify_totp_code(secret, "12345"), (False, None))
        self.assertFalse(totp_svc.verify_device_totp(None, "123456"))

        dev = UserTOTPDevice.objects.create(
            user=self.member,
            secret_encrypted="v1:AAAA" + "A" * 80,
            is_confirmed=True,
        )
        self.assertFalse(totp_svc.verify_device_totp(dev, "123456"))
        self.assertFalse(totp_svc.consume_recovery_code(dev, "short"))

    def test_oidc_and_ldap_adapter_paths(self):
        import base64
        import socket as std_socket
        import sys
        from urllib.error import HTTPError, URLError

        from library.services import oidc_ldap

        with override_settings(
            AUTH_OIDC_ENABLED=True,
            OIDC_CLIENT_ID="cid",
            OIDC_CLIENT_SECRET="csec",
            OIDC_ISSUER="https://idp.example.com",
            OIDC_AUTO_CREATE_USER=True,
        ):
            self.assertTrue(oidc_ldap.is_oidc_enabled())
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap._http_json("ftp://bad.example.com")

            class _Resp:
                def __init__(self, body: bytes):
                    self._body = body

                def read(self, _n=None):
                    return self._body

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            with patch("library.services.oidc_ldap.urlopen", return_value=_Resp(b"not-json")):
                with self.assertRaises(oidc_ldap.OIDCAuthError):
                    oidc_ldap._http_json("https://idp.example.com/x")
            with patch("library.services.oidc_ldap.urlopen", return_value=_Resp(b"[1, 2]")):
                with self.assertRaises(oidc_ldap.OIDCAuthError):
                    oidc_ldap._http_json("https://idp.example.com/x")
            with patch(
                "library.services.oidc_ldap.urlopen",
                side_effect=HTTPError("https://idp.example.com", 500, "err", {}, None),
            ):
                with self.assertRaises(oidc_ldap.OIDCAuthError):
                    oidc_ldap._http_json("https://idp.example.com/x")
            with patch("library.services.oidc_ldap.urlopen", side_effect=URLError("down")):
                with self.assertRaises(oidc_ldap.OIDCAuthError):
                    oidc_ldap._http_json("https://idp.example.com/x")

            discovery_doc = {
                "issuer": "https://idp.example.com",
                "authorization_endpoint": "https://idp.example.com/auth",
                "token_endpoint": "https://idp.example.com/token",
                "userinfo_endpoint": "https://idp.example.com/userinfo",
                "jwks_uri": "https://idp.example.com/jwks",
            }
            cache.clear()
            with patch("library.services.oidc_ldap.urlopen", return_value=_Resp(json.dumps(discovery_doc).encode())):
                eps = oidc_ldap.get_oidc_endpoints()
            self.assertEqual(eps["token_endpoint"], "https://idp.example.com/token")
            # Second call hits cache
            eps_cached = oidc_ldap.get_oidc_endpoints()
            self.assertEqual(eps_cached["authorization_endpoint"], "https://idp.example.com/auth")

            req_mock = SimpleNamespace(build_absolute_uri=lambda p: f"https://app.example.com{p}")
            verifier, challenge = oidc_ldap.generate_pkce_pair()
            auth_url = oidc_ldap.build_oidc_authorize_url(
                req_mock,
                state="st1",
                nonce="nc1",
                code_challenge=challenge,
                code_challenge_method="S256",
            )
            self.assertIn("state=st1", auth_url)
            self.assertIn("code_challenge_method=S256", auth_url)

            with patch("library.services.oidc_ldap.urlopen", return_value=_Resp(b'{"access_token":"at1"}')):
                tok_resp = oidc_ldap.exchange_oidc_code(
                    "code1", redirect_uri="https://app.example.com/cb", code_verifier=verifier
                )
            self.assertEqual(tok_resp["access_token"], "at1")

            from cryptography.hazmat.primitives.asymmetric import rsa
            import jwt as pyjwt

            priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            pub_jwk = json.loads(pyjwt.algorithms.RSAAlgorithm.to_jwk(priv_key.public_key()))
            pub_jwk.update({"kid": "c4-rsa-kid", "use": "sig", "alg": "RS256"})
            jwks_payload = {"keys": [pub_jwk]}

            def _rs256_jwt(claims_dict):
                now_ts = int(timezone.now().timestamp())
                full_claims = {
                    "iss": "https://idp.example.com",
                    "aud": "cid",
                    "exp": now_ts + 300,
                    "nbf": now_ts - 10,
                    **claims_dict,
                }
                return pyjwt.encode(full_claims, priv_key, algorithm="RS256", headers={"kid": "c4-rsa-kid"})

            def _alg_none_jwt(claims_dict):
                hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
                pl = base64.urlsafe_b64encode(json.dumps(claims_dict).encode()).decode().rstrip("=")
                return f"{hdr}.{pl}."

            def _urlopen_oidc_dispatch(req_obj, timeout=10):
                target = getattr(req_obj, "full_url", str(req_obj))
                if target.endswith("/jwks"):
                    return _Resp(json.dumps(jwks_payload).encode())
                if target.endswith("/userinfo"):
                    return _Resp(json.dumps({"sub": "u1", "preferred_username": "c4cov_mem"}).encode())
                raise AssertionError(f"Unexpected OIDC URL: {target}")

            ExternalIdentity.objects.create(
                provider="oidc",
                issuer="https://idp.example.com",
                subject="u1",
                user=self.member,
            )

            with patch("library.services.oidc_ldap.urlopen", side_effect=_urlopen_oidc_dispatch):
                claims = oidc_ldap.fetch_oidc_claims(
                    {"id_token": _rs256_jwt({"sub": "u1", "nonce": "nc1"}), "access_token": "at1"},
                    expected_nonce="nc1",
                )
            self.assertEqual(claims["preferred_username"], "c4cov_mem")
            self.assertEqual(oidc_ldap.resolve_oidc_user(claims), self.member)

            # alg=none and HS256 must be rejected
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap.fetch_oidc_claims(
                    {"id_token": _alg_none_jwt({"sub": "u1", "iss": "https://idp.example.com", "aud": "cid"})}
                )
            hs256_tok = pyjwt.encode(
                {
                    "sub": "u1",
                    "iss": "https://idp.example.com",
                    "aud": "cid",
                    "exp": int(timezone.now().timestamp()) + 300,
                },
                "csec",
                algorithm="HS256",
            )
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap.fetch_oidc_claims({"id_token": hs256_tok})

            # Nonce mismatch, malformed JWT, and userinfo subject mismatch
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap.fetch_oidc_claims(
                    {"id_token": _rs256_jwt({"sub": "u1", "nonce": "wrong"})},
                    expected_nonce="nc1",
                )
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap.fetch_oidc_claims({"id_token": "bad.jwt"})
            with patch(
                "library.services.oidc_ldap.urlopen",
                side_effect=lambda req_obj, timeout=10: (
                    _Resp(json.dumps(jwks_payload).encode())
                    if getattr(req_obj, "full_url", str(req_obj)).endswith("/jwks")
                    else _Resp(json.dumps({"sub": "other"}).encode())
                ),
            ):
                with self.assertRaises(oidc_ldap.OIDCAuthError):
                    oidc_ldap.fetch_oidc_claims({"id_token": _rs256_jwt({"sub": "u1"}), "access_token": "at1"})

            # preferred_username alone or privileged is_staff must NOT auto-link existing users
            with override_settings(OIDC_AUTO_CREATE_USER=False, OIDC_AUTO_LINK_VERIFIED_EMAIL=True):
                self.assertIsNone(
                    oidc_ldap.resolve_oidc_user(
                        {
                            "iss": "https://idp.example.com",
                            "sub": "unlinked-sub",
                            "preferred_username": self.member.username,
                        }
                    )
                )
                self.admin.email = "staff_oidc@example.com"
                self.admin.save(update_fields=["email"])
                self.assertIsNone(
                    oidc_ldap.resolve_oidc_user(
                        {
                            "iss": "https://idp.example.com",
                            "sub": "staff-sub",
                            "email": "staff_oidc@example.com",
                            "email_verified": True,
                        }
                    )
                )

            created = oidc_ldap.resolve_oidc_user(
                {
                    "iss": "https://idp.example.com",
                    "sub": "oidc_new_sub",
                    "preferred_username": "oidc_new_u",
                    "email": "oidc@example.com",
                    "given_name": "Ada",
                }
            )
            self.assertIsNotNone(created)
            self.assertEqual(created.username, "oidc_new_u")
            self.assertTrue(
                ExternalIdentity.objects.filter(
                    provider="oidc", issuer="https://idp.example.com", subject="oidc_new_sub", user=created
                ).exists()
            )

        # LDAP helpers + BER bind + stdlib socket & ldap3 mock
        self.assertEqual(oidc_ldap._escape_ldap_dn_value("#alice,=+ "), "\\#alice\\,\\=\\+\\ ")
        self.assertEqual(oidc_ldap._escape_ldap_dn_value(" alice"), "\\ alice")
        self.assertEqual(oidc_ldap._ber_len(200), b"\x81\xc8")
        self.assertEqual(oidc_ldap._ber_read_len(b"\x81\xc8", 0), (200, 2))
        pkt = oidc_ldap._build_ldap_bind_request("uid=alice,dc=example,dc=com", "secret")
        self.assertTrue(pkt.startswith(b"\x30"))
        # Valid LDAP BindResponse packet (resultCode=0)
        bind_ok = b"\x30\x0c\x02\x01\x01\x61\x07\x0a\x01\x00\x04\x00\x04\x00"
        self.assertEqual(oidc_ldap._parse_ldap_bind_result(bind_ok), 0)
        with self.assertRaises(oidc_ldap.LDAPAuthError):
            oidc_ldap._parse_ldap_bind_result(b"\x00\x01")

        fake_sock = MagicMock()
        fake_sock.recv.return_value = bind_ok
        with (
            override_settings(
                AUTH_LDAP_ENABLED=True,
                LDAP_SERVER_URL="ldap://ldap.example.com:389",
                LDAP_BIND_DN_TEMPLATE="uid={username},ou=people,dc=example,dc=com",
                LDAP_AUTO_CREATE_USER=True,
            ),
            patch.dict(sys.modules, {"ldap3": None}),
            patch.object(std_socket, "create_connection", return_value=fake_sock),
        ):
            ldap_user = oidc_ldap.authenticate_ldap("ldap_new_u", "pass123")
        self.assertIsNotNone(ldap_user)
        self.assertEqual(ldap_user.username, "ldap_new_u")

        # ldap3 branch
        fake_conn = MagicMock()
        fake_conn.bind.return_value = True
        fake_ldap3 = SimpleNamespace(
            Server=MagicMock(),
            Connection=MagicMock(return_value=fake_conn),
            SIMPLE="SIMPLE",
        )
        with (
            override_settings(
                AUTH_LDAP_ENABLED=True,
                LDAP_SERVER_URL="ldaps://ldap.example.com",
                LDAP_BIND_DN_TEMPLATE="ou=people,dc=example,dc=com",
            ),
            patch.dict(sys.modules, {"ldap3": fake_ldap3}),
        ):
            self.assertEqual(oidc_ldap.authenticate_ldap("c4cov_mem", "pw"), self.member)

    def test_share_views_html_json_preview_download_and_validation(self):
        from django.core.files.base import ContentFile

        folder = Folder.objects.create(name="ShareFolder", group=self.conf_group, created_by=self.admin)
        mat_txt = Material.objects.create(
            title="Share Txt", uploaded_by=self.admin, folder=folder, record_type=Material.RecordType.MATERIAL
        )
        mat_txt.groups.add(self.conf_group)
        ver_txt = MaterialVersion.objects.create(
            material=mat_txt,
            version_number=1,
            original_file=ContentFile(b"hello share preview", name="share.txt"),
            original_name="share.txt",
            extension=".txt",
            file_size=19,
            sha256="1" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        mat_txt.current_version = ver_txt
        mat_txt.save(update_fields=["current_version"])

        self.client.force_login(self.admin)
        shares_url = reverse("material_shares", args=[mat_txt.pk])

        # HTML & JSON validation errors
        bad_exp = self.client.post(
            shares_url,
            {"action": "create", "expires_at": "not-a-date"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(bad_exp.status_code, 400)
        bad_mv = self.client.post(
            shares_url,
            {"action": "create", "max_views": "0"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(bad_mv.status_code, 400)

        # JSON create with allow_download=False + GET JSON list
        created_resp = self.client.post(
            shares_url,
            {"action": "create", "ttl_days": "2", "allow_download_present": "1", "label": "NoDL"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(created_resp.status_code, 201)
        token_no_dl = created_resp.json()["share_path"].strip("/").split("/")[-1]

        list_resp = self.client.get(shares_url, HTTP_ACCEPT="application/json")
        self.assertEqual(list_resp.status_code, 200)
        self.assertGreaterEqual(len(list_resp.json()["links"]), 1)

        # Anonymous preview + download blocked when allow_download=False
        anon = Client()
        pub_url = reverse("share_public", args=[token_no_dl])
        self.assertEqual(anon.post(pub_url).status_code, 302)  # POST without passcode redirects
        self.assertEqual(anon.get(pub_url + "?preview=1").status_code, 200)
        self.assertEqual(anon.get(pub_url + "?download=1").status_code, 404)

        # Revoke via JSON (idempotent 200)
        link_id = created_resp.json()["id"]
        rev1 = self.client.post(shares_url, {"action": "revoke", "link_id": link_id}, HTTP_ACCEPT="application/json")
        self.assertEqual(rev1.status_code, 200)
        rev2 = self.client.post(shares_url, {"action": "revoke", "link_id": link_id}, HTTP_ACCEPT="application/json")
        self.assertEqual(rev2.status_code, 200)

        # Secret-group material share creation blocked (400 JSON / 302 HTML)
        sec_folder = Folder.objects.create(name="SecShareF", group=self.sec_group, created_by=self.admin)
        mat_sec = Material.objects.create(title="SecShare", uploaded_by=self.admin, folder=sec_folder)
        mat_sec.groups.add(self.sec_group)
        r_sec = self.client.post(
            reverse("material_shares", args=[mat_sec.pk]),
            {"action": "create"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_sec.status_code, 400)

        # HTML create with PDF watermark preview
        mat_pdf = Material.objects.create(
            title="Share PDF", uploaded_by=self.admin, folder=folder, record_type=Material.RecordType.MATERIAL
        )
        mat_pdf.groups.add(self.conf_group)
        pdf_bytes = _make_pdf_bytes()
        ver_pdf = MaterialVersion.objects.create(
            material=mat_pdf,
            version_number=1,
            original_file=ContentFile(pdf_bytes, name="wm.pdf"),
            original_name="wm.pdf",
            extension=".pdf",
            file_size=len(pdf_bytes),
            sha256="2" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        mat_pdf.current_version = ver_pdf
        mat_pdf.save(update_fields=["current_version"])
        from library.services.shares import create_external_share_link

        _, raw_pdf_tok = create_external_share_link(material=mat_pdf, created_by=self.admin, allow_download=True)
        wm_prev = anon.get(reverse("share_public", args=[raw_pdf_tok]) + "?preview=1")
        self.assertEqual(wm_prev.status_code, 200)
        self.assertEqual(wm_prev.headers.get("X-Watermark-Applied"), "1")

    def test_content_security_ole2_pdf_objects_and_clamav_policy_branches(self):
        import socket as std_socket

        # OLE2 macro detection
        ole_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 32 + b"_VBA_PROJECT"
        with override_settings(UPLOAD_BLOCK_MACROS=True):
            res_ole = scan_file_content_security(ole_bytes, filename="legacy.doc", extension=".doc")
        self.assertEqual(res_ole["risk_level"], "blocked")
        self.assertTrue(res_ole["has_macro"])

        # ClamAV clean, infected (blocked), and error branches
        clean_sock = MagicMock()
        clean_sock.__enter__.return_value = clean_sock
        clean_sock.recv.side_effect = [b"stream: OK\x00"]
        with (
            override_settings(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=3310),
            patch.object(std_socket, "create_connection", return_value=clean_sock),
        ):
            res_clean = scan_file_content_security(b"clean text", filename="ok.txt", extension=".txt")
        self.assertEqual(res_clean["clamav_status"], "clean")
        self.assertEqual(res_clean["risk_level"], "clean")

        inf_sock = MagicMock()
        inf_sock.__enter__.return_value = inf_sock
        inf_sock.recv.side_effect = [b"stream: Eicar-Test-Signature FOUND\x00"]
        with (
            override_settings(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=3310, UPLOAD_BLOCK_MALWARE=True),
            patch.object(std_socket, "create_connection", return_value=inf_sock),
        ):
            res_inf = scan_file_content_security(b"bad", filename="eicar.txt", extension=".txt")
        self.assertEqual(res_inf["clamav_status"], "infected")
        self.assertEqual(res_inf["risk_level"], "blocked")

        with (
            override_settings(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=3310),
            patch.object(std_socket, "create_connection", side_effect=OSError("refused")),
        ):
            res_err = scan_file_content_security(b"plain", filename="a.txt", extension=".txt")
        self.assertEqual(res_err["clamav_status"], "error")

    def test_django_admin_changelists_forms_and_sod_isolation(self):
        folder = Folder.objects.create(name="AdmSecFolder", group=self.sec_group, created_by=self.admin)
        mat_sec = Material.objects.create(title="Adm Secret Mat", uploaded_by=self.admin, folder=folder)
        mat_sec.groups.add(self.sec_group)
        mat_std = Material.objects.create(title="Adm Std Mat", uploaded_by=self.admin)
        mat_std.groups.add(self.std_group)
        pat_std, _ = PersonalAccessToken.create_token(user=self.member, name="AdmPAT")
        pat_adm, _ = PersonalAccessToken.create_token(user=self.admin, name="AdmSecretPAT")
        share_std = ExternalShareLink.objects.create(
            material=mat_std,
            created_by=self.admin,
            token_hash="h" * 64,
            token_prefix="adm12345",
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        AuditLog.objects.create(actor=self.admin, action="system.maintenance", object_type="System", object_id="1")

        self.client.force_login(self.admin)
        changelist_names = [
            "admin:library_archivegroup_changelist",
            "admin:library_groupmembership_changelist",
            "admin:library_materialcategory_changelist",
            "admin:library_auditlog_changelist",
            "admin:library_materialcollection_changelist",
            "admin:library_journal_changelist",
            "admin:library_publicationmetadata_changelist",
            "admin:library_uploadbatch_changelist",
            "admin:library_storedfile_changelist",
            "admin:library_starredmaterial_changelist",
            "admin:library_recentmaterialaccess_changelist",
            "admin:library_savedfilter_changelist",
            "admin:library_materialannotation_changelist",
            "admin:library_materialrelation_changelist",
            "admin:library_personalaccesstoken_changelist",
            "admin:library_externalsharelink_changelist",
            "admin:auth_user_changelist",
        ]
        for url_name in changelist_names:
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200, url_name)

        self.assertEqual(
            self.client.get(reverse("admin:library_archivegroup_change", args=[self.std_group.pk])).status_code, 200
        )
        self.assertEqual(
            self.client.get(reverse("admin:library_personalaccesstoken_change", args=[pat_std.pk])).status_code, 200
        )
        self.assertEqual(
            self.client.get(reverse("admin:library_externalsharelink_change", args=[share_std.pk])).status_code, 200
        )

        # ops_admin cannot view secret group / secret group membership / secret material in Admin
        self.client.force_login(self.ops)
        sec_gm = GroupMembership.objects.get(user=self.admin, group=self.sec_group)
        for denied_url in (
            reverse("admin:library_archivegroup_change", args=[self.sec_group.pk]),
            reverse("admin:library_groupmembership_change", args=[sec_gm.pk]),
            reverse("admin:library_personalaccesstoken_change", args=[pat_adm.pk]),
        ):
            r_ops = self.client.get(denied_url)
            self.assertIn(r_ops.status_code, (302, 403))

    def test_auth_device_labels_throttling_oidc_views_and_system_dlq_metrics_errors(self):
        from library.views import auth as auth_views

        # Device label parser branches
        samples = [
            ("", "未知设备"),
            ("curl/8.4.0", "命令行 (curl)"),
            ("python-requests/2.31.0", "Python 客户端"),
            ("Mozilla/5.0 (Windows NT 10.0) Edg/120.0", "Edge · Windows"),
            ("Mozilla/5.0 (Macintosh; Intel Mac OS X) Safari/605.1.15", "Safari · macOS"),
            ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) CriOS/120.0", "Chrome · iOS"),
            ("Mozilla/5.0 (Linux; Android 14) Firefox/121.0", "Firefox · Android"),
            ("Mozilla/5.0 (X11; Linux x86_64) OPR/105.0", "Opera · Linux"),
        ]
        for ua, expected in samples:
            self.assertEqual(auth_views.parse_device_label(ua), expected)

        # Login throttling via AuditLog failure records
        with override_settings(LOGIN_THROTTLE_WINDOW_SECONDS=300, LOGIN_THROTTLE_LIMIT=2, LOGIN_THROTTLE_IP_LIMIT=10):
            self.assertFalse(auth_views._is_login_throttled(self.member.username, "203.0.113.5"))
            AuditLog.objects.create(
                actor=None,
                action="login.failure",
                object_type="User",
                details={"username": self.member.username, "remote_ip": "203.0.113.5"},
            )
            AuditLog.objects.create(
                actor=None,
                action="login.failure",
                object_type="User",
                details={"username": self.member.username, "remote_ip": "203.0.113.5"},
            )
            self.assertTrue(auth_views._is_login_throttled(self.member.username, "203.0.113.5"))

        # OIDC login & callback views (disabled returns 404)
        anon = Client()
        with override_settings(AUTH_OIDC_ENABLED=False):
            self.assertEqual(anon.get(reverse("login_oidc")).status_code, 404)
            self.assertEqual(anon.get(reverse("login_oidc_callback")).status_code, 404)

        ExternalIdentity.objects.get_or_create(
            provider="oidc",
            issuer="https://idp.example.com",
            subject="cov-sub-1",
            defaults={"user": self.member},
        )
        with (
            override_settings(
                AUTH_OIDC_ENABLED=True,
                OIDC_CLIENT_ID="cid",
                OIDC_ISSUER="https://idp.example.com",
                OIDC_AUTHORIZE_URL="https://idp.example.com/auth",
                OIDC_TOKEN_URL="https://idp.example.com/token",
                OIDC_JWKS_URI="https://idp.example.com/jwks",
            ),
            patch("library.views.auth.exchange_oidc_code", return_value={"access_token": "at", "id_token": "h.p.s"}),
            patch(
                "library.views.auth.fetch_oidc_claims",
                return_value={
                    "sub": "cov-sub-1",
                    "iss": "https://idp.example.com",
                    "preferred_username": "c4cov_mem",
                },
            ),
        ):
            r_go = anon.get(reverse("login_oidc"))
            self.assertEqual(r_go.status_code, 302)
            self.assertIn("https://idp.example.com/auth", r_go["Location"])
            self.assertIn("code_challenge_method=S256", r_go["Location"])
            sess = anon.session
            state_val = sess.get("_oidc_state", "")
            self.assertTrue(state_val)
            self.assertTrue(sess.get("_oidc_code_verifier"))
            r_cb_ok = anon.get(reverse("login_oidc_callback"), {"code": "c1", "state": state_val})
            self.assertEqual(r_cb_ok.status_code, 302)
            self.assertEqual(int(anon.session.get("_auth_user_id")), self.member.pk)
            # State mismatch fallback
            r_cb_bad = anon.get(reverse("login_oidc_callback"), {"code": "c1", "state": "wrong"})
            self.assertEqual(r_cb_bad.status_code, 302)

        # /metrics CIDR allowlist
        with override_settings(METRICS_ENABLED=True, METRICS_BEARER_TOKEN="", METRICS_ALLOWLIST=["127.0.0.1/32"]):
            self.assertEqual(self.client.get("/metrics", REMOTE_ADDR="127.0.0.1").status_code, 200)
            self.assertEqual(self.client.get("/metrics", REMOTE_ADDR="198.51.100.2").status_code, 403)

    def test_chunked_upload_service_validation_and_error_branches(self):
        import tempfile

        from library.services import uploads as chunk_svc

        self.conf_group.members.add(self.member)
        GroupMembership.objects.get_or_create(
            user=self.member, group=self.conf_group, defaults={"role": GroupMembership.Role.CONTRIBUTOR}
        )

        with tempfile.TemporaryDirectory() as tmpd, override_settings(DATA_ROOT=tmpd):
            # Init validation errors
            for bad_kwargs in (
                {"filename": "../", "total_size": 10, "group": self.std_group},
                {"filename": "a.txt", "total_size": -1, "group": self.std_group},
                {"filename": "a.txt", "total_size": 10, "chunk_size": 0, "group": self.std_group},
                {"filename": "a.txt", "total_size": 10, "expected_sha256": "not-sha", "group": self.std_group},
                {"filename": "a.txt", "total_size": 10, "group_ids": []},
            ):
                with self.assertRaises(chunk_svc.ChunkUploadValidationError):
                    chunk_svc.init_chunked_upload(self.member, **bad_kwargs)

            with override_settings(MAX_CHUNKED_FILE_SIZE=5):
                with self.assertRaises(chunk_svc.ChunkUploadTooLargeError):
                    chunk_svc.init_chunked_upload(self.member, filename="big.bin", total_size=10, group=self.std_group)

            # Public group requires confirm_public=True when user also has private groups
            pub_grp = ArchiveGroup.objects.create(name="PubCov", is_public=True, allow_public_write=True)
            with self.assertRaises(chunk_svc.ChunkUploadValidationError):
                chunk_svc.init_chunked_upload(self.member, filename="p.txt", total_size=4, group=pub_grp)

            with self.assertRaises(chunk_svc.ChunkUploadValidationError):
                chunk_svc.init_chunked_upload(
                    self.member,
                    filename="bad_extra.bin",
                    total_size=4,
                    group=self.std_group,
                    metadata={"extra_metadata": {"unknown_key": "x"}},
                )

            sess = chunk_svc.init_chunked_upload(
                self.member,
                filename="chunks.bin",
                total_size=10,
                chunk_size=5,
                expected_sha256=hashlib.sha256(b"0123456789").hexdigest(),
                group=self.std_group,
                metadata={"tags": "c4, chunk", "extra_metadata": {"source_note": "test"}},
            )
            # Chunk index & size & hash validation errors
            with self.assertRaises(chunk_svc.ChunkUploadValidationError):
                chunk_svc.store_chunk(self.member, sess.upload_id, 5, b"01234")
            with self.assertRaises(chunk_svc.ChunkUploadValidationError):
                chunk_svc.store_chunk(self.member, sess.upload_id, 0, b"012")
            with self.assertRaises(chunk_svc.ChunkUploadValidationError):
                chunk_svc.store_chunk(self.member, sess.upload_id, 0, b"01234", chunk_sha256="0" * 64)

            # Incomplete complete raises
            chunk_svc.store_chunk(self.member, sess.upload_id, 0, b"01234")
            with self.assertRaises(chunk_svc.ChunkUploadValidationError):
                chunk_svc.complete_chunked_upload(self.member, sess.upload_id)

            # Wrong second chunk triggers assembled SHA mismatch
            chunk_svc.store_chunk(self.member, sess.upload_id, 1, b"XXXXX")
            with self.assertRaises(chunk_svc.ChunkUploadValidationError):
                chunk_svc.complete_chunked_upload(self.member, sess.upload_id)

            # Abort session & verify subsequent store_chunk hits conflict
            chunk_svc.abort_chunked_upload(self.member, sess.upload_id)
            with self.assertRaises(chunk_svc.ChunkUploadConflictError):
                chunk_svc.store_chunk(self.member, sess.upload_id, 0, b"01234")

    def test_health_ready_metrics_and_system_status_async_redis_circuit_branches(self):
        import sys

        fake_conn = MagicMock()
        fake_conn.ping.return_value = True
        fake_job = SimpleNamespace(
            id="job-err-1",
            func_name="library.tasks.process_version",
            ended_at=None,
            created_at=None,
            exc_info="SecretToken=abc Traceback",
        )
        fake_reg = MagicMock(count=1)
        fake_reg.get_job_ids.return_value = ["job-err-1", "job-missing"]
        fake_queue = MagicMock(count=2)

        fake_redis_mod = SimpleNamespace(from_url=MagicMock(return_value=fake_conn))
        fake_rq_mod = SimpleNamespace(
            Queue=MagicMock(return_value=fake_queue), Worker=SimpleNamespace(all=MagicMock(return_value=["w1"]))
        )
        fake_rq_job_mod = SimpleNamespace(Job=SimpleNamespace(fetch_many=MagicMock(return_value=[fake_job, None])))
        fake_rq_reg_mod = SimpleNamespace(FailedJobRegistry=MagicMock(return_value=fake_reg))

        self.client.force_login(self.admin)
        reset_meili_circuit()
        for _ in range(5):
            record_meili_failure()

        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                REDIS_URL="redis://127.0.0.1:6379/0",
                MEILI_ENABLED=True,
                MEILI_REQUIRED_FOR_READY=True,
                METRICS_ENABLED=True,
                METRICS_BEARER_TOKEN="m-tok",
            ),
            patch.dict(
                sys.modules,
                {
                    "redis": fake_redis_mod,
                    "rq": fake_rq_mod,
                    "rq.job": fake_rq_job_mod,
                    "rq.registry": fake_rq_reg_mod,
                },
            ),
        ):
            r_ready = self.client.get("/health/ready")
            self.assertEqual(r_ready.status_code, 503)
            self.assertEqual(r_ready.json()["checks"]["meilisearch"]["status"], "circuit_open")

            with patch(
                "library.services.storage_governance.os.walk",
                side_effect=AssertionError("os.walk forbidden inside metrics_view"),
            ):
                r_met = self.client.get("/metrics", HTTP_AUTHORIZATION="Bearer m-tok")
            self.assertEqual(r_met.status_code, 200)
            met_text = r_met.content.decode()
            self.assertIn("teaminfo_rq_failed_jobs 4", met_text)
            self.assertIn("teaminfo_orphan_storage_bytes -1", met_text)
            self.assertIn("teaminfo_orphan_storage_cache_hit 0", met_text)

            r_sys = self.client.get(reverse("system_status"))
            self.assertEqual(r_sys.status_code, 200)
            self.assertContains(r_sys, "job-err-1")

            # DLQ invalid queue / missing job error path
            r_bad_dlq = self.client.post(
                reverse("system_status"), {"action": "dlq_retry", "queue_name": "invalid", "job_id": "1"}
            )
            self.assertEqual(r_bad_dlq.status_code, 302)
        reset_meili_circuit()

    def test_web_chunked_upload_endpoints_validation_and_roundtrip(self):
        import tempfile

        self.client.force_login(self.member)
        init_url = reverse("chunked_upload_init")

        # JSON / param validation branches in web chunked_upload_init
        self.assertEqual(self.client.post(init_url, data="{bad", content_type="application/json").status_code, 400)
        self.assertEqual(
            self.client.post(init_url, data=json.dumps([1, 2]), content_type="application/json").status_code, 400
        )
        for bad_payload in (
            {"filename": "x.txt", "total_size": "abc"},
            {"filename": "x.txt", "total_size": 10, "chunk_size": "0"},
            {"filename": "x.txt", "total_size": 10, "material_id": "bad"},
            {"filename": "x.txt", "total_size": 10, "folder_id": "bad"},
            {"filename": "x.txt", "total_size": 10, "group_id": "bad"},
            {"filename": "x.txt", "total_size": 10, "group_ids": "not-list"},
            {"filename": "x.txt", "total_size": 10, "group_ids": ["bad"]},
        ):
            self.assertEqual(
                self.client.post(init_url, data=json.dumps(bad_payload), content_type="application/json").status_code,
                400,
            )
        for missing_payload in (
            {"filename": "x.txt", "total_size": 10, "material_id": 999999},
            {"filename": "x.txt", "total_size": 10, "folder_id": 999999},
            {"filename": "x.txt", "total_size": 10, "group_id": 999999},
        ):
            self.assertEqual(
                self.client.post(
                    init_url, data=json.dumps(missing_payload), content_type="application/json"
                ).status_code,
                404,
            )

        with tempfile.TemporaryDirectory() as tmpd, override_settings(DATA_ROOT=tmpd):
            content = b"web-chunked-body-1234"
            sha = hashlib.sha256(content).hexdigest()
            r_init = self.client.post(
                init_url,
                data=json.dumps(
                    {
                        "filename": "web_chunk.txt",
                        "total_size": len(content),
                        "chunk_size": 10,
                        "expected_sha256": sha,
                        "group_ids": [self.std_group.pk],
                        "metadata": {"title": "Web Chunk Mat", "tags": "web, chunk"},
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(r_init.status_code, 201)
            uid = r_init.json()["upload_id"]

            r_stat = self.client.get(reverse("chunked_upload_status", args=[uid]))
            self.assertEqual(r_stat.status_code, 200)

            r_bad_part = self.client.put(reverse("chunked_upload_part", args=[uid, 9]), data=b"x")
            self.assertEqual(r_bad_part.status_code, 400)

            self.assertEqual(
                self.client.put(reverse("chunked_upload_part", args=[uid, 0]), data=content[:10]).status_code, 200
            )
            self.assertEqual(
                self.client.put(reverse("chunked_upload_part", args=[uid, 1]), data=content[10:20]).status_code, 200
            )
            self.assertEqual(
                self.client.put(reverse("chunked_upload_part", args=[uid, 2]), data=content[20:]).status_code, 200
            )

            r_bad_comp = self.client.post(
                reverse("chunked_upload_complete", args=[uid]),
                data="{bad",
                content_type="application/json",
            )
            self.assertEqual(r_bad_comp.status_code, 400)
            r_comp = self.client.post(
                reverse("chunked_upload_complete", args=[uid]),
                data=json.dumps({"expected_sha256": sha}),
                content_type="application/json",
            )
            self.assertEqual(r_comp.status_code, 200)
            self.assertTrue(r_comp.json()["ok"])

            # Abort endpoint on new session
            r_init2 = self.client.post(
                init_url,
                data=json.dumps(
                    {
                        "filename": "web_abort.txt",
                        "total_size": 5,
                        "group_ids": [self.std_group.pk],
                    }
                ),
                content_type="application/json",
            )
            uid2 = r_init2.json()["upload_id"]
            self.assertEqual(self.client.delete(reverse("chunked_upload_abort", args=[uid2])).status_code, 200)

            # Web /upload/ blocked by UPLOAD_BLOCK_MACROS & mode=new_version upgrade
            self.client.force_login(self.admin)
            with override_settings(UPLOAD_BLOCK_MACROS=True):
                r_blk = self.client.post(
                    reverse("upload"),
                    {
                        "groups": [str(self.std_group.pk)],
                        "files": SimpleUploadedFile(
                            "bad_js.pdf",
                            _make_pdf_bytes(extra_raw=b"/JavaScript"),
                            content_type="application/pdf",
                        ),
                    },
                )
            self.assertEqual(r_blk.status_code, 200)
            self.assertFalse(Material.objects.filter(title="bad_js.pdf").exists())
