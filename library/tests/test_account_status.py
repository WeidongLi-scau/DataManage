from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.models import ArchiveGroup, Material, MaterialVersion, UserAccountState


@override_settings(MEILI_ENABLED=False, BACKUP_STATUS_FILE=None, DEV_SYNC_FILE_PROCESSING=False)
class AccountStatusTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("operator", is_staff=True)
        self.client.force_login(self.user)

    def test_offline_is_not_an_empty_queue(self):
        with patch("redis.from_url", side_effect=ConnectionError), self.assertLogs("library.views.system"):
            response = self.client.get(reverse("system_status"))
        self.assertIsNone(response.context["rq_queue_depth"])
        self.assertIsNone(response.context["rq_failed_job_count"])
        self.assertContains(response, "队列暂不可达")
        self.assertNotContains(response, "暂无失败任务")

    def test_queue_head_age_and_partial_status(self):
        def queue(name, connection):
            if name == "search":
                raise TimeoutError
            q = MagicMock()
            q.count = 2 if name == "default" else 0
            q.get_job_ids.return_value = ["head"]
            return q

        with (
            patch("redis.from_url"),
            patch("rq.Worker.all", return_value=[]),
            patch("rq.Queue", side_effect=queue),
            patch("rq.registry.FailedJobRegistry", side_effect=TimeoutError),
            patch("rq.job.Job.fetch", return_value=SimpleNamespace(enqueued_at=timezone.now() - timedelta(minutes=7))),
        ):
            response = self.client.get(reverse("system_status"))
        self.assertEqual(response.context["rq_queue_depth"], 2)
        self.assertEqual(response.context["rq_ocr_queue_depth"], 0)
        self.assertIsNone(response.context["rq_search_queue_depth"])
        self.assertIsNone(response.context["rq_failed_job_count"])
        self.assertContains(response, "队首已等待 7 分钟")
        self.assertContains(response, "尚无在线 Worker")
        self.assertNotContains(response, "暂无失败任务")

    @override_settings(DEV_SYNC_FILE_PROCESSING=True)
    def test_readonly_status_limits_group_and_failure_counts(self):
        UserAccountState.objects.update_or_create(
            user=self.user,
            defaults={"security_role": UserAccountState.SecurityRole.AUDITOR, "must_change_password": False},
        )
        hidden = ArchiveGroup.objects.create(name="Private-team")
        paper = Material.objects.create(title="Private-paper", uploaded_by=self.user)
        paper.groups.add(hidden)
        MaterialVersion.objects.create(material=paper, version_number=1, status="failed", created_by=self.user)
        response = self.client.get(reverse("system_status"))
        self.assertNotContains(response, hidden.name)
        self.assertNotContains(response, paper.title)
        self.assertEqual(response.context["failed_count"], 0)
        self.assertEqual(response.context["group_count"], 0)
        self.assertNotContains(response, 'href="#failed-versions"')
        self.assertNotContains(response, 'name="confirm_ops"')
        self.assertContains(response, "备份状态未知")

    def test_preferences_and_sync_scope(self):
        page = self.client.get(reverse("personal_settings"))
        self.assertContains(page, "登录首页保存在账号中")
        self.assertContains(page, "列表密度保存在当前浏览器")
        guide = self.client.get(reverse("agent_skill"))
        self.assertContains(guide, "--dry-run")
        self.assertContains(guide, "dry_run=true")
        self.assertContains(guide, "退出码 5")
        self.assertContains(self.client.get(reverse("notifications")), reverse("saved_filters"))

    @override_settings(DEV_SYNC_FILE_PROCESSING=True)
    def test_ops_can_inspect_but_not_retry_public_versions(self):
        UserAccountState.objects.update_or_create(
            user=self.user,
            defaults={"security_role": UserAccountState.SecurityRole.OPS_ADMIN, "must_change_password": False},
        )
        public = ArchiveGroup.objects.create(name="Public-team", is_public=True)
        paper = Material.objects.create(title="Public-paper", uploaded_by=self.user)
        paper.groups.add(public)
        version = MaterialVersion.objects.create(
            material=paper, version_number=1, status="failed", created_by=self.user
        )
        response = self.client.get(reverse("system_status"))
        self.assertContains(response, public.name)
        self.assertContains(response, paper.title)
        self.assertEqual(response.context["failed_count"], 1)
        self.assertNotContains(response, reverse("retry_processing", args=[paper.pk, version.pk]))
