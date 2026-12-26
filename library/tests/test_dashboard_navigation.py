from html import unescape
import re
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.core import signing
from django.test import TestCase
from django.utils import timezone

from library.models import ArchiveGroup, Material, MaterialVersion, MeetingTask, ReadingMeeting
from library.services.dashboard_navigation import SALT


class DashboardNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lead = get_user_model().objects.create_user("lead")
        cls.member = get_user_model().objects.create_user("contributor")
        cls.group = ArchiveGroup.objects.create(name="Lab")
        cls.group.managers.add(cls.lead)
        cls.group.members.add(cls.member)
        cls.title = "实验 A+B & D#7"
        cls.item = Material.objects.create(title=cls.title, uploaded_by=cls.member)
        cls.item.groups.add(cls.group)
        cls.version = MaterialVersion.objects.create(material=cls.item, version_number=1, created_by=cls.member)
        cls.item.current_version = cls.version
        cls.item.save()

    def setUp(self):
        self.client.force_login(self.lead)

    def link(self, response, text):
        self.assertEqual(response.status_code, 200)
        for url, body in re.findall(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', response.content.decode(), re.S):
            if text in unescape(body):
                return unescape(url)
        self.fail(f"Missing link {text}")

    def check_back(self, response, fields, item_id):
        back = self.link(response, "返回驾驶舱明细")
        url = urlsplit(back)
        self.assertEqual(url.scheme, "")
        self.assertEqual(url.netloc, "")
        self.assertEqual(url.path, "/projects/dashboard/")
        self.assertEqual(parse_qs(url.query), {k: [str(v)] for k, v in fields.items()})
        self.assertEqual(url.fragment, f"pd-item-{item_id}")
        self.assertContains(self.client.get(back), f'id="pd-item-{item_id}"')

    def test_return_from_material_and_delivery_preserves_filters_after_save(self):
        for i in range(20):
            extra = Material.objects.create(title=f"{self.title} {i}", uploaded_by=self.member)
            extra.groups.add(self.group)
        params = dict(project=self.group.pk, queue="missing", q=self.title, page=2)
        page = self.client.get("/projects/dashboard/", {**params, "unused": "ignore"})
        target = self.link(page, self.title)
        self.check_back(self.client.get(target), params, self.item.pk)
        delivery = self.link(page, "交付核对")
        self.assertEqual(urlsplit(delivery).fragment, "delivery")
        self.check_back(self.client.get(delivery), params, self.item.pk)
        post = self.client.post(
            delivery, {"action": "check", "kind": "source", "note": "manual", "version": self.version.pk}
        )
        self.assertEqual(post.status_code, 302)
        self.assertEqual(urlsplit(post.url).fragment, "delivery")
        self.check_back(self.client.get(post.url), params, self.item.pk)
        self.client.force_login(self.member)
        self.assertNotContains(self.client.get(target), "返回驾驶舱明细")
        self.assertNotContains(self.client.get(delivery), "返回驾驶舱明细")

    def test_meeting_link_keeps_personal_queue_and_task_anchor(self):
        meeting = ReadingMeeting.objects.create(
            group=self.group,
            version=self.version,
            title="Workshop",
            date=timezone.localdate(),
            organizer=self.lead,
            presenter=self.member,
            closed_at=timezone.now(),
        )
        task = MeetingTask.objects.create(
            meeting=meeting, assignee=self.member, description="Prepare data", deadline=timezone.localdate()
        )
        params = dict(project=self.group.pk, queue="person_tasks", member=self.member.pk, page=1)
        page = self.client.get("/projects/dashboard/", params)
        target = self.link(page, task.description)
        self.assertEqual(urlsplit(target).fragment, f"task-{task.pk}")
        self.check_back(self.client.get(target), params, task.pk)

    def test_member_origin_keeps_old_token_shape_and_rechecks_permissions(self):
        self.item.lifecycle_status = "in_review"
        self.item.assigned_reviewer = self.member
        self.item.save()
        params = dict(project=self.group.pk, queue="person_reviews", member=str(self.member.pk), page=1)
        old = signing.dumps([self.lead.pk, self.item.pk, None, params], salt=SALT, compress=True)
        path = f"/materials/{self.item.pk}/"
        self.check_back(self.client.get(path, {"dashboard": old}), params, self.item.pk)
        page = self.client.get("/projects/dashboard/", params)
        token = page.context["page"][0].dashboard_token
        self.assertEqual(len(signing.loads(token, salt=SALT)), 4)
        self.group.members.add(self.lead)
        self.group.managers.remove(self.lead)
        self.assertNotContains(self.client.get(path, {"dashboard": token}), "返回驾驶舱明细")
        self.assertEqual(self.client.get("/projects/dashboard/", params).status_code, 404)

    def test_review_settings_return_to_current_visible_member_queue(self):
        self.item.lifecycle_status = "in_review"
        self.item.assigned_reviewer = self.member
        self.item.save()
        others = []
        for i in range(20):
            other = Material.objects.create(
                title=f"{self.title} {i}",
                uploaded_by=self.member,
                lifecycle_status="in_review",
                assigned_reviewer=self.member,
            )
            other.groups.add(self.group)
            others.append(other)
        params = dict(project=self.group.pk, queue="person_reviews", member=self.member.pk, page=2, q=self.title)
        dashboard = "/projects/dashboard/"
        page = self.client.get(dashboard, params)
        target = self.link(page, self.title)
        detail = self.client.get(target)
        self.check_back(detail, params, self.item.pk)
        self.assertContains(detail, f'action="{target}"')
        post = self.client.post(
            target,
            dict(
                action="review_metadata",
                assigned_reviewer=self.lead.pk,
                expected_updated_at=detail.context["expected_updated_at"],
            ),
            follow=True,
        )
        self.item.refresh_from_db()
        self.assertEqual(self.item.assigned_reviewer, self.lead)
        self.check_back(post, params | {"page": 1}, others[0].pk)
        Material.objects.filter(assigned_reviewer=self.member).update(assigned_reviewer=None)
        detail = self.client.get(target)
        back = self.link(detail, "返回驾驶舱明细")
        self.assertFalse(urlsplit(back).fragment)
        self.assertEqual(parse_qs(urlsplit(back).query), {k: [str(v)] for k, v in (params | {"page": 1}).items()})
        self.assertContains(self.client.get(back), "没有符合条件")
        self.group.members.remove(self.member)
        self.assertNotContains(self.client.get(target), "返回驾驶舱明细")
        self.assertEqual(self.client.get(dashboard, params).status_code, 404)

    def test_unrelated_or_bad_arguments_leave_normal_navigation_in_place(self):
        detail = self.client.get(f"/materials/{self.item.pk}/", {"dashboard": "bad"})
        self.assertContains(detail, "返回资料列表")
        self.assertNotContains(detail, "返回驾驶舱明细")
        record = self.client.get(
            f"/research/materials/{self.item.pk}/", {"dashboard": "bad", "status": "missing", "page": "2"}
        )
        self.assertContains(record, "返回筛选结果")
        self.assertNotContains(record, "返回驾驶舱明细")
