import csv
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    AuditLog,
    ExperimentRecord,
    Folder,
    GroupMembership,
    Material,
    MaterialVersion,
    MeetingTask,
    PublicationMetadata,
    ReadingMeeting,
    UserAccountState,
)

User = get_user_model()


class ProjectDashboardTests(TestCase):
    path = "/projects/dashboard/"

    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.lead = User.objects.create_user("supervisor")
        cls.member = User.objects.create_user("researcher")
        cls.other = User.objects.create_user("not_on_team")
        cls.project = ArchiveGroup.objects.create(name="Optics")
        cls.project.managers.add(cls.lead)
        cls.project.members.add(cls.member)
        cls.hidden = ArchiveGroup.objects.create(name="Hidden project")

    def setUp(self):
        self.client.force_login(self.lead)

    def item(self, title, group=None, **fields):
        item = Material.objects.create(title=title, uploaded_by=self.member, **fields)
        item.groups.add(group or self.project)
        return item

    def version(self, item, n=1, **fields):
        item.current_version = MaterialVersion.objects.create(
            material=item, version_number=n, created_by=self.lead, **fields
        )
        item.save()
        return item.current_version

    def get(self, **params):
        return self.client.get(self.path, {"project": self.project.pk, **params})

    def test_selection_scope_and_empty_states(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.path).status_code, 302)
        self.client.force_login(self.other)
        self.assertContains(self.client.get(self.path), "暂无可查看的项目")
        self.assertEqual(self.get().status_code, 404)
        self.client.force_login(self.member)
        self.assertEqual(self.client.post(self.path).status_code, 405)
        page = self.client.get(self.path)
        self.assertContains(page, "暂无可见资料")
        self.assertNotContains(page, self.hidden.name)
        self.assertIn("no-store", page["Cache-Control"])
        self.assertNotContains(page, 'max="0"')
        self.assertNotContains(page, "导出快照")
        for arg in [self.hidden.pk, "1e5", "９", "0", "-1", "", "7" * 25]:
            self.assertEqual(self.get(project=arg).status_code, 404)
        for queue in ["unknown", "year_1991", "person_reviews", "outside_tasks"]:
            self.assertEqual(self.get(queue=queue).status_code, 404)
        self.project.is_active = False
        self.project.save()
        self.assertEqual(self.get().status_code, 404)

    def test_default_selection_uses_latest_visible_update(self):
        earlier = ArchiveGroup.objects.create(name="A")
        earlier.members.add(self.lead)
        self.item("Old", earlier)
        self.item("New").groups.add(self.hidden)
        self.item("Hidden", self.hidden)
        page = self.client.get(self.path)
        self.assertEqual(page.context["group"], self.project)
        self.assertContains(page, "优先处理 · Optics")
        self.assertNotContains(page, self.hidden.name)
        self.assertEqual(self.get(project=earlier.pk).context["group"], earlier)
        self.assertEqual(self.client.get(self.path, {"queue": "total"}).status_code, 404)
        self.assertEqual(self.client.get(self.path, {"export": "csv"}).status_code, 404)

    def test_counts_match_every_drilldown_and_publication_years(self):
        for i, day in enumerate([-1, 0, 7, 8, None]):
            m = self.item(
                f"review {i}",
                lifecycle_status="in_review",
                due_date=self.today + timedelta(days=day) if day is not None else None,
                assigned_reviewer=self.member if i else None,
            )
            if not i:
                m.groups.add(self.hidden)
        for age in [0, 4, 5, None]:
            m = self.item(
                f"paper {age}",
                record_type="publication",
                lifecycle_status="final",
                due_date=self.today - timedelta(days=1),
            )
            if age is not None:
                PublicationMetadata.objects.create(material=m, publication_year=self.today.year - age)
        self.item("deleted", deleted_at=timezone.now())
        self.item("vanished", folder=Folder.objects.create(group=self.project, name="Old", deleted_at=timezone.now()))
        self.item("elsewhere", group=self.hidden)
        self.version(m, status="failed")
        page = self.get()
        self.assertEqual(page.status_code, 200)
        counts = page.context["counts"]
        self.assertEqual((counts["total"], counts["stage_in_review"], counts["type_publication"]), (9, 5, 4))
        self.assertEqual((counts["overdue"], counts["upcoming"], counts["no_due"], counts["unassigned"]), (1, 2, 1, 1))
        self.assertEqual((counts["failed"], counts["no_file"], counts["unchecked"]), (1, 8, 9))
        self.assertEqual([counts[f"year_{self.today.year - i}"] for i in range(5)], [1, 0, 0, 0, 1])
        self.assertEqual((counts["undated"], counts["other_years"]), (1, 1))
        self.assertEqual(page.context["dispatch_count"], 0)
        for queue, count in counts.items():
            with self.subTest(queue=queue):
                detail = self.get(queue=queue)
                self.assertEqual(detail.status_code, 200)
                self.assertEqual(detail.context["page"].paginator.count, count)
                self.assertNotContains(detail, self.hidden.name)

    def test_task_rollup_and_member_scope_are_revalidated(self):
        m = self.item("Brief", lifecycle_status="in_review", assigned_reviewer=self.other)
        meet = ReadingMeeting.objects.create(
            group=self.project,
            version=self.version(m),
            title="Workshop",
            date=self.today,
            organizer=self.lead,
            presenter=self.member,
            closed_at=timezone.now(),
        )
        for name, fields in [
            ("Review", {}),
            ("Done", dict(closed_at=timezone.now())),
            ("Cancelled", dict(closed_at=timezone.now(), cancelled=True)),
        ]:
            MeetingTask.objects.create(
                meeting=meet, description=name, assignee=self.member, deadline=self.today - timedelta(days=1), **fields
            )
        counts = self.get().context["counts"]
        self.assertEqual((counts["tasks"], counts["tasks_done"], counts["tasks_overdue"]), (2, 1, 1))
        self.assertEqual(counts["outside_reviews"], 1)
        self.assertContains(self.get(queue="outside_reviews"), "Brief")
        personal = self.get(queue="person_tasks", member=self.member.pk, q="workshop")
        self.assertContains(personal, f"?meeting={meet.pk}")
        self.assertContains(personal, "#task-")
        self.assertEqual(personal.context["page"].paginator.count, 1)
        self.assertEqual(self.get(queue="person_reviews", member=self.other.pk).status_code, 404)
        GroupMembership.objects.update_or_create(user=self.lead, group=self.project, defaults={"role": "viewer"})
        self.assertEqual(self.get(queue="person_tasks", member=self.member.pk).status_code, 404)
        self.assertEqual(self.get(queue="outside_reviews").status_code, 404)
        self.assertNotContains(self.get(), self.member.username)
        self.assertNotContains(self.get(), "审阅调度")
        self.assertEqual(self.get(export="csv").status_code, 404)
        self.client.force_login(self.member)
        self.assertContains(self.get(queue="person_tasks", member=self.member.pk), "Review")
        self.assertNotContains(self.get(queue="total"), self.other.username)
        self.assertNotContains(self.get(), 'aria-label="researcher 的负载"')

    def test_reverification_tracks_only_visible_current_experiments_once(self):
        item = self.item("Study")
        v = self.version(item)
        private = self.version(self.item("Private", group=self.hidden))
        for code in [v, v, private]:
            ExperimentRecord.objects.create(version=v, code=code, dataset=v, output=v, author=self.lead)
        self.assertEqual(self.get().context["counts"]["experiments"], 1)
        detail = self.get(queue="experiments")
        self.assertContains(detail, f"/research/materials/{item.pk}/")
        self.assertContains(detail, "#experiments")
        ExperimentRecord.objects.filter(code=v).update(verified_at=timezone.now())
        self.assertEqual(self.get().context["counts"]["experiments"], 0)
        self.hidden.members.add(self.lead)
        self.assertEqual(self.get().context["counts"]["experiments"], 1)
        self.version(item, 2)
        self.assertEqual(self.get().context["counts"]["experiments"], 0)

    def test_restricted_staff_cannot_include_shared_secret_records(self):
        self.hidden.sensitivity = "secret"
        self.hidden.save()
        self.lead.is_staff = True
        self.lead.save()
        UserAccountState.objects.update_or_create(
            user=self.lead, defaults={"security_role": "auditor", "must_change_password": False}
        )
        self.item("visible")
        self.item("confidential").groups.add(self.hidden)
        self.assertEqual(self.get().context["counts"]["total"], 1)
        self.assertNotContains(self.get(queue="missing"), "confidential")
        self.assertEqual(self.get(export="csv").status_code, 404)

    def test_csv_is_project_scoped_audited_and_formula_safe(self):
        self.project.name = "=unsafe"
        self.project.save()
        self.item("Research title", lifecycle_status="in_review")
        self.item("Invisible", self.hidden)
        response = self.get(export="csv")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/csv"))
        self.assertIn("attachment", response["Content-Disposition"])
        data = response.content.decode("utf-8-sig")
        rows = list(csv.reader(StringIO(data)))
        self.assertTrue(all(len(row) == len(rows[0]) for row in rows))
        self.assertIn("'=unsafe", rows[1])
        self.assertNotIn("Invisible", data)
        self.assertNotIn("Research title", data)
        self.assertEqual(
            AuditLog.objects.get(action="research.dashboard.export", actor=self.lead).object_id, str(self.project.pk)
        )
        self.assertEqual(self.get(export="csv", queue="total").status_code, 404)

    def test_search_pagination_and_no_row_queries(self):
        self.item("Optics - 0")
        self.get()
        with CaptureQueriesContext(connection) as start:
            self.get()
        for i in range(1, 23):
            self.item(f"Optics - {i}")
        self.item("Noise")
        with CaptureQueriesContext(connection) as end:
            self.get()
        self.assertEqual(len(start), len(end))
        self.assertFalse(any("extracted_text" in q["sql"] for q in end))
        page = self.get(queue="total", q="optics", page="2")
        self.assertEqual(page.context["page"].paginator.count, 23)
        self.assertEqual(len(page.context["page"]), 3)
        self.assertNotContains(page, "Noise")
        self.assertContains(page, "q=optics")
        self.assertContains(self.get(queue="total", q="empty", page="bad"), "没有符合条件")
