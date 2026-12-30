from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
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

    def test_workbench_uses_personal_deadlines_and_current_access(self):
        from library.models import Folder, GroupMembership

        self.review.folder = Folder.objects.create(group=self.closed, name="不应出现在工作台的目录")
        self.review.save()
        GroupMembership.objects.create(group=self.group, user=self.member, role="viewer")
        page = self.client.get("/workbench/")
        self.assertContains(page, "优先处理")
        self.assertNotContains(page, self.closed.name)
        self.assertNotContains(page, self.review.folder.name)
        self.assertContains(page, "待改派")
        self.assertEqual(
            [row["title"] for row in page.context["priorities"]],
            [self.action.description, self.phase.title, self.next_task.title, self.review.title],
        )
        self.assertContains(page, "前置未完成")
        self.assertContains(page, f"/materials/{self.review.pk}/?queue=reviews&amp;focus=1")
        self.action.cancelled = True
        self.action.save()
        self.group.members.remove(self.member)
        GroupMembership.objects.filter(user=self.member).delete()
        page = self.client.get("/workbench/")
        self.assertNotContains(page, self.action.description)
        self.assertNotContains(page, self.phase.title)
        self.assertContains(page, self.shared.name)
        self.assertNotContains(page, self.group.name)
        self.shared.members.remove(self.member)
        self.assertNotContains(self.client.get("/workbench/"), self.review.title)

    def test_workbench_mixed_load_is_bounded_and_priority_ignores_queue_pagination(self):
        self.review.due_date = self.today - timedelta(days=3)
        self.review.save()
        self.client.get("/workbench/")
        for size in (20, 200):
            with self.subTest(size=size):
                for i in range(Material.objects.filter(assigned_reviewer=self.member).count(), size):
                    obj = Material.objects.create(
                        title=f"待审 {i}",
                        uploaded_by=self.other,
                        lifecycle_status="in_review",
                        assigned_reviewer=self.member,
                    )
                    obj.groups.add(self.group, self.shared)
                    ProjectTask.objects.create(
                        title=f"待办 {i}",
                        group=self.group,
                        deadline=self.today + timedelta(days=7),
                        start_date=self.today,
                        assignee=self.member,
                    )
                    MeetingTask.objects.create(
                        meeting=self.action.meeting,
                        deadline=self.today + timedelta(days=4),
                        description=f"行动项 {i}",
                        assignee=self.member,
                    )
                with CaptureQueriesContext(connection) as queries:
                    page = self.client.get("/workbench/")
                self.assertLessEqual(len(queries), 25)
                self.assertEqual(page.context["wb_card_counts"]["reviews"], size)
                self.assertEqual(page.context["meeting_count"], size)
                self.assertEqual(page.context["plan_tasks"][0].total, size + 1)
                self.assertContains(page, "资料截止日期")
                self.assertNotContains(page, "即将到期与已逾期里程碑")
                first = [row["title"] for row in page.context["priorities"]]
                self.assertEqual(
                    first, [self.review.title, self.action.description, self.phase.title, self.next_task.title]
                )
                later = self.client.get("/workbench/?queue=reviews&page=2")
                self.assertEqual([row["title"] for row in later.context["priorities"]], first)
                self.assertNotIn(self.review, later.context["assigned_reviews"])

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
