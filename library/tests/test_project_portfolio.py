from datetime import timedelta

from django.contrib.auth import get_user_model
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
    ProjectMilestone,
    ProjectTask,
    ReadingMeeting,
    UserAccountState,
)
from library.permissions import get_security_role
from library.services.project_portfolio import portfolio

User = get_user_model()


class PortfolioTests(TestCase):
    path = "/projects/portfolio/"

    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.lead = User.objects.create_user("pi")
        cls.member = User.objects.create_user("alice")
        cls.external = User.objects.create_user("external")
        cls.a = ArchiveGroup.objects.create(name="Robotics")
        cls.b = ArchiveGroup.objects.create(name="Computer vision")
        cls.other = ArchiveGroup.objects.create(name="Elsewhere")
        for g in (cls.a, cls.b):
            g.managers.add(cls.lead)
            g.members.add(cls.member)
        cls.other.managers.add(cls.external)

    def setUp(self):
        self.client.force_login(self.lead)

    def task(self, group, user, days=0, status="todo"):
        return ProjectTask.objects.create(
            group=group,
            title="Calibrate",
            deadline=self.today + timedelta(days=days),
            start_date=self.today - timedelta(days=12),
            assignee=user,
            status=status,
        )

    def review(self, *groups, reviewer=None, days=-1, **fields):
        item = Material.objects.create(
            title="Calibration",
            lifecycle_status="in_review",
            assigned_reviewer=reviewer,
            uploaded_by=self.lead,
            due_date=self.today + timedelta(days=days) if days is not None else None,
            **fields,
        )
        item.groups.add(*groups)
        return item

    def meeting(self, item, group, user, **fields):
        version = MaterialVersion.objects.create(material=item, created_by=self.lead, version_number=1)
        meeting = ReadingMeeting.objects.create(
            group=group,
            title="Planning",
            date=self.today,
            presenter=user,
            organizer=self.lead,
            closed_at=timezone.now(),
            version=version,
        )
        return MeetingTask.objects.create(
            meeting=meeting, description="Read", assignee=user, deadline=self.today, **fields
        )

    def test_project_rows_are_local_cross_project_reviews_deduplicate(self):
        item = self.review(self.a, self.b, self.other, reviewer=self.member)
        self.review(self.a, days=-2)
        self.review(self.a, reviewer=self.member, days=None)
        self.meeting(item, self.b, self.member)
        self.task(self.b, self.member, days=7)
        self.task(self.a, self.member, days=-2, status="doing")
        self.task(self.a, self.member, days=-3, status="done")
        self.task(self.a, self.member, days=-3, status="cancelled")
        self.task(self.b, self.lead, days=8)
        for state in ("done", "todo", "cancelled"):
            ProjectMilestone.objects.create(
                group=self.a,
                title=state,
                status=state,
                start_date=self.today - timedelta(days=3),
                deadline=self.today - timedelta(days=1),
            )
        result = portfolio(self.lead, self.today)
        self.assertEqual(result["totals"], dict(materials=3, reviews=3, meetings=1, tasks=3, milestones=1, overdue=4))
        a, b = result["projects"]
        self.assertEqual(a["group"], self.a)
        self.assertEqual((a["reviews"], a["tasks"], a["milestones"], a["overdue"]), (3, 1, 1, 4))
        self.assertEqual((b["reviews"], b["meetings"], b["tasks"], b["overdue"]), (1, 1, 2, 1))
        person = result["team"][0]
        self.assertEqual(person["person"], self.member)
        self.assertEqual((person["reviews"], person["meetings"], person["tasks"], person["total"]), (2, 1, 2, 5))
        self.assertEqual((person["overdue"], person["upcoming"]), (2, 2))
        self.assertEqual(result["mine"]["total"], 1)
        self.assertEqual(result["mine"]["upcoming"], 0)

    def test_mixed_roles_limit_named_work_and_preserve_own_tasks(self):
        GroupMembership.objects.update_or_create(group=self.b, user=self.lead, defaults={"role": "contributor"})
        self.b.members.add(self.external)
        self.task(self.b, self.member)
        self.task(self.b, self.lead)
        self.task(self.b, self.external)
        self.task(self.a, self.member)
        self.review(self.b, self.a, reviewer=self.member)
        result = portfolio(self.lead, self.today)
        self.assertEqual(result["mine"]["total"], 1)
        self.assertEqual([p["person"] for p in result["team"] if p["total"]], [self.member])
        self.assertEqual(result["team"][0]["total"], 2)
        self.assertEqual(result["team"][0]["links"], [(self.a, {"tasks", "reviews"})])
        self.assertNotContains(self.client.get(self.path), self.external.username)
        self.assertEqual(portfolio(self.member, self.today)["team"], [])
        self.client.force_login(self.member)
        self.assertNotContains(self.client.get(self.path), self.external.username)

    def test_public_outsider_and_removed_members_have_no_internal_visibility(self):
        self.other.is_public = True
        self.other.save()
        self.task(self.other, self.lead)
        self.review(self.other, reviewer=self.lead)
        self.task(self.a, self.external)
        self.review(self.b, reviewer=self.external)
        self.task(self.a, self.member)
        self.a.members.remove(self.member)
        result = portfolio(self.lead, self.today)
        self.assertEqual(result["mine"]["total"], 0)
        self.assertEqual(sum(p["total"] for p in result["team"]), 0)
        response = self.client.get(self.path)
        self.assertNotContains(response, self.other.name)
        self.assertNotContains(response, self.external.username)
        self.client.force_login(User.objects.create_user("visitor"))
        self.assertContains(self.client.get(self.path), "暂无可查看的项目")

    def test_hidden_and_archived_records_do_not_enter_totals(self):
        self.other.sensitivity = "secret"
        self.other.save()
        self.b.is_active = False
        self.b.save()
        self.lead.is_staff = True
        self.lead.save()
        UserAccountState.objects.update_or_create(
            user=self.lead, defaults={"security_role": "auditor", "must_change_password": False}
        )
        self.review(self.a, deleted_at=timezone.now())
        self.review(self.a, folder=Folder.objects.create(group=self.a, name="deleted", deleted_at=timezone.now()))
        self.meeting(self.review(self.a, self.other), self.a, self.member)
        self.meeting(self.review(self.a, reviewer=self.member), self.a, self.member, cancelled=True)
        self.meeting(self.review(self.b), self.b, self.member)
        self.task(self.b, self.member)
        self.task(self.other, self.member)
        page = self.client.get(self.path)
        self.assertEqual(len(page.context["projects"]), 1)
        self.assertEqual(page.context["totals"]["materials"], 1)
        self.assertEqual(page.context["totals"]["meetings"], 0)
        self.assertEqual(page.context["totals"]["tasks"], 0)
        self.assertNotContains(page, self.member.username)

    def test_visible_filters_navigation_and_method(self):
        self.task(self.a, self.member)
        self.task(self.b, self.member)
        page = self.client.get(self.path, {"q": "ROBOT"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("no-store", page["Cache-Control"])
        self.assertContains(page, f"/projects/dashboard/?project={self.a.pk}")
        self.assertContains(page, f"/projects/{self.a.pk}/plan/?due=open")
        self.assertContains(page, f"/projects/{self.a.pk}/plan/?member={self.member.pk}&amp;due=open")
        self.assertNotContains(page, self.b.name)
        self.assertEqual(page.context["totals"]["tasks"], 1)
        self.assertEqual(self.client.post(self.path).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.get(self.path).status_code, 302)

    def test_mixed_viewer_assignment_is_not_a_link_to_an_unavailable_member_filter(self):
        GroupMembership.objects.update_or_create(group=self.a, user=self.member, defaults={"role": "viewer"})
        self.task(self.a, self.member)
        self.task(self.b, self.member)
        self.review(self.a, self.b, reviewer=self.member)
        page = self.client.get(self.path)
        self.assertNotContains(page, f"/projects/{self.a.pk}/plan/?member={self.member.pk}")
        self.assertContains(page, f"/projects/{self.b.pk}/plan/?member={self.member.pk}")
        self.assertContains(page, f"project={self.a.pk}&amp;queue=person_reviews&amp;member={self.member.pk}")
        self.assertContains(page, f"project={self.b.pk}&amp;queue=person_reviews&amp;member={self.member.pk}")
        self.assertEqual(page.context["team"][0]["reviews"], 1)

    def test_member_drilldowns_open_only_current_assignments(self):
        task = self.task(self.a, self.member)
        self.task(self.a, self.member, status="done")
        self.task(self.a, self.lead)
        review = self.review(self.a, reviewer=self.member)
        meeting = self.meeting(review, self.a, self.member)
        self.meeting(self.review(self.a, reviewer=self.lead), self.a, self.member, closed_at=timezone.now())
        response = self.client.get(self.path)
        for url, expected in (
            (f"/projects/{self.a.pk}/plan/?member={self.member.pk}&due=open", task),
            (f"/projects/dashboard/?project={self.a.pk}&queue=person_reviews&member={self.member.pk}", review),
            (f"/projects/dashboard/?project={self.a.pk}&queue=person_tasks&member={self.member.pk}", meeting),
        ):
            with self.subTest(url=url):
                self.assertContains(response, url.replace("&", "&amp;"))
                details = self.client.get(url)
                self.assertEqual(details.status_code, 200)
                self.assertEqual(list(details.context["page"]), [expected])

    def test_project_and_team_pages_preserve_totals(self):
        for i in range(22):
            person = User.objects.create_user(f"student-{i}")
            group = ArchiveGroup.objects.create(name=f"portfolio-{i}")
            group.managers.add(self.lead)
            group.members.add(person)
            self.task(group, person)
        first = self.client.get(self.path, {"q": "portfolio"})
        second = self.client.get(self.path, {"q": "portfolio", "projects_page": 2, "team_page": 2})
        self.assertContains(first, "projects_page=2#pf-projects")
        self.assertContains(first, "team_page=2#pf-team")
        self.assertEqual(len(first.context["projects_page"]), 20)
        self.assertEqual(len(second.context["projects_page"]), 2)
        self.assertEqual(len(second.context["team_page"]), 3)
        self.assertEqual(second.context["totals"]["tasks"], 22)
        self.assertEqual(second.context["totals"], first.context["totals"])

    def test_query_count_does_not_grow_per_project_or_assignee(self):
        get_security_role(self.lead)
        self.task(self.a, self.member)
        with CaptureQueriesContext(connection) as initial:
            portfolio(self.lead, self.today)
        for i in range(11):
            person = User.objects.create_user(f"student-{i}")
            group = ArchiveGroup.objects.create(name=f"project-{i}")
            group.managers.add(self.lead)
            group.members.add(person)
            self.task(group, person)
            self.meeting(self.review(group, reviewer=person), group, person)
        with CaptureQueriesContext(connection) as final:
            result = portfolio(self.lead, self.today)
        self.assertEqual(len(final), len(initial))
        self.assertLessEqual(len(final), 12)
        self.assertEqual(sum(p["total"] for p in result["team"]), 34)
        self.assertFalse(any("extracted_text" in q["sql"] or "password" in q["sql"] for q in final))
