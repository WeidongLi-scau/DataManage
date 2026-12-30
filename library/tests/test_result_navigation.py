"""Read a result, then restore its authorized row even if the list changed."""

from html import unescape
import re
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from library.models import (
    ArchiveGroup,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialCollection,
    RecentMaterialAccess,
    StarredMaterial,
    UserAccountState,
)


@override_settings(MEILI_ENABLED=False)
class ResultNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("reader")
        UserAccountState.objects.create(user=cls.user, must_change_password=False)
        cls.group = ArchiveGroup.objects.create(name="实验")
        GroupMembership.objects.create(user=cls.user, group=cls.group)
        cls.items = [
            Material.objects.create(title=f"tactile {i:02}", tags="red,blue", uploaded_by=cls.user) for i in range(23)
        ]
        cls.group.materials.add(*cls.items)

    def setUp(self):
        self.client.force_login(self.user)

    def back_link(self, url):
        detail = self.client.get(url)
        self.assertEqual(detail.status_code, 200)
        return unescape(re.search(r'<a class="back-link" href="([^"]+)"', detail.content.decode())[1])

    def test_sort_automatic_explicit_and_presets(self):
        for query, effective in (("", "-created_at"), ("tactile", "relevance")):
            page = self.client.get("/", {"q": query})
            self.assertEqual(page.context["sort_filter"], effective)
            self.assertContains(page, '<option value="" selected>自动排序')
        page = self.client.get("/?sort=-created_at&q=tactile&tags=red&tags=blue&starred=0&type=")
        self.assertContains(page, '<option value="-created_at" selected>最新上传')
        self.assertContains(page, '<option value="0" selected>仅未收藏')
        for key in ("pagination_query", "current_filter_query"):
            self.assertEqual(parse_qs(page.context[key])["tags"], ["red", "blue"])
            self.assertNotIn("type=", page.context[key])

    def test_second_page_return_and_relocation_after_changes(self):
        for view in ("list", "card", "table"):
            with self.subTest(view=view):
                page = self.client.get(f"/?q=tactile&sort=title&tags=red&tags=blue&view={view}&page=2")
                item = page.context["page_obj"][0]
                self.assertEqual(item.pk, self.items[20].pk)
                back = self.back_link(item.detail_url)
                query = parse_qs(urlsplit(back).query)
                self.assertEqual(query.get("q"), ["tactile"])
                self.assertEqual(query["page"], ["2"])
                self.assertEqual(query["tags"], ["red", "blue"])
                self.assertEqual(query["view"], [view])
                self.assertEqual(query["sort"], ["title"])
                self.assertEqual(urlsplit(back).fragment, "result-target")
                restored = self.client.get(back, follow=True)
                self.assertContains(restored, 'id="result-target"', count=1)
                self.assertTrue(restored.context["page_obj"][0].is_result_target)
                self.assertNotIn("locate=", restored.context["pagination_query"])
        self.group.materials.remove(self.items[0])
        restored = self.client.get(back, follow=True)
        self.assertEqual(restored.context["page_obj"].number, 1)
        self.assertTrue(restored.context["page_obj"][-1].is_result_target)
        self.group.materials.remove(item)
        restored = self.client.get(back, follow=True)
        self.assertNotContains(restored, item.title)
        self.assertTrue(restored.context["page_obj"][0].is_result_target)
        self.group.materials.clear()
        self.assertNotContains(self.client.get(back, follow=True), 'id="result-target"')

    def test_expiration_material_and_account_binding(self):
        item = self.client.get("/?q=tactile").context["page_obj"][0]
        detail = item.detail_url
        self.assertNotEqual(self.back_link(detail), "/")
        self.assertEqual(self.back_link(detail + "x"), "/")
        other_url = reverse("material_detail", args=[self.items[2].pk])
        self.assertEqual(self.back_link(other_url + "?" + urlsplit(detail).query), "/")
        with patch("django.core.signing.time.time", return_value=4000000000):
            self.assertEqual(self.back_link(detail), "/")
        other = get_user_model().objects.create_user("second")
        GroupMembership.objects.create(user=other, group=self.group)
        self.client.force_login(other)
        self.assertEqual(self.back_link(detail), "/")

    def test_actual_synonym_and_annotation_without_unescaped_markup(self):
        mat = self.items[0]
        mat.title = "传感器 <i>示例</i>"
        mat.save()
        page = self.client.get("/?q=tactile&sort=-title")
        self.assertContains(page, "同义词")
        self.assertContains(page, "&lt;i&gt;示例&lt;/i&gt;")
        self.assertNotContains(page, "<i>示例</i>")
        MaterialAnnotation.objects.create(material=mat, body="precise-marker", author=self.user)
        page = self.client.get("/?q=precise-marker")
        self.assertContains(page, "批注命中")

    def test_other_lists_restore_their_own_routes(self):
        item = self.items[0]
        item.record_type = "publication"
        item.save()
        collection = MaterialCollection.objects.create(name="阅读", created_by=self.user)
        collection.materials.add(item)
        RecentMaterialAccess.objects.create(user=self.user, material=item)
        StarredMaterial.objects.create(user=self.user, material=item)
        for url in (
            "/workspace/starred/?q=tactile",
            "/workspace/recent/?tab=personal",
            "/publications/?sort=title",
            f"/collections/{collection.pk}/",
        ):
            with self.subTest(url=url):
                page = self.client.get(url)
                link = re.search(rf'href="(/materials/{item.pk}/[^"]*)"', page.content.decode())[1]
                back = self.back_link(unescape(link))
                self.assertEqual(urlsplit(back).path, urlsplit(url).path)
                self.assertContains(self.client.get(back, follow=True), 'id="result-target"', count=1)
