"""Task-scoped links must not mutate the task or certify a delivery."""

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    AuditLog,
    DeliveryCandidate,
    DeliveryCheck,
    DeliveryFollowUp,
    Folder,
    GroupMembership,
    Material,
    MaterialRelation,
    MaterialVersion,
    Notification,
    ProjectTask,
)
from library.services.agenda_navigation import AgendaOrigin
from library.services.research import fingerprint


class DeliveryLinkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.lead = User.objects.create_user("lead")
        cls.owner = User.objects.create_user("assignee")
        cls.peer = User.objects.create_user("peer")
        cls.project = ArchiveGroup.objects.create(name="声场")
        cls.project.managers.add(cls.lead)
        cls.project.members.add(cls.owner, cls.peer)
        cls.private = ArchiveGroup.objects.create(name="私有项目")
        cls.private.members.add(cls.owner)
        cls.report = cls.material("report.txt")
        cls.report.delivery_required = ["code", "data", "slides"]
        cls.report.save()
        cls.alpha = cls.material("alpha.txt")
        cls.beta = cls.material("beta.txt")
        cls.external = cls.material("personal.txt", private=True)
        cls.task = ProjectTask.objects.create(
            group=cls.project,
            assignee=cls.owner,
            title="补代码",
            start_date=timezone.localdate(),
            deadline=timezone.localdate(),
        )
        cls.gap = DeliveryCheck.objects.create(
            material=cls.report,
            version=cls.report.current_version,
            kind="code",
            gap=True,
            required=True,
            fingerprint=fingerprint(cls.report),
            checked_by=cls.lead,
        )
        DeliveryFollowUp.objects.create(task=cls.task, gap=cls.gap, created_by=cls.lead)
        cls.detail = f"/projects/{cls.project.pk}/plan/?task={cls.task.pk}"
        cls.submit = dict(
            kind="task",
            action="link_attachment",
            item=cls.task.pk,
            snapshot=cls.task.updated_at.isoformat(),
            link_version=cls.beta.current_version_id,
        )

    @classmethod
    def material(cls, name, *, private=False):
        obj = Material.objects.create(title="同名脚本", tags="算法", uploaded_by=cls.lead)
        obj.groups.add(cls.private if private else cls.project)
        obj.current_version = MaterialVersion.objects.create(
            material=obj, version_number=1, created_by=cls.lead, original_name=name, original_file=name
        )
        obj.save()
        return obj

    def setUp(self):
        self.client.force_login(self.owner)

    def test_supplement_link_only_preselects_a_writable_record_folder(self):
        self.report.groups.add(self.private)
        folder = Folder.objects.create(group=self.private, name="只在另一个项目归档")
        self.report.folder = folder
        self.report.save()
        path = f"/research/materials/{self.report.pk}/"
        self.assertContains(self.client.get(path), f'href="/upload/?folder={folder.pk}"')
        folder.is_locked = True
        folder.save()
        self.assertNotContains(self.client.get(path), f'?folder={folder.pk}"')
        self.client.force_login(self.peer)
        self.assertNotContains(self.client.get(path), f'?folder={folder.pk}"')
        GroupMembership.objects.create(group=self.project, user=self.peer, role="viewer")
        self.assertNotContains(self.client.get(path), ">补交资料</a>")

    def test_find_by_title_name_tags_excludes_self_linked_external_and_no_version(self):
        empty = Material.objects.create(title="同名脚本空", uploaded_by=self.owner)
        empty.groups.add(self.project)
        first = self.client.get(self.detail)
        self.assertContains(first, "查找本项目附件")
        self.assertNotContains(first, "beta.txt")
        for term in ["同名", "算法", "txt"]:
            page = self.client.get(self.detail, {"attachment_q": term, "task": self.task.pk})
            self.assertContains(page, "beta.txt")
            self.assertContains(page, "alpha.txt")
            self.assertContains(page, f"#{self.beta.current_version_id}")
            self.assertContains(page, "v1")
            for label in ["personal.txt", "report.txt", empty.title]:
                self.assertNotContains(page, label)
        narrow = self.client.get(self.detail + "&attachment_q=beta")
        self.assertContains(narrow, "beta.txt")
        self.assertNotContains(narrow, "alpha.txt")
        MaterialRelation.link(self.beta, self.report)
        page = self.client.get(self.detail + "&attachment_q=beta")
        self.assertContains(page, "没有匹配的可关联附件")
        self.assertNotContains(page, 'name="link_version"')
        self.assertFalse(AuditLog.objects.exists())

    def test_relation_only_preserves_agenda_and_independent_manual_review(self):
        origin = AgendaOrigin(self.owner.pk, "task", self.task.pk, self.project.pk, {"q": "补代码"}, 1)
        path = self.detail + "&attachment_q=beta&" + origin.params()
        before = ProjectTask.objects.values().get()
        response = self.client.post(path, self.submit)
        self.assertEqual(response.status_code, 302)
        dest = urlsplit(response.url)
        params = parse_qs(dest.query)
        self.assertEqual(params["task"], [str(self.task.pk)])
        self.assertIn("agenda", params)
        self.assertNotIn("attachment_q", params)
        page = self.client.get(response.url)
        self.assertContains(page, "返回我的日程")
        self.assertContains(page, "beta.txt")
        self.assertContains(page, 'name="candidate"')
        self.assertContains(page, '<option value="">不指定候选</option>', html=True)
        self.assertEqual(self.client.post(path, self.submit).status_code, 302)
        edge = MaterialRelation.objects.get()
        self.assertEqual(
            (edge.from_material, edge.to_material, edge.created_by, edge.relation_type),
            (self.report, self.beta, self.owner, "related"),
        )
        log = AuditLog.objects.get()
        self.assertEqual((log.action, log.details["target_id"]), ("material.relation.create", self.beta.pk))
        self.assertEqual(ProjectTask.objects.values().get(), before)
        self.assertEqual(DeliveryCheck.objects.count(), 1)
        self.assertFalse(DeliveryCandidate.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_manager_can_link_and_existing_reverse_relation_keeps_its_type(self):
        self.client.force_login(self.lead)
        edge, _ = MaterialRelation.link(self.beta, self.report, relation_type="extends", created_by=self.peer)
        self.assertEqual(self.client.post(self.detail, self.submit).status_code, 302)
        self.assertEqual(MaterialRelation.objects.get().pk, edge.pk)
        edge.refresh_from_db()
        self.assertEqual((edge.relation_type, edge.created_by), ("extends", self.peer))
        self.assertFalse(AuditLog.objects.exists())
        for kind in ["data", "slides"]:
            self.gap.kind = kind
            self.gap.save()
            self.assertContains(self.client.get(self.detail), "查找本项目附件")
        new = self.submit | {"link_version": self.alpha.current_version_id}
        self.assertEqual(self.client.post(self.detail, new).status_code, 302)
        self.assertEqual(AuditLog.objects.get().actor, self.lead)

    def test_wrong_version_snapshot_and_superseded_gap_never_link(self):
        stale = self.submit | {"snapshot": "stale"}
        self.assertEqual(self.client.post(self.detail, stale).status_code, 409)
        self.beta.current_version = MaterialVersion.objects.create(
            material=self.beta,
            version_number=2,
            created_by=self.lead,
            original_file="new.txt",
            original_name="beta-new.txt",
        )
        self.beta.save()
        response = self.client.post(self.detail + "&attachment_q=beta", self.submit)
        self.assertContains(response, "已换版", status_code=400)
        self.assertContains(response, "beta-new.txt", status_code=400)
        self.assertContains(response, 'value="beta"', status_code=400)
        self.report.delivery_required = ["data"]
        self.report.save()
        fresh = self.submit | {"link_version": self.beta.current_version_id}
        self.assertEqual(self.client.post(self.detail, fresh).status_code, 400)
        self.report.delivery_required = ["code", "data", "slides"]
        self.report.save()
        self.gap.pk = None
        self.gap.save()
        self.assertEqual(self.client.post(self.detail, fresh).status_code, 400)
        self.assertFalse(MaterialRelation.objects.exists())
        self.assertFalse(AuditLog.objects.exists())

    def test_access_and_project_scope_are_rechecked(self):
        for value in [
            self.report.current_version_id,
            self.external.current_version_id,
            0,
            "",
            [self.beta.current_version_id] * 2,
        ]:
            self.assertEqual(self.client.post(self.detail, self.submit | {"link_version": value}).status_code, 404)
        self.assertEqual(self.client.post(self.detail.split("?")[0], self.submit).status_code, 404)
        self.assertEqual(self.client.post(self.detail + "&task=9999", self.submit).status_code, 404)
        self.beta.groups.set([self.private])
        self.assertEqual(self.client.post(self.detail, self.submit).status_code, 404)
        self.beta.groups.set([self.project])
        self.client.force_login(self.peer)
        self.assertNotContains(self.client.get(self.detail + "&attachment_q=beta"), "beta.txt")
        self.assertEqual(self.client.post(self.detail, self.submit).status_code, 404)
        self.client.force_login(self.owner)
        GroupMembership.objects.update_or_create(user=self.owner, group=self.project, defaults={"role": "viewer"})
        self.assertNotContains(self.client.get(self.detail), "查找本项目附件")
        self.assertEqual(self.client.post(self.detail, self.submit).status_code, 404)
        self.assertFalse(MaterialRelation.objects.exists())

    def test_closed_blocked_unrelated_and_special_tasks_cannot_link(self):
        self.task.status = "done"
        self.task.save(update_fields=["status"])
        self.assertNotContains(self.client.get(self.detail), "查找本项目附件")
        self.assertEqual(self.client.post(self.detail, self.submit).status_code, 400)
        self.task.status = "todo"
        self.task.save(update_fields=["status"])
        dep = ProjectTask.objects.create(
            group=self.project,
            assignee=self.owner,
            title="准备",
            start_date=timezone.localdate(),
            deadline=timezone.localdate(),
        )
        self.task.dependencies.add(dep)
        self.assertNotContains(self.client.get(self.detail), "查找本项目附件")
        self.assertEqual(self.client.post(self.detail, self.submit).status_code, 400)
        self.task.dependencies.clear()
        for kind in ("final", "source"):
            self.gap.kind = kind
            self.gap.save()
            self.assertNotContains(self.client.get(self.detail), "查找本项目附件")
            self.assertEqual(self.client.post(self.detail, self.submit).status_code, 404)
        self.gap.delete()
        self.assertEqual(self.client.post(self.detail, self.submit).status_code, 404)
        self.assertFalse(MaterialRelation.objects.exists())

    def test_audit_failure_rolls_back_link(self):
        with patch("library.views._helpers.audit", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.client.post(self.detail, self.submit)
        self.assertFalse(MaterialRelation.objects.exists())
        self.assertFalse(DeliveryCandidate.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_pagination_preserves_search_filter_and_navigation_without_per_row_queries(self):
        origin = AgendaOrigin(self.owner.pk, "task", self.task.pk, self.project.pk, {"q": "补代码"}, 1)
        path = self.detail + "&attachment_q=算法&" + origin.params()
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.client.get(path)
        with CaptureQueriesContext(connection) as first:
            self.client.get(path)
        for i in range(11):
            self.material(f"extra-{i}.txt")
        with CaptureQueriesContext(connection) as many:
            result = self.client.get(path)
        self.assertEqual(len(first), len(many))
        self.assertFalse(any('"extracted_text"' in row["sql"] for row in many))
        self.assertContains(result, "attachment_page=2#link-attachment")
        second = self.client.get(path + "&attachment_page=2")
        self.assertContains(second, "alpha.txt")
        self.assertContains(second, "返回我的日程")
        self.assertContains(second, "attachment_page=1#link-attachment")
        self.assertContains(second, 'value="算法"')

    def test_source_removed_or_attachment_deleted_after_search(self):
        self.assertContains(self.client.get(self.detail + "&attachment_q=beta"), "beta.txt")
        self.report.groups.set([self.private])
        self.assertEqual(self.client.post(self.detail, self.submit).status_code, 404)
        self.assertNotContains(self.client.get(self.detail + "&attachment_q=beta"), "beta.txt")
        self.report.groups.set([self.project])
        self.beta.deleted_at = timezone.now()
        self.beta.save()
        self.assertEqual(self.client.post(self.detail, self.submit).status_code, 404)
        self.assertFalse(MaterialRelation.objects.exists())

    def test_identifies_source_only_on_authorized_task_not_board_or_detached_project(self):
        page = self.client.get(self.detail)
        self.assertContains(page, f"关联到资料 #{self.report.pk}")
        self.assertContains(page, f"版本 #{self.report.current_version_id}")
        self.assertNotContains(self.client.get(self.detail.split("?")[0]), "关联到资料")
        self.report.groups.set([self.private])
        self.assertNotContains(self.client.get(self.detail), "关联到资料")
