from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    AuditLog,
    GroupMembership,
    Material,
    ProjectMilestone,
    ProjectTarget,
    ProjectTask,
    PublicationMetadata,
    UserAccountState,
)

User = get_user_model()


class ProjectPlanTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.lead = User.objects.create_user("lead")
        cls.dev = User.objects.create_user("member")
        cls.viewer = User.objects.create_user("viewer")
        cls.guest = User.objects.create_user("guest")
        cls.group = ArchiveGroup.objects.create(name="小组", is_public=True)
        cls.group.managers.add(cls.lead)
        cls.group.members.add(cls.dev)
        GroupMembership.objects.create(user=cls.viewer, group=cls.group, role="viewer")
        cls.hidden = ArchiveGroup.objects.create(name="Other project")
        cls.path = f"/projects/{cls.group.pk}/plan/"
        cls.dates = dict(start_date=cls.today - timedelta(days=2), deadline=cls.today + timedelta(days=7))

    def setUp(self):
        self.client.force_login(self.lead)

    def task(self, title, **kwargs):
        data = dict(group=self.group, assignee=self.dev, **self.dates)
        return ProjectTask.objects.create(title=title, **(data | kwargs))

    def test_only_shell_marks_current_page(self):
        for view in ("board", "timeline", "responsibilities", "responsibilities&scope=all"):
            with self.subTest(view=view):
                page = self.client.get(self.path + "?view=" + view)
                self.assertContains(page, 'aria-current="page"', count=1)
                self.assertContains(page, 'aria-current="true"', count=2 if "responsibilities" in view else 1)

    def test_board_soon_includes_today_but_agenda_soon_starts_tomorrow(self):
        self.task("今日任务", deadline=self.today)
        self.task("第七天")
        self.task("第八天", deadline=self.today + timedelta(days=8))
        self.client.force_login(self.dev)
        board = self.client.get(self.path, {"due": "soon"})
        self.assertContains(board, "今天至 7 天后到期")
        self.assertContains(board, "今日任务")
        self.assertContains(board, "第七天")
        self.assertNotContains(board, "第八天")
        agenda = self.client.get("/workbench/agenda/", {"due": "soon"})
        self.assertContains(agenda, "明天至第 7 天")
        self.assertNotContains(agenda, "今日任务")
        self.assertContains(agenda, "第七天")
        self.assertNotContains(agenda, "第八天")

    def test_internal_plan_is_distinct_from_public_archive(self):
        task = self.task("Internal schedule")
        hidden = self.task("Other plan", group=self.hidden)
        self.client.logout()
        self.assertEqual(self.client.get(self.path).status_code, 302)
        self.client.force_login(self.guest)
        self.assertEqual(self.client.get(self.path).status_code, 404)
        self.assertNotContains(self.client.get("/projects/dashboard/", {"project": self.group.pk}), self.path)
        self.assertNotContains(self.client.get(f"/projects/{self.group.pk}/"), self.path)
        self.client.force_login(self.viewer)
        page = self.client.get(self.path)
        self.assertContains(page, task.title)
        self.assertNotContains(page, hidden.title)
        self.assertNotContains(page, "新建任务")
        self.assertEqual(self.client.get(self.path, {"new": "task"}).status_code, 404)
        self.assertEqual(self.client.get(self.path, {"task": hidden.pk}).status_code, 404)
        self.assertEqual(self.client.get(self.path, {"member": self.dev.pk}).status_code, 404)
        self.assertEqual(self.client.get(self.path, {"view": "unknown"}).status_code, 404)
        self.assertIn("no-store", page["Cache-Control"])
        self.assertContains(self.client.get("/projects/dashboard/", {"project": self.group.pk}), self.path)
        self.assertContains(self.client.get(f"/projects/{self.group.pk}/"), self.path)
        self.assertNotContains(self.client.get("/workbench/"), task.title)
        self.client.force_login(self.dev)
        self.assertContains(self.client.get("/workbench/"), task.title)
        self.group.members.remove(self.dev)
        self.assertNotContains(self.client.get("/workbench/"), task.title)
        self.assertEqual(self.client.get(self.path).status_code, 404)

    def test_restricted_staff_and_inactive_projects(self):
        self.dev.is_staff = True
        self.dev.save()
        UserAccountState.objects.update_or_create(
            user=self.dev, defaults={"security_role": "auditor", "must_change_password": False}
        )
        self.client.force_login(self.dev)
        self.assertNotContains(self.client.get(self.path), "新建任务")
        self.group.sensitivity = "secret"
        self.group.save()
        self.assertEqual(self.client.get(self.path).status_code, 404)
        self.client.force_login(self.lead)
        self.group.is_active = False
        self.group.save()
        self.assertEqual(self.client.get(self.path).status_code, 404)

    def test_post_create_update_and_finish(self):
        form = self.client.get(self.path, {"new": "task"})
        self.assertContains(form, 'name="assignee"')
        self.assertNotContains(form, ">viewer<")
        data = dict(kind="task", action="save", title="Research", priority=1, assignee=self.dev.pk, **self.dates)
        self.assertEqual(self.client.post(self.path, data).status_code, 302)
        task = ProjectTask.objects.get()
        self.assertContains(self.client.get(self.path, {"edit": "task", "item": task.pk}), task.title)
        complete = dict(kind="task", action="finish", item=task.pk, snapshot=task.updated_at.isoformat())
        self.client.force_login(self.dev)
        self.assertEqual(self.client.post(self.path, complete).status_code, 302)
        self.assertEqual(self.client.post(self.path, complete).status_code, 409)
        task.refresh_from_db()
        self.assertEqual(task.status, "done")
        self.assertIsNotNone(task.completed_at)
        self.assertContains(self.client.get(self.path, {"view": "archive"}), task.title)
        self.assertTrue(AuditLog.objects.filter(action="project.task.finish").exists())

    def test_form_errors_and_invalid_selection(self):
        for params in [
            {"mine": "x"},
            {"milestone": "bad"},
            {"member": self.guest.pk},
            {"view": "targets", "year": "0000"},
            {"new": "bad"},
            {"edit": "task", "item": "999"},
        ]:
            self.assertEqual(self.client.get(self.path, params).status_code, 404, params)
        data = dict(kind="milestone", action="save", title="test", **self.dates)
        page = self.client.post(self.path, {**data, "deadline": self.today - timedelta(days=3)})
        self.assertEqual(page.status_code, 400)
        self.assertContains(page, 'name="deadline"', status_code=400)
        self.assertFalse(ProjectMilestone.objects.exists())
        self.assertEqual(self.client.post(self.path, data).status_code, 302)
        milestone = ProjectMilestone.objects.get()
        self.assertContains(self.client.get(self.path, {"edit": "milestone", "item": milestone.pk}), "test")

    def test_board_filters_dependencies_and_closed_items(self):
        m = ProjectMilestone.objects.create(group=self.group, title="汇报", **self.dates)
        a = self.task("prior", priority=1, deadline=self.today - timedelta(days=1))
        b = self.task("dependent", priority=2, milestone=m)
        b.dependencies.add(a)
        self.task("cancelled task", status="cancelled")
        page = self.client.get(self.path)
        self.assertContains(page, "前置未完成")
        self.assertContains(page, "已逾期")
        self.assertNotContains(page, "cancelled task")
        self.assertContains(self.client.get(self.path, {"task": b.pk}), a.title)
        for params in [{"member": self.dev.pk, "priority": 1}, {"q": "prior"}, {"due": "late"}]:
            page = self.client.get(self.path, params)
            self.assertContains(page, a.title)
            self.assertNotContains(page, b.title)
        self.assertContains(self.client.get(self.path, {"milestone": m.pk}), b.title)
        self.assertNotContains(self.client.get(self.path, {"mine": "1"}), b.title)
        self.assertContains(self.client.get(self.path, {"view": "archive"}), "cancelled task")

    def test_gantt_clips_bars_and_supports_leap_month_navigation(self):
        from datetime import date

        m = ProjectMilestone.objects.create(
            group=self.group, title="冬季", start_date=date(2023, 11, 1), deadline=date(2024, 4, 1)
        )
        self.task("Leap Day", start_date=date(2024, 2, 29), deadline=date(2024, 2, 29), milestone=m)
        self.task("March", start_date=date(2024, 3, 1), deadline=date(2024, 3, 2))
        page = self.client.get(self.path, {"view": "timeline", "month": "2024-02"})
        self.assertContains(page, "Leap Day")
        self.assertContains(page, "2024-03")
        self.assertNotContains(page, "March")
        self.assertEqual(page.context["timeline_days"], 29)
        self.assertEqual([(r["x"], r["width"]) for r in page.context["timeline"]], [(0, 29), (28, 1)])
        self.assertEqual(self.client.get(self.path, {"view": "timeline", "month": "2024-13"}).status_code, 404)

    def test_annual_targets_and_actuals_use_declared_dates(self):
        year = self.today.year

        def material(title, kind, group=None, **kwargs):
            obj = Material.objects.create(title=title, record_type=kind, uploaded_by=self.lead, **kwargs)
            obj.groups.add(group or self.group)
            return obj

        for name, yr in [("In scope", year), ("No year", None), ("Earlier", year - 1)]:
            PublicationMetadata.objects.create(
                material=material(name, "publication", document_date=self.today), publication_year=yr
            )
        material("Granted", "patent", document_date=self.today)
        material("Draft", "patent", lifecycle_status="draft", document_date=self.today)
        material("Other", "patent", self.hidden, document_date=self.today)
        material("Deleted", "patent", document_date=self.today, deleted_at=timezone.now())
        params = {"view": "targets", "year": year}
        page = self.client.get(self.path, params)
        self.assertEqual([r["actual"] for r in page.context["targets"]][:2], [1, 1])
        detail = self.client.get(self.path, {**params, "category": "publication"})
        self.assertContains(detail, "In scope")
        self.assertNotContains(detail, "No year")
        self.assertNotContains(detail, "Earlier")
        post = dict(
            kind="targets",
            action="save",
            year=year,
            snapshot=page.context["target_snapshot"],
            publication="5",
            patent="1",
        )
        self.assertEqual(self.client.post(self.path, post).status_code, 302)
        self.assertEqual(ProjectTarget.objects.count(), 2)
        self.assertEqual(self.client.post(self.path, post).status_code, 409)
        updated = self.client.get(self.path, params)
        self.assertEqual(updated.context["targets"][0]["gap"], 4)
        post.update(snapshot=updated.context["target_snapshot"], patent="-1")
        self.assertEqual(self.client.post(self.path, post).status_code, 400)
        self.assertEqual(ProjectTarget.objects.count(), 2)
        self.client.force_login(self.dev)
        self.assertEqual(self.client.post(self.path, post).status_code, 404)
        self.assertNotContains(self.client.get(self.path, params), "保存目标")
        self.client.force_login(self.lead)
        post.update(patent="", publication="1")
        self.assertEqual(self.client.post(self.path, post).status_code, 302)
        self.assertEqual(ProjectTarget.objects.get().quantity, 1)

    def test_query_budget_and_task_pagination(self):
        a = self.task("First")
        self.task("Second").dependencies.add(a)
        self.client.get(self.path)
        with CaptureQueriesContext(connection) as before:
            self.client.get(self.path)
        for n in range(36):
            self.task(str(n)).dependencies.add(a)
        with CaptureQueriesContext(connection) as after:
            page = self.client.get(self.path)
        self.assertEqual(len(before), len(after))
        self.assertLessEqual(len(after), 20)
        self.assertContains(page, "下一页")
        self.assertEqual(page.context["page"].paginator.count, 38)

    def test_closed_milestone_does_not_create_an_unlinked_task(self):
        closed = ProjectMilestone.objects.create(
            group=self.group, title="Closed milestone", status="done", **self.dates
        )
        create = {"new": "task", "milestone": closed.pk}
        self.assertEqual(self.client.get(self.path, create).status_code, 404)
        page = self.client.get(self.path, {"milestone": closed.pk})
        self.assertNotContains(page, f"?new=task&amp;milestone={closed.pk}")
        self.assertNotContains(page, "添加任务")
        self.assertContains(page, "已完成")
        self.assertFalse(ProjectTask.objects.exists())

    def test_removed_public_member_loses_project_inbox_link(self):
        from library.models import Notification
        from library.services.notifications import (
            accessible_notifications,
            sanitize_notifications_for_user,
            serialize_notification,
        )

        data = dict(kind="task", action="save", title="New assignment", priority=2, assignee=self.dev.pk, **self.dates)
        self.assertEqual(self.client.post(self.path, data).status_code, 302)
        notice = Notification.objects.get(recipient=self.dev)
        self.assertIn(notice, accessible_notifications(self.dev))
        self.assertEqual(len(sanitize_notifications_for_user(self.dev, [notice])), 1)
        self.group.members.remove(self.dev)
        self.assertNotIn(notice, accessible_notifications(self.dev))
        self.assertIsNone(serialize_notification(notice, user=self.dev))
        self.assertEqual(sanitize_notifications_for_user(self.dev, [notice]), [])

    def test_milestone_due_filters_and_active_progress(self):
        late = ProjectMilestone.objects.create(
            group=self.group, title="Past milestone", **(self.dates | {"deadline": self.today - timedelta(days=1)})
        )
        upcoming = ProjectMilestone.objects.create(group=self.group, title="Later milestone", **self.dates)
        for state in ("done", "cancelled", "todo"):
            self.task(state, milestone=late, status=state)
        page = self.client.get(self.path, {"view": "milestones", "due": "late"})
        self.assertContains(page, "已完成 1 / 2 项任务")
        self.assertNotContains(page, upcoming.title)
        self.assertContains(self.client.get(self.path, {"view": "milestones", "due": "open"}), upcoming.title)
        self.assertEqual(self.client.get(self.path, {"view": "milestones", "due": "invalid"}).status_code, 404)
        params = {"new": "task", "milestone": late.pk}
        self.assertEqual(self.client.get(self.path, params).context["form"].initial["milestone"], late)
        self.assertContains(self.client.get(f"/projects/{self.group.pk}/report/"), "?view=milestones&amp;due=late")

    def test_valid_due_filters_and_raw_parameters(self):
        earlier = self.task("first", deadline=self.today - timedelta(days=1))
        next_task = self.task("waiting", priority=3)
        next_task.dependencies.add(earlier)
        self.task("expired", status="done")
        for due in ["blocked", "soon", "open"]:
            page = self.client.get(self.path, {"due": due})
            self.assertContains(page, next_task.title)
            self.assertNotContains(page, "expired")
            self.assertEqual(page.context["page"].paginator.count, 2 if due == "open" else 1)
        for params in [{"priority": 4}, {"due": "invalid"}, {"view": "targets", "category": "unknown"}]:
            self.assertEqual(self.client.get(self.path, params).status_code, 404)

    def test_month_boundary_and_pagination_between_milestones_and_tasks(self):
        for n in range(32):
            ProjectMilestone.objects.create(group=self.group, title=f"M{n}", **self.dates)
        self.task("task-on-second-page")
        self.task("cancelled", status="cancelled")
        params = {"view": "timeline"}
        first = self.client.get(self.path, params)
        second = self.client.get(self.path, params | {"page": 2})
        self.assertEqual(first.context["page"].paginator.count, 33)
        self.assertEqual(len(first.context["timeline"]), 30)
        self.assertEqual([r["item"].title for r in second.context["timeline"]], ["M30", "M31", "task-on-second-page"])
        self.assertIsNone(self.client.get(self.path, params | {"month": "1900-01"}).context["previous"])
        self.assertIsNone(self.client.get(self.path, params | {"month": "9998-12"}).context["following"])

    def test_target_snapshot_scope_and_shared_material_visibility(self):
        self.hidden.sensitivity = "secret"
        self.hidden.save()
        shared = Material.objects.create(
            title="Restricted output", record_type="patent", document_date=self.today, uploaded_by=self.lead
        )
        shared.groups.add(self.group, self.hidden)
        year = self.today.year
        params = dict(view="targets", category="patent", year=year)
        displayed = self.client.get(self.path, params)
        self.assertContains(displayed, shared.title)
        data = dict(kind="targets", year=year, action="save", snapshot=displayed.context["target_snapshot"], patent="2")
        self.assertEqual(self.client.post(self.path, data | {"year": year + 1}).status_code, 409)
        self.group.managers.add(self.guest)
        self.client.force_login(self.guest)
        self.assertEqual(self.client.post(self.path, data).status_code, 409)
        self.assertFalse(ProjectTarget.objects.exists())
        self.dev.is_staff = True
        self.dev.save()
        UserAccountState.objects.update_or_create(
            user=self.dev, defaults={"security_role": "auditor", "must_change_password": False}
        )
        self.client.force_login(self.dev)
        visible = self.client.get(self.path, params)
        self.assertNotContains(visible, shared.title)
        self.assertEqual(visible.context["targets"][1]["actual"], 0)
