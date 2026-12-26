"""Browser form contracts and persisted state for project inventory round trips."""

from html import unescape
import re
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.core import signing
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from library.models import ArchiveGroup, AuditLog, Folder, Material, MaterialVersion, Notification


class InventoryNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("technician")
        cls.peer = get_user_model().objects.create_user("reader")
        cls.group = ArchiveGroup.objects.create(name="成像实验室")
        cls.group.members.add(cls.owner, cls.peer)
        cls.target = Folder.objects.create(group=cls.group, name="实验记录")
        cls.folder = Folder.objects.create(group=cls.group, name="待整理资料")
        cls.items = []
        for number in range(1, 28):
            item = Material.objects.create(title=f"标定 {number:02}", uploaded_by=cls.owner, tags="测量 A+B & #3")
            item.groups.add(cls.group)
            item.current_version = MaterialVersion.objects.create(
                material=item,
                created_by=cls.owner,
                version_number=1,
                original_name=f"sensor_{number:02}.txt",
                original_file="camera.txt",
                file_size=number,
            )
            item.save()
            cls.items.append(item)
        cls.files = reverse("project_files", args=[cls.group.pk])
        cls.move = reverse("move_materials")
        cls.query = {"location": "inbox", "q": "标定", "sort": "title", "page": 2}

    def setUp(self):
        self.client.force_login(self.owner)

    def link(self, response, label):
        for url, text in re.findall(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', response.content.decode(), re.S):
            if label in text:
                return unescape(url)
        self.fail(f"Missing link: {label}")

    def fields(self, response, *items):
        fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', response.content.decode()))
        fields.pop("csrfmiddlewaretoken", None)
        if items:
            fields["materials"] = [item.pk for item in items]
        return fields

    def check_return(self, url, query, anchor, count):
        response = self.client.get(url, follow=True)
        final = urlsplit(response.redirect_chain[-1][0] if response.redirect_chain else url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(final.path, self.files)
        self.assertEqual(parse_qs(final.query), {k: [str(v)] for k, v in query.items()})
        self.assertEqual(final.fragment, f"file-{anchor.pk}" if anchor else "")
        if anchor:
            self.assertContains(response, f'id="file-{anchor.pk}"')
        self.assertEqual(len(response.context["page_obj"]), count)
        self.assertNotRegex(response.content.decode(), r'name="materials"[^>]*checked')
        return response

    def test_cancel_empty_and_invalid_target_preserve_original_scope_not_destination(self):
        Material.objects.update(folder=self.folder)
        params = dict(
            self.query,
            folder=self.folder.pk,
            q="测量 A+B & #3",
            scope="direct",
            record_type="material",
            lock="unlocked",
        )
        page = self.client.get(self.files, params | {"next": "https://example.org"})
        empty = self.client.post(self.move, self.fields(page))
        self.assertEqual(empty.status_code, 302)
        self.assertContains(self.check_return(empty.url, params, self.items[-2], 2), "请先选择")
        preview = self.client.post(self.move, self.fields(page, self.items[-1]))
        self.check_return(self.link(preview, "取消"), params, self.items[-1], 2)
        invalid = self.client.post(self.move, self.fields(preview, self.items[-1]) | {"folder": ""})
        self.assertContains(invalid, "请选择目标文件夹")
        self.check_return(self.link(invalid, "取消"), params, self.items[-1], 2)
        self.assertEqual(Material.objects.filter(folder=self.folder).count(), 27)
        self.assertFalse(AuditLog.objects.filter(action="material.folder.move").exists())

    def test_detail_link_can_round_trip_across_a_rolling_upgrade(self):
        row = self.items[-1]
        detail_url = reverse("material_detail", args=[row.pk])
        salt = "library.project-files.v1"
        old_token = signing.dumps([self.owner.pk, row.pk, self.group.pk, self.query], salt=salt, compress=True)
        detail = self.client.get(detail_url, {"files": old_token})
        self.check_return(self.link(detail, "返回文件清单"), self.query, row, 2)
        page = self.client.get(self.files, self.query)
        token = page.context["page_obj"][1].files_token
        old_reader = signing.loads(token, salt=salt)
        self.assertEqual(len(old_reader), 4)
        self.assertEqual(old_reader[:3], [self.owner.pk, row.pk, self.group.pk])
        self.assertEqual(old_reader[3].get("page"), 2)

    def test_recheck_management_after_role_change_before_lock(self):
        from library.permissions import can_write_folder

        self.group.managers.add(self.peer)
        self.client.force_login(self.peer)
        item = self.items[-1]
        data = self.confirm_data(self.query, item)

        def step_down(user, folder):
            self.group.managers.remove(self.peer)
            return can_write_folder(user, folder)

        with patch("library.views.directories.can_write_folder", step_down):
            response = self.client.post(self.move, data)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Material.objects.filter(pk=item.pk, folder=None).exists())
        self.assertFalse(AuditLog.objects.filter(action="material.folder.move").exists())

    def test_cancel_relocates_after_sort_change_even_after_preview(self):
        page = self.client.get(self.files, self.query)
        row = self.items[-1]
        preview = self.client.post(self.move, self.fields(page, row))
        Material.objects.filter(pk=row.pk).update(title="标定 00")
        self.check_return(self.link(preview, "取消"), self.query | {"page": 1}, row, 25)
        detail = self.client.get(self.link(page, "标定 27"))
        self.check_return(self.link(detail, "返回文件清单"), self.query | {"page": 1}, row, 25)

    def test_expired_folder_omits_scope_and_detail_hides_revoked_project(self):
        row = self.items[-1]
        Material.objects.filter(pk=row.pk).update(folder=self.folder)
        page = self.client.get(self.files, self.query | {"folder": self.folder.pk, "scope": "direct"})
        detail_url = self.link(page, "标定 27")
        preview = self.client.post(self.move, self.fields(page, row))
        Material.objects.filter(pk=row.pk).update(folder=None)
        Folder.objects.filter(pk=self.folder.pk).update(deleted_at=timezone.now())
        self.check_return(self.link(preview, "取消"), self.query, row, 2)
        other = ArchiveGroup.objects.create(name="仍有授权")
        other.members.add(self.owner)
        row.groups.add(other)
        self.group.members.remove(self.owner)
        self.assertNotContains(self.client.get(detail_url), "返回文件清单")
        self.assertEqual(self.client.post(self.move, self.fields(page, row)).status_code, 404)

    def test_tab_local_origins_and_invalid_tokens_never_select_or_redirect_offsite(self):
        a = self.client.get(self.files, self.query)
        b = self.client.get(self.files, {"q": "标定 01"})
        first = self.client.post(self.move, self.fields(a, self.items[-2]))
        second = self.client.post(self.move, self.fields(b, self.items[0]))
        self.check_return(self.link(second, "取消"), {"q": "标定 01", "page": 1}, self.items[0], 1)
        self.check_return(self.link(first, "取消"), self.query, self.items[-2], 2)
        bad = self.fields(a) | {"files_origin": "https://example.org"}
        self.assertRedirects(self.client.post(self.move, bad), self.files)
        self.client.force_login(self.peer)
        self.assertRedirects(self.client.post(self.move, self.fields(a)), self.files)
        self.assertEqual(self.client.post(self.move, self.fields(a, self.items[-2])).status_code, 404)
        self.assertNotContains(self.client.get(self.link(first, "取消"), follow=True), "26–27 / 27")

    def confirm_data(self, params, *items):
        page = self.client.get(self.files, params)
        preview = self.client.post(self.move, self.fields(page, *items))
        self.assertEqual(preview.status_code, 200)
        return self.fields(preview, *items) | {"folder": self.target.pk}

    def continue_link(self, data):
        result = self.client.post(self.move, data)
        self.assertEqual(result.status_code, 302)
        self.assertEqual(urlsplit(result.url).path, reverse("folder_browse", args=[self.group.pk, self.target.pk]))
        directory = self.client.get(result.url)
        self.assertContains(directory, "历史版本保留")
        return self.link(directory, "返回清单继续整理")

    def assert_inbox(self, expected):
        projects = self.client.get(reverse("projects"))
        root = self.client.get(reverse("folder_root", args=[self.group.pk]))
        files = self.client.get(self.files)
        self.assertEqual(projects.context["groups"][0].inbox_count, expected)
        self.assertEqual(root.context["unfiled_count"], expected)
        self.assertEqual(files.context["counts"]["inbox"], expected)

    def test_continue_twice_clamps_last_page_preserves_versions_and_updates_counts(self):
        loose, direct = self.items[-2:]
        child = Folder.objects.create(group=self.group, parent=self.folder, name="一级")
        extra = Material.objects.create(title="已入目录", uploaded_by=self.peer, folder=child)
        extra.groups.add(self.group)
        Material.objects.filter(pk=direct.pk).update(folder=self.folder, lifecycle_status="archived")
        loose.current_version = MaterialVersion.objects.create(
            material=loose, created_by=self.owner, version_number=2, original_name="other.txt"
        )
        loose.save(update_fields=["current_version"])
        before = list(MaterialVersion.objects.order_by("pk").values())
        self.assert_inbox(27)
        back = self.continue_link(self.confirm_data(self.query, loose))
        self.check_return(back, self.query, direct, 1)
        self.assert_inbox(26)
        self.assertTrue(Material.objects.filter(pk=direct.pk, folder=self.folder).exists())
        back = self.continue_link(self.confirm_data(self.query, direct))
        self.check_return(back, self.query | {"page": 1}, self.items[24], 25)
        self.assert_inbox(25)
        self.assertEqual(Material.objects.filter(folder=self.target).count(), 2)
        self.assertTrue(Material.objects.filter(pk=direct.pk, lifecycle_status="archived").exists())
        self.assertEqual(list(MaterialVersion.objects.order_by("pk").values()), before)
        self.assertEqual(AuditLog.objects.filter(action="material.folder.move").count(), 2)
        self.assertFalse(Notification.objects.exists())
        self.client.force_login(self.peer)
        self.assert_inbox(25)
        self.assertEqual(self.client.get(self.files, {"location": "filed"}).context["counts"]["filed"], 3)

    def test_whole_page_and_empty_set_do_not_point_at_vanished_rows(self):
        back = self.continue_link(self.confirm_data(self.query, *self.items[-2:]))
        self.check_return(back, self.query | {"page": 1}, self.items[24], 25)
        params = {"q": "标定 01", "location": "inbox"}
        back = self.continue_link(self.confirm_data(params, self.items[0]))
        response = self.check_return(back, params | {"page": 1}, None, 0)
        self.assertContains(response, "没有符合条件的资料")

    def test_live_order_for_every_sort_and_destination_binding(self):
        for sort in ("title", "original_name", "-file_size", "file_size", "-updated_at"):
            with self.subTest(sort=sort):
                Material.objects.filter(folder=self.target).update(folder=None)
                params = {"sort": sort, "page": 2}
                page = self.client.get(self.files, params)
                row = page.context["page_obj"][0]
                preview = self.client.post(self.move, self.fields(page, row))
                result = self.client.post(self.move, self.fields(preview, row) | {"folder": self.target.pk})
                self.assertEqual(result.status_code, 302)
                target = self.client.get(result.url)
                back = self.link(target, "返回清单继续整理")
                current = {} if sort == "-updated_at" else {"sort": sort}
                self.check_return(back, current | {"page": 1 if not current else 2}, row, 25 if not current else 2)
                other_path = reverse("folder_browse", args=[self.group.pk, self.folder.pk])
                self.assertNotContains(
                    self.client.get(other_path + "?" + urlsplit(result.url).query), "返回清单继续整理"
                )
                self.client.force_login(self.peer)
                self.assertNotContains(self.client.get(result.url), "返回清单继续整理")
                self.client.force_login(self.owner)

    def test_concurrent_batch_requires_explicit_review_and_fresh_snapshot(self):
        a, b = self.items[-2:]
        data = self.confirm_data(self.query, a, b)
        Material.objects.filter(pk=b.pk).update(folder=self.folder, updated_at=timezone.now())
        with self.captureOnCommitCallbacks() as callbacks:
            conflict = self.client.post(self.move, data)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(callbacks, [])
        self.assertEqual([item.pk for item in conflict.context["materials"] if item.move_conflict], [b.pk])
        self.check_return(self.link(conflict, "取消"), self.query, a, 2)
        self.assertContains(conflict, "sensor_27.txt", status_code=409)
        self.assertContains(conflict, "已核对", status_code=409)
        retry = self.fields(conflict, a, b) | {"folder": self.target.pk}
        refused = self.client.post(self.move, retry)
        self.assertEqual(refused.status_code, 409)
        self.assertFalse(AuditLog.objects.filter(action="material.folder.move").exists())
        self.assertFalse(Material.objects.filter(folder=self.target).exists())
        retry["reviewed"] = "yes"
        self.check_return(self.continue_link(retry), self.query | {"page": 1}, self.items[24], 25)
        self.assertEqual(self.client.post(self.move, retry).status_code, 409)
        self.assertEqual(AuditLog.objects.filter(action="material.folder.move").count(), 2)
        self.assertEqual(Material.objects.filter(folder=self.target).count(), 2)
        self.assertEqual(Material.objects.filter(folder=None).count(), 25)
