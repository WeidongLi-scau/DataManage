from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.http import Http404
from django.test import RequestFactory, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    AuditLog,
    GroupMembership,
    Notification,
    ProjectMilestone,
    ProjectTask,
    UserAccountState,
)
from library.services import plan_actions as actions

User = get_user_model()


def request(user, **data):
    req = RequestFactory().post("/", data)
    req.user = user
    return req


class PlanActionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lead = User.objects.create_user("lead")
        cls.person = User.objects.create_user("person")
        cls.outsider = User.objects.create_user("outsider")
        cls.group = ArchiveGroup.objects.create(name="实验项目", is_public=True)
        cls.group.managers.add(cls.lead)
        cls.group.members.add(cls.person)
        cls.other = ArchiveGroup.objects.create(name="另一项目")
        cls.today = timezone.localdate()

    def save(self, obj=None, *, kind="task", user=None, **values):
        data = dict(
            action="save", kind=kind, title="项目计划", start_date=self.today, deadline=self.today + timedelta(days=7)
        )
        if kind == "task":
            data.update(assignee=self.person.pk, priority=2)
        if obj:
            data.update(snapshot=obj.updated_at.isoformat(), item=obj.pk)
        try:
            return actions.apply_action(request(user or self.lead, **(data | values)), self.group), None
        except actions.PlanInvalid as exc:
            return None, exc.form

    def create(self, **values):
        obj, form = self.save(**values)
        self.assertIsNotNone(obj, form.errors if form else None)
        return obj

    def change(self, obj, status, user=None):
        kind = "task" if isinstance(obj, ProjectTask) else "milestone"
        req = request(
            user or self.lead,
            kind=kind,
            item=obj.pk,
            snapshot=obj.updated_at.isoformat(),
            action={"todo": "reopen", "doing": "start", "done": "finish", "cancelled": "cancel"}[status],
        )
        actions.apply_action(req, self.group)
        obj.refresh_from_db()

    def test_task_creation_and_assignment_are_audited_and_inbox_only(self):
        with patch("library.services.notifications.enqueue_notification_dispatch") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                task = self.create(title="未公开的任务")
        notification = Notification.objects.get()
        self.assertEqual(notification.recipient, self.person)
        self.assertEqual(notification.kind, Notification.Kind.RESEARCH)
        self.assertNotIn(task.title, notification.title + notification.body)
        enqueue.assert_not_called()
        self.assertEqual(AuditLog.objects.filter(action="project.task.create").count(), 1)
        task = self.save(task, title="编辑任务", assignee=self.lead.pk)[0]
        self.assertEqual(task.assignee, self.lead)
        self.assertEqual(task.title, "编辑任务")
        self.assertFalse(Notification.objects.filter(recipient=self.lead).exists())

    def test_failure_in_audit_rolls_back_task_dependencies_and_notice(self):
        first = self.create()
        with patch("library.views._helpers.audit", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.create(dependencies=[first.pk])
        self.assertEqual(ProjectTask.objects.count(), 1)
        self.assertFalse(ProjectTask.dependencies.through.objects.exists())
        self.assertEqual(Notification.objects.count(), 1)

    def test_edit_round_trip_keeps_selected_dependencies_on_invalid_post(self):
        earlier = self.create(title="早期数据")
        later = self.create(dependencies=[earlier.pk])
        self.client.force_login(self.lead)
        url = f"/projects/{self.group.pk}/plan/?edit=task&item={later.pk}"
        page = self.client.get(url)
        self.assertContains(page, f'name="snapshot" value="{later.updated_at.isoformat()}"')
        self.assertContains(page, 'type="checkbox" name="dependencies"')
        self.assertContains(page, "早期数据")
        data = dict(
            kind="task",
            action="save",
            item=later.pk,
            snapshot=later.updated_at.isoformat(),
            title="复验结果",
            assignee=self.person.pk,
            start_date=self.today,
            deadline=self.today,
            priority=1,
            dependencies=[earlier.pk],
        )
        invalid = self.client.post(url, data | {"deadline": "9999-01-01"})
        self.assertContains(invalid, "9998", status_code=400)
        self.assertContains(invalid, 'value="复验结果"', status_code=400)
        self.assertContains(invalid, "checked", status_code=400)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        later.refresh_from_db()
        self.assertEqual(later.title, "复验结果")
        self.assertEqual(list(later.dependencies.all()), [earlier])

    def test_scoped_inputs(self):
        for value in ("9" * 80, "1.0", "-1", "bad"):
            for field in ("milestone", "assignee", "dependencies"):
                self.assertIn(field, self.save(**{field: [value]})[1].errors)
        for data, field in [
            (dict(title="  "), "title"),
            (dict(start_date="2026-02-29"), "start_date"),
            (dict(start_date="1899-12-31"), "start_date"),
            (dict(deadline=self.today - timedelta(days=1)), "deadline"),
            (dict(priority=17), "priority"),
            (dict(assignee=self.outsider.pk), "assignee"),
        ]:
            self.assertIn(field, self.save(**data)[1].errors)
        self.assertFalse(ProjectTask.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_cannot_edit_or_reference_other_group_items(self):
        values = dict(group=self.other, start_date=self.today, deadline=self.today, title="不可见")
        milestone = ProjectMilestone.objects.create(**values)
        task = ProjectTask.objects.create(assignee=self.outsider, **values)
        self.assertIn("milestone", self.save(milestone=milestone.pk)[1].errors)
        self.assertIn("dependencies", self.save(dependencies=[task.pk])[1].errors)
        with self.assertRaises(Http404):
            self.save(task)
        with self.assertRaises(Http404):
            self.change(milestone, "done")

    def test_access_is_rechecked_at_write_time(self):
        task = self.create()
        with self.assertRaises(Http404):
            self.save(user=self.outsider)
        with self.assertRaises(Http404):
            self.save(user=self.person)
        with self.assertRaises(Http404):
            self.change(task, "cancelled", self.person)
        self.change(task, "doing", self.person)
        GroupMembership.objects.update_or_create(
            group=self.group, user=self.person, defaults={"role": GroupMembership.Role.VIEWER}
        )
        with self.assertRaises(Http404):
            self.change(task, "done", self.person)
        self.assertIn("assignee", self.save()[1].errors)
        self.group.is_active = False
        self.group.save()
        with self.assertRaises(Http404):
            self.change(task, "done")

    def test_assignee_cannot_be_inactive_or_restricted(self):
        task = self.create()
        User.objects.filter(pk=self.person.pk).update(is_active=False)
        self.assertIn("assignee", self.save()[1].errors)
        with self.assertRaisesMessage(actions.PlanInvalid, "请先改派"):
            self.change(task, "done")
        self.change(task, "cancelled")
        self.assertEqual(Notification.objects.count(), 1)
        User.objects.filter(pk=self.person.pk).update(is_active=True, is_staff=True)
        UserAccountState.objects.update_or_create(
            user=self.person, defaults={"security_role": UserAccountState.SecurityRole.AUDITOR}
        )
        self.assertIn("assignee", self.save()[1].errors)

    def test_action_scope_missing_version_and_invalid_transitions(self):
        task = self.create(assignee=self.lead.pk)
        data = dict(kind="task", item=task.pk, action="finish")
        for change in [{"kind": "other"}, {"action": "invalid"}, {"item": "9" * 100}, {"item": ""}]:
            with self.assertRaises(Http404):
                actions.apply_action(request(self.lead, **(data | change)), self.group)
        with self.assertRaises(Http404):
            self.change(task, "done", self.person)
        with self.assertRaises(actions.PlanConflict):
            actions.apply_action(request(self.lead, **data), self.group)
        with self.assertRaises(actions.PlanInvalid):
            self.change(task, "todo")
        self.change(task, "done")
        with self.assertRaises(actions.PlanInvalid):
            self.change(task, "doing")

    def test_stale_snapshot_cannot_overwrite_edits(self):
        for kind in ("task", "milestone"):
            item = self.create(kind=kind)
            self.save(item, kind=kind, title="新版本")
            with self.assertRaises(actions.PlanConflict):
                self.save(item, kind=kind, title="旧版本")
            with self.assertRaises(actions.PlanConflict):
                self.change(item, "done")
            item.refresh_from_db()
            self.assertEqual((item.title, item.status), ("新版本", "todo"))

    def test_dependency_graph_rejects_cycles(self):
        first = self.create()
        second = self.create(dependencies=[first.pk])
        third = self.create(dependencies=[second.pk])
        self.assertIn("dependencies", self.save(first, dependencies=[first.pk])[1].errors)
        self.assertIn("循环", str(self.save(first, dependencies=[third.pk])[1].errors))
        self.assertFalse(first.dependencies.exists())
        self.assertEqual(AuditLog.objects.filter(action="project.task.create").count(), 3)

    def test_reopening_and_editing_an_active_chain(self):
        a, b = self.create(), self.create()
        c = self.create(dependencies=[a.pk, b.pk])
        self.change(a, "done")
        for state in ("doing", "done"):
            with self.assertRaises(actions.PlanInvalid):
                self.change(c, state, self.person)
        self.change(b, "done")
        self.change(c, "doing", self.person)
        other = self.create()
        self.assertIn("前置", str(self.save(c, dependencies=[other.pk])[1].errors))
        with self.assertRaises(actions.PlanInvalid):
            self.change(b, "todo")
        self.change(c, "done", self.person)
        self.assertIsNotNone(c.completed_at)
        with self.assertRaises(actions.PlanInvalid):
            self.change(b, "todo")
        self.change(c, "todo")
        self.assertIsNone(c.completed_at)
        self.change(b, "todo")
        with self.assertRaises(actions.PlanInvalid):
            self.change(b, "cancelled")
        self.change(c, "cancelled")
        self.change(b, "cancelled")
        with self.assertRaises(actions.PlanInvalid):
            self.change(c, "todo")
        self.assertIn("取消", str(self.save(dependencies=[b.pk])[1].errors))

    def test_milestone_must_not_have_open_tasks_when_closed(self):
        milestone = self.create(kind="milestone")
        child = self.create(milestone=milestone.pk)
        for state in ("done", "cancelled"):
            with self.assertRaises(actions.PlanInvalid):
                self.change(milestone, state)
        self.change(child, "done")
        self.change(milestone, "done")
        self.assertIsNotNone(milestone.completed_at)
        with self.assertRaises(actions.PlanInvalid):
            self.change(child, "todo")
        self.assertIn("里程碑", str(self.save(milestone=milestone.pk)[1].errors))
        self.change(milestone, "todo")
        self.change(child, "todo")
        self.assertIsNone(milestone.completed_at)


class PlanActionConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_opposing_dependencies_cannot_create_a_cycle(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        lead = User.objects.create_user("project_lead")
        group = ArchiveGroup.objects.create(name="项目")
        group.managers.add(lead)
        today = timezone.localdate()
        items = [
            ProjectTask.objects.create(group=group, assignee=lead, title=title, start_date=today, deadline=today)
            for title in ("A", "B")
        ]
        gate = Barrier(2)

        def save(index):
            try:
                item = items[index]
                req = request(
                    User.objects.get(pk=lead.pk),
                    action="save",
                    kind="task",
                    item=item.pk,
                    snapshot=item.updated_at.isoformat(),
                    title=item.title,
                    assignee=lead.pk,
                    priority=2,
                    start_date=today,
                    deadline=today,
                    dependencies=[items[1 - index].pk],
                )
                gate.wait(timeout=15)
                actions.apply_action(req, group)
                return "saved"
            except actions.PlanInvalid as exc:
                return "cycle" if "循环" in str(exc.form.errors) else str(exc.form.errors)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(save, i) for i in range(2)]
            self.assertCountEqual([f.result(timeout=30) for f in futures], ["saved", "cycle"])
        self.assertEqual(ProjectTask.dependencies.through.objects.count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="project.task.edit").count(), 1)
