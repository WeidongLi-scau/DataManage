from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import difflib
import hashlib
import io
from pathlib import Path
import tempfile
import time
from unittest.mock import MagicMock, patch
import warnings

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from PIL import Image, ImageFile

from library.models import (
    ArchiveGroup,
    AuditLog,
    GroupMembership,
    Material,
    MaterialVersion,
    Notification,
    NotificationWebhook,
)
from library.permissions import get_security_role
from library.services import diff as diff_svc
from library.services import notifications as notif_svc
from library.services import preview as preview_svc
from library.services import telemetry
from library.views.auth import _is_login_throttled

User = get_user_model()


def _make_image_bytes(fmt: str, size: tuple[int, int] = (24, 24), color=(30, 120, 210), mode: str = "RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color=color).save(buf, format=fmt)
    return buf.getvalue()


def _make_multipage_tiff_bytes(pages: int = 3, size: tuple[int, int] = (24, 24)) -> bytes:
    frames = [Image.new("RGB", size, color=(20 * (idx + 1), 80, 160)) for idx in range(pages)]
    buf = io.BytesIO()
    frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    return buf.getvalue()


class _BytesFileField:
    def __init__(self, payload: bytes):
        self._payload = payload
        self.size = len(payload)

    def open(self, mode="rb"):
        return io.BytesIO(self._payload)


class PreviewThreadSafetyTests(SimpleTestCase):
    def test_concurrent_image_validation_thumbnail_and_tiff_no_global_state_race(self):
        png_bytes = _make_image_bytes("PNG", color=(30, 120, 210, 180), mode="RGBA")
        jpg_bytes = _make_image_bytes("JPEG")
        tiff_bytes = _make_multipage_tiff_bytes(pages=2)
        sos_idx = jpg_bytes.index(b"\xff\xda")
        truncated_jpg = jpg_bytes[: sos_idx + 12]

        initial_truncated_flag = ImageFile.LOAD_TRUNCATED_IMAGES
        initial_filters = list(warnings.filters)

        png_sha = hashlib.sha256(png_bytes).hexdigest()
        tiff_sha = hashlib.sha256(tiff_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):

            def _worker(idx: int) -> None:
                mode = idx % 5
                if mode == 0:
                    mime = preview_svc.validate_image_stream(io.BytesIO(png_bytes), ".png", full_decode=True)
                    assert mime == "image/png"
                elif mode == 1:
                    payload, ctype = preview_svc.render_image_thumbnail(_BytesFileField(jpg_bytes), ".jpg", sha256="")
                    assert ctype == "image/jpeg" and payload
                elif mode == 2:
                    payload, ctype = preview_svc.render_image_thumbnail(
                        _BytesFileField(png_bytes), ".png", sha256=png_sha
                    )
                    assert ctype == "image/webp" and payload
                elif mode == 3:
                    png_out = preview_svc.render_tiff_page_png(
                        _BytesFileField(tiff_bytes), page_index=(idx % 2) + 1, sha256=tiff_sha
                    )
                    assert png_out.startswith(b"\x89PNG\r\n\x1a\n")
                else:
                    try:
                        preview_svc.validate_image_stream(io.BytesIO(truncated_jpg), ".jpg", full_decode=True)
                    except ValueError:
                        pass

                assert ImageFile.LOAD_TRUNCATED_IMAGES is initial_truncated_flag
                assert list(warnings.filters) == initial_filters

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(_worker, range(48)))

        self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, initial_truncated_flag)
        self.assertEqual(list(warnings.filters), initial_filters)

    @override_settings(MAX_IMAGE_PIXELS=100)
    def test_pixel_limit_enforced_before_decoding(self):
        big_png = _make_image_bytes("PNG", size=(20, 20))
        big_tiff = _make_multipage_tiff_bytes(pages=2, size=(20, 20))

        with patch.object(Image.Image, "load", side_effect=AssertionError("must not decode oversized image")):
            with self.assertRaises(ValueError):
                preview_svc.validate_image_stream(io.BytesIO(big_png), ".png", full_decode=True)
            with self.assertRaises(ValueError):
                preview_svc.render_image_thumbnail(_BytesFileField(big_png), ".png")
            with self.assertRaises(ValueError):
                preview_svc.inspect_tiff_pages(_BytesFileField(big_tiff))
            with self.assertRaises(ValueError):
                preview_svc.render_tiff_page_png(_BytesFileField(big_tiff), page_index=1)

    def test_decompression_bomb_warning_and_error_caught_cleanly(self):
        png_bytes = _make_image_bytes("PNG")
        for exc_cls in (Image.DecompressionBombError, Image.DecompressionBombWarning):
            with patch("library.services.preview.Image.open", side_effect=exc_cls("bomb")):
                with self.assertRaises(ValueError):
                    preview_svc.validate_image_stream(io.BytesIO(png_bytes), ".png", full_decode=True)
                with self.assertRaises(ValueError):
                    preview_svc.render_image_thumbnail(_BytesFileField(png_bytes), ".png")


class MarkdownLinearMaskingTests(SimpleTestCase):
    def test_linear_runtime_on_pathological_unclosed_fences_and_backticks(self):
        pathological_cases = [
            ("unclosed_backtick_fences", "```python\n" * 12_000),
            ("unclosed_tilde_fences", "~~~bash\n" * 12_000),
            ("contiguous_backticks", "`" * 15_000),
            ("alternating_backticks", "`a ``b " * 5_000),
            ("unclosed_bracket_math", r"\[" * 12_000),
            ("unclosed_paren_math", r"\(" * 12_000),
        ]
        for label, payload in pathological_cases:
            t0 = time.perf_counter()
            prepared, mermaid_blocks, math_items = preview_svc._extract_fenced_blocks_and_math(payload, token="bench")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 500.0, f"{label} took {elapsed_ms:.1f} ms")
            self.assertEqual(mermaid_blocks, [])
            self.assertEqual(math_items, [])
            self.assertNotIn("@@TI_CODE_", prepared)

    def test_fenced_code_and_unclosed_fence_mask_math_while_preserving_outside_math_and_mermaid(self):
        md = (
            "Inline math $E=mc^2$ and bracket \\[a+b\\].\n\n"
            "```python\n"
            "price = '$not_math$'\n"
            "block = '$$also_not_math$$'\n"
            "```\n\n"
            "~~~text\n"
            "\\(not_inline_paren\\)\n"
            "~~~\n\n"
            "```mermaid\n"
            "graph TD;\n"
            "  A-->B;\n"
            "```\n\n"
            "Inline code `$code_math$` and ```$triple_code_math$```.\n\n"
            "```bash\n"
            "echo '$unclosed_fence_math$'\n"
        )
        res = preview_svc.render_markdown_preview(md, diagram_frame_url="/diagram/", version_id=7)
        html_str = str(res["html"])
        self.assertTrue(res["has_math"])
        self.assertEqual(res["mermaid_count"], 1)
        self.assertIn('data-tex="E=mc^2"', html_str)
        self.assertIn('data-tex="a+b"', html_str)
        self.assertNotIn("not_math", html_str.split('data-tex="', 1)[1] if 'data-tex="not_math' in html_str else "")
        self.assertNotIn('data-tex="$not_math$"', html_str)
        self.assertNotIn('data-tex="not_math"', html_str)
        self.assertNotIn('data-tex="also_not_math"', html_str)
        self.assertNotIn('data-tex="not_inline_paren"', html_str)
        self.assertNotIn('data-tex="code_math"', html_str)
        self.assertNotIn('data-tex="triple_code_math"', html_str)
        self.assertNotIn('data-tex="unclosed_fence_math"', html_str)
        self.assertIn("$not_math$", html_str)
        self.assertIn("$unclosed_fence_math$", html_str)
        self.assertIn("/diagram/?idx=0&amp;version_id=7", html_str)


class SinglePassDiffAndBudgetTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="diff_user", password="pw")
        self.group = ArchiveGroup.objects.create(name="Diff Group")
        GroupMembership.objects.create(user=self.user, group=self.group, role=GroupMembership.Role.MANAGER)
        self.material = Material.objects.create(title="Diff Doc", uploaded_by=self.user)
        self.material.groups.add(self.group)

    def _add_version(self, num: int, name: str, content: bytes, *, extracted_text: str = "") -> MaterialVersion:
        ext = Path(name).suffix.lower()
        return MaterialVersion.objects.create(
            material=self.material,
            version_number=num,
            original_file=SimpleUploadedFile(name, content),
            original_name=name,
            extension=ext,
            file_size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            extracted_text=extracted_text,
            created_by=self.user,
            status=MaterialVersion.Status.READY,
        )

    def test_single_pass_sequence_matcher_parity_and_side_by_side_equal_rows(self):
        left_lines = (
            [f"head_{i}" for i in range(5)]
            + ["alpha", "beta", "gamma", "to_delete", "delta"]
            + [f"tail_{i}" for i in range(5)]
        )
        right_lines = (
            [f"head_{i}" for i in range(5)]
            + ["alpha", "BETA", "gamma", "delta", "inserted"]
            + [f"tail_{i}" for i in range(5)]
        )
        v1 = self._add_version(1, "notes.txt", "\n".join(left_lines).encode("utf-8"))
        v2 = self._add_version(2, "notes.txt", "\n".join(right_lines).encode("utf-8"))

        expected_unified = list(
            difflib.unified_diff(
                left_lines,
                right_lines,
                fromfile=f"v1 ({v1.original_name})",
                tofile=f"v2 ({v2.original_name})",
                n=2,
                lineterm="",
            )
        )

        with patch("library.services.diff.difflib.SequenceMatcher", wraps=difflib.SequenceMatcher) as spy:
            res = diff_svc.diff_material_versions(self.material, v1, v2, context_lines=2)

        self.assertEqual(spy.call_count, 1)
        self.assertTrue(res["comparable"])
        self.assertFalse(res["is_identical"])
        self.assertEqual(res["unified_diff"], expected_unified)
        self.assertTrue(any(row["kind"] == "equal" for row in res["side_by_side"]))
        self.assertTrue(any(row["kind"] == "replace" for row in res["side_by_side"]))
        self.assertTrue(any(row["kind"] == "delete" for row in res["side_by_side"]))
        self.assertTrue(any(row["kind"] == "insert" for row in res["side_by_side"]))
        self.assertEqual(res["stats"], {"added_lines": 2, "removed_lines": 2, "changed_hunks": 3})

        # Also check zero prefix/suffix case calls SequenceMatcher once and matches difflib.unified_diff
        v3 = self._add_version(3, "zero.txt", b"a\nb\nc\n")
        v4 = self._add_version(4, "zero.txt", b"x\nb\ny\n")
        expected_zero = list(
            difflib.unified_diff(
                ["a", "b", "c"],
                ["x", "b", "y"],
                fromfile=f"v3 ({v3.original_name})",
                tofile=f"v4 ({v4.original_name})",
                n=1,
                lineterm="",
            )
        )
        with patch("library.services.diff.difflib.SequenceMatcher", wraps=difflib.SequenceMatcher) as spy2:
            res_zero = diff_svc.diff_material_versions(self.material, v3, v4, context_lines=1)
        self.assertEqual(spy2.call_count, 1)
        self.assertEqual(res_zero["unified_diff"], expected_zero)

    def test_complexity_budget_degradation_and_binary_never_raise_validation_error(self):
        # 1. Binary / unavailable files return comparable=False cleanly
        bin1 = self._add_version(1, "a.bin", b"\x00\x01\x02")
        bin2 = self._add_version(2, "b.bin", b"\x00\x01\x03")
        bin_res = diff_svc.diff_material_versions(self.material, bin1, bin2)
        self.assertFalse(bin_res["comparable"])
        self.assertTrue(bin_res["reason"])

        # 2. Exceeding MAX_DIFF_BYTES (or max_bytes) degrades gracefully
        v_big1 = self._add_version(3, "big1.txt", b"a\n" * 1500)
        v_big2 = self._add_version(4, "big2.txt", b"b\n" * 1500)
        byte_res = diff_svc.diff_material_versions(self.material, v_big1, v_big2, max_bytes=1024)
        self.assertFalse(byte_res["comparable"])
        self.assertTrue(byte_res["truncated"])
        self.assertTrue(byte_res["reason"])

        # 3. Exceeding MAX_DIFF_LINES degrades gracefully
        with patch.object(diff_svc, "MAX_DIFF_LINES", 10):
            v_lines1 = self._add_version(5, "l1.txt", "\n".join(f"L{i}" for i in range(15)).encode("utf-8"))
            v_lines2 = self._add_version(6, "l2.txt", "\n".join(f"R{i}" for i in range(15)).encode("utf-8"))
            line_res = diff_svc.diff_material_versions(self.material, v_lines1, v_lines2)
        self.assertFalse(line_res["comparable"])
        self.assertTrue(line_res["truncated"])
        self.assertTrue(line_res["reason"])

        # 4. Exceeding MAX_DIFF_MATCHER_LINES on differing middle degrades gracefully,
        # while large identical prefix/suffix + small differing middle succeeds fast!
        with patch.object(diff_svc, "MAX_DIFF_MATCHER_LINES", 20), patch.object(diff_svc, "MAX_DIFF_LINES", 200):
            prefix = [f"same_{i}" for i in range(50)]
            suffix = [f"end_{i}" for i in range(50)]
            v_mid_ok1 = self._add_version(
                7, "mid_ok1.txt", "\n".join(prefix + ["old_1", "old_2"] + suffix).encode("utf-8")
            )
            v_mid_ok2 = self._add_version(
                8, "mid_ok2.txt", "\n".join(prefix + ["new_1", "new_2"] + suffix).encode("utf-8")
            )
            ok_res = diff_svc.diff_material_versions(self.material, v_mid_ok1, v_mid_ok2)
            self.assertTrue(ok_res["comparable"])
            self.assertEqual(ok_res["stats"], {"added_lines": 2, "removed_lines": 2, "changed_hunks": 1})

            v_mid_big1 = self._add_version(
                9, "mid_big1.txt", "\n".join(prefix + [f"a_{i}" for i in range(30)] + suffix).encode("utf-8")
            )
            v_mid_big2 = self._add_version(
                10, "mid_big2.txt", "\n".join(prefix + [f"b_{i}" for i in range(30)] + suffix).encode("utf-8")
            )
            mid_res = diff_svc.diff_material_versions(self.material, v_mid_big1, v_mid_big2)
            self.assertFalse(mid_res["comparable"])
            self.assertTrue(mid_res["truncated"])
            self.assertTrue(mid_res["reason"])


class AuthThrottleAndNotificationPerfTests(TestCase):
    def setUp(self):
        telemetry.reset_telemetry_for_tests()
        self.user = User.objects.create_user(username="perf_user", password="pw", email="perf@example.com")
        self.other = User.objects.create_user(username="other_user", password="pw", email="other@example.com")
        self.public_group = ArchiveGroup.objects.create(name="Perf Public", is_public=True)
        self.private_group = ArchiveGroup.objects.create(name="Perf Private", is_public=False)
        GroupMembership.objects.create(user=self.other, group=self.private_group, role=GroupMembership.Role.MANAGER)

    def tearDown(self):
        telemetry.reset_telemetry_for_tests()
        super().tearDown()

    def test_is_login_throttled_uses_indexed_remote_ip_for_both_ip_and_user_queries(self):
        ip = "198.51.100.42"
        with (
            override_settings(LOGIN_THROTTLE_WINDOW_SECONDS=300, LOGIN_THROTTLE_IP_LIMIT=20, LOGIN_THROTTLE_LIMIT=3),
            patch("library.views.auth.AuditLog.objects.filter") as mock_filter,
        ):
            mock_filter.return_value.count.return_value = 0
            mock_filter.return_value.filter.return_value.select_related.return_value.order_by.return_value = []
            self.assertFalse(_is_login_throttled("perf_user", ip))
            self.assertEqual(mock_filter.call_count, 2)
            for call_obj in mock_filter.call_args_list:
                self.assertEqual(call_obj.kwargs.get("remote_ip"), ip)
                self.assertNotIn("details__contains", call_obj.kwargs)
                self.assertNotIn("details__remote_ip", call_obj.kwargs)

        # Functional end-to-end check with remote_ip populated automatically by AuditLog.save()
        with override_settings(LOGIN_THROTTLE_WINDOW_SECONDS=300, LOGIN_THROTTLE_IP_LIMIT=20, LOGIN_THROTTLE_LIMIT=2):
            AuditLog.objects.create(action="login.failure", details={"username": "perf_user", "remote_ip": ip})
            AuditLog.objects.create(
                action="login.failure", details={"username": "perf_user", "remote_ip": "198.51.100.99"}
            )
            self.assertFalse(_is_login_throttled("perf_user", ip))
            AuditLog.objects.create(action="login.failure", details={"username": "perf_user", "remote_ip": ip})
            self.assertTrue(_is_login_throttled("perf_user", ip))
            AuditLog.objects.create(actor=self.user, action="login.success", details={"remote_ip": ip})
            self.assertFalse(_is_login_throttled("perf_user", ip))

    def test_unread_notification_count_single_sql_query_and_acl_isolation(self):
        pub_mat = Material.objects.create(title="Public Mat", uploaded_by=self.user)
        pub_mat.groups.add(self.public_group)
        priv_mat = Material.objects.create(title="Secret Mat", uploaded_by=self.other)
        priv_mat.groups.add(self.private_group)

        Notification.objects.create(
            recipient=self.user, group=self.public_group, material=pub_mat, kind="mention", title="Unread 1"
        )
        Notification.objects.create(recipient=self.user, group=self.public_group, kind="mention", title="Unread 2")
        Notification.objects.create(recipient=self.user, kind="mention", title="Unread Global")
        Notification.objects.create(
            recipient=self.user, group=self.public_group, kind="mention", title="Already Read", is_read=True
        )
        # Inaccessible material & private group must NOT be counted
        Notification.objects.create(
            recipient=self.user, group=self.private_group, material=priv_mat, kind="mention", title="Hidden Mat"
        )
        Notification.objects.create(recipient=self.user, group=self.private_group, kind="mention", title="Hidden Group")

        # Warm cached security role as done during request auth/permissions
        get_security_role(self.user)
        with self.assertNumQueries(2):
            count = notif_svc.unread_notification_count(self.user)
        self.assertEqual(count, 3)

        # Fast-path when user has 0 unread notifications: 1 indexed check, zero library_material_groups subqueries
        get_security_role(self.other)
        with CaptureQueriesContext(connection) as ctx:
            zero_count = notif_svc.unread_notification_count(self.other)
        self.assertEqual(zero_count, 0)
        self.assertEqual(len(ctx), 1)
        self.assertFalse(any("library_material_groups" in q["sql"] for q in ctx))

    def test_enqueue_notification_dispatch_routes_to_notifications_queue_when_configured(self):
        notif = Notification.objects.create(
            recipient=self.user,
            group=self.public_group,
            kind=Notification.Kind.MENTION,
            title="Queue Route Test",
        )
        NotificationWebhook.objects.create(
            name="Hook",
            url="https://example.com/hook",
            group=self.public_group,
            created_by=self.other,
            is_active=True,
        )

        fake_queue = MagicMock()
        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                NOTIFICATION_WEBHOOK_ENABLED=True,
                NOTIFICATION_EMAIL_ENABLED=True,
                RQ_QUEUES={
                    "default": {"URL": "redis://localhost:6379/0"},
                    "notifications": {"URL": "redis://localhost:6379/0"},
                },
            ),
            patch("django_rq.get_queue", return_value=fake_queue) as mock_get_queue,
            patch("django_rq.enqueue") as mock_default_enqueue,
            patch("library.services.notifications._is_webhook_creator_valid", return_value=True),
        ):
            notif_svc.enqueue_notification_dispatch(notif.pk)

        mock_get_queue.assert_called_once_with("notifications")
        self.assertEqual(fake_queue.enqueue.call_count, 2)
        mock_default_enqueue.assert_not_called()

        # Fallback to django_rq.enqueue when "notifications" queue is absent
        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                NOTIFICATION_WEBHOOK_ENABLED=False,
                NOTIFICATION_EMAIL_ENABLED=True,
                RQ_QUEUES={"default": {"URL": "redis://localhost:6379/0"}},
            ),
            patch("django_rq.get_queue") as mock_get_queue_absent,
            patch("django_rq.enqueue") as mock_fallback_enqueue,
        ):
            notif_svc.enqueue_notification_dispatch(notif.pk)

        mock_get_queue_absent.assert_not_called()
        mock_fallback_enqueue.assert_called_once()

    def test_notification_rq_tasks_record_telemetry_fail_open(self):
        notif = Notification.objects.create(
            recipient=self.user,
            group=self.public_group,
            kind=Notification.Kind.MENTION,
            title="Telemetry Task Test",
            body="Body",
        )
        hook = NotificationWebhook.objects.create(
            name="Hook",
            url="https://example.com/hook",
            group=self.public_group,
            created_by=self.other,
            is_active=True,
        )

        with (
            override_settings(NOTIFICATION_WEBHOOK_ENABLED=True, NOTIFICATION_EMAIL_ENABLED=True),
            patch("library.services.notifications._is_webhook_creator_valid", return_value=True),
            patch("library.services.notifications.send_webhook_payload", return_value=True),
            patch("library.services.notifications.send_mail", return_value=1),
        ):
            res_wh = notif_svc.dispatch_webhook_delivery_task(notif.pk, hook.pk)
            res_em = notif_svc.dispatch_email_notification_task(notif.pk)
            self.assertTrue(res_wh["dispatched"])
            self.assertTrue(res_em["email_sent"])

        snap = telemetry.read_prometheus_telemetry()
        self.assertEqual(snap["rq_jobs"]["notifications|ok"], 2)
        self.assertEqual(snap["rq_duration_count"]["notifications"], 2)

        # Retryable webhook failure records "retried" and email failure records "retried"
        with (
            override_settings(NOTIFICATION_WEBHOOK_ENABLED=True, NOTIFICATION_EMAIL_ENABLED=True),
            patch("library.services.notifications._is_webhook_creator_valid", return_value=True),
            patch(
                "library.services.notifications.send_webhook_payload",
                side_effect=notif_svc.WebhookRetryableError("503"),
            ),
            patch("library.services.notifications.send_mail", side_effect=RuntimeError("smtp down")),
        ):
            with self.assertRaises(notif_svc.WebhookRetryableError):
                notif_svc.dispatch_webhook_delivery_task(notif.pk, hook.pk)
            with self.assertRaises(RuntimeError):
                notif_svc.dispatch_email_notification_task(notif.pk)

        snap2 = telemetry.read_prometheus_telemetry()
        self.assertEqual(snap2["rq_jobs"]["notifications|retried"], 2)

        # Fail-open if telemetry raises
        with (
            override_settings(NOTIFICATION_EMAIL_ENABLED=True),
            patch("library.services.notifications.send_mail", return_value=1),
            patch("library.services.telemetry.record_rq_job_metric", side_effect=RuntimeError("telemetry boom")),
        ):
            res_fail_open = notif_svc.dispatch_email_notification_task(notif.pk)
            self.assertTrue(res_fail_open["email_sent"])
