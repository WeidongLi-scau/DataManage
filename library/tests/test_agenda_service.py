from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.http import Http404
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    Folder,
    Material,
    MaterialVersion,
    MeetingTask,
    ProjectTask,
    ReadingMeeting,
    UserAccountState,
)
from library.services.agenda import agenda, enrich_rows

User = get_user_model()


class AgendaTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.user = User.objects.create_user("contributor")
        cls.other = User.objects.create_user("another")
        cls.a = ArchiveGroup.objects.create(name="A", is_public=True)
        cls.b = ArchiveGroup.objects.create(name="B")
        cls.secret = ArchiveGroup.objects.create(name="Invisible", sensitivity="secret")
        cls.a.members.add(cls.user)
        cls.b.managers.add(cls.user)

    def task(self, days=0, **overrides):
        return ProjectTask.objects.create(
            **(
                dict(
                    title="Precision testing",
                    group=self.a,
                    assignee=self.user,
                    start_date=self.today - timedelta(days=30),
                    deadline=self.today + timedelta(days=days),
                )
                | overrides
            )
        )

    def review(self, *groups, days=0, **overrides):
        item = Material.objects.create(
            **(
                dict(
                    title="Test data",
                    uploaded_by=self.other,
                    assigned_reviewer=self.user,
                    lifecycle_status="in_review",
                    due_date=None if days is None else self.today + timedelta(days=days),
                )
                | overrides
            )
        )
        item.groups.add(*(groups or [self.a]))
        return item

    def meeting(self, group=None, **overrides):
        group = group or self.a
        item = self.review(group, assigned_reviewer=None)
        version = MaterialVersion.objects.create(material=item, created_by=self.other, version_number=1)
        meeting = ReadingMeeting.objects.create(
            group=group,
            version=version,
            title="Testing",
            date=self.today,
            presenter=self.user,
            organizer=self.other,
            closed_at=timezone.now(),
        )
        return MeetingTask.objects.create(
            **(
                dict(meeting=meeting, assignee=self.user, description="Summarize results", deadline=self.today)
                | overrides
            )
        )

    def get(self, **params):
        return agenda(self.user, params, self.today)

    def test_project_scope_deduplicates_materials_and_only_labels_visible_groups(self):
        shared = self.review(self.a, self.b, self.secret)
        self.review(self.secret)
        self.review(self.b)
        action = self.meeting()
        task = self.task()
        result = self.get(project=str(self.a.pk))
        self.assertEqual(result["project"], self.a)
        self.assertEqual(set(result["projects"]), {self.a, self.b})
        rows = list(result["rows"])
        enrich_rows(self.user, rows)
        self.assertEqual(
            [(row["source"], row["item_id"]) for row in rows],
            [("meeting", action.pk), ("review", shared.pk), ("task", task.pk)],
        )
        self.assertEqual([r["project_names"] for r in rows], [["A"], ["A", "B"], ["A"]])
        self.assertEqual([r["project_id"] for r in rows], [self.a.pk, None, self.a.pk])
        self.assertEqual([r["parent_id"] for r in rows], [action.meeting_id, None, None])
        self.assertEqual([r["title"] for r in rows], [action.description, shared.title, task.title])
        self.assertEqual(self.get()["totals"]["all"], 4)

    def test_filter_facets_are_independent_and_never_drop_undated_reviews(self):
        self.task(-1)
        self.task(1)
        self.task(7)
        self.task(8)
        self.meeting()
        self.review(days=None)
        self.review(days=2)
        result = self.get()
        self.assertEqual(result["totals"], dict(all=7, late=1, today=1, soon=3, later=1, none=1))
        self.assertEqual(result["counts"], dict(task=4, meeting=1, review=2))
        self.assertEqual(
            [r["agenda_date"] for r in result["rows"]],
            [self.today + timedelta(days=i) for i in [-1, 0, 1, 2, 7, 8]] + [None],
        )
        focused = self.get(source="task", due="soon")
        self.assertEqual(focused["totals"], dict(all=4, late=1, today=0, soon=2, later=1, none=0))
        self.assertEqual(focused["counts"], dict(task=2, meeting=0, review=1))
        self.assertEqual([r["source"] for r in focused["rows"]], ["task", "task"])
        for key in ("late", "today", "soon", "later", "none"):
            scoped = self.get(due=key)
            self.assertEqual(scoped["rows"].count(), result["totals"][key])
            self.assertEqual(sum(scoped["counts"].values()), result["totals"][key])
        self.assertEqual(list(self.get(due="none", source="meeting")["rows"]), [])

    def test_search_blocking_and_in_progress_flags(self):
        previous = self.task(status="doing", title="First")
        blocked = self.task()
        blocked.dependencies.add(previous)
        self.meeting()
        self.review()
        rows = {r["title"]: r for r in self.get()["rows"]}
        self.assertTrue(rows["First"]["doing"])
        self.assertFalse(rows["First"]["blocked"])
        self.assertTrue(rows[blocked.title]["blocked"])
        self.assertFalse(rows[blocked.title]["doing"])
        self.assertEqual(self.get(q=" test\x00 ")["counts"], dict(task=1, meeting=1, review=1))
        self.assertEqual(self.get(q="results")["totals"]["all"], 1)
        self.assertEqual(len(self.get(q="x" * 300)["query"]), 120)
        previous.status = "done"
        previous.save()
        self.assertFalse(self.get(source="task")["rows"][0]["blocked"])

    def test_visibility_and_state_rechecked_across_sources(self):
        self.task(status="done")
        self.task(status="cancelled")
        self.task(assignee=self.other)
        self.meeting(assignee=self.other)
        self.meeting(cancelled=True)
        self.meeting(closed_at=timezone.now())
        self.review(assigned_reviewer=None)
        self.review(assigned_reviewer=self.other)
        self.review(lifecycle_status="approved")
        self.review(deleted_at=timezone.now())
        self.review(folder=Folder.objects.create(name="Deleted", group=self.a, deleted_at=timezone.now()))
        self.assertEqual(self.get()["totals"]["all"], 0)
        self.task()
        self.meeting()
        self.review()
        self.task(group=self.b)
        self.b.is_active = False
        self.b.save()
        self.assertEqual(self.get()["totals"]["all"], 3)
        self.a.members.remove(self.user)
        self.assertEqual(self.get()["counts"], dict(task=0, meeting=0, review=1))
        self.a.is_public = False
        self.a.save()
        self.assertFalse(list(self.get()["rows"]))

    def test_restricted_staff_cannot_see_shared_secret_reviews_or_secret_tasks(self):
        self.user.is_staff = True
        self.user.save()
        UserAccountState.objects.update_or_create(user=self.user, defaults={"security_role": "auditor"})
        self.secret.members.add(self.user)
        self.task(group=self.secret)
        self.meeting(group=self.secret)
        self.review(self.a, self.secret)
        self.review(self.a)
        self.assertEqual(self.get()["counts"], dict(task=0, meeting=0, review=1))
        with self.assertRaises(Http404):
            self.get(project=self.secret.pk)

    def test_invalid_filters_do_not_silently_expand_scope(self):
        for params in (
            dict(source="all"),
            dict(due="bad"),
            dict(project="oops"),
            dict(project=self.secret.pk),
            dict(project=0),
            dict(project="9" * 20),
        ):
            with self.subTest(**params), self.assertRaises(Http404):
                self.get(**params)
        self.assertEqual(self.get(project="", due="", source="")["totals"]["all"], 0)

    def test_pagination_ties_and_project_enrichment_use_fixed_query_count(self):
        def load():
            with CaptureQueriesContext(connection) as captured:
                listing = self.get()
                rows = list(listing["rows"][:20])
                enrich_rows(self.user, rows)
            self.assertFalse(any("extracted_text" in q["sql"] for q in captured))
            return len(captured), rows

        self.task()
        self.meeting()
        self.review(self.a, self.b)
        self.get()
        before, _ = load()
        for _ in range(24):
            self.task()
            self.review(self.a, self.b)
        after, first = load()
        self.assertEqual(before, after)
        self.assertLessEqual(after, 8)
        remaining = list(self.get()["rows"][20:])
        keys = [(r["source"], r["item_id"]) for r in first + remaining]
        self.assertEqual(keys, sorted(set(keys)))
        self.assertEqual(len(keys), 51)
