from datetime import UTC, date, datetime, timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    AuditLog,
    ExperimentRecord,
    Folder,
    GroupMembership,
    Material,
    MaterialVersion,
    MeetingTask,
    ProjectMilestone,
    ProjectTask,
    ReadingMeeting,
    UserAccountState,
)

User = get_user_model()


class ProjectReportTests(TestCase):
    # 00:00 in Asia/Shanghai on Monday, 29 December 2025.
    start = datetime(2025, 12, 28, 16, tzinfo=UTC)
    end = start + timedelta(days=7)
    anchor = date(2026, 1, 1)

    @classmethod
    def setUpTestData(cls):
        cls.lead = User.objects.create_user("lead")
        cls.member = User.objects.create_user("member")
        cls.hidden = ArchiveGroup.objects.create(name="Invisible")
        cls.group = ArchiveGroup.objects.create(name="Lab")
        cls.group.managers.add(cls.lead)
        cls.group.members.add(cls.member)
        cls.path = f"/projects/{cls.group.pk}/report/"

    def setUp(self):
        self.client.force_login(self.lead)

    def get(self, **params):
        return self.client.get(self.path, {"date": self.anchor.isoformat(), **params})

    def item(self, title, stamp=None, group=None, **fields):
        m = Material.objects.create(title=title, uploaded_by=self.lead, **fields)
        m.groups.add(group or self.group)
        Material.objects.filter(pk=m.pk).update(created_at=stamp or self.start)
        return m

    def version(self, m):
        v = MaterialVersion.objects.create(material=m, version_number=1, created_by=self.lead)
        m.current_version = v
        m.save(update_fields=["current_version"])
        return v

    def test_calendar_navigation_leap_year_and_local_boundaries(self):
        for name, stamp in [
            ("early", self.start - timedelta(microseconds=1)),
            ("first-row", self.start),
            ("final-row", self.end - timedelta(microseconds=1)),
            ("later", self.end),
        ]:
            self.item(name, stamp)
        page = self.get()
        self.assertContains(page, "项目周报")
        self.assertContains(page, "first-row")
        self.assertContains(page, "final-row")
        self.assertNotContains(page, "early")
        self.assertNotContains(page, "later")
        self.assertContains(page, "date=2025-12-22")
        self.assertContains(page, "date=2026-01-05")
        self.assertEqual(page.context["page"].paginator.count, 2)
        month = self.get(period="month", date="2024-02-29")
        self.assertContains(month, "项目月报")
        self.assertEqual(month.context["period"].start, date(2024, 2, 1))
        self.assertEqual(month.context["period"].end, date(2024, 2, 29))
        self.assertContains(month, "date=2024-01-01")
        self.assertContains(month, "date=2024-03-01")
        self.assertContains(month, "暂无记录")
        self.item("Leap day", datetime(2024, 2, 29, 15, 59, tzinfo=UTC))
        self.item("March", datetime(2024, 2, 29, 16, tzinfo=UTC))
        february = self.get(period="month", date="2024-02-01")
        self.assertContains(february, "Leap day")
        self.assertNotContains(february, "March")
        self.assertIsNone(self.get(period="month", date="1900-01-01").context["period"].previous)
        self.assertIsNone(self.get(period="month", date="9998-12-31").context["period"].following)
        self.assertEqual(self.client.get(self.path).context["period"].anchor, timezone.localdate())

    def test_events_and_live_risk_have_different_time_scopes(self):
        today = timezone.localdate()
        d = dict(group=self.group, start_date=today - timedelta(days=5), deadline=today - timedelta(days=1))
        milestone = ProjectMilestone.objects.create(**d, title="Finish review", status="done", completed_at=self.start)
        task = ProjectTask.objects.create(
            **d, title="Test run", assignee=self.member, status="done", completed_at=self.start
        )
        ProjectTask.objects.create(
            **d, title="Cancelled", assignee=self.member, status="cancelled", completed_at=self.start
        )
        ProjectTask.objects.create(**d, title="Late example", assignee=self.member)
        v = self.version(self.item("Dataset", self.end))
        meeting = ReadingMeeting.objects.create(
            group=self.group,
            version=v,
            title="Discussion",
            presenter=self.lead,
            organizer=self.lead,
            date=self.anchor,
            closed_at=self.start,
        )
        mt = MeetingTask.objects.create(
            meeting=meeting, description="Prepare data", assignee=self.member, deadline=today, closed_at=self.start
        )
        MeetingTask.objects.create(
            meeting=meeting,
            description="Ignored",
            assignee=self.member,
            deadline=today,
            closed_at=self.start,
            cancelled=True,
        )
        ExperimentRecord.objects.create(
            version=v, code=v, dataset=v, output=v, author=self.member, verified_at=self.start, reproduced=False
        )
        page = self.get()
        self.assertEqual(page.context["page"].paginator.count, 4)
        self.assertContains(page, "未复现")
        self.assertContains(page, "Dataset")
        self.assertContains(page, f"/plan/?milestone={milestone.pk}")
        self.assertContains(page, f"/plan/?task={task.pk}")
        self.assertContains(page, f"?meeting={meeting.pk}#task-{mt.pk}")
        for event in page.context["page"]:
            with self.subTest(source=event["source"]):
                detail = self.client.get(event["url"])
                self.assertContains(detail, event["event_title"])
        self.assertNotContains(page, "Ignored")
        self.assertNotContains(page, "Cancelled")
        self.assertEqual(page.context["sections"][1]["overdue"], 1)
        selected = self.get(section="tasks")
        self.assertContains(selected, "Test run")
        self.assertNotContains(selected, "Prepare data")
        self.assertEqual(selected.context["total"], 4)
        self.assertEqual(selected.context["page"].paginator.count, 1)
        task.status = "doing"
        task.completed_at = None
        task.save()
        updated = self.get()
        self.assertNotContains(updated, "Test run")
        self.assertEqual(updated.context["total"], 3)
        self.assertEqual(updated.context["sections"][1]["overdue"], 2)

    def test_overdue_counts_exclude_cancelled_and_due_today_for_every_period(self):
        today = timezone.localdate()
        late = today - timedelta(days=1)
        material = self.item("Review", stamp=self.end, due_date=late, lifecycle_status="in_review")
        self.item("Open", stamp=self.end, due_date=today, lifecycle_status="in_review")
        meeting = ReadingMeeting.objects.create(
            group=self.group,
            version=self.version(material),
            title="Meeting",
            date=today,
            presenter=self.lead,
            organizer=self.lead,
            closed_at=timezone.now(),
        )
        for cancelled, deadline in [(True, late), (False, today), (False, late)]:
            fields = dict(
                group=self.group,
                title="Pending",
                deadline=deadline,
                start_date=late,
                status="cancelled" if cancelled else "doing",
            )
            ProjectMilestone.objects.create(**fields)
            ProjectTask.objects.create(**fields, assignee=self.member)
            MeetingTask.objects.create(
                meeting=meeting, description="Open task", assignee=self.member, cancelled=cancelled, deadline=deadline
            )
        for period in ("week", "month"):
            page = self.get(period=period, date="2020-02-01")
            self.assertEqual(page.context["total"], 0)
            self.assertEqual([s["overdue"] for s in page.context["sections"] if s["risk"]], [1, 1, 1, 1])
            self.assertContains(page, "当前逾期")
            self.assertContains(page, today.isoformat())
            self.assertContains(page, "queue=tasks_overdue")
            self.assertContains(page, "due=late")

    def test_tied_events_keep_stable_paging_with_a_fixed_period(self):
        for i in range(22):
            self.item(f"Title {i}")
        page = self.get(section="materials")
        self.assertEqual(
            [item["event_title"] for item in page.context["page"]], [f"Title {i}" for i in range(21, 1, -1)]
        )
        self.assertContains(page, "section=materials")
        self.assertContains(page, "page=2#report-events")
        page = self.get(section="materials", page=2)
        self.assertEqual([item["event_title"] for item in page.context["page"]], ["Title 1", "Title 0"])
        self.assertContains(page, "上一页")

    def test_scope_and_current_visibility_of_links(self):
        self.item("Hidden1", group=self.hidden)
        self.item("Hidden2", deleted_at=timezone.now())
        self.item("Hidden3", folder=Folder.objects.create(group=self.group, name="Archive", deleted_at=timezone.now()))
        self.hidden.sensitivity = "secret"
        self.hidden.save()
        shared = self.item("Shared")
        shared.groups.add(self.hidden)
        v = self.version(self.item("Paper", self.end))
        private = self.version(self.item("Private", group=self.hidden))
        ExperimentRecord.objects.create(
            version=v, code=private, dataset=v, output=v, author=self.member, verified_at=self.start
        )
        self.assertEqual(self.get().context["page"].paginator.count, 1)
        UserAccountState.objects.update_or_create(
            user=self.lead, defaults={"security_role": "auditor", "must_change_password": False}
        )
        self.lead.is_staff = True
        self.lead.save()
        self.assertEqual(self.get().context["page"].paginator.count, 0)
        self.assertEqual(self.get(export="md").status_code, 404)
        self.assertEqual(self.client.get(f"/projects/{self.hidden.pk}/report/").status_code, 404)
        self.group.is_active = False
        self.group.save()
        self.assertEqual(self.get().status_code, 404)

    def test_markdown_is_audited_and_contains_whole_period_only(self):
        self.item("[bad](test) <b>title</b>\n# heading")
        self.item("Other group", group=self.hidden)
        self.item("Out of time", stamp=self.end)
        for i in range(24):
            self.item(f"Source {i}")
        page = self.get()
        self.assertIn("no-store", page["Cache-Control"])
        self.assertContains(page, "下一页")
        self.assertEqual(self.get(page=2).context["page"].number, 2)
        export = self.get(export="md", section="tasks", page=2)
        self.assertTrue(export["Content-Type"].startswith("text/markdown"))
        self.assertIn("attachment", export["Content-Disposition"])
        self.assertIn("no-store", export["Cache-Control"])
        content = b"".join(export.streaming_content).decode()
        self.assertEqual(content.count("Source "), 24)
        self.assertNotIn("Other group", content)
        self.assertNotIn("Out of time", content)
        self.assertNotIn("<b>", content)
        self.assertNotIn("[bad](test)", content)
        self.assertNotIn("\n# heading", content)
        self.assertIn("http://testserver/materials/", content)
        self.assertEqual(
            AuditLog.objects.get(action="project.report.export", actor=self.lead).object_id, str(self.group.pk)
        )
        GroupMembership.objects.update_or_create(group=self.group, user=self.lead, defaults={"role": "viewer"})
        self.assertNotContains(self.get(), "导出 Markdown")
        self.assertEqual(self.get(export="md").status_code, 404)
        self.assertEqual(AuditLog.objects.filter(action="project.report.export").count(), 1)

    def test_invalid_arguments_and_private_group(self):
        for params in [
            {"date": "2025-02-29"},
            {"date": "9999-12-31"},
            {"date": "0001-01-01"},
            {"period": "unknown"},
            {"section": "unknown"},
            {"export": "unknown"},
        ]:
            self.assertEqual(self.get(**params).status_code, 404, params)
        self.assertEqual(self.client.post(self.path).status_code, 405)
        self.client.force_login(self.member)
        self.assertEqual(self.get().status_code, 200)
        self.assertEqual(self.get(export="md").status_code, 404)
        self.group.members.remove(self.member)
        self.assertEqual(self.get().status_code, 404)
        self.group.is_public = True
        self.group.save()
        self.assertEqual(self.get().status_code, 404)
        self.member.is_staff = True
        self.member.save()
        self.assertEqual(self.get().status_code, 200)
        self.client.logout()
        self.assertEqual(self.get().status_code, 302)

    def test_query_budget_constant_for_paged_rows(self):
        self.item("Entry 1")
        self.get()
        with CaptureQueriesContext(connection) as first:
            self.assertEqual(self.get().status_code, 200)
        for i in range(25):
            self.item(str(i))
        with CaptureQueriesContext(connection) as second:
            self.assertEqual(self.get().status_code, 200)
        self.assertEqual(len(first), len(second))
        self.assertLessEqual(len(second), 16)
        self.assertFalse(any("extracted_text" in q["sql"] for q in second))
