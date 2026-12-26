from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from library.models import ArchiveGroup, Folder, Material, UserAccountState
from library.permissions import get_security_role
from library.services.review_workload import Workload, suggest, workload

User = get_user_model()


class ReviewWorkloadTests(TestCase):
    today = date(2026, 12, 26)

    @classmethod
    def setUpTestData(cls):
        cls.lead = User.objects.create_user("lead")
        cls.a = User.objects.create_user("a")
        cls.b = User.objects.create_user("b")
        cls.project = ArchiveGroup.objects.create(name="Project")
        cls.project.managers.add(cls.lead)
        cls.project.members.add(cls.a, cls.b)
        cls.other = ArchiveGroup.objects.create(name="Other")

    def item(self, days=None, **kwargs):
        fields = dict(
            title="Work item",
            uploaded_by=self.lead,
            assigned_reviewer=self.a,
            lifecycle_status="in_review",
            due_date=self.today + timedelta(days=days) if days is not None else None,
        )
        item = Material.objects.create(**(fields | kwargs))
        item.groups.add(self.project)
        return item

    def test_project_summary_counts_visible_reviews_and_calendar_boundaries(self):
        for days in (-1, 0, 7, 8, None):
            self.item(days)
        self.item(2).groups.add(self.other)
        self.item(0).groups.set([self.other])
        self.item(0, assigned_reviewer=None)
        self.item(0, assigned_reviewer=self.lead)
        self.item(0, lifecycle_status="approved")
        self.item(0, deleted_at=timezone.now())
        self.item(0, folder=Folder.objects.create(group=self.project, name="Deleted", deleted_at=timezone.now()))
        self.assertEqual(
            workload(self.lead, self.project, [self.a, self.b, self.a], self.today),
            {self.a.pk: Workload(total=6, overdue=1, upcoming=3, undated=1), self.b.pk: Workload()},
        )

    def test_material_shared_with_inaccessible_project_does_not_disclose_its_load(self):
        self.item().groups.add(self.other)
        self.assertEqual(workload(self.lead, self.other, [self.a], self.today), {self.a.pk: Workload()})
        self.project.is_active = False
        self.project.save()
        self.lead.is_staff = True
        self.assertEqual(workload(self.lead, self.project, [self.a], self.today), {self.a.pk: Workload()})

    def test_role_excludes_hidden_material_in_visible_project(self):
        self.other.sensitivity = ArchiveGroup.Sensitivity.SECRET
        self.other.save()
        self.item().groups.add(self.other)
        self.item()
        UserAccountState.objects.update_or_create(
            user=self.lead, defaults={"security_role": UserAccountState.SecurityRole.AUDITOR}
        )
        actor = User.objects.get(pk=self.lead.pk)
        self.assertEqual(workload(actor, self.project, [self.a], self.today)[self.a.pk], Workload(total=1, undated=1))

    def test_single_query_independent_of_candidate_count(self):
        get_security_role(self.lead)
        self.item()
        with self.assertNumQueries(0):
            self.assertEqual(workload(self.lead, self.project, [], self.today), {})
        for candidates in ([self.a], [self.a, self.b, self.lead]):
            with self.assertNumQueries(1):
                self.assertEqual(workload(self.lead, self.project, candidates, self.today)[self.a.pk].total, 1)

    def test_suggestions_balance_the_batch_without_writes_or_input_mutation(self):
        items = [self.item(assigned_reviewer=None) for _ in range(5)]
        pool = {obj.pk: [self.b, self.a] for obj in items}
        pool[items[-1].pk] = [self.a]
        loads = {self.a.pk: Workload(), self.b.pk: Workload()}
        with self.assertNumQueries(0):
            result = suggest(items, pool, loads)
        self.assertEqual([result[obj.pk] for obj in items], [self.b.pk, self.a.pk, self.b.pk, self.a.pk, self.a.pk])
        self.assertEqual(loads, {self.a.pk: Workload(), self.b.pk: Workload()})
        self.assertTrue(all(item.assigned_reviewer_id is None for item in items))

    def test_suggestion_prefers_fewer_reviews_then_fewer_overdue_then_fewer_upcoming(self):
        m = self.item(assigned_reviewer=None)
        pool = {m.pk: [self.b, self.a]}
        for left, right, preferred in [
            (Workload(3), Workload(2, 1), self.b),
            (Workload(2, 1), Workload(2, 0, 2), self.b),
            (Workload(2, 1, 1), Workload(2, 1), self.b),
            (Workload(2), Workload(2), self.a),
        ]:
            with self.subTest(left=left, right=right):
                loads = {self.a.pk: left, self.b.pk: right}
                self.assertEqual(suggest([m], pool, loads), {m.pk: preferred.pk})

    def test_suggestion_never_assigns_author_or_unavailable_reviewer(self):
        self.b.is_active = False
        one = self.item(uploaded_by=self.a, assigned_reviewer=None)
        two = self.item(uploaded_by=self.b, assigned_reviewer=None)
        pool = {one.pk: [self.a, self.b, self.lead]}
        loads = {self.a.pk: Workload(), self.b.pk: Workload()}
        self.assertEqual(suggest([one, two], pool, loads), {one.pk: None, two.pk: None})
