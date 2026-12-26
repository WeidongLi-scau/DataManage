from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    AuditLog,
    DeliveryCheck,
    GroupMembership,
    Material,
    MaterialRelation,
    MaterialVersion,
    Notification,
    ProjectTask,
    UserAccountState,
)
from library.services.dashboard_delivery import delivery_summary
from library.services.research import fingerprint

User = get_user_model()


class DeliveryFollowUpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user("manager")
        cls.writer = User.objects.create_user("writer")
        cls.other = User.objects.create_user("outsider")
        cls.group = ArchiveGroup.objects.create(name="资料项目")
        cls.group.managers.add(cls.manager)
        cls.group.members.add(cls.writer)
        cls.other_group = ArchiveGroup.objects.create(name="未关联项目")
        cls.other_group.members.add(cls.other)
        cls.item = Material.objects.create(title="研究报告", uploaded_by=cls.writer)
        cls.item.groups.add(cls.group)
        cls.version = MaterialVersion.objects.create(
            material=cls.item, created_by=cls.writer, version_number=1, original_file="test.txt"
        )
        cls.item.current_version = cls.version
        cls.item.save()
        cls.url = f"/research/materials/{cls.item.pk}/"
        cls.plan = f"/projects/{cls.group.pk}/plan/"
        cls.today = timezone.localdate()
        cls.common = {"version": cls.version.pk, "signature": fingerprint(cls.item), "kind": "source"}

    def setUp(self):
        self.client.force_login(self.manager)

    def register(self, **overrides):
        data = dict(self.common, action="gap", note="请补充原始书目", previous=0)
        return self.client.post(self.url, data | overrides)

    def assign(self, **overrides):
        data = dict(
            self.common,
            action="followup",
            group=self.group.pk,
            assignee=self.writer.pk,
            deadline=self.today,
            gap=DeliveryCheck.objects.first().pk if DeliveryCheck.objects.exists() else 0,
        )
        return self.client.post(self.url, data | overrides)

    def queue(self, status):
        response = self.client.get("/research/", {"status": status})
        return list(response.context["page"])

    def transition(self, task, action):
        task.refresh_from_db()
        return self.client.post(
            self.plan, dict(kind="task", action=action, item=task.pk, snapshot=task.updated_at.isoformat())
        )

    def test_explicit_gap_is_not_evidence_and_preserves_filter(self):
        self.assertEqual(self.queue("unchecked"), [self.item])
        self.assertContains(
            self.client.get("/projects/dashboard/", {"project": self.group.pk, "queue": "unchecked"}), "首次核对"
        )
        self.assertEqual(self.queue("gap"), [])
        self.assertNotContains(self.client.get(self.url), "确认创建补交任务")
        self.assign(gap=1)
        self.assertFalse(ProjectTask.objects.exists())
        self.assertEqual(self.register().status_code, 302)
        self.assertEqual(self.queue("unchecked"), [])
        self.assertEqual(self.queue("gap"), [self.item])
        self.assertEqual(self.queue("missing"), [self.item])
        self.assertEqual(self.queue("recheck"), [])
        page = self.client.get(self.url + "?status=gap&page=1")
        self.assertContains(page, "确认创建补交任务")
        self.assertContains(page, "status=gap")
        self.assertEqual(page.context["complete"], 0)
        check = self.client.get(self.url + "?export=manifest").json()["checks"][1]
        self.assertTrue(check["gap"])
        self.assertFalse(check["valid"])
        self.assertEqual(DeliveryCheck.objects.count(), 1)
        self.assertTrue(AuditLog.objects.filter(action="research.gap").exists())
        dashboard = self.client.get("/projects/dashboard/", {"project": self.group.pk, "queue": "gap"})
        self.assertEqual(list(dashboard.context["page"]), [self.item])

    def test_required_code_needs_a_current_related_attachment_even_after_completion(self):
        self.item.delivery_required = ["code"]
        self.item.save()
        self.common.update(kind="code", signature=fingerprint(self.item))
        self.register()
        self.assertEqual(self.queue("gap"), [self.item])
        self.assign()
        task = ProjectTask.objects.get()
        data = dict(self.common, action="check", previous=DeliveryCheck.objects.get().pk)
        evidence = Material.objects.create(title="代码", uploaded_by=self.writer)
        evidence.groups.add(self.group)
        evidence.current_version = MaterialVersion.objects.create(
            material=evidence, created_by=self.writer, version_number=1
        )
        evidence.save()
        MaterialRelation.objects.create(from_material=self.item, to_material=evidence)
        self.client.post(self.url, data | {"evidence": evidence.current_version_id})
        self.assertEqual(DeliveryCheck.objects.count(), 1)
        self.transition(task, "finish")
        self.client.post(self.url, data)
        self.client.post(self.url, data | {"waived": 1, "note": "不能豁免"})
        self.assertEqual(self.queue("recheck"), [self.item])
        self.client.post(self.url, data | {"evidence": evidence.current_version_id})
        self.assertEqual(DeliveryCheck.objects.first().evidence, evidence.current_version)
        self.assertEqual(self.queue("recheck"), [])
        self.assertEqual(self.client.get(self.url).context["complete"], 1)

    def test_recheck_queue_requires_current_internal_membership_in_the_task_project(self):
        self.other_group.managers.add(self.manager)
        self.item.groups.add(self.other_group)
        self.group.is_public = True
        self.group.save()
        self.register()
        self.assign()
        task = ProjectTask.objects.get()
        self.transition(task, "finish")
        self.assertEqual(delivery_summary(self.manager, self.group)["recheck"], 1)
        self.assertEqual(delivery_summary(self.manager, self.other_group)["recheck"], 0)
        self.client.force_login(self.other)
        self.assertEqual(self.queue("gap"), [self.item])
        self.assertEqual(self.queue("recheck"), [])
        self.assertNotContains(self.client.get(self.url), "补交待复核")
        self.client.force_login(self.manager)
        self.assertEqual(self.transition(task, "reopen").status_code, 302)
        self.assertEqual(self.queue("recheck"), [])
        self.assertEqual(self.queue("gap"), [self.item])

    def test_replacement_version_disables_follow_up_until_a_fresh_check(self):
        self.register()
        self.assign()
        task = ProjectTask.objects.get()
        version = MaterialVersion.objects.create(material=self.item, created_by=self.writer, version_number=2)
        self.item.current_version = version
        self.item.save()
        self.assertEqual(self.queue("changed"), [self.item])
        self.assertEqual(self.queue("gap"), [])
        self.assertContains(self.client.get(f"{self.plan}?task={task.pk}"), "原缺项记录已更新")
        self.client.force_login(self.writer)
        self.transition(task, "finish")
        self.assertFalse(Notification.objects.filter(recipient=self.manager).exists())
        self.client.force_login(self.manager)
        self.assertEqual(self.queue("recheck"), [])
        self.assertEqual(self.transition(task, "reopen").status_code, 400)
        self.register(previous=DeliveryCheck.objects.get().pk, version=version.pk, signature=fingerprint(self.item))
        self.assertEqual(self.queue("gap"), [self.item])
        self.assertContains(self.client.get(self.url), "确认创建补交任务")

    def test_booking_finish_and_manual_recheck_are_separate(self):
        self.register()
        self.assertEqual(self.assign().status_code, 302)
        self.assign()
        task = ProjectTask.objects.get()
        self.assertEqual((task.group, task.assignee, task.deadline), (self.group, self.writer, self.today))
        self.assertNotIn(self.item.title, task.title)
        self.assertEqual(Notification.objects.get().recipient, self.writer)
        self.assertEqual(AuditLog.objects.filter(action="project.task.create").count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="research.followup").count(), 1)
        self.client.force_login(self.writer)
        self.assertContains(self.client.get("/workbench/agenda/"), task.title)
        self.assertContains(self.client.get(f"{self.plan}?task={task.pk}"), self.url + "#delivery-source")
        self.assertEqual(self.transition(task, "finish").status_code, 302)
        self.assertNotContains(self.client.get("/workbench/agenda/"), task.title)
        self.assertEqual(Notification.objects.filter(recipient=self.manager, material=self.item).count(), 1)
        self.client.force_login(self.manager)
        self.assertEqual(self.queue("recheck"), [self.item])
        self.assertContains(self.client.get(self.url), "补交待复核")
        self.assertEqual(DeliveryCheck.objects.count(), 1)
        self.client.post(
            self.url, dict(self.common, action="check", note="已核实", previous=DeliveryCheck.objects.get().pk)
        )
        self.assertEqual(self.queue("recheck"), [])
        self.assertEqual(self.queue("gap"), [])
        self.assertEqual(self.client.get(self.url).context["complete"], 1)
        self.assertEqual(self.transition(task, "reopen").status_code, 400)
        self.assertContains(self.client.get(f"{self.plan}?task={task.pk}"), "原缺项记录已更新")

    def test_new_check_or_replacement_invalidates_old_plan(self):
        self.register()
        gap = DeliveryCheck.objects.get()
        self.register()
        self.assertEqual(DeliveryCheck.objects.count(), 1)
        self.client.post(self.url, dict(self.common, action="check", note="核对", previous=gap.pk))
        self.assign(gap=gap.pk)
        self.assertFalse(ProjectTask.objects.exists())
        self.assertEqual(self.queue("gap"), [])
        self.register(previous=DeliveryCheck.objects.first().pk)
        self.item.description = "资料已更新"
        self.item.save()
        self.assign()
        self.assertFalse(ProjectTask.objects.exists())
        self.assertEqual(self.queue("gap"), [])

    def test_invalid_fields_stale_permissions_and_restricted_assignees(self):
        for fields in (dict(note=""), dict(kind="code"), dict(signature=""), dict(previous=1), dict(signature="old")):
            self.register(**fields)
        self.assertFalse(DeliveryCheck.objects.exists())
        self.client.force_login(self.writer)
        self.assertEqual(self.register().status_code, 403)
        self.client.force_login(self.manager)
        self.register()
        for fields in (
            dict(deadline=self.today - timedelta(days=1)),
            dict(deadline="9999-01-01"),
            dict(assignee=self.other.pk),
            dict(group=self.other_group.pk),
            dict(kind="final"),
            dict(signature=""),
        ):
            self.assign(**fields)
        GroupMembership.objects.update_or_create(group=self.group, user=self.writer, defaults={"role": "viewer"})
        self.assign()
        GroupMembership.objects.filter(group=self.group, user=self.writer).update(role="editor")
        UserAccountState.objects.update_or_create(user=self.writer, defaults={"security_role": "auditor"})
        self.assign()
        self.assertNotContains(self.client.get(self.url), "@writer")
        self.item.groups.add(self.other_group)
        self.assertEqual(self.assign(assignee=self.manager.pk).status_code, 403)
        self.assertFalse(ProjectTask.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_hidden_group_or_detached_material_hides_cross_links(self):
        self.register()
        self.assign()
        task = ProjectTask.objects.get()
        self.item.groups.add(self.other_group)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(self.url), task.title)
        self.assertNotContains(self.client.get(self.url), self.plan)
        self.item.groups.remove(self.group)
        self.client.force_login(self.writer)
        self.assertNotContains(self.client.get(f"{self.plan}?task={task.pk}"), self.url)
        self.assertEqual(self.transition(task, "finish").status_code, 302)
        self.assertFalse(Notification.objects.filter(recipient=self.manager).exists())

    def test_cancel_and_return_for_correction_without_duplicate_active_tasks(self):
        self.register()
        self.assign()
        old = ProjectTask.objects.get()
        first = DeliveryCheck.objects.get()
        self.register(previous=first.pk)
        self.assertEqual(DeliveryCheck.objects.count(), 1)
        self.assertEqual(self.transition(old, "cancel").status_code, 302)
        self.register(previous=first.pk)
        self.assign()
        self.assertEqual(ProjectTask.objects.count(), 2)
        self.assertEqual(self.transition(old, "reopen").status_code, 400)

    def test_audit_failure_rolls_back_assignment(self):
        self.register()
        with patch("library.views.research._audit", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.assign()
        self.assertFalse(ProjectTask.objects.exists())
        self.assertFalse(Notification.objects.exists())


class DeliveryFollowUpConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_projects_cannot_create_tasks_for_a_single_shared_gap(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        manager = User.objects.create_user("lead")
        member = User.objects.create_user("member")
        groups = [ArchiveGroup.objects.create(name=name) for name in ("项目甲", "项目乙")]
        item = Material.objects.create(title="共同成果", uploaded_by=member)
        for group in groups:
            group.managers.add(manager)
            group.members.add(member)
            item.groups.add(group)
        item.current_version = MaterialVersion.objects.create(material=item, created_by=member, version_number=1)
        item.save()
        url = f"/research/materials/{item.pk}/"
        common = dict(version=item.current_version_id, kind="source", signature=fingerprint(item))
        self.client.force_login(manager)
        self.client.post(url, dict(common, action="gap", previous=0, note="请核对原文来源"))
        gap = DeliveryCheck.objects.get()
        data = dict(common, action="followup", gap=gap.pk, assignee=member.pk, deadline=timezone.localdate())
        gate = Barrier(2)

        def submit(group):
            try:
                client = Client()
                client.force_login(User.objects.get(pk=manager.pk))
                gate.wait(timeout=15)
                return client.post(url, dict(data, group=group.pk)).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            attempts = [pool.submit(submit, group) for group in groups]
            self.assertEqual([result.result(timeout=30) for result in attempts], [302, 302])
        self.assertEqual(ProjectTask.objects.count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=member).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="research.followup").count(), 1)
