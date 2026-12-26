import csv
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    GroupMembership,
    Material,
    MaterialVersion,
    MeetingTask,
    ProjectTask,
    ReadingMeeting,
    UserAccountState,
)
from library.services.project_portfolio import portfolio

User = get_user_model()


class DashboardWorkloadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.lead = User.objects.create_user("manager")
        cls.member = User.objects.create_user("researcher")
        cls.other = User.objects.create_user("ex-member")
        cls.group = ArchiveGroup.objects.create(name="海洋观测", is_public=True)
        cls.group.managers.add(cls.lead)
        cls.group.members.add(cls.member)
        cls.board = f"/projects/{cls.group.pk}/plan/"
        cls.dashboard = f"/projects/dashboard/?project={cls.group.pk}"

    def setUp(self):
        self.client.force_login(self.lead)

    def task(self, owner, days=-1, status="todo", group=None):
        return ProjectTask.objects.create(
            group=group or self.group,
            title="任务内容不应被导出",
            assignee=owner,
            start_date=self.today - timedelta(days=10),
            deadline=self.today + timedelta(days=days),
            status=status,
        )

    def test_three_sources_and_deadlines_match_portfolio_open_board_and_csv(self):
        doc = Material.objects.create(
            title="日志",
            uploaded_by=self.lead,
            assigned_reviewer=self.member,
            lifecycle_status="in_review",
            due_date=self.today,
        )
        doc.groups.add(self.group)
        meeting = ReadingMeeting.objects.create(
            group=self.group,
            title="观测简报",
            date=self.today,
            presenter=self.member,
            organizer=self.lead,
            version=MaterialVersion.objects.create(material=doc, version_number=1, created_by=self.lead),
        )
        MeetingTask.objects.create(
            meeting=meeting, assignee=self.member, deadline=self.today - timedelta(days=1), description="核实"
        )
        for days, status in ((-1, "doing"), (0, "todo"), (7, "todo"), (8, "todo"), (-1, "done"), (0, "cancelled")):
            self.task(self.member, days, status)
        self.task(self.member, group=ArchiveGroup.objects.create(name="外部"))
        response = self.client.get(self.dashboard)
        row = response.context["team"]["rows"][0]
        self.assertEqual((row["total"], row["overdue"], row["upcoming"]), (6, 2, 3))
        other = portfolio(self.lead, self.today)["team"][0]
        self.assertEqual(
            (row["reviews"], row["tasks"], row["project_tasks"]), (other["reviews"], other["meetings"], other["tasks"])
        )
        self.assertEqual(response.context["plan"], dict(active=4, done=1, overdue=1))
        link = f"{self.board}?member={self.member.pk}&due=open"
        self.assertContains(response, link.replace("&", "&amp;"))
        self.assertEqual(self.client.get(link).context["page"].paginator.count, 4)
        data = self.client.get(self.dashboard + "&export=csv").content.decode("utf-8-sig")
        rows = list(csv.reader(StringIO(data)))
        self.assertTrue(all(len(r) == len(rows[0]) for r in rows))
        self.assertNotIn("任务内容不应被导出", data)
        self.assertEqual(rows[0][5:], ["待审阅", "未完成组会任务", "已逾期", "近期到期", "未完成项目任务"])
        self.assertEqual(
            next(r[4:] for r in rows if r[2] == "成员负载" and "@researcher" in r[3]), ["6", "1", "1", "2", "3", "4"]
        )
        self.assertEqual(
            {r[3]: r[4] for r in rows if r[2] == "项目任务"},
            {"未完成": "4", "已完成": "1", "已逾期": "1", "待改派": "0"},
        )

    def test_reassignment_matches_eligibility_without_disclosing_former_staff(self):
        self.task(self.other)
        self.task(self.other, status="done")
        GroupMembership.objects.create(user=self.member, group=self.group, role="viewer")
        self.task(self.member)
        staff = User.objects.create_user("staff", is_staff=True)
        GroupMembership.objects.create(user=staff, group=self.group, role="viewer")
        self.task(staff, days=7)
        audit = User.objects.create_user("audit", is_staff=True)
        UserAccountState.objects.update_or_create(user=audit, defaults=dict(security_role="auditor"))
        inactive = User.objects.create_user("inactive", is_active=False)
        self.group.members.add(audit, inactive)
        self.task(audit)
        self.task(inactive)
        page = self.client.get(self.dashboard)
        self.assertContains(page, "待改派 4 项")
        link = self.board + "?view=responsibilities"
        self.assertContains(page, link)
        self.assertEqual(self.client.get(link).context["pending"], 4)
        self.assertNotContains(page, self.other.username)
        self.assertNotContains(page, self.board + f"?member={self.member.pk}")
        self.assertEqual(sum(r["project_tasks"] for r in page.context["team"]["rows"]), 1)
        self.assertEqual(portfolio(self.lead, self.today)["projects"][0]["pending"], 4)
        data = self.client.get(self.dashboard + "&export=csv").content.decode("utf-8-sig")
        self.assertIn(",项目任务,待改派,4,", data)
        self.assertNotIn(self.other.username, data)
        self.client.force_login(self.member)
        personal = self.client.get(self.dashboard)
        self.assertContains(personal, self.board + "?mine=1&amp;due=open")
        self.assertNotContains(personal, "待改派 4 项")
        self.assertEqual(personal.context["team"]["rows"][0]["project_tasks"], 1)
        self.assertEqual(self.client.get(self.dashboard + "&export=csv").status_code, 404)
        self.client.force_login(self.other)
        public = self.client.get(self.dashboard)
        self.assertNotContains(public, self.board)
        self.assertNotContains(public, "项目任务")
        self.assertEqual(public.context["team"]["rows"][0]["total"], 0)
        self.assertEqual(self.client.get(self.board + "?mine=1&due=open").status_code, 404)

    def test_review_detail_does_not_compute_any_project_task_counts(self):
        self.task(self.member)
        with CaptureQueriesContext(connection) as calls:
            page = self.client.get(self.dashboard + f"&queue=person_reviews&member={self.member.pk}")
        self.assertEqual(page.status_code, 200)
        self.assertFalse(any("library_projecttask" in row["sql"] for row in calls))
