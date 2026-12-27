from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    AuditLog,
    DeliveryCheck,
    DeliveryFollowUp,
    GroupMembership,
    Material,
    MaterialVersion,
    Notification,
    ProjectMilestone,
    ProjectTask,
    ResearchHandover,
    UserAccountState,
)
from library.permissions import sync_group_membership_from_m2ms
from library.services.agenda import agenda
from library.services.project_plan import assignable_projects, plan_people, tasks_for_plan
from library.services.research import fingerprint

User = get_user_model()


class TaskResponsibilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lead = User.objects.create_user("lead")
        cls.owner = User.objects.create_user("researcher")
        cls.next_owner = User.objects.create_user("replacement")
        cls.other = User.objects.create_user("outsider")
        cls.group = ArchiveGroup.objects.create(name="水声实验", is_public=True)
        cls.group.managers.add(cls.lead)
        cls.group.members.add(cls.owner, cls.next_owner)
        cls.hidden = ArchiveGroup.objects.create(name="另一项目")
        cls.today = timezone.localdate()
        cls.dates = dict(start_date=cls.today - timedelta(days=3), deadline=cls.today - timedelta(days=1))
        cls.plan = f"/projects/{cls.group.pk}/plan/"
        cls.queue = cls.plan + "?view=responsibilities"
        cls.members = f"/projects/{cls.group.pk}/members/"
        cls.handover = f"/research/handover/?group={cls.group.pk}"

    def setUp(self):
        self.client.force_login(self.lead)
        self.task = self.make("校准仪器")
        self.child = self.make("验证校准结果", assignee=self.lead)
        self.child.dependencies.add(self.task)

    def make(self, title, **options):
        return ProjectTask.objects.create(
            **(dict(title=title, group=self.group, assignee=self.owner, **self.dates) | options)
        )

    def reassign(self, url=None, **overrides):
        data = dict(
            kind="task",
            action="reassign",
            item=self.task.pk,
            snapshot=self.task.updated_at.isoformat(),
            assignee=self.next_owner.pk,
        )
        return self.client.post(url or self.queue, data | overrides)

    def test_handover_links_respect_current_roster_and_manager_scope(self):
        from library.models import MeetingTask, ReadingMeeting

        handover = self.client.get(self.handover)
        dashboard = f"/projects/dashboard/?project={self.group.pk}"
        self.assertContains(handover, f'href="{dashboard}#team"')
        self.assertContains(handover, 'href="/projects/portfolio/#pf-team"')
        self.assertFalse(ResearchHandover.objects.exists())
        item = Material.objects.create(
            title="共享方案", uploaded_by=self.lead, lifecycle_status="in_review", assigned_reviewer=self.owner
        )
        item.groups.add(self.group, self.hidden)
        version = MaterialVersion.objects.create(material=item, version_number=1, created_by=self.lead)
        meeting = ReadingMeeting.objects.create(
            group=self.group,
            version=version,
            date=self.today,
            title="总结",
            organizer=self.lead,
            presenter=self.lead,
            closed_at=timezone.now(),
        )
        action = MeetingTask.objects.create(
            meeting=meeting, assignee=self.owner, description="准备", deadline=self.today
        )
        ticket = dict(group=self.group, owner=self.owner, manager=self.lead, recipient=self.next_owner)
        ResearchHandover.objects.create(**ticket)
        personal = [f"{dashboard}&queue=person_{kind}&member={self.owner.pk}" for kind in ("reviews", "tasks")]
        outside = [f"{dashboard}&queue=outside_{kind}" for kind in ("reviews", "tasks")]

        def check(response, urls, denied):
            self.assertNotContains(response, self.hidden.name)
            for target in denied:
                self.assertNotContains(response, target.replace("&", "&amp;"))
            for target, expected in zip(urls, (item, action), strict=True):
                self.assertContains(response, target.replace("&", "&amp;"))
                details = self.client.get(target)
                self.assertEqual(list(details.context["page"]), [expected])
                self.assertContains(details, f'href="{self.handover}"')

        with CaptureQueriesContext(connection) as small:
            page = self.client.get(self.handover)
        check(page, personal, outside)
        for _ in range(7):
            ResearchHandover.objects.create(**ticket, state="completed")
        with CaptureQueriesContext(connection) as large:
            page = self.client.get(self.handover)
        self.assertEqual(len(small), len(large))
        check(page, personal, outside)

        self.client.force_login(self.next_owner)
        page = self.client.get("/research/handover/")
        for target in personal + outside:
            self.assertNotContains(page, target.replace("&", "&amp;"))
            self.assertEqual(self.client.get(target).status_code, 404)
        self.assertContains(page, "1 条未完成组会任务")
        self.assertNotContains(page, "未完成项目任务")
        own = self.client.get(f"{dashboard}&queue=person_reviews&member={self.next_owner.pk}")
        self.assertNotContains(own, f'href="{self.handover}"')

        self.client.force_login(self.lead)
        self.group.members.remove(self.owner)
        departed = self.client.get(self.handover)
        check(departed, outside, personal)
        self.assertContains(departed, f"@{self.owner.username}")
        check(departed, [f"{target}&member={self.owner.pk}" for target in outside], personal)
        for target in personal:
            self.assertEqual(self.client.get(target).status_code, 404)
        GroupMembership.objects.create(user=self.owner, group=self.group, role="viewer")
        check(self.client.get(self.handover), personal, outside)
        UserAccountState.objects.update_or_create(user=self.owner, defaults={"security_role": "auditor"})
        check(self.client.get(self.handover), outside, personal)
        self.assertFalse(Notification.objects.exists())

    def test_active_member_can_be_checked_without_uploads_or_handover(self):
        sync_group_membership_from_m2ms(self.group)
        url = f"{self.queue}&scope=all&owner={self.owner.pk}"
        self.assertContains(self.client.get(self.members), url.replace("&", "&amp;"))
        self.assertContains(self.client.get(self.handover), (self.queue + "&scope=all").replace("&", "&amp;"))
        page = self.client.get(url)
        self.assertEqual(list(page.context["page"]), [self.task])
        self.assertContains(page, self.child.title)
        self.assertNotContains(page, "另一项目")
        self.assertFalse(ResearchHandover.objects.exists())
        self.assertEqual(self.client.get(self.queue).context["page"].paginator.count, 0)
        result = self.reassign(url + "&page=1")
        self.assertRedirects(result, self.queue + "&scope=all", fetch_redirect_response=False)
        self.assertContains(self.client.get(result.url), "已清除负责人筛选")

    def test_role_changes_leave_tasks_open_and_reassignable(self):
        sync_group_membership_from_m2ms(self.group)
        for action, role, count in (("set_role", "viewer", 1), ("set_role", "editor", 0), ("remove_member", "", 1)):
            with self.subTest(action=action, role=role):
                response = self.client.post(self.members, dict(action=action, role=role, user_id=self.owner.pk))
                self.assertRedirects(response, self.members)
                self.assertEqual(self.client.get(self.queue).context["pending"], count)
        self.assertFalse(self.group.members.filter(pk=self.owner.pk).exists())
        self.assertFalse(GroupMembership.objects.filter(group=self.group, user=self.owner).exists())
        self.assertEqual(ProjectTask.objects.get(pk=self.task.pk).assignee, self.owner)
        self.assertRedirects(self.reassign(), self.queue)
        self.assertTrue(tasks_for_plan(self.group).get(pk=self.child.pk).blocked)

    def test_removed_or_ineligible_owner_and_live_dependencies(self):
        self.group.members.remove(self.owner)
        self.make("已取消", status="cancelled")
        self.make("已完成", status="done")
        self.make("已归档", group=self.hidden)
        self.child.dependencies.add(self.make("不可见的前置", group=self.hidden))
        self.make("私有后续", group=self.hidden).dependencies.add(self.task)
        upstream = self.make("校准前准备", assignee=self.lead)
        self.task.dependencies.add(upstream)
        page = self.client.get(self.queue)
        self.assertEqual(list(page.context["page"]), [self.task])
        self.assertContains(page, upstream.title)
        self.assertContains(page, self.child.title)
        self.assertNotContains(page, "私有后续")
        self.assertNotContains(page, "已归档")
        self.assertContains(self.client.get(self.plan), "待改派 1")
        self.assertContains(self.client.get(self.members), "待改派 1")
        result = self.client.get("/projects/portfolio/")
        self.assertContains(result, self.queue)
        self.assertNotContains(result, self.owner.username)
        self.assertEqual(result.context["totals"]["tasks"], 3)
        self.assertEqual(sum(row["tasks"] for row in result.context["team"]), 2)
        self.assertEqual(agenda(self.owner, {}, self.today)["totals"]["all"], 0)
        self.assertEqual(self.reassign().status_code, 302)
        self.assertEqual(self.client.get(self.queue).context["page"].paginator.count, 0)
        self.assertNotContains(self.client.get("/projects/portfolio/"), "待改派 1")

    def test_manager_sees_reassignment_instead_of_unavailable_progress_actions(self):
        self.group.members.remove(self.owner)
        for url in (self.plan, self.plan + f"?task={self.task.pk}"):
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertContains(page, f"?view=responsibilities&amp;owner={self.owner.pk}")
                self.assertNotContains(page, 'value="start"')
                self.assertNotContains(page, 'value="finish"')
                self.assertContains(page, 'value="cancel"')
        self.client.force_login(self.next_owner)
        self.assertNotContains(self.client.get(self.plan), "待改派")
        self.assertNotContains(self.client.get("/projects/portfolio/"), "待改派")

    def test_viewer_reassignment_preserves_state_dependencies_and_updates_agendas(self):
        GroupMembership.objects.update_or_create(group=self.group, user=self.owner, defaults=dict(role="viewer"))
        self.task.status = "doing"
        self.task.milestone = ProjectMilestone.objects.create(group=self.group, title="调试", **self.dates)
        self.task.save()
        self.assertEqual(agenda(self.owner, {}, self.today)["totals"]["all"], 1)
        owner_client = Client()
        owner_client.force_login(self.owner)
        page = owner_client.get("/workbench/agenda/")
        self.assertContains(page, "待改派")
        self.assertNotContains(page, "view=responsibilities")
        self.assertContains(owner_client.get(page.context["page"][0]["url"]), "请联系项目负责人改派")
        self.assertEqual(agenda(self.next_owner, {}, self.today)["totals"]["all"], 0)
        self.assertContains(self.client.get(self.queue), self.task.title)
        self.assertEqual(self.reassign(status="done", title="篡改", deadline="2050-01-01").status_code, 302)
        self.assertEqual(self.reassign().status_code, 409)
        self.assertEqual(agenda(self.owner, {}, self.today)["totals"]["all"], 0)
        self.assertEqual(agenda(self.next_owner, {}, self.today)["totals"]["all"], 1)
        owner_client.force_login(self.next_owner)
        self.assertNotContains(owner_client.get("/workbench/agenda/"), "待改派")
        item = ProjectTask.objects.get(pk=self.task.pk)
        self.assertEqual(item.assignee, self.next_owner)
        self.assertEqual(item.title, self.task.title)
        self.assertEqual(item.deadline, self.task.deadline)
        self.assertEqual(item.status, "doing")
        self.assertEqual(item.milestone, self.task.milestone)
        self.assertTrue(tasks_for_plan(self.group).get(pk=self.child.pk).blocked)
        notice = Notification.objects.get()
        self.assertEqual(notice.recipient, self.next_owner)
        self.assertEqual(notice.link_url, f"{self.plan}?task={item.pk}")
        self.assertNotIn(self.task.title, notice.title + notice.body)
        audit = AuditLog.objects.get(action="project.task.reassign")
        self.assertEqual(audit.details["previous_assignee"], self.owner.pk)
        self.assertEqual(audit.details["assignee"], self.next_owner.pk)
        self.assertEqual(sum(p["tasks"] for p in self.client.get("/projects/portfolio/").context["team"]), 2)

    def test_personal_reassignment_flags_match_manager_roster(self):
        User.objects.filter(pk=self.owner.pk).update(is_staff=True)
        GroupMembership.objects.create(group=self.group, user=self.owner, role="viewer")
        self.make("离组前的任务", group=self.hidden)
        for role in ("standard", "auditor"):
            with self.subTest(role=role):
                UserAccountState.objects.update_or_create(
                    user=self.owner, defaults={"security_role": role, "must_change_password": False}
                )
                actor = User.objects.get(pk=self.owner.pk)
                eligible = set(assignable_projects(actor))
                expected = {g for g in (self.group, self.hidden) if plan_people(g).filter(pk=actor.pk).exists()}
                self.assertEqual(eligible, expected)
                self.client.force_login(actor)
                page = self.client.get("/workbench/agenda/?source=task")
                self.assertContains(page, "待改派", count=1)
                for row in page.context["page"]:
                    self.assertEqual(row["needs_reassignment"], row["project_id"] not in {g.pk for g in expected})

    def test_manager_only_and_current_group_only(self):
        hidden = self.make("另一项目", group=self.hidden)
        self.assertEqual(self.reassign(item=hidden.pk, snapshot=hidden.updated_at.isoformat()).status_code, 404)
        for user in (self.owner, self.next_owner, self.other):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.queue).status_code, 404)
            self.assertEqual(self.reassign().status_code, 404)
            self.assertEqual(
                self.client.post(
                    self.plan,
                    {
                        "kind": "task",
                        "action": "reassign",
                        "item": self.task.pk,
                        "snapshot": self.task.updated_at.isoformat(),
                        "assignee": self.next_owner.pk,
                    },
                ).status_code,
                404,
            )
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(self.plan), "责任核查")
        self.assertNotContains(self.client.get("/projects/portfolio/"), "待改派")
        UserAccountState.objects.update_or_create(
            user=self.lead, defaults={"security_role": "auditor", "must_change_password": False}
        )
        self.client.force_login(self.lead)
        self.assertEqual(self.client.get(self.queue).status_code, 404)
        self.assertFalse(Notification.objects.exists())

    def test_stale_disabled_restricted_and_closed(self):
        for value in ("", "9" * 70, self.other.pk, self.owner.pk, [self.next_owner.pk, self.lead.pk]):
            self.assertEqual(self.reassign(assignee=value).status_code, 400)
        self.assertEqual(self.reassign(snapshot="").status_code, 409)
        self.assertEqual(self.reassign(kind="milestone").status_code, 404)
        self.assertEqual(self.reassign(item="").status_code, 404)
        User.objects.filter(pk=self.next_owner.pk).update(is_active=False)
        self.assertEqual(self.reassign().status_code, 400)
        User.objects.filter(pk=self.next_owner.pk).update(is_active=True)
        UserAccountState.objects.update_or_create(user=self.next_owner, defaults={"security_role": "auditor"})
        self.assertEqual(self.reassign().status_code, 400)
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        self.assertContains(self.client.get(self.queue), self.task.title)
        self.task.status = "done"
        self.task.save()
        self.assertEqual(self.reassign(assignee=self.lead.pk).status_code, 400)
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(AuditLog.objects.filter(action="project.task.reassign").exists())

    def test_notification_and_owner_rollback_if_audit_fails(self):
        with patch("library.views._helpers.audit", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.reassign()
        self.task.refresh_from_db()
        self.assertEqual(self.task.assignee, self.owner)
        self.assertFalse(Notification.objects.exists())

    def test_reassigned_delivery_task_still_requires_manual_recheck(self):
        material = Material.objects.create(title="标定报告", uploaded_by=self.owner)
        material.groups.add(self.group)
        material.current_version = MaterialVersion.objects.create(
            material=material, created_by=self.owner, version_number=1
        )
        material.save()
        gap = DeliveryCheck.objects.create(
            material=material,
            version=material.current_version,
            kind="source",
            fingerprint=fingerprint(material),
            checked_by=self.lead,
            gap=True,
        )
        DeliveryFollowUp.objects.create(task=self.task, gap=gap, created_by=self.lead)
        self.group.members.remove(self.owner)
        self.assertRedirects(self.reassign(), self.queue)
        self.client.force_login(self.next_owner)
        self.task.refresh_from_db()
        task_url = f"{self.plan}?task={self.task.pk}"
        record_url = f"/research/materials/{material.pk}/"
        self.assertContains(self.client.get(task_url), record_url + "#delivery-source")
        data = dict(kind="task", action="finish", item=self.task.pk, snapshot=self.task.updated_at.isoformat())
        self.assertEqual(self.client.post(task_url, data).status_code, 302)
        self.assertEqual(DeliveryCheck.objects.get(), gap)
        self.assertEqual(Notification.objects.filter(recipient=self.lead, material=material).count(), 1)
        self.client.force_login(self.lead)
        self.assertContains(self.client.get(record_url), "补交待复核")

    def test_active_handover_checks_manager_scoped_project_tasks(self):
        ResearchHandover.objects.create(
            group=self.group, owner=self.owner, recipient=self.next_owner, manager=self.lead, manifest=[]
        )
        self.make("退回", status="cancelled")
        self.make("完成", status="done")
        self.make("其他项目", group=self.hidden)
        self.assertContains(self.client.get(self.handover), "1 条未完成项目任务")
        self.client.force_login(self.next_owner)
        self.assertNotContains(self.client.get("/research/handover/"), "未完成项目任务")

    def test_filters_pagination_and_fixed_queries(self):
        self.group.members.remove(self.owner)
        for key in ("scope=bad", "owner=-1", f"owner={self.other.pk}"):
            self.assertEqual(self.client.get(self.queue + "&" + key).status_code, 404)
        self.client.get(self.queue)
        with CaptureQueriesContext(connection) as small:
            self.client.get(self.queue)
        for index in range(23):
            self.make(f"试验{index}").dependencies.add(self.child)
        with CaptureQueriesContext(connection) as large:
            page = self.client.get(self.queue)
        self.assertEqual(len(small), len(large))
        self.assertLessEqual(len(large), 14)
        self.assertContains(page, "下一页")
        self.assertEqual(page.context["page"].paginator.count, 24)
        self.assertEqual(self.client.get(self.queue + "&q=校准仪器").context["page"].paginator.count, 1)
        self.assertEqual(self.client.get(self.queue + "&scope=all").context["page"].paginator.count, 25)


class TaskReassignmentConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_only_one_manager_can_reassign_the_same_snapshot(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        managers = [User.objects.create_user(f"manager{i}") for i in range(2)]
        recipients = [User.objects.create_user(f"next{i}") for i in range(2)]
        group = ArchiveGroup.objects.create(name="项目")
        group.managers.add(*managers)
        group.members.add(*recipients)
        former = User.objects.create_user("former")
        today = timezone.localdate()
        item = ProjectTask.objects.create(
            group=group, title="校准仪器", assignee=former, start_date=today, deadline=today
        )
        url = f"/projects/{group.pk}/plan/?view=responsibilities"
        data = dict(kind="task", action="reassign", item=item.pk, snapshot=item.updated_at.isoformat())
        gate = Barrier(2)

        def submit(index):
            try:
                client = Client()
                client.force_login(managers[index])
                gate.wait(timeout=15)
                return client.post(url, dict(data, assignee=recipients[index].pk)).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            attempts = [pool.submit(submit, index) for index in range(2)]
            results = [attempt.result(timeout=30) for attempt in attempts]
        self.assertCountEqual(results, [302, 409])
        item.refresh_from_db()
        self.assertEqual(item.assignee, recipients[results.index(302)])
        self.assertEqual(Notification.objects.get().recipient_id, item.assignee_id)
        audit = AuditLog.objects.get(action="project.task.reassign")
        self.assertEqual(audit.details["assignee"], item.assignee_id)
        self.assertEqual(audit.details["previous_assignee"], former.pk)
