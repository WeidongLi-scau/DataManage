from __future__ import annotations

from io import BytesIO
from pathlib import Path
import re
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from pypdf import PdfWriter
import requests

from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    GroupMembership,
    Material,
    MaterialCollection,
    MaterialTextChunk,
    MaterialVersion,
    Notification,
    NotificationWebhook,
    UserAccountState,
)
from library.services.notifications import compute_webhook_signature

User = get_user_model()
REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_pdf_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=400)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


class WebhookManagementTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(
            username="p5_admin",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(user=self.admin, must_change_password=False)

        self.mgr_a = User.objects.create_user(username="p5_mgr_a", password="Password123!")
        UserAccountState.objects.create(user=self.mgr_a, must_change_password=False)

        self.member = User.objects.create_user(username="p5_member", password="Password123!")
        UserAccountState.objects.create(user=self.member, must_change_password=False)

        self.auditor = User.objects.create_user(username="p5_auditor", password="Password123!")
        UserAccountState.objects.create(
            user=self.auditor,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.AUDITOR,
        )

        self.ops_admin = User.objects.create_user(username="p5_ops", password="Password123!")
        UserAccountState.objects.create(
            user=self.ops_admin,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
        )

        self.group_a = ArchiveGroup.objects.create(name="P5 Group A", is_public=False, is_active=True)
        self.group_b = ArchiveGroup.objects.create(name="P5 Group B", is_public=False, is_active=True)
        GroupMembership.objects.create(user=self.mgr_a, group=self.group_a, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.member, group=self.group_a, role=GroupMembership.Role.CONTRIBUTOR)

        self.hook_a = NotificationWebhook.objects.create(
            name="Hook Alpha",
            provider=NotificationWebhook.Provider.GENERIC_JSON,
            url="https://hooks.example.com/alpha",
            secret="alpha_secret_val",
            group=self.group_a,
            event_types=[Notification.Kind.MENTION],
            is_active=True,
            created_by=self.mgr_a,
        )
        self.hook_b = NotificationWebhook.objects.create(
            name="Hook Beta",
            provider=NotificationWebhook.Provider.WECOM,
            url="https://hooks.example.com/beta",
            secret="beta_secret_val",
            group=self.group_b,
            is_active=True,
            created_by=self.admin,
        )
        self.global_hook = NotificationWebhook.objects.create(
            name="Global Hook",
            provider=NotificationWebhook.Provider.GENERIC_JSON,
            url="https://hooks.example.com/global",
            secret="global_secret_val",
            group=None,
            is_active=True,
            created_by=self.admin,
        )

    def test_webhook_scope_wording_edit_and_clear_secret(self):
        wh_url = reverse("manage_webhooks")
        self.client.force_login(self.admin)

        r_get = self.client.get(wh_url)
        self.assertEqual(r_get.status_code, 200)
        html = r_get.content.decode("utf-8")
        self.assertIn("全局（仅投递公共与非涉密组通知；绝密分组永久隔离）", html)
        self.assertNotIn("alpha_secret_val", html)
        self.assertNotIn("global_secret_val", html)

        # GET ?edit=<id> pre-populates edit form without leaking raw secret
        r_edit_get = self.client.get(f"{wh_url}?edit={self.hook_a.pk}")
        self.assertEqual(r_edit_get.status_code, 200)
        edit_html = r_edit_get.content.decode("utf-8")
        self.assertIn('name="action" value="update"', edit_html)
        self.assertIn('name="clear_secret" value="1"', edit_html)
        self.assertIn("Hook Alpha", edit_html)
        self.assertNotIn("alpha_secret_val", edit_html)

        # Blank secret preserves encrypted ciphertext
        orig_cipher = self.hook_a.secret
        with override_settings(NOTIFICATION_WEBHOOK_STRICT_DNS=False):
            r_keep = self.client.post(
                wh_url,
                {
                    "action": "update",
                    "webhook_id": str(self.hook_a.pk),
                    "name": "Hook Alpha Renamed",
                    "provider": NotificationWebhook.Provider.FEISHU,
                    "url": "https://hooks.example.com/alpha-v2",
                    "secret": "",
                    "group_id": str(self.group_a.pk),
                    "is_active": "on",
                },
            )
        self.assertEqual(r_keep.status_code, 302)
        self.hook_a.refresh_from_db()
        self.assertEqual(self.hook_a.name, "Hook Alpha Renamed")
        self.assertEqual(self.hook_a.provider, NotificationWebhook.Provider.FEISHU)
        self.assertEqual(self.hook_a.secret, orig_cipher)
        self.assertEqual(self.hook_a.get_secret(), "alpha_secret_val")

        # clear_secret=1 removes encrypted secret
        with override_settings(NOTIFICATION_WEBHOOK_STRICT_DNS=False):
            r_clear = self.client.post(
                wh_url,
                {
                    "action": "update",
                    "webhook_id": str(self.hook_a.pk),
                    "name": "Hook Alpha Cleared",
                    "provider": NotificationWebhook.Provider.GENERIC_JSON,
                    "url": "https://hooks.example.com/alpha-v2",
                    "secret": "",
                    "clear_secret": "1",
                    "group_id": str(self.group_a.pk),
                    "is_active": "on",
                },
            )
        self.assertEqual(r_clear.status_code, 302)
        self.hook_a.refresh_from_db()
        self.assertEqual(self.hook_a.secret, "")
        self.assertEqual(self.hook_a.get_secret(), "")
        self.assertTrue(
            AuditLog.objects.filter(
                action="notification.webhook.update",
                object_id=str(self.hook_a.pk),
            ).exists()
        )

    def test_webhook_test_ping_hmac_ssrf_redirect_and_rate_limit(self):
        wh_url = reverse("manage_webhooks")
        self.client.force_login(self.mgr_a)

        # Signed test_ping against resolved public IP + pinned transport
        captured_calls: list[dict] = []

        def fake_post(url, data=None, headers=None, timeout=None, allow_redirects=None):
            captured_calls.append(
                {
                    "url": url,
                    "data": data,
                    "headers": dict(headers or {}),
                    "allow_redirects": allow_redirects,
                }
            )
            resp = mock.MagicMock()
            resp.status_code = 204
            return resp

        with (
            override_settings(
                NOTIFICATION_WEBHOOK_ENABLED=True,
                NOTIFICATION_WEBHOOK_STRICT_DNS=True,
                WEBHOOK_TEST_PING_RATE_LIMIT=2,
                WEBHOOK_TEST_PING_RATE_WINDOW_SECONDS=60,
            ),
            mock.patch(
                "library.services.notifications.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
            ),
            mock.patch("library.views.notifications.requests.post", side_effect=fake_post),
        ):
            r_ping = self.client.post(
                wh_url,
                {"action": "test_ping", "webhook_id": str(self.hook_a.pk)},
                follow=True,
            )
            self.assertEqual(r_ping.status_code, 200)
            self.assertEqual(len(captured_calls), 1)
            call_info = captured_calls[0]
            self.assertFalse(call_info["allow_redirects"])
            expected_sig = compute_webhook_signature("alpha_secret_val", call_info["data"])
            self.assertEqual(call_info["headers"].get("X-TeamInfo-Signature"), expected_sig)
            self.assertEqual(call_info["headers"].get("X-TeamInfo-Event"), "webhook.test_ping")
            page_text = r_ping.content.decode("utf-8")
            self.assertIn("HTTP 204", page_text)
            self.assertNotIn("alpha_secret_val", page_text)

            # 3xx redirect blocked (no redirect URL leakage)
            redirect_resp = mock.MagicMock()
            redirect_resp.status_code = 302
            redirect_resp.headers = {"Location": "http://169.254.169.254/latest/meta-data"}
            with mock.patch("library.views.notifications.requests.post", return_value=redirect_resp):
                r_redir = self.client.post(
                    wh_url,
                    {"action": "test_ping", "webhook_id": str(self.hook_a.pk)},
                    follow=True,
                )
            self.assertEqual(r_redir.status_code, 200)
            redir_text = r_redir.content.decode("utf-8")
            self.assertIn("重定向响应已被安全策略拦截", redir_text)
            self.assertNotIn("169.254.169.254", redir_text)
            self.assertNotIn("alpha_secret_val", redir_text)

            # Third ping exceeds WEBHOOK_TEST_PING_RATE_LIMIT=2 -> HTTP 429, no outbound HTTP
            with mock.patch("library.views.notifications.requests.post") as blocked_post:
                r_rl = self.client.post(
                    wh_url,
                    {"action": "test_ping", "webhook_id": str(self.hook_a.pk)},
                )
            self.assertEqual(r_rl.status_code, 429)
            blocked_post.assert_not_called()

        # SSRF private IP blocked before HTTP call
        cache.clear()
        self.hook_a.url = "https://127.0.0.1/internal"
        self.hook_a.save(update_fields=["url"])
        with (
            override_settings(
                NOTIFICATION_WEBHOOK_ENABLED=True,
                NOTIFICATION_WEBHOOK_ALLOW_PRIVATE_URLS=False,
            ),
            mock.patch("library.views.notifications.requests.post") as ssrf_post,
        ):
            r_ssrf = self.client.post(
                wh_url,
                {"action": "test_ping", "webhook_id": str(self.hook_a.pk)},
                follow=True,
            )
        self.assertEqual(r_ssrf.status_code, 200)
        ssrf_post.assert_not_called()
        self.assertIn("内网", r_ssrf.content.decode("utf-8"))
        self.assertTrue(
            AuditLog.objects.filter(
                action="notification.webhook.dispatch",
                object_id=str(self.hook_a.pk),
            ).count()
            >= 3
        )

    def test_webhook_edit_and_test_ping_enforce_acl_and_sod(self):
        wh_url = reverse("manage_webhooks")

        # Cross-group manager cannot view/edit/ping group_b hook
        self.client.force_login(self.mgr_a)
        self.assertEqual(self.client.get(f"{wh_url}?edit={self.hook_b.pk}").status_code, 404)
        self.assertEqual(
            self.client.post(wh_url, {"action": "test_ping", "webhook_id": str(self.hook_b.pk)}).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                wh_url,
                {
                    "action": "update",
                    "webhook_id": str(self.hook_b.pk),
                    "name": "Hijack",
                    "provider": NotificationWebhook.Provider.GENERIC_JSON,
                    "url": "https://hooks.example.com/hijack",
                    "group_id": str(self.group_b.pk),
                },
            ).status_code,
            404,
        )

        # Restricted security roles (auditor, ops_admin) & regular member are blocked (404)
        for actor in (self.auditor, self.ops_admin, self.member):
            self.client.force_login(actor)
            self.assertEqual(self.client.get(f"{wh_url}?edit={self.hook_a.pk}").status_code, 404)
            self.assertEqual(
                self.client.post(wh_url, {"action": "test_ping", "webhook_id": str(self.hook_a.pk)}).status_code,
                404,
            )

    def test_webhook_test_ping_payload_providers_and_error_paths(self):
        from library.views.notifications import _build_test_ping_payload, _send_webhook_test_ping

        # Provider-specific test ping payloads
        wecom_payload = _build_test_ping_payload(self.hook_b, self.admin)
        self.assertEqual(wecom_payload.get("msgtype"), "markdown")
        feishu_hook = NotificationWebhook(
            name="Feishu Ping",
            provider=NotificationWebhook.Provider.FEISHU,
            url="https://hooks.example.com/feishu",
        )
        self.assertEqual(_build_test_ping_payload(feishu_hook, self.admin).get("msg_type"), "text")
        ding_hook = NotificationWebhook(
            name="Ding Ping",
            provider=NotificationWebhook.Provider.DINGTALK,
            url="https://hooks.example.com/ding",
        )
        self.assertEqual(_build_test_ping_payload(ding_hook, None).get("msgtype"), "markdown")
        generic_payload = _build_test_ping_payload(self.global_hook, self.admin)
        self.assertTrue(generic_payload.get("test_ping"))

        # Pinned Session.post path (unpatched requests.post) + HTTP 500 + secret scrubbing on RequestException
        with (
            mock.patch(
                "library.views.notifications.resolve_and_pin_webhook_target",
                return_value=(
                    "93.184.216.34",
                    443,
                    mock.MagicMock(netloc="hooks.example.com", hostname="hooks.example.com"),
                ),
            ),
            mock.patch("requests.Session.post") as sess_post_mock,
        ):
            sess_post_mock.return_value = SimpleNamespace(status_code=500)
            res_500 = _send_webhook_test_ping(self.hook_a, self.admin)
            self.assertFalse(res_500["ok"])
            self.assertEqual(res_500["status_code"], 500)
            self.assertIn("HTTP 500", res_500["error"])

            sess_post_mock.side_effect = requests.RequestException("boom alpha_secret_val timeout")
            res_exc = _send_webhook_test_ping(self.hook_a, self.admin)
            self.assertFalse(res_exc["ok"])
            self.assertIsNone(res_exc["status_code"])
            self.assertNotIn("alpha_secret_val", res_exc["error"])

        # Edit validation error keeps form in edit mode (HTTP 400); non-blank secret rotates ciphertext; bad IDs -> 404
        wh_url = reverse("manage_webhooks")
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(f"{wh_url}?edit=not-an-int").status_code, 404)
        self.assertEqual(
            self.client.post(wh_url, {"action": "test_ping", "webhook_id": "not-an-int"}).status_code,
            404,
        )

        old_cipher = self.hook_a.secret
        r_bad = self.client.post(
            wh_url,
            {
                "action": "update",
                "webhook_id": str(self.hook_a.pk),
                "name": "",
                "provider": NotificationWebhook.Provider.GENERIC_JSON,
                "url": "https://hooks.example.com/alpha",
                "group_id": str(self.group_a.pk),
            },
        )
        self.assertEqual(r_bad.status_code, 200)
        self.assertIn('name="action" value="update"', r_bad.content.decode("utf-8"))

        with override_settings(NOTIFICATION_WEBHOOK_STRICT_DNS=False):
            r_rot = self.client.post(
                wh_url,
                {
                    "action": "update",
                    "webhook_id": str(self.hook_a.pk),
                    "name": "Hook Alpha Rotated",
                    "provider": NotificationWebhook.Provider.GENERIC_JSON,
                    "url": "https://hooks.example.com/alpha",
                    "secret": "brand_new_secret_999",
                    "group_id": str(self.group_a.pk),
                    "is_active": "on",
                },
            )
            self.assertEqual(r_rot.status_code, 302)
        self.hook_a.refresh_from_db()
        self.assertNotEqual(self.hook_a.secret, old_cipher)
        self.assertEqual(self.hook_a.get_secret(), "brand_new_secret_999")


class SystemObservabilityAndOpsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(
            username="p5_sys_admin",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(user=self.admin, must_change_password=False)

        self.ops_admin = User.objects.create_user(username="p5_sys_ops", password="Password123!")
        UserAccountState.objects.create(
            user=self.ops_admin,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
        )

        self.auditor = User.objects.create_user(username="p5_sys_aud", password="Password123!")
        UserAccountState.objects.create(
            user=self.auditor,
            must_change_password=False,
            security_role=UserAccountState.SecurityRole.AUDITOR,
        )

        self.member = User.objects.create_user(username="p5_sys_mem", password="Password123!")
        UserAccountState.objects.create(user=self.member, must_change_password=False)

        self.group = ArchiveGroup.objects.create(name="P5 Sys Group", is_public=False, is_active=True)
        GroupMembership.objects.create(user=self.member, group=self.group, role=GroupMembership.Role.CONTRIBUTOR)
        self.folder = Folder.objects.create(
            group=self.group,
            name="PDFs",
            normalized_name="pdfs",
            created_by=self.admin,
        )

        # 1) Empty-text PDF (missing text AND missing chunks)
        self.mat_empty_pdf = Material.objects.create(
            title="Empty Scanned PDF",
            folder=self.folder,
            uploaded_by=self.admin,
        )
        self.mat_empty_pdf.groups.add(self.group)
        self.ver_empty_pdf = MaterialVersion.objects.create(
            material=self.mat_empty_pdf,
            version_number=1,
            original_file=SimpleUploadedFile("empty.pdf", _make_pdf_bytes(), content_type="application/pdf"),
            original_name="empty.pdf",
            extension=".pdf",
            file_size=128,
            sha256="a" * 64,
            extracted_text="",
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        self.mat_empty_pdf.current_version = self.ver_empty_pdf
        self.mat_empty_pdf.save(update_fields=["current_version"])

        # 2) PDF with text, but missing MaterialTextChunk.page_number
        self.mat_nochunk_pdf = Material.objects.create(
            title="Legacy NoChunk PDF",
            folder=self.folder,
            uploaded_by=self.admin,
        )
        self.mat_nochunk_pdf.groups.add(self.group)
        self.ver_nochunk_pdf = MaterialVersion.objects.create(
            material=self.mat_nochunk_pdf,
            version_number=1,
            original_file=SimpleUploadedFile("nochunk.pdf", _make_pdf_bytes(), content_type="application/pdf"),
            original_name="nochunk.pdf",
            extension=".pdf",
            file_size=128,
            sha256="b" * 64,
            extracted_text="Has legacy text without page numbers.",
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        self.mat_nochunk_pdf.current_version = self.ver_nochunk_pdf
        self.mat_nochunk_pdf.save(update_fields=["current_version"])

        # 3) Healthy PDF with page-numbered chunk
        self.mat_ok_pdf = Material.objects.create(
            title="Indexed Page PDF",
            folder=self.folder,
            uploaded_by=self.admin,
        )
        self.mat_ok_pdf.groups.add(self.group)
        self.ver_ok_pdf = MaterialVersion.objects.create(
            material=self.mat_ok_pdf,
            version_number=1,
            original_file=SimpleUploadedFile("ok.pdf", _make_pdf_bytes(), content_type="application/pdf"),
            original_name="ok.pdf",
            extension=".pdf",
            file_size=128,
            sha256="c" * 64,
            extracted_text="Page 1 body text.",
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        self.mat_ok_pdf.current_version = self.ver_ok_pdf
        self.mat_ok_pdf.save(update_fields=["current_version"])
        MaterialTextChunk.objects.update_or_create(
            version=self.ver_ok_pdf,
            seq=0,
            defaults={
                "page_number": 1,
                "content": "Page 1 body text.",
            },
        )

    def test_system_status_7_orphans_semantic_coverage_config_matrix_and_sql_budget(self):
        fake_orphans = {
            "orphan_stored_file_count": 1,
            "orphan_stored_file_bytes": 100,
            "orphan_preview_count": 2,
            "orphan_preview_bytes": 200,
            "untracked_object_count": 3,
            "untracked_object_bytes": 300,
            "orphan_original_count": 4,
            "orphan_original_bytes": 400,
            "orphan_thumbnail_count": 5,
            "orphan_thumbnail_bytes": 500,
            "orphan_tiff_page_count": 6,
            "orphan_tiff_page_bytes": 600,
            "orphan_pending_upload_count": 7,
            "orphan_pending_upload_bytes": 700,
            "orphan_file_count": 28,
            "orphan_reclaimable_bytes": 2800,
        }
        fake_telemetry = {
            "semantic_enabled": True,
            "model": "bge-m3",
            "dimensions": 1024,
            "embedding_circuit": {
                "enabled": True,
                "state": "closed",
                "is_open": False,
                "failure_count": 0,
                "threshold": 5,
                "retry_after_seconds": 0,
            },
            "meili_circuit": {
                "state": "closed",
                "is_open": False,
                "failure_count": 0,
                "threshold": 5,
                "retry_after_seconds": 0,
            },
            "index_stats": {
                "stats_available": True,
                "index_exists": True,
                "number_of_documents": 3,
                "active_documents": 3,
                "number_of_embeddings": 2,
                "is_indexing": False,
            },
        }
        fake_redis_cache = {
            "configured": True,
            "backend": "redis",
            "ok": True,
            "status": "ok",
            "shared_with_rq": False,
            "used_bytes": 2097152,
            "max_bytes": 67108864,
            "usage_ratio": 0.03125,
        }

        self.client.force_login(self.admin)
        with (
            override_settings(
                MEILI_ENABLED=True,
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="http://127.0.0.1:11434/v1/embeddings",
                EMBEDDING_API_KEY="SUPER_SECRET_EMB_KEY_DO_NOT_LEAK",
                EMAIL_HOST_PASSWORD="SUPER_SECRET_SMTP_PASS",
                OIDC_CLIENT_SECRET="SUPER_SECRET_OIDC_SECRET",
                LDAP_BIND_PASSWORD="SUPER_SECRET_LDAP_PASS",
                OCR_HTTP_TOKEN="SUPER_SECRET_OCR_TOKEN",
                ENABLE_EXTERNAL_METADATA_ENRICHER=False,
                CLAMAV_HOST="clamav",
                CLAMAV_FAIL_CLOSED=True,
                NOTIFICATION_WEBHOOK_ENABLED=True,
                NOTIFICATION_EMAIL_ENABLED=True,
            ),
            mock.patch("library.views.system.estimate_orphan_storage", return_value=fake_orphans),
            mock.patch("library.views.system.get_hybrid_search_telemetry", return_value=fake_telemetry),
            mock.patch("library.views.system._collect_cache_redis_status", return_value=fake_redis_cache),
            mock.patch("library.services.search._meili_request", return_value=SimpleNamespace(ok=True)),
            CaptureQueriesContext(connection) as ctx,
        ):
            resp = self.client.get(reverse("system_status"))

        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(ctx), 20, f"system_status exceeded 20 SQL queries: {len(ctx)}")

        # 7 orphan categories strictly sum to total
        self.assertEqual(resp.context["orphan_tiff_page_count"], 6)
        self.assertEqual(resp.context["orphan_tiff_page_bytes"], 600)
        total_cat_count = (
            resp.context["orphan_stored_file_count"]
            + resp.context["orphan_preview_count"]
            + resp.context["untracked_object_count"]
            + resp.context["orphan_original_count"]
            + resp.context["orphan_thumbnail_count"]
            + resp.context["orphan_tiff_page_count"]
            + resp.context["orphan_pending_upload_count"]
        )
        self.assertEqual(total_cat_count, resp.context["orphan_file_count"])

        html = resp.content.decode("utf-8")
        self.assertIn("冗余 TIFF 分页", html)
        self.assertIn("共享缓存 (redis-cache)", html)
        self.assertIn("Redis（独立缓存实例）", html)
        self.assertIn("语义向量覆盖", html)
        self.assertIn("bge-m3", html)
        self.assertIn("功能与安全配置生效总览", html)
        self.assertIn("ENABLE_EXTERNAL_METADATA_ENRICHER", html)
        self.assertIn("Fail-Closed（异常阻断）", html)

        # Zero secret leakage
        for secret_val in (
            "SUPER_SECRET_EMB_KEY_DO_NOT_LEAK",
            "SUPER_SECRET_SMTP_PASS",
            "SUPER_SECRET_OIDC_SECRET",
            "SUPER_SECRET_LDAP_PASS",
            "SUPER_SECRET_OCR_TOKEN",
        ):
            self.assertNotIn(secret_val, html)

        # Missing-chunk and empty-text PDF counts
        self.assertEqual(resp.context["empty_text_pdf_count"], 1)
        self.assertEqual(resp.context["missing_chunk_pdf_count"], 2)

    def test_health_ready_non_blocking_redis_cache(self):
        # Cache degradation NEVER causes HTTP 503 readiness failure
        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=True,
                MEILI_ENABLED=False,
                CACHES={
                    "default": {
                        "BACKEND": "django.core.cache.backends.redis.RedisCache",
                        "LOCATION": "redis://127.0.0.1:6399/0",
                    }
                },
            ),
            mock.patch("redis.from_url", side_effect=OSError("cache redis down")),
        ):
            r_degraded = self.client.get(reverse("health_ready"))
        self.assertEqual(r_degraded.status_code, 200)
        payload = r_degraded.json()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["checks"]["redis_cache"]["status"], "degraded")
        self.assertFalse(payload["checks"]["redis_cache"]["ok"])

        # Healthy redis-cache reports memory stats
        fake_conn = mock.MagicMock()
        fake_conn.ping.return_value = True
        fake_conn.info.return_value = {"used_memory": 1024, "maxmemory": 4096}
        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=True,
                MEILI_ENABLED=False,
                CACHES={
                    "default": {
                        "BACKEND": "django.core.cache.backends.redis.RedisCache",
                        "LOCATION": "redis://127.0.0.1:6399/0",
                    }
                },
            ),
            mock.patch("redis.from_url", return_value=fake_conn),
        ):
            r_ok = self.client.get(reverse("health_ready"))
        self.assertEqual(r_ok.status_code, 200)
        ok_cache = r_ok.json()["checks"]["redis_cache"]
        self.assertTrue(ok_cache["ok"])
        self.assertEqual(ok_cache["status"], "ok")
        self.assertEqual(ok_cache["used_bytes"], 1024)

    def test_controlled_ops_triggers_confirm_auditor_403_and_ops_admin_allowed(self):
        sys_url = reverse("system_status")

        # Auditor gets 200 read-only on GET, 403 on controlled ops triggers, 404 on refresh_storage
        self.client.force_login(self.auditor)
        r_aud_get = self.client.get(sys_url)
        self.assertEqual(r_aud_get.status_code, 200)
        self.assertIn("安全审计只读", r_aud_get.content.decode("utf-8"))
        for ops_action in ("gc_storage", "reindex_pdf_pages", "ocr_backfill"):
            self.assertEqual(
                self.client.post(sys_url, {"action": ops_action, "confirm_ops": "1"}).status_code,
                403,
            )
        self.assertEqual(self.client.post(sys_url, {"action": "refresh_storage"}).status_code, 404)

        # Regular member gets 404
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(sys_url).status_code, 404)
        self.assertEqual(self.client.post(sys_url, {"action": "gc_storage", "confirm_ops": "1"}).status_code, 404)

        # ops_admin can preview & execute gc_storage, enqueue reindex_pdf_pages & ocr_backfill (with confirm_ops=1)
        self.client.force_login(self.ops_admin)
        fake_gc_preview = {
            "dry_run": True,
            "reclaimed_bytes": 512,
            "orphan_stored_files_deleted": 1,
            "orphan_objects_deleted": 1,
            "orphan_originals_deleted": 0,
            "orphan_previews_deleted": 0,
            "orphan_thumbnails_deleted": 0,
            "orphan_tiff_pages_deleted": 0,
            "orphan_pending_uploads_deleted": 0,
            "skipped_grace": 2,
        }
        fake_gc_exec = dict(fake_gc_preview, dry_run=False)

        with mock.patch("library.views.system.run_storage_gc", return_value=fake_gc_preview) as gc_mock:
            r_prev = self.client.post(sys_url, {"action": "gc_storage", "gc_mode": "preview"}, follow=True)
            self.assertEqual(r_prev.status_code, 200)
            gc_mock.assert_called_once_with(dry_run=True)
            self.assertIn("512", r_prev.content.decode("utf-8"))

        # Execute without confirm_ops=1 is blocked
        with mock.patch("library.views.system.run_storage_gc") as gc_blocked:
            r_no_conf = self.client.post(sys_url, {"action": "gc_storage", "gc_mode": "execute"}, follow=True)
            self.assertEqual(r_no_conf.status_code, 200)
            gc_blocked.assert_not_called()
            self.assertIn("二次确认", r_no_conf.content.decode("utf-8"))

        # Execute with confirm_ops=1 succeeds and audits
        with mock.patch("library.views.system.run_storage_gc", return_value=fake_gc_exec) as gc_exec_mock:
            r_exec = self.client.post(
                sys_url,
                {"action": "gc_storage", "gc_mode": "execute", "confirm_ops": "1"},
                follow=True,
            )
            self.assertEqual(r_exec.status_code, 200)
            gc_exec_mock.assert_called_once_with(dry_run=False)

        # reindex_pdf_pages & ocr_backfill without confirm_ops=1 are blocked; with confirm_ops=1 enqueue on ocr queue
        fake_ocr_queue = mock.MagicMock()
        fake_ocr_queue.count = 0
        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                RQ_QUEUES={"default": {"URL": "redis://127.0.0.1:6379/0"}, "ocr": {"URL": "redis://127.0.0.1:6379/0"}},
            ),
            mock.patch("django_rq.get_queue", return_value=fake_ocr_queue) as get_q_mock,
        ):
            self.client.post(sys_url, {"action": "reindex_pdf_pages"})
            fake_ocr_queue.enqueue.assert_not_called()

            r_reidx = self.client.post(sys_url, {"action": "reindex_pdf_pages", "confirm_ops": "1"})
            self.assertEqual(r_reidx.status_code, 302)
            get_q_mock.assert_called_with("ocr")
            enqueued_reidx_ids = {call.args[1] for call in fake_ocr_queue.enqueue.call_args_list}
            self.assertEqual(enqueued_reidx_ids, {self.ver_empty_pdf.pk, self.ver_nochunk_pdf.pk})

            fake_ocr_queue.enqueue.reset_mock()
            self.client.post(sys_url, {"action": "ocr_backfill"})
            fake_ocr_queue.enqueue.assert_not_called()

            r_ocr = self.client.post(sys_url, {"action": "ocr_backfill", "confirm_ops": "1"})
            self.assertEqual(r_ocr.status_code, 302)
            self.assertEqual(fake_ocr_queue.enqueue.call_count, 1)
            ocr_call = fake_ocr_queue.enqueue.call_args
            self.assertEqual(ocr_call.args[1], self.ver_empty_pdf.pk)
            self.assertTrue(ocr_call.kwargs.get("force"))
            self.assertTrue(ocr_call.kwargs.get("force_ocr"))

        ops_logs = AuditLog.objects.filter(actor=self.ops_admin, action="system.maintenance")
        self.assertGreaterEqual(ops_logs.count(), 4)

    def test_system_status_ops_error_and_sync_branches(self):
        from library.services.storage_governance import StorageGCLockError
        from library.views.system import _dispatch_ops_version_tasks

        sys_url = reverse("system_status")
        self.client.force_login(self.ops_admin)

        # Empty version_ids returns zero counts cleanly in both sync & async modes
        with override_settings(DEV_SYNC_FILE_PROCESSING=True):
            self.assertEqual(_dispatch_ops_version_tasks([]), (0, 0, "sync"))
        with override_settings(DEV_SYNC_FILE_PROCESSING=False):
            self.assertEqual(_dispatch_ops_version_tasks([]), (0, 0, "async"))

        # StorageGCLockError is caught cleanly with warning flash
        with mock.patch("library.views.system.run_storage_gc", side_effect=StorageGCLockError("locked")):
            r_lock = self.client.post(sys_url, {"action": "gc_storage", "gc_mode": "preview"})
            self.assertEqual(r_lock.status_code, 302)

        # DEV_SYNC_FILE_PROCESSING=True runs process_version synchronously (both ok and failure branches)
        with (
            override_settings(DEV_SYNC_FILE_PROCESSING=True),
            mock.patch(
                "library.services.tasks.process_version", side_effect=[None, RuntimeError("sync boom")]
            ) as pv_mock,
        ):
            r_sync = self.client.post(sys_url, {"action": "reindex_pdf_pages", "confirm_ops": "1"})
            self.assertEqual(r_sync.status_code, 302)
            self.assertEqual(pv_mock.call_count, 2)

        # Async enqueue failure when all queue.enqueue calls raise
        bad_queue = mock.MagicMock()
        bad_queue.enqueue.side_effect = RuntimeError("redis down")
        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                RQ_QUEUES={"default": {"URL": "redis://127.0.0.1:6379/0"}, "ocr": {"URL": "redis://127.0.0.1:6379/0"}},
            ),
            mock.patch("django_rq.get_queue", return_value=bad_queue),
        ):
            r_fail = self.client.post(sys_url, {"action": "ocr_backfill", "confirm_ops": "1"}, follow=True)
            self.assertEqual(r_fail.status_code, 200)
            self.assertIn("入队", r_fail.content.decode("utf-8"))

        # Empty-candidate paths when no active PDF matches
        Material.objects.update(current_version=None)
        MaterialVersion.objects.all().delete()
        Material.objects.all().delete()
        with override_settings(DEV_SYNC_FILE_PROCESSING=True):
            r_empty_reidx = self.client.post(sys_url, {"action": "reindex_pdf_pages", "confirm_ops": "1"}, follow=True)
            r_empty_ocr = self.client.post(sys_url, {"action": "ocr_backfill", "confirm_ops": "1"}, follow=True)
            self.assertIn("当前没有缺页码分块的活跃 PDF 文件", r_empty_reidx.content.decode("utf-8"))
            self.assertIn("当前没有空文本的活跃 PDF 文件", r_empty_ocr.content.decode("utf-8"))

    def test_system_status_cache_redis_config_matrix_circuit_and_sql_hygiene(self):
        from library.views.system import _build_config_overview_matrix, _collect_cache_redis_status
        from scripts.benchmark_scale import check_sql_hygiene

        # _collect_cache_redis_status: shared_with_rq fast path & get_client path
        with override_settings(
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.redis.RedisCache",
                    "LOCATION": "redis://redis:6379/1",
                }
            }
        ):
            shared = _collect_cache_redis_status("redis://redis:6379/0", (1024, 4096, 0.25))
            self.assertTrue(shared["ok"])
            self.assertTrue(shared["shared_with_rq"])
            self.assertEqual(shared["used_bytes"], 1024)

            fake_client = mock.MagicMock()
            fake_client.ping.return_value = True
            fake_client.info.return_value = {"used_memory": 2048, "maxmemory": 8192}
            with mock.patch("library.views.system.cache") as cache_mock:
                cache_mock._cache.get_client.return_value = fake_client
                direct = _collect_cache_redis_status("redis://other:6379/0", (1024, 4096, 0.25))
                self.assertTrue(direct["ok"])
                self.assertFalse(direct["shared_with_rq"])
                self.assertEqual(direct["used_bytes"], 2048)

        # _build_config_overview_matrix SSL, TLS, and watermark disk cache branches
        with override_settings(
            EMAIL_USE_SSL=True,
            EMAIL_USE_TLS=False,
            WATERMARK_DISK_CACHE_DIR="/tmp/teaminfo-wm-cache",
            WATERMARK_DISK_CACHE_TTL_SECONDS=300,
            WATERMARK_DISK_CACHE_MAX_BYTES=64 * 1024 * 1024,
        ):
            ssl_rows = {row["key"]: row for row in _build_config_overview_matrix()}
            self.assertIn("SSL", ssl_rows["smtp"]["mode_detail"])
            self.assertTrue(ssl_rows["watermark_cache"]["enabled"])
        with override_settings(EMAIL_USE_SSL=False, EMAIL_USE_TLS=True):
            tls_rows = {row["key"]: row for row in _build_config_overview_matrix()}
            self.assertIn("STARTTLS", tls_rows["smtp"]["mode_detail"])

        # /system/ degraded redis_cache, open embedding circuit breaker, and SQL hygiene check
        self.client.force_login(self.admin)
        open_circuit_telemetry = {
            "semantic_enabled": True,
            "model": "BAAI/bge-m3",
            "dimensions": 1024,
            "embedding_circuit": {
                "enabled": True,
                "state": "open",
                "is_open": True,
                "failure_count": 5,
                "threshold": 5,
                "retry_after_seconds": 30,
            },
            "index_stats": {
                "stats_available": True,
                "index_exists": True,
                "number_of_documents": 3,
                "number_of_embeddings": 2,
                "is_indexing": False,
            },
        }
        degraded_cache = {
            "configured": True,
            "backend": "redis",
            "ok": False,
            "status": "degraded",
            "shared_with_rq": False,
            "used_bytes": None,
            "max_bytes": None,
            "usage_ratio": None,
        }
        with (
            mock.patch("library.views.system._collect_cache_redis_status", return_value=degraded_cache),
            mock.patch("library.views.system.get_hybrid_search_telemetry", return_value=open_circuit_telemetry),
            CaptureQueriesContext(connection) as ctx,
        ):
            r_sys = self.client.get(reverse("system_status"))
        self.assertEqual(r_sys.status_code, 200)
        self.assertLessEqual(len(ctx.captured_queries), 20)
        self.assertEqual(check_sql_hygiene("system_status", "/system/", ctx.captured_queries), [])
        html = r_sys.content.decode("utf-8")
        self.assertIn("向量熔断中", html)
        self.assertIn("已降级（缓存不可达）", html)


class CollectionExportAndSidebarUITests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="p5_ui_admin",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(user=self.admin, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="P5 UI Group", is_public=True, is_active=True)
        self.collection = MaterialCollection.objects.create(
            name="P5 Reading List",
            description="Collection UI polish test",
            created_by=self.admin,
            is_active=True,
        )
        self.collection.groups.add(self.group)

    def test_collection_detail_export_popover_base_sidebar_and_css_csp_hygiene(self):
        self.client.force_login(self.admin)
        col_resp = self.client.get(reverse("collection_detail", args=[self.collection.pk]))
        self.assertEqual(col_resp.status_code, 200)
        col_html = col_resp.content.decode("utf-8")

        self.assertIn('<details class="export-popover toolbar-disclosure">', col_html)
        self.assertIn("导出档案包 (.zip)", col_html)
        self.assertIn("导出含笔记档案包 (.zip)", col_html)
        self.assertIn("导出阅读笔记 (.md)", col_html)
        self.assertIn('role="group" aria-labelledby="nav-group-workspace"', col_html)
        self.assertIn('role="group" aria-labelledby="nav-group-collab"', col_html)
        self.assertIn('role="group" aria-labelledby="nav-group-governance"', col_html)

        # Strict CSP hygiene across edited templates
        for url in (
            reverse("collection_detail", args=[self.collection.pk]),
            reverse("system_status"),
            reverse("manage_webhooks"),
        ):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            body = r.content.decode("utf-8")
            self.assertIsNone(re.search(r"\son[a-z]+\s*=", body, re.IGNORECASE), f"Inline handler found on {url}")
            self.assertIsNone(re.search(r"\sstyle\s*=", body, re.IGNORECASE), f"Inline style found on {url}")

        # CSS floor & forced-colors checks
        for css_rel in ("library/static/library/css/stats.css", "library/static/library/css/app-widgets.css"):
            css_text = (REPO_ROOT / css_rel).read_text(encoding="utf-8")
            self.assertIn("@media (forced-colors: active)", css_text)
            for lineno, line in enumerate(css_text.splitlines(), 1):
                m = re.search(r"font-size:\s*([0-9.]+)(rem|px)", line)
                if m:
                    val, unit = float(m.group(1)), m.group(2)
                    px = val * 16 if unit == "rem" else val
                    self.assertGreaterEqual(px, 12.0, f"{css_rel}:{lineno} < 12px")
