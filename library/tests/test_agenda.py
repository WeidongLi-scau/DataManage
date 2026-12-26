from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from library.models import ArchiveGroup, AuditLog, Material, MaterialVersion, MeetingTask, ProjectTask, ReadingMeeting

User = get_user_model()


class AgendaViewTests(TestCase):
    path = "/workbench/agenda/"

    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.member = User.objects.create_user("schedule_member")
        cls.other = User.objects.create_user("other")
        cls.group = ArchiveGroup.objects.create(name="项目甲")
        cls.group.members.add(cls.member, cls.other)
        cls.shared = ArchiveGroup.objects.create(name="共享计划")
        cls.shared.members.add(cls.member)
        cls.closed = ArchiveGroup.objects.create(name="未获授权的项目")
        cls.review = Material.objects.create(
            title="无日期手稿", uploaded_by=cls.other, lifecycle_status="in_review", assigned_reviewer=cls.member
        )
        cls.review.groups.add(cls.group, cls.shared, cls.closed)
        cls.phase = ProjectTask.objects.create(
            group=cls.group, title="验证仪器", deadline=cls.today, start_date=cls.today, assignee=cls.member
        )
        cls.next_task = ProjectTask.objects.create(
            group=cls.group,
            title="验证假设",
            deadline=cls.today + timedelta(days=2),
            start_date=cls.today,
            assignee=cls.member,
        )
        cls.next_task.dependencies.add(cls.phase)
        source = Material.objects.create(title="组会记录", uploaded_by=cls.other)
        source.groups.add(cls.group)
        version = MaterialVersion.objects.create(material=source, created_by=cls.other, version_number=1)
        meeting = ReadingMeeting.objects.create(
            group=cls.group,
            title="研究进展",
            version=version,
            presenter=cls.other,
            organizer=cls.other,
            date=cls.today,
            closed_at=timezone.now(),
        )
        cls.action = MeetingTask.objects.create(
            meeting=meeting, description="修改实验流程", assignee=cls.member, deadline=cls.today - timedelta(days=1)
        )

    def setUp(self):
        self.client.force_login(self.member)

    def test_all_three_sources_with_deadline_drilldown(self):
        self.assertContains(self.client.get("/workbench/"), self.path)
        page = self.client.get(self.path)
        self.assertEqual(page.context["page"].paginator.count, 4)
        self.assertIn("no-store", page["Cache-Control"])
        self.assertContains(page, "3 项有截止日期，跳过 1 项")
        self.assertContains(page, "前置未完成")
        self.assertNotContains(page, self.closed.name)
        self.assertContains(page, f"/projects/{self.group.pk}/plan/?task={self.phase.pk}")
        self.assertContains(page, f"/research/meetings/?meeting={self.action.meeting_id}&amp;agenda=")
        self.assertContains(page, f'#task-{self.action.pk}"')
        self.assertContains(page, f"/materials/{self.review.pk}/")
        for due, title in (
            ("late", self.action.description),
            ("today", self.phase.title),
            ("soon", self.next_task.title),
            ("none", self.review.title),
        ):
            page = self.client.get(self.path, {"due": due})
            self.assertEqual(page.context["page"].paginator.count, 1)
            self.assertContains(page, title)
            self.assertEqual(page.context["totals"]["all"], 4)
            if due == "none":
                self.assertNotContains(page, "export=ics")
        term = self.client.get(self.path, {"q": "验证", "project": self.group.pk, "source": "task"})
        self.assertEqual(term.context["page"].paginator.count, 2)
        self.assertNotContains(term, self.review.title)
        self.assertNotContains(term, self.action.description)

    def test_calendar_export_filters_every_page_and_redacts(self):
        for i in range(22):
            ProjectTask.objects.create(
                group=self.group,
                title=f"验证温度 {i}",
                assignee=self.member,
                start_date=self.today,
                deadline=self.today,
            )
        filters = {"project": self.group.pk, "source": "task", "q": "验证", "due": "today"}
        page = self.client.get(self.path, filters)
        self.assertContains(page, "下一页")
        self.assertEqual(page.context["page"].paginator.count, 23)
        calendar = self.client.get(self.path, filters | {"export": "ics", "page": 2})
        self.assertEqual(calendar.status_code, 200)
        self.assertIn("teaminfo-agenda.ics", calendar["Content-Disposition"])
        self.assertIn("no-store", calendar["Cache-Control"])
        body = calendar.content.decode().replace("\r\n ", "")
        self.assertEqual(body.count("BEGIN:VEVENT"), 23)
        self.assertNotIn("验证", body)
        self.assertNotIn("agenda=", body)
        self.assertNotIn(self.group.name, body)
        self.assertNotIn("组会任务", body)
        self.assertNotIn(f"?task={self.next_task.pk}\r\n", body)
        event = AuditLog.objects.get(action="agenda.calendar", actor=self.member)
        self.assertNotIn("验证", str(event.details))
        self.assertEqual(event.details["count"], 23)

    def test_revocation_empty_state_and_invalid_requests(self):
        self.group.members.remove(self.member)
        self.shared.members.remove(self.member)
        page = self.client.get(self.path)
        self.assertContains(page, "暂无待办")
        self.assertNotContains(page, "export=ics")
        for params in (
            {"source": "other"},
            {"project": self.group.pk},
            {"due": "old"},
            {"export": "txt"},
            {"export": "ics", "project": self.closed.pk},
        ):
            self.assertEqual(self.client.get(self.path, params).status_code, 404)
        self.assertEqual(self.client.post(self.path).status_code, 405)
        self.assertNotIn(b"BEGIN:VEVENT", self.client.get(self.path, {"export": "ics"}).content)
        self.client.logout()
        self.assertEqual(self.client.get(self.path).status_code, 302)
