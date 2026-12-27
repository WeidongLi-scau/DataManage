"""Member administration must reflect the same visible work as the original queues."""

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
    MaterialVersion,
    MeetingTask,
    Notification,
    ProjectTask,
    ReadingMeeting,
    UserAccountState,
)
from library.permissions import sync_group_membership_from_m2ms

User = get_user_model()


class MemberResponsibilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lead = User.objects.create_user("manager")
        cls.student = User.objects.create_user("student")
        cls.group = ArchiveGroup.objects.create(name="仪器组")
        cls.group.managers.add(cls.lead)
        cls.group.members.add(cls.student)
        sync_group_membership_from_m2ms(cls.group)
        cls.other = ArchiveGroup.objects.create(name="另一个项目")
        cls.other.members.add(cls.student)
        cls.today = timezone.localdate()
        cls.members = f"/projects/{cls.group.pk}/members/"
        cls.plan = f"/projects/{cls.group.pk}/plan/?view=responsibilities"
        cls.dashboard = f"/projects/dashboard/?project={cls.group.pk}"
        cls.review = Material.objects.create(
            title="共享记录", uploaded_by=cls.lead, assigned_reviewer=cls.student, lifecycle_status="in_review"
        )
        cls.review.groups.add(cls.group, cls.other)
        version = MaterialVersion.objects.create(material=cls.review, version_number=1, created_by=cls.lead)
        cls.meeting = ReadingMeeting.objects.create(
            group=cls.group,
            version=version,
            title="本周组会",
            organizer=cls.lead,
            presenter=cls.lead,
            date=cls.today,
            closed_at=timezone.now(),
        )
        cls.action = MeetingTask.objects.create(
            meeting=cls.meeting, assignee=cls.student, description="跟进", deadline=cls.today
        )
        cls.task = ProjectTask.objects.create(
            group=cls.group, assignee=cls.student, title="项目记录", start_date=cls.today, deadline=cls.today
        )

    def setUp(self):
        self.client.force_login(self.lead)

    def check_queues(self, response, *, outside=False):
        for kind, expected in (("reviews", self.review), ("tasks", self.action)):
            person_url = f"{self.dashboard}&queue=person_{kind}&member={self.student.pk}"
            all_url = f"{self.dashboard}&queue=outside_{kind}"
            target, excluded = (all_url, person_url) if outside else (person_url, all_url)
            self.assertContains(response, target.replace("&", "&amp;"))
            self.assertNotContains(response, excluded.replace("&", "&amp;"))
            self.assertEqual(list(self.client.get(target).context["page"]), [expected])
            if outside:
                self.assertEqual(self.client.get(person_url).status_code, 404)

    def test_zero_uploads_and_three_live_queues_are_independent_of_handover(self):
        for kwargs in ({"closed_at": timezone.now()}, {"cancelled": True}):
            MeetingTask.objects.create(
                meeting=self.meeting, assignee=self.student, description="跳过", deadline=self.today, **kwargs
            )
        for group, status in ((self.group, "draft"), (self.other, "in_review")):
            item = Material.objects.create(
                title="不在当前范围", uploaded_by=self.lead, assigned_reviewer=self.student, lifecycle_status=status
            )
            item.groups.add(group)
        page = self.client.get(self.members)
        self.check_queues(page)
        self.assertContains(page, f"{self.plan}&amp;scope=all&amp;owner={self.student.pk}")
        self.assertContains(page, "@student")
        self.assertContains(page, "项目任务 1 项、组会任务 1 项、待审资料 1 份")
        self.assertNotContains(page, self.other.name)
        self.assertFalse(Material.objects.filter(uploaded_by=self.student).exists())
        self.assertFalse(AuditLog.objects.exists())
        self.assertFalse(Notification.objects.exists())
        # A change in source visibility also removes its meeting from the queue.
        self.review.groups.remove(self.group)
        empty = self.client.get(self.members)
        self.assertContains(empty, "项目任务 1 项、组会任务 0 项、待审资料 0 份")
        self.assertNotContains(empty, "queue=person_")
        self.assertNotContains(empty, "queue=outside_")

    def test_viewer_keeps_reviews_and_meetings_removal_does_not_reassign(self):
        for action, removed in (("set_role", False), ("remove_member", True)):
            response = self.client.post(self.members, {"action": action, "user_id": self.student.pk, "role": "viewer"})
            self.assertRedirects(response, self.members)
            page = self.client.get(self.members)
            self.assertContains(page, "待改派 1 项")
            self.check_queues(page, outside=removed)
            self.task.refresh_from_db()
            self.action.refresh_from_db()
            self.review.refresh_from_db()
            self.assertEqual(self.task.assignee, self.student)
            self.assertEqual(self.action.assignee, self.student)
            self.assertEqual(self.review.assigned_reviewer, self.student)
        self.assertEqual(AuditLog.objects.filter(action="group.membership.update").count(), 2)
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(self.group.members.filter(pk=self.student.pk).exists())
        self.assertTrue(self.other.members.filter(pk=self.student.pk).exists())
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(self.members).status_code, 404)
        self.assertEqual(self.client.get(f"{self.dashboard}&queue=outside_reviews").status_code, 404)

    def test_inactive_and_restricted_members_have_counts_but_no_personal_links(self):
        self.student.is_active = False
        self.student.save(update_fields=["is_active"])
        for active in (False, True):
            if active:
                UserAccountState.objects.update_or_create(
                    user=self.student, defaults={"security_role": "auditor", "must_change_password": False}
                )
                self.student.is_active = True
                self.student.save(update_fields=["is_active"])
            page = self.client.get(self.members)
            self.assertContains(page, "项目任务 1 项、组会任务 1 项、待审资料 1 份")
            self.check_queues(page, outside=True)
            for kind in ("tasks", "reviews"):
                url = f"{self.dashboard}&queue=outside_{kind}&member={self.student.pk}"
                self.assertContains(page, f'href="{url.replace("&", "&amp;")}"')
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(self.members).status_code, 404)

    def test_bulk_counts_avoid_per_member_reads_and_respect_legacy_roster(self):
        self.client.get(self.members)
        with CaptureQueriesContext(connection) as small:
            self.client.get(self.members)
        for i in range(12):
            user = User.objects.create_user(f"peer-{i}")
            GroupMembership.objects.create(group=self.group, user=user, role="contributor")
            MeetingTask.objects.create(meeting=self.meeting, assignee=user, description="复核", deadline=self.today)
        with CaptureQueriesContext(connection) as large:
            page = self.client.get(self.members)
        self.assertEqual(len(small), len(large))
        self.assertFalse(any("extracted_text" in row["sql"] for row in large))
        self.assertContains(page, "queue=person_tasks", count=13)
        GroupMembership.objects.filter(group=self.group, user=self.student).delete()
        self.assertTrue(self.group.members.filter(pk=self.student.pk).exists())
        self.assertNotContains(self.client.get(self.members), "queue=outside_")
