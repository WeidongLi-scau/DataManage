from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import ArchiveGroup, Material, MaterialVersion, MeetingTask, ProjectTask, ReadingMeeting
from library.services.agenda_navigation import AgendaOrigin

User = get_user_model()


class AgendaNavigationTests(TestCase):
    path = "/workbench/agenda/"

    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.owner = User.objects.create_user("owner")
        cls.member = User.objects.create_user("member")
        cls.project = ArchiveGroup.objects.create(name="光学组")
        cls.project.managers.add(cls.owner)
        cls.project.members.add(cls.member)
        cls.other = ArchiveGroup.objects.create(name="第二项目")
        cls.other.managers.add(cls.owner)
        cls.filters = {"project": str(cls.project.pk), "source": "review", "q": "光 & 样本", "due": "soon"}

    def setUp(self):
        self.client.force_login(self.owner)

    def review(self, day=7, title="光 & 样本 A", *, group=None, assigned=True):
        item = Material.objects.create(
            title=title,
            uploaded_by=self.member,
            assigned_reviewer=self.owner if assigned else None,
            lifecycle_status="in_review",
            due_date=self.today + timedelta(days=day) if day is not None else None,
        )
        item.groups.add(group or self.project)
        return item

    def test_manager_dispatch_hint_only_when_actionable_and_unfiltered(self):
        self.assertNotContains(self.client.get(self.path), "去审阅调度")
        item = self.review(assigned=False)
        self.assertContains(self.client.get(self.path), "去审阅调度")
        self.assertNotContains(self.client.get(self.path, {"source": "review"}), "去审阅调度")
        self.client.force_login(self.member)
        self.assertNotContains(self.client.get(self.path), "去审阅调度")
        self.client.force_login(self.owner)
        item.groups.add(ArchiveGroup.objects.create(name="不能管理"))
        self.assertNotContains(self.client.get(self.path), "去审阅调度")
        self.review()
        self.review(assigned=False)
        self.assertNotContains(self.client.get(self.path), "去审阅调度")

    def test_return_to_filtered_project_task_and_meeting_after_status_change(self):
        material = self.review()
        meeting = ReadingMeeting.objects.create(
            group=self.project,
            title="光 & 样本",
            organizer=self.owner,
            presenter=self.member,
            date=self.today,
            closed_at=timezone.now(),
            version=MaterialVersion.objects.create(material=material, created_by=self.member, version_number=1),
        )
        task = ProjectTask.objects.create(
            title="光 & 样本",
            assignee=self.owner,
            group=self.project,
            start_date=self.today,
            deadline=self.today + timedelta(days=1),
        )
        action = MeetingTask.objects.create(
            meeting=meeting, description="清点", assignee=self.owner, deadline=self.today + timedelta(days=1)
        )
        for source, obj, post in (
            ("task", task, {"action": "start", "item": task.pk, "kind": "task"}),
            ("meeting", action, {"task_action": "finish", "task": action.pk, "meeting": meeting.pk}),
        ):
            with self.subTest(source=source):
                filters = self.filters | {"source": source}
                row = list(self.client.get(self.path, filters).context["page"])[0]
                url = row["url"]
                self.assertIn("agenda=", url)
                if source == "meeting":
                    self.assertEqual(urlsplit(url).fragment, f"task-{action.pk}")
                page = self.client.get(url)
                self.assertContains(page, "返回我的日程")
                back = page.context["agenda_back"]
                self.assertBack(back, filters, 1)
                self.assertContains(self.client.get(back), f'id="{urlsplit(back).fragment}"')
                changed = self.client.post(url, post | {"snapshot": obj.updated_at.isoformat()}, follow=True)
                self.assertContains(changed, "返回我的日程")
                self.assertBack(changed.context["agenda_back"], filters, 1)
                self.assertEqual(self.client.get(back).context["page"].paginator.count, int(source == "task"))

    def assertBack(self, link, filters, page):
        parts = urlsplit(link)
        self.assertEqual(parts.path, self.path)
        values = parse_qs(parts.query)
        self.assertEqual(values, {k: [str(v)] for k, v in (filters | {"page": page}).items()})

    def assertTarget(self, link, filters, page, source, item):
        self.assertBack(link, filters, page)
        self.assertEqual(urlsplit(link).fragment, f"agenda-{source}-{item.pk}")
        self.assertContains(self.client.get(link), f'id="{urlsplit(link).fragment}"')

    def test_task_reschedule_across_pages_and_leave_title_filter(self):
        tasks = ProjectTask.objects.bulk_create(
            [
                ProjectTask(
                    group=self.project,
                    title=f"光 & 样本 {i}",
                    assignee=self.owner,
                    start_date=self.today,
                    deadline=self.today + timedelta(days=2),
                )
                for i in range(21)
            ]
        )
        first = tasks[0]
        filters = self.filters | {"source": "task"}
        url = self.client.get(self.path, filters).context["page"][0]["url"]
        edit = url.replace("?task=", "?edit=task&item=")
        data = dict(
            kind="task",
            action="save",
            item=first.pk,
            snapshot=first.updated_at.isoformat(),
            title=first.title,
            assignee=self.owner.pk,
            start_date=self.today,
            deadline=self.today + timedelta(days=3),
            priority=1,
        )
        moved = self.client.post(edit, data, follow=True)
        self.assertTarget(moved.context["agenda_back"], filters, 2, "task", first)
        self.assertTarget(self.client.get(edit).context["agenda_back"], filters, 2, "task", first)
        first.refresh_from_db()
        data.update(title="核对数据", snapshot=first.updated_at.isoformat())
        renamed = self.client.post(edit, data, follow=True)
        self.assertTarget(renamed.context["agenda_back"], filters, 1, "task", tasks[1])
        for change in (dict(assignee=self.member), dict(deadline=self.today)):
            with self.subTest(change=change):
                ProjectTask.objects.filter(pk=first.pk).update(title=first.title, assignee=self.owner)
                ProjectTask.objects.filter(pk=first.pk).update(**change)
                self.assertTarget(self.client.get(url).context["agenda_back"], filters, 1, "task", tasks[1])

    def test_meeting_position_changes_with_mixed_queue_and_current_project_permissions(self):
        material = self.review(1)
        meeting = ReadingMeeting.objects.create(
            group=self.project,
            title="光 & 样本",
            organizer=self.owner,
            presenter=self.member,
            date=self.today,
            closed_at=timezone.now(),
            version=MaterialVersion.objects.create(material=material, created_by=self.member, version_number=1),
        )
        action = MeetingTask.objects.create(
            meeting=meeting, description="清点", assignee=self.owner, deadline=self.today + timedelta(days=1)
        )
        filters = {"q": "光 & 样本"}
        url = self.client.get(self.path, filters).context["page"][0]["url"]
        for _ in range(20):
            self.review(0, group=self.other)
        self.review(None)
        self.review(0, title="其他事项")
        self.assertTarget(self.client.get(url).context["agenda_back"], filters, 2, "meeting", action)
        self.other.managers.remove(self.owner)
        self.assertTarget(self.client.get(url).context["agenda_back"], filters, 1, "meeting", action)
        meeting.title = "不再匹配"
        meeting.save(update_fields=["title"])
        self.assertTarget(self.client.get(url).context["agenda_back"], filters, 1, "review", material)
        Material.objects.update(assigned_reviewer=None)
        back = self.client.get(url).context["agenda_back"]
        self.assertBack(back, filters, 1)
        self.assertFalse(urlsplit(back).fragment)

    def test_mixed_undated_review_uses_live_position_and_fixed_query_count(self):
        review = self.review(None)
        url = self.client.get(self.path).context["page"][0]["url"]
        origin = AgendaOrigin(self.owner.pk, "review", review.pk, None, {}, 1)

        def resolve():
            user = User.objects.get(pk=self.owner.pk)
            with CaptureQueriesContext(connection) as captured:
                link = origin.resolve_back(user)
            self.assertFalse(any("extracted_text" in q["sql"] for q in captured))
            return link, len(captured)

        original, count = resolve()
        self.assertTarget(original, {}, 1, "review", review)
        for _ in range(20):
            self.review(2)
        self.review(None)
        self.review(0, assigned=False)
        shifted, after = resolve()
        self.assertEqual(count, after)
        self.assertLessEqual(after, 2)
        self.assertTarget(shifted, {}, 2, "review", review)
        self.assertEqual(self.client.get(url).context["agenda_back"], shifted)

    def test_review_navigation_matches_dates_title_project_and_sort_across_pages(self):
        for day in (0, 8, None):
            self.review(day)
        self.review(title="Other")
        self.review(group=self.other)
        self.review(assigned=False)
        items = [self.review() for _ in range(21)]
        items.insert(0, self.review(1))
        entries = self.client.get(self.path, self.filters | {"page": 2}).context["page"]
        self.assertEqual([e["item_id"] for e in entries], [obj.pk for obj in items[20:]])
        detail = self.client.get(entries[0]["url"])
        self.assertContains(detail, "处理下一份")
        nav = detail.context["review_nav"]
        self.assertEqual((nav["position"], nav["total"]), (21, 22))
        self.assertBack(nav["back"], self.filters, 2)
        self.assertContains(self.client.get(nav["back"]), f'id="{urlsplit(nav["back"]).fragment}"')
        self.assertIn(f"/materials/{items[19].pk}/", nav["previous"])
        self.assertIn(f"/materials/{items[21].pk}/", nav["next"])
        result = self.approve(items[20], nav)
        self.assertIn(f"/materials/{items[21].pk}/", result.url)
        after = self.client.get(result.url).context["review_nav"]
        self.assertEqual((after["position"], after["total"]), (21, 21))
        self.assertIsNone(after["next"])
        last = self.approve(items[21], after)
        self.assertBack(last.url, self.filters, 1)
        self.assertContains(self.client.get(last.url), f'id="{urlsplit(last.url).fragment}"')

    def approve(self, item, nav):
        return self.client.post(
            f"/materials/{item.pk}/lifecycle/?" + nav["params"],
            {"review_position": nav["position"], "lifecycle_status": "approved"},
        )

    def test_invalid_context_never_redirects_or_exposes_a_different_queue(self):
        first = self.review()
        second = self.review()
        first.groups.add(self.other)
        url = self.client.get(self.path, self.filters).context["page"][0]["url"]
        self.assertIn("agenda=", url)
        self.assertNotContains(self.client.get(url.replace(f"/{first.pk}/", f"/{second.pk}/")), "返回我的日程")
        self.assertNotContains(self.client.get(url.replace("agenda=", "agenda=bad")), "返回我的日程")
        self.client.force_login(self.member)
        self.assertNotContains(self.client.get(url), "返回我的日程")
        self.client.force_login(self.owner)
        self.project.managers.remove(self.owner)
        self.assertIsNone(self.client.get(url).context["review_nav"])

    def test_changed_successor_and_hidden_project_do_not_leak_into_next_review(self):
        first = self.review()
        second = self.review()
        third = self.review()
        url = self.client.get(self.path, self.filters).context["page"][0]["url"]
        nav = self.client.get(url).context["review_nav"]
        second.groups.clear()
        response = self.approve(first, nav)
        self.assertIn(f"/materials/{third.pk}/", response.url)
        self.assertEqual(self.client.get(response.url).context["review_nav"]["total"], 1)

    def test_member_can_approve_from_agenda_and_return_to_empty_filtered_list(self):
        first = self.review()
        locked = self.review()
        Material.objects.filter(pk__in=[first.pk, locked.pk]).update(
            assigned_reviewer=self.member, uploaded_by=self.owner
        )
        Material.objects.filter(pk=locked.pk).update(is_locked=True)
        self.client.force_login(self.member)
        rows = self.client.get(self.path, self.filters).context["page"]
        self.assertNotContains(self.client.get(rows[1]["url"]), 'id="detail-lifecycle-select"')
        self.assertContains(self.client.get(f"/materials/{first.pk}/"), 'id="detail-lifecycle-select"')
        page = self.client.get(rows[0]["url"])
        self.assertFalse(page.context["can_edit"])
        self.assertContains(page, 'id="detail-lifecycle-select"')
        self.assertNotContains(page, 'name="assigned_reviewer"')
        self.assertNotContains(page, '<option value="archived"')
        Material.objects.filter(pk=locked.pk).update(assigned_reviewer=self.owner)
        reply = self.approve(first, page.context["review_nav"])
        self.assertEqual(parse_qs(urlsplit(reply.url).query), {k: [v] for k, v in self.filters.items()})
        self.assertContains(self.client.get(reply.url), "没有符合筛选条件的待办")
        first.refresh_from_db()
        self.assertEqual(first.lifecycle_status, "approved")

    def test_editing_deadline_continues_from_original_date_including_undated(self):
        undated = self.review(day=None)
        first = self.review(day=1)
        later = self.review(day=2)
        rows = self.client.get(self.path, {"source": "review"}).context["page"]
        nav = self.client.get(rows[0]["url"]).context["review_nav"]
        action = f"/materials/{first.pk}/?" + nav["params"]
        data = {"action": "review_metadata", "review_position": nav["position"], "assigned_reviewer": self.owner.pk}
        invalid = self.client.post(action, data | {"due_date": "bad"})
        self.assertContains(invalid, "返回我的日程", status_code=400)
        saved = self.client.post(action, data | {"due_date": self.today + timedelta(days=4)})
        self.assertIn(f"/materials/{later.pk}/", saved.url)
        nav = self.client.get(saved.url).context["review_nav"]
        self.assertEqual((nav["position"], nav["total"]), (1, 3))
        first_after = self.approve(later, nav)
        self.assertIn(f"/materials/{first.pk}/", first_after.url)
        result = self.approve(first, self.client.get(first_after.url).context["review_nav"])
        self.assertIn(f"/materials/{undated.pk}/", result.url)

    def test_task_edit_save_and_complete_targets_adjacent_on_previous_page(self):
        tasks = [
            ProjectTask.objects.create(
                group=self.project,
                title=f"光 & 样本 {i}",
                assignee=self.owner,
                start_date=self.today,
                deadline=self.today + timedelta(days=1),
            )
            for i in range(21)
        ]
        filters = self.filters | {"source": "task"}
        row = self.client.get(self.path, filters | {"page": 2}).context["page"][0]
        detail = self.client.get(row["url"])
        task = tasks[-1]
        edit = f"?edit=task&item={task.pk}&" + detail.context["agenda_params"]
        self.assertContains(detail, edit.replace("&", "&amp;"))
        edit_url = urlsplit(row["url"]).path + edit
        form = self.client.get(edit_url)
        self.assertBack(form.context["agenda_back"], filters, 2)
        self.assertContains(form, f"?task={task.pk}&amp;agenda=")
        saved = self.client.post(
            edit_url,
            dict(
                kind="task",
                action="save",
                item=task.pk,
                snapshot=task.updated_at.isoformat(),
                title=task.title + " 修订",
                assignee=self.owner.pk,
                start_date=task.start_date,
                deadline=task.deadline,
                priority=1,
            ),
        )
        self.assertBack(self.client.get(saved.url).context["agenda_back"], filters, 2)
        task.refresh_from_db()
        closed = self.client.post(
            saved.url,
            dict(kind="task", action="finish", item=task.pk, snapshot=task.updated_at.isoformat()),
            follow=True,
        )
        back = closed.context["agenda_back"]
        self.assertBack(back, filters, 1)
        self.assertEqual(urlsplit(back).fragment, f"agenda-task-{tasks[-2].pk}")

    def test_review_only_continues_from_the_review_facet(self):
        for day in (None, 9, 0, -1, 3):
            self.review(day)
            self.review(day)
        row = self.client.get(self.path).context["page"][0]
        mixed = self.client.get(row["url"])
        self.assertContains(mixed, "返回我的日程")
        self.assertIsNone(mixed.context["review_nav"])
        for due in ("none", "later", "late", "today", "soon"):
            filters = self.filters | {"due": due}
            row = self.client.get(self.path, filters).context["page"][0]
            nav = self.client.get(row["url"]).context["review_nav"]
            self.assertEqual(nav["total"], 2)
            self.assertBack(nav["back"], filters, 1)
            self.assertEqual(self.client.get(nav["next"]).context["review_nav"]["position"], 2)

    def test_completing_a_review_from_mixed_sources_returns_to_adjacent_task(self):
        item = self.review(day=1)
        task = ProjectTask.objects.create(
            group=self.project,
            title="光 & 样本 记录",
            assignee=self.owner,
            start_date=self.today,
            deadline=self.today + timedelta(days=1),
        )
        filters = {"q": "光 & 样本", "due": "soon"}
        url = self.client.get(self.path, filters).context["page"][0]["url"]
        detail = self.client.get(url)
        self.assertIsNone(detail.context["review_nav"])
        result = self.client.post(
            f"/materials/{item.pk}/lifecycle/?" + detail.context["agenda_params"],
            {"lifecycle_status": "approved"},
            follow=True,
        )
        self.assertIsNone(result.context["review_nav"])
        back = result.context["agenda_back"]
        self.assertBack(back, filters, 1)
        self.assertEqual(urlsplit(back).fragment, f"agenda-task-{task.pk}")
        self.assertContains(self.client.get(back), f'id="{urlsplit(back).fragment}"')
