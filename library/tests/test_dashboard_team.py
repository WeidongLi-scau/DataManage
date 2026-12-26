from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Material,
    MaterialVersion,
    MeetingTask,
    ProjectTask,
    ReadingMeeting,
    UserAccountState,
)
from library.permissions import get_security_role
from library.services.dashboard_team import team_summary

User = get_user_model()


class DashboardTeamTests(TestCase):
    today = date(2026, 12, 26)

    @classmethod
    def setUpTestData(cls):
        cls.lead = User.objects.create_user("lead")
        cls.alice = User.objects.create_user("alice")
        cls.bob = User.objects.create_user("bob")
        cls.outside = User.objects.create_user("outside")
        cls.project = ArchiveGroup.objects.create(name="Lab")
        cls.other = ArchiveGroup.objects.create(name="Other")
        cls.project.managers.add(cls.lead)
        cls.project.members.add(cls.alice)
        GroupMembership.objects.create(group=cls.project, user=cls.bob, role=GroupMembership.Role.EDITOR)

    def review(self, person, days=None, **kwargs):
        item = Material.objects.create(
            title="Paper",
            uploaded_by=self.lead,
            assigned_reviewer=person,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            due_date=self.today + timedelta(days=days) if days is not None else None,
            **kwargs,
        )
        item.groups.add(self.project)
        return item

    def meeting(self, item, group=None):
        return ReadingMeeting.objects.create(
            group=group or self.project,
            version=MaterialVersion.objects.create(material=item, version_number=1, created_by=self.lead),
            title="Workshop",
            date=self.today,
            organizer=self.lead,
            presenter=self.alice,
            closed_at=timezone.now(),
        )

    def task(self, meeting, person, days=0, **kwargs):
        return MeetingTask.objects.create(
            meeting=meeting, assignee=person, deadline=self.today + timedelta(days=days), description="Read", **kwargs
        )

    def test_combines_deadlines_and_includes_idle_members(self):
        meeting = self.meeting(self.review(self.bob))
        for days in (-1, 0, 7, 8):
            self.review(self.bob, days)
            self.task(meeting, self.bob, days)
        self.task(meeting, self.alice, closed_at=timezone.now())
        self.task(meeting, self.alice, closed_at=timezone.now(), cancelled=True)
        summary = team_summary(self.lead, self.project, self.today)
        self.assertTrue(summary["can_manage"])
        self.assertEqual(
            summary["rows"],
            [
                dict(person=self.bob, reviews=5, tasks=4, project_tasks=0, total=9, overdue=2, upcoming=4),
                dict(person=self.alice, reviews=0, tasks=0, project_tasks=0, total=0, overdue=0, upcoming=0),
                dict(person=self.lead, reviews=0, tasks=0, project_tasks=0, total=0, overdue=0, upcoming=0),
            ],
        )

    def test_managers_see_counts_only_for_assignments_outside_the_eligible_roster(self):
        inactive = User.objects.create_user("inactive", is_active=False)
        auditor = User.objects.create_user("audit", is_staff=True)
        self.project.members.add(inactive, auditor)
        UserAccountState.objects.create(user=auditor, security_role=UserAccountState.SecurityRole.AUDITOR)
        meeting = self.meeting(self.review(None))
        for person in (inactive, auditor, self.outside):
            self.review(person)
            self.task(meeting, person)
        self.review(self.outside)
        self.task(meeting, self.outside, closed_at=timezone.now())
        summary = team_summary(self.lead, self.project, self.today)
        self.assertEqual([r["person"] for r in summary["rows"]], [self.alice, self.bob, self.lead])
        self.assertEqual((summary["outside_reviews"], summary["outside_tasks"]), (4, 3))

    def test_personal_scope_honors_role_override_and_meeting_membership(self):
        meeting = self.meeting(self.review(self.lead, -1))
        self.task(meeting, self.lead)
        for person in (self.outside, self.bob):
            self.review(person)
            self.task(meeting, person)
        GroupMembership.objects.update_or_create(
            user=self.lead, group=self.project, defaults={"role": GroupMembership.Role.VIEWER}
        )
        summary = team_summary(self.lead, self.project, self.today)
        self.assertFalse(summary["can_manage"])
        self.assertEqual(
            summary["rows"],
            [dict(person=self.lead, reviews=1, tasks=1, project_tasks=0, total=2, overdue=1, upcoming=1)],
        )
        self.assertEqual((summary["outside_reviews"], summary["outside_tasks"]), (0, 0))
        self.project.is_public = True
        self.project.save()
        public = team_summary(self.outside, self.project, self.today)
        self.assertEqual(
            public["rows"],
            [dict(person=self.outside, reviews=1, tasks=0, project_tasks=0, total=1, overdue=0, upcoming=0)],
        )

    def test_hidden_projects_never_disclose_shared_work_or_roster(self):
        self.review(self.outside).groups.add(self.other)
        self.other.members.add(self.outside)
        empty = dict(can_manage=False, internal=False, rows=[], outside_reviews=0, outside_tasks=0, pending=0)
        for actor in (self.outside, AnonymousUser()):
            self.assertEqual(team_summary(actor, self.project, self.today), empty)
        ArchiveGroup.objects.filter(pk=self.project.pk).update(is_active=False)
        self.assertEqual(team_summary(self.lead, self.project, self.today), empty)

    def test_material_and_meeting_visibility_are_checked_independently(self):
        self.other.members.add(self.lead)
        deleted = Folder.objects.create(name="Deleted", group=self.project, deleted_at=timezone.now())
        for item in (self.review(self.bob, deleted_at=timezone.now()), self.review(self.bob, folder=deleted)):
            self.task(self.meeting(item), self.bob)
        moved = self.review(self.bob)
        self.task(self.meeting(moved), self.bob)
        moved.groups.set([self.other])
        shared = self.review(self.bob)
        shared.groups.add(self.other)
        self.task(self.meeting(shared, self.other), self.bob)
        Material.objects.filter(pk=self.review(self.bob).pk).update(lifecycle_status="approved")
        summary = team_summary(self.lead, self.project, self.today)
        self.assertEqual(
            summary["rows"][0],
            dict(person=self.bob, reviews=1, tasks=0, project_tasks=0, total=1, overdue=0, upcoming=0),
        )

    def test_restricted_staff_see_neither_secret_work_nor_other_people(self):
        self.other.sensitivity = ArchiveGroup.Sensitivity.SECRET
        self.other.save()
        shared = self.review(self.lead)
        shared.groups.add(self.other)
        self.task(self.meeting(shared), self.lead)
        self.review(self.bob)
        self.review(self.lead)
        self.lead.is_staff = True
        self.lead.save()
        UserAccountState.objects.create(user=self.lead, security_role=UserAccountState.SecurityRole.OPS_ADMIN)
        actor = User.objects.get(pk=self.lead.pk)
        summary = team_summary(actor, self.project, self.today)
        self.assertFalse(summary["can_manage"])
        self.assertEqual(
            summary["rows"], [dict(person=actor, reviews=1, tasks=0, project_tasks=0, total=1, overdue=0, upcoming=0)]
        )

    def test_query_count_is_independent_of_team_size(self):
        get_security_role(self.lead)
        meeting = self.meeting(self.review(self.alice))
        self.task(meeting, self.bob)
        with CaptureQueriesContext(connection) as initial:
            team_summary(self.lead, self.project, self.today)
        self.assertLessEqual(len(initial), 6)
        self.assertFalse(any("extracted_text" in query["sql"] or "password" in query["sql"] for query in initial))
        for i in range(12):
            member = User.objects.create_user(f"new-{i}")
            self.project.members.add(member)
            self.review(member)
            self.task(meeting, member)
            ProjectTask.objects.create(
                group=self.project, title="任务", assignee=member, start_date=self.today, deadline=self.today
            )
        with self.assertNumQueries(len(initial)):
            summary = team_summary(self.lead, self.project, self.today)
            self.assertEqual(sum(row["total"] for row in summary["rows"]), 38)
