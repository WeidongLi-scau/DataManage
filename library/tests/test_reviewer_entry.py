from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from library.models import ArchiveGroup, Folder, Material, Notification, UserAccountState
from library.services.material_ops import update_material_review_metadata


class ReviewerEntryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lead = get_user_model().objects.create_user("owner")
        cls.member = get_user_model().objects.create_user("reviewer")
        cls.project = ArchiveGroup.objects.create(name="计算组")
        cls.project.managers.add(cls.lead)
        cls.project.members.add(cls.member)
        cls.today = timezone.localdate()
        cls.queue = f"focus=1&queue=reviews&due=today&project={cls.project.pk}"

    def setUp(self):
        self.client.force_login(self.member)

    def item(self, title="样本复查", **fields):
        obj = Material.objects.create(
            title=title,
            uploaded_by=self.lead,
            lifecycle_status="in_review",
            **({"due_date": self.today, "assigned_reviewer": self.member} | fields),
        )
        obj.groups.add(self.project)
        return obj

    def assertReviewer(self, page):
        self.assertFalse(page.context["can_edit"])
        self.assertTrue(page.context["reviewer_only"])
        self.assertContains(page, 'href="#detail-lifecycle-select"', count=1)
        self.assertContains(page, "提交审阅", count=1)
        for name in ("assigned_reviewer", "due_date", "force_overwrite"):
            self.assertNotContains(page, f'name="{name}"')
        self.assertNotContains(page, 'value="archived"')
        self.assertNotContains(page, "data-lifecycle-form")

    def test_focused_queue_keeps_its_kind_through_filters(self):
        self.item()
        self.item(assigned_reviewer=None)
        mine = self.client.get("/workbench/?" + self.queue)
        self.assertContains(mine, "<h1>待我审阅 · 1</h1>")
        self.assertContains(mine, 'name="queue" value="reviews"')
        self.assertContains(mine, f"?focus=1&amp;queue=reviews&amp;project={self.project.pk}&amp;due=none")
        self.assertNotContains(mine, 'name="materials"')
        self.client.force_login(self.lead)
        pending = self.client.get("/workbench/?" + self.queue.replace("reviews", "unassigned_reviews"))
        self.assertContains(pending, 'name="queue" value="unassigned_reviews"')
        self.assertContains(pending, 'type="checkbox" name="materials"')
        self.assertContains(pending, "审阅调度")
        self.assertContains(pending, "批量指派 / 整理所选")

    def test_workbench_bulk_form_covers_exactly_the_expanded_page(self):
        import re

        self.client.force_login(self.lead)
        for i in range(15):
            self.item(f"未指派 {i}", assigned_reviewer=None)
        preview = self.client.get("/workbench/")
        self.assertContains(preview, "待指派 15")
        self.assertNotContains(preview, 'name="materials"')
        self.assertContains(preview, "?queue=unassigned_reviews&amp;page=1#wb-unassigned-reviews")
        pages = []
        for num, size in ((1, 12), (2, 3)):
            page = self.client.get("/workbench/", {"queue": "unassigned_reviews", "page": num})
            self.assertContains(page, f"批量指派 / 整理本页 {size} 份")
            ids = re.findall(r'name="materials" value="(\d+)"', page.content.decode())
            self.assertEqual(ids, [str(item.pk) for item in page.context["unassigned_in_review"]])
            pages.extend(ids)
        self.assertEqual(len(set(pages)), 15)

    def test_ordinary_reviewer_can_act_on_the_actual_notification_and_calendar_url(self):
        material = self.item(assigned_reviewer=None)
        update_material_review_metadata(self.lead, material, assigned_reviewer=self.member.pk)
        notification = Notification.objects.get(recipient=self.member, kind=Notification.Kind.REVIEW_ASSIGNED)
        path = f"/materials/{material.pk}/"
        self.assertEqual(notification.link_url, path)
        calendar = self.client.get("/workbench/agenda/?export=ics")
        self.assertContains(calendar, f"URL:http://testserver{path}\r\n")
        self.assertContains(self.client.get("/workbench/"), f'href="{path}"')
        self.assertReviewer(self.client.get(notification.link_url))
        self.assertReviewer(self.client.get(path, {"agenda": "stale"}))

    def test_direct_decisions_end_the_review_without_edit_rights(self):
        for status in ("approved", "final", "draft"):
            with self.subTest(status=status):
                material = self.item()
                path = f"/materials/{material.pk}/"
                detail = self.client.get(path)
                self.assertReviewer(detail)
                reply = self.client.post(
                    path + "lifecycle/",
                    {"lifecycle_status": status, "expected_updated_at": detail.context["expected_updated_at"]},
                    follow=True,
                )
                self.assertNotContains(reply, "提交审阅")
                self.assertNotContains(reply, "填写审阅结果")
                material.refresh_from_db()
                self.assertEqual(material.lifecycle_status, status)

    def test_locks_restricted_roles_and_others_never_grant_reviewer_controls(self):
        root = Folder.objects.create(group=self.project, name="只读", is_locked=True)
        sub = Folder.objects.create(group=self.project, parent=root, name="原始")
        for item in (self.item(is_locked=True), self.item(folder=sub), self.item(assigned_reviewer=self.lead)):
            path = f"/materials/{item.pk}/"
            self.assertNotContains(self.client.get(path), "提交审阅")
            self.client.post(path + "lifecycle/", {"lifecycle_status": "approved"})
            item.refresh_from_db()
            self.assertEqual(item.lifecycle_status, "in_review")
        UserAccountState.objects.update_or_create(
            user=self.member,
            defaults={"security_role": UserAccountState.SecurityRole.AUDITOR, "must_change_password": False},
        )
        self.assertNotContains(self.client.get(f"/materials/{self.item().pk}/"), "提交审阅")

    def submit(self, material, page, status="approved"):
        nav = page.context["review_nav"]
        return self.client.post(
            f"/materials/{material.pk}/lifecycle/?" + nav["params"],
            {
                "review_position": nav["position"],
                "lifecycle_status": status,
                "expected_updated_at": page.context["expected_updated_at"],
            },
        )

    def test_workbench_queue_rechecks_order_after_both_neighbors_leave(self):
        last, gone, current, previous = [self.item(str(i)) for i in range(4)]
        Material.objects.update(updated_at=last.updated_at)
        detail = self.client.get(f"/materials/{current.pk}/?" + self.queue)
        self.assertReviewer(detail)
        self.assertEqual(detail.context["review_nav"]["position"], 2)
        Material.objects.filter(pk__in=[previous.pk, gone.pk]).update(assigned_reviewer=self.lead)
        response = self.submit(current, detail)
        self.assertEqual(urlsplit(response.url).path, f"/materials/{last.pk}/")
        self.assertEqual(parse_qs(urlsplit(response.url).query), parse_qs(self.queue))
        after = self.client.get(response.url)
        self.assertContains(after, "保存成功后返回队列")
        result = self.submit(last, after)
        self.assertContains(self.client.get(result.url), "该范围内没有待审资料")

    def test_last_review_on_page_two_returns_to_previous_page_with_live_anchor(self):
        last = self.item()
        adjacent = self.item()
        for n in range(19):
            self.item(str(n))
        self.item(due_date=self.today - timedelta(days=1))
        Material.objects.update(updated_at=last.updated_at)
        page = self.client.get(f"/materials/{last.pk}/?" + self.queue)
        self.assertEqual(page.context["review_nav"]["position"], 21)
        response = self.submit(last, page)
        parts = urlsplit(response.url)
        self.assertEqual(parts.path, "/workbench/")
        self.assertEqual(parse_qs(parts.query), parse_qs(self.queue + "&page=1"))
        self.assertEqual(parts.fragment, f"review-{adjacent.pk}")
        self.assertContains(self.client.get(response.url), f'id="{parts.fragment}"')

    def test_failed_decision_stays_in_queue_and_conflict_rechecks_assignment(self):
        current = self.item()
        path = f"/materials/{current.pk}/?" + self.queue
        page = self.client.get(path)
        failed = self.submit(current, page, "archived")
        self.assertEqual(failed.url, path)
        self.assertReviewer(self.client.get(failed.url))
        self.client.post(f"/materials/{current.pk}/", {"action": "review_metadata", "assigned_reviewer": self.lead.pk})
        current.refresh_from_db()
        self.assertEqual(current.assigned_reviewer_id, self.member.pk)
        current.assigned_reviewer = self.lead
        current.save()
        changed = self.submit(current, page)
        self.assertContains(changed, "审阅结果未提交", status_code=409)
        self.assertNotContains(changed, 'id="detail-lifecycle-select"', status_code=409)
        current.refresh_from_db()
        self.assertEqual(current.lifecycle_status, "in_review")

    def test_changed_content_requires_a_fresh_decision_even_with_a_force_flag(self):
        item = self.item()
        page = self.client.get(f"/materials/{item.pk}/?" + self.queue)
        item.title = "材料已修改"
        item.save()
        response = self.client.post(
            f"/materials/{item.pk}/lifecycle/?" + self.queue,
            dict(
                lifecycle_status="approved", force_overwrite=1, expected_updated_at=page.context["expected_updated_at"]
            ),
        )
        self.assertContains(response, "请核对最新内容", status_code=409)
        self.assertContains(response, "填写审阅结果", status_code=409)
        self.assertNotContains(response, "确认覆盖当前状态", status_code=409)
        item.refresh_from_db()
        self.assertEqual(item.lifecycle_status, "in_review")

    def test_lost_project_filter_after_submission_returns_to_accessible_material(self):
        current = self.item()
        other = ArchiveGroup.objects.create(name="共享项目")
        other.members.add(self.member)
        current.groups.add(other)
        page = self.client.get(f"/materials/{current.pk}/?" + self.queue)
        self.project.members.remove(self.member)
        result = self.submit(current, page)
        self.assertRedirects(result, f"/materials/{current.pk}/")
        current.refresh_from_db()
        self.assertEqual(current.lifecycle_status, "approved")

    def test_dashboard_origin_survives_direct_review_without_authorizing_other_items(self):
        item = self.item()
        filters = {"project": self.project.pk, "queue": "total", "q": item.title}
        dashboard = self.client.get("/projects/dashboard/", filters)
        token = dashboard.context["page"][0].dashboard_token
        params = urlencode({"dashboard": token})
        detail = self.client.get(f"/materials/{item.pk}/?" + params)
        self.assertReviewer(detail)
        path = f"/materials/{item.pk}/lifecycle/?" + params
        self.assertContains(detail, f'action="{path}"')
        result = self.client.post(path, {"lifecycle_status": "approved"}, follow=True)
        self.assertEqual(result.context["dashboard_back"], detail.context["dashboard_back"])
        self.assertContains(self.client.get(result.context["dashboard_back"]), f'id="pd-item-{item.pk}"')
        other = self.item()
        ret = self.client.post(f"/materials/{other.pk}/lifecycle/?" + params, {"lifecycle_status": "approved"})
        self.assertEqual(ret.url, f"/materials/{other.pk}/")
