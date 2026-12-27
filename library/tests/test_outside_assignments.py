"""Manager drill-down for work that outlived a project membership."""

from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import ArchiveGroup, GroupMembership, Material, MaterialVersion, MeetingTask, ReadingMeeting

User = get_user_model()


class OutsideAssignmentTests(TestCase):
    path = "/projects/dashboard/"
    queues = ("outside_reviews", "outside_tasks")

    @classmethod
    def setUpTestData(cls):
        cls.lead = User.objects.create_user("manager")
        cls.member = User.objects.create_user("active_member")
        cls.first = User.objects.create_user("lin_first", first_name="林同学")
        cls.second = User.objects.create_user("lin_second", first_name="林同学", is_active=False)
        cls.hidden = User.objects.create_user("hidden_peer")
        cls.group = ArchiveGroup.objects.create(name="传感")
        cls.group.managers.add(cls.lead)
        cls.group.members.add(cls.member)
        cls.other = ArchiveGroup.objects.create(name="另一项目")
        cls.today = timezone.localdate()
        cls.review = cls.add_review(cls.first, "报告甲")
        cls.review.groups.add(cls.other)
        version = MaterialVersion.objects.create(material=cls.review, version_number=1, created_by=cls.lead)
        cls.review.current_version = version
        cls.review.save()
        cls.meeting = ReadingMeeting.objects.create(
            group=cls.group,
            version=version,
            title="周例会",
            date=cls.today,
            organizer=cls.lead,
            presenter=cls.member,
            closed_at=timezone.now(),
        )
        for person, title in ((cls.second, "报告乙"), (cls.member, "在册报告")):
            cls.add_review(person, title)
            cls.add_task(person, title)
        cls.action = cls.add_task(cls.first, "仪器甲")
        cls.add_review(cls.hidden, "其他组", cls.other)
        cls.add_task(cls.hidden, "已取消", cancelled=True, closed_at=timezone.now())

    @classmethod
    def add_review(cls, person, title, group=None):
        item = Material.objects.create(
            title=title, uploaded_by=cls.lead, lifecycle_status="in_review", assigned_reviewer=person
        )
        item.groups.add(group or cls.group)
        return item

    @classmethod
    def add_task(cls, person, title, **kwargs):
        return MeetingTask.objects.create(
            meeting=cls.meeting, assignee=person, deadline=cls.today, description=title, **kwargs
        )

    def setUp(self):
        self.client.force_login(self.lead)

    def queue(self, queue, **params):
        return self.client.get(self.path, dict(project=self.group.pk, queue=queue, **params))

    def test_choices_and_rows_follow_live_visible_work_per_kind(self):
        for kind, expected in zip(self.queues, (self.review, self.action), strict=True):
            with self.subTest(queue=kind):
                full = self.queue(kind)
                for account in ("lin_first", "lin_second"):
                    self.assertContains(full, "@" + account, count=2)  # choice and row
                self.assertNotContains(full, "hidden_peer")
                self.assertNotContains(full, "active_member")
                self.assertEqual(full.context["page"].paginator.count, 2)
                scoped = self.queue(kind, member=self.first.pk)
                self.assertEqual(list(scoped.context["page"]), [expected])
                self.assertNotContains(scoped, "报告乙")
                self.assertContains(scoped, f'value="{self.first.pk}" selected')
                empty = self.queue(kind, member=self.first.pk, q="不存在")
                self.assertContains(empty, "没有符合条件")
                self.assertContains(empty, "@lin_first")
                self.assertContains(empty, f"member={self.first.pk}")
                self.assertNotContains(empty, "已无可见")
        self.assertNotContains(self.queue("tasks"), "@lin_first")
        self.assertNotContains(self.client.get(self.path, {"project": self.group.pk, "export": "csv"}), "lin_first")

    def test_same_title_in_one_meeting_can_be_checked_against_the_task_number(self):
        self.add_task(self.second, self.action.description)
        page = self.queue("outside_tasks", member=self.first.pk)
        number = f"任务 #{self.action.pk}"
        self.assertContains(page, number)
        token = page.context["page"][0].dashboard_token
        meeting = self.client.get("/research/meetings/", {"meeting": self.meeting.pk, "dashboard": token})
        self.assertContains(meeting, number)
        self.assertContains(meeting, f'id="task-{self.action.pk}"')

    def test_invalid_or_stale_filter_never_selects_someone_else(self):
        self.group.members.add(self.first)
        for kind in self.queues:
            for member in (self.first.pk, self.hidden.pk, 999999):
                page = self.queue(kind, member=member)
                self.assertContains(page, "已无可见")
                self.assertNotContains(page, "@lin_first")
                self.assertNotContains(page, "hidden_peer")
                self.assertNotContains(page, "报告乙")
                self.assertEqual(page.context["page"].paginator.count, 0)
            self.assertEqual(self.queue(kind, member="").context["page"].paginator.count, 1)
            for bad in ("１２", "-1", "0", "9" * 25, [self.first.pk, self.second.pk]):
                self.assertEqual(self.queue(kind, member=bad).status_code, 404)
        self.assertEqual(self.queue("total", member=self.first.pk).status_code, 404)
        self.client.force_login(self.member)
        for kind in self.queues:
            self.assertEqual(self.queue(kind, member=self.second.pk).status_code, 404)

    def test_signed_return_stays_on_same_person_after_reassignment_or_clearance(self):
        other = [self.add_review(self.first, f"报告副本 {i}") for i in range(20)]
        params = dict(member=self.first.pk, page=2, q="报告")
        page = self.queue("outside_reviews", **params)
        self.assertContains(page, "上一页")
        self.assertEqual(list(page.context["page"]), [self.review])
        url = f"/materials/{self.review.pk}/"
        token = {"dashboard": page.context["page"][0].dashboard_token}

        def back():
            detail = self.client.get(url, token)
            link = detail.context["dashboard_back"]
            self.assertContains(detail, "返回驾驶舱明细")
            parts = urlsplit(link)
            expected = dict(params, page=1, project=self.group.pk, queue="outside_reviews")
            self.assertEqual(parse_qs(parts.query), {k: [str(v)] for k, v in expected.items()})
            return parts.fragment, self.client.get(link)

        Material.objects.filter(pk=self.review.pk).update(assigned_reviewer=self.member)
        fragment, page = back()
        self.assertEqual(fragment, f"pd-item-{other[0].pk}")
        self.assertContains(page, "报告副本", count=20)
        self.assertNotContains(page, "报告乙")
        Material.objects.filter(assigned_reviewer=self.first).update(assigned_reviewer=self.member)
        fragment, page = back()
        self.assertFalse(fragment)
        self.assertContains(page, "已无可见")
        self.assertNotContains(page, "报告乙")
        GroupMembership.objects.create(group=self.group, user=self.lead, role="viewer")
        self.assertNotContains(self.client.get(url, token), "返回驾驶舱明细")

    def test_last_assignment_moves_while_loading_owner_choices(self):
        for kind, model, field in (
            ("outside_reviews", Material, "assigned_reviewer"),
            ("outside_tasks", MeetingTask, "assignee"),
        ):
            with self.subTest(queue=kind):
                changed = False

                def move_before_choices(execute, sql, params, many, context, model=model, field=field):
                    nonlocal changed
                    if not changed and "person_id" in sql and "GROUP BY" in sql:
                        changed = True
                        model.objects.filter(**{field: self.first}).update(**{field: self.member})
                    return execute(sql, params, many, context)

                with connection.execute_wrapper(move_before_choices):
                    page = self.queue(kind, member=self.first.pk)
                self.assertTrue(changed)
                self.assertContains(page, "已无可见")
                self.assertNotContains(page, 'name="member"')
                self.assertEqual(page.context["page"].paginator.count, 0)

    def test_query_count_is_constant_as_more_owners_and_items_are_added(self):
        def counts():
            results = []
            for kind in self.queues:
                with CaptureQueriesContext(connection) as queries:
                    page = self.queue(kind)
                self.assertEqual(page.status_code, 200)
                self.assertFalse(any("extracted_text" in q["sql"] for q in queries))
                results.append(len(queries))
            return results

        self.queue("outside_tasks")
        before = counts()
        for n in range(16):
            person = User.objects.create_user(f"former-{n}")
            self.add_task(person, "检查")
            self.add_review(person, "实验")
        self.assertEqual(counts(), before)
