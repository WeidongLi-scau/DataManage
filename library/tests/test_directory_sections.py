from urllib.parse import parse_qs

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ..models import ArchiveGroup, Folder, GroupMembership, Material
from ..services.material_ops import version_token_for_datetime


@override_settings(MEILI_ENABLED=False)
class DirectorySectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user("inbox-member")
        cls.peer = get_user_model().objects.create_user("inbox-peer")
        cls.group = ArchiveGroup.objects.create(name="资料整理")
        cls.group.members.add(cls.member)
        cls.source = ArchiveGroup.objects.create(name="来源受限项目")
        cls.source_root = Folder.objects.create(group=cls.source, name="内部文件夹")
        cls.source_folder = Folder.objects.create(group=cls.source, parent=cls.source_root, name="内部子目录")
        cls.url = reverse("folder_root", args=[cls.group.pk])

    def setUp(self):
        self.client.force_login(self.member)

    def material(self, title, *, folder=None, owner=None):
        item = Material.objects.create(title=title, uploaded_by=owner or self.member, folder=folder)
        item.groups.add(self.group)
        if folder and folder.group_id != self.group.pk:
            item.groups.add(folder.group)
        return item

    def test_inbox_only_includes_unfiled_and_direct_default_folder_items(self):
        inbox = Folder.objects.create(group=self.group, name="待整理资料")
        nested_inbox = Folder.objects.create(group=self.group, name=inbox.name, parent=inbox)
        child = Folder.objects.create(group=self.group, name="已分类", parent=inbox)
        other_inbox = Folder.objects.create(group=self.source, name=inbox.name)
        loose = self.material("未选目录")
        uploaded = self.material("根目录上传", folder=inbox)
        self.material("同名子目录资料", folder=nested_inbox)
        self.material("下级目录资料", folder=child)
        shared = self.material("外部共享", folder=other_inbox)
        wrong_group = self.material("其他项目资料")
        wrong_group.groups.set([self.source])

        response = self.client.get(self.url)
        self.assertEqual(response.context["unfiled_count"], 2)
        self.assertCountEqual(response.context["unfiled_page_obj"], [loose, uploaded])
        self.assertEqual(list(response.context["cross_materials"]), [shared])
        self.assertContains(response, "未指定文件夹")
        self.assertContains(response, "资料整理 / 待整理资料")
        self.assertContains(
            response,
            f'name="expected_updated_at_{uploaded.pk}" value="{version_token_for_datetime(uploaded.updated_at)}"',
        )
        self.assertContains(response, f'name="materials" value="{uploaded.pk}"')
        self.assertNotContains(response, "同名子目录资料")
        self.assertNotContains(response, "下级目录资料")
        self.assertNotContains(response, "其他项目资料")

    def test_shared_material_titles_remain_visible_but_paths_require_access(self):
        shared = self.material("经授权共享的资料", folder=self.source_folder)
        path_url = reverse("folder_browse", args=[self.source.pk, self.source_folder.pk])
        response = self.client.get(self.url)
        self.assertContains(response, shared.title)
        self.assertNotContains(response, self.source.name)
        self.assertNotContains(response, self.source_root.name)
        self.assertNotContains(response, self.source_folder.name)
        self.assertNotContains(response, path_url)
        self.assertNotContains(response, "当前目录为空")
        self.assertContains(response, "来源目录受限")

        self.source.members.add(self.member)
        response = self.client.get(self.url)
        self.assertContains(response, "来源受限项目 / 内部文件夹 / 内部子目录")
        self.assertContains(response, path_url)

        self.client.force_login(get_user_model().objects.create_user("inbox-admin", is_staff=True))
        self.assertContains(self.client.get(self.url), "来源受限项目 / 内部文件夹 / 内部子目录")

    def test_inbox_selection_uses_per_item_permissions_and_writable_targets(self):
        inbox = Folder.objects.create(group=self.group, name="待整理资料")
        locked = Folder.objects.create(group=self.group, name="冻结目录", is_locked=True)
        Folder.objects.create(group=self.group, name="继承锁定", parent=locked)
        target = Folder.objects.create(group=self.group, name="可归档位置")
        own = self.material("可移动", folder=inbox)
        peer = self.material("仅供查阅", owner=self.peer)

        response = self.client.get(self.url)
        self.assertContains(response, f'name="materials" value="{own.pk}"')
        self.assertNotContains(response, f'name="materials" value="{peer.pk}"')
        self.assertContains(response, f'<option value="{target.pk}">{target.name}</option>')
        self.assertNotContains(response, "冻结目录 / 继承锁定")
        self.assertNotContains(response, f'<option value="{inbox.pk}">{inbox.name}</option>')
        self.assertContains(response, "全选本页可移动资料（1）")

        GroupMembership.objects.create(group=self.group, user=self.member, role=GroupMembership.Role.VIEWER)
        response = self.client.get(self.url)
        self.assertNotContains(response, 'name="materials"')
        self.assertNotContains(response, 'id="unfiled-target-folder"')
        self.assertNotContains(response, 'draggable="true"')
        self.assertContains(response, own.title)

    def test_inbox_with_no_writable_destination_keeps_read_access(self):
        inbox = Folder.objects.create(group=self.group, name="待整理资料")
        self.material("待指派目录", folder=inbox)
        response = self.client.get(self.url)
        self.assertContains(response, "待指派目录")
        self.assertContains(response, "暂无可移入的文件夹")
        self.assertNotContains(response, 'name="materials"')
        self.assertNotContains(response, 'id="unfiled-target-folder"')

    def test_shared_and_inbox_pagination_keep_each_other_and_folder_position(self):
        for index in range(31):
            Folder.objects.create(group=self.group, name=f"项目资料 {index:02d}")
        for index in range(21):
            self.material(f"待归档 {index:02d}")
            self.material(f"共享项 {index:02d}", folder=self.source_folder)
        params = {"folder_page": "2", "unfiled_page": "2", "cross_page": "2", "sort": "updated_at"}
        response = self.client.get(self.url, params)
        self.assertEqual(response.context["cross_page_obj"].paginator.count, 21)
        self.assertEqual([item.title for item in response.context["cross_materials"]], ["共享项 20"])
        self.assertEqual([item.title for item in response.context["unfiled_page_obj"]], ["待归档 20"])
        for prefix in ("folder", "unfiled", "cross"):
            key = f"{prefix}_page"
            query = parse_qs(response.context[f"{key}_base_query"])
            for name, value in params.items():
                if name != key:
                    self.assertEqual(query[name], [value])
            self.assertNotIn(key, query)
            self.assertContains(response, f"{key}=1")

    def test_query_count_is_independent_of_visible_row_count(self):
        self.source.members.add(self.member)
        self.material("一份待整理")
        self.material("一份共享", folder=self.source_folder)
        self.client.get(self.url)
        with CaptureQueriesContext(connection) as one:
            self.client.get(self.url)
        for index in range(10):
            self.material(f"待整理 {index:02d}")
            source_folder = Folder.objects.create(group=self.source, name=f"来源 {index:02d}", parent=self.source_root)
            self.material(f"共享 {index:02d}", folder=source_folder)
        with CaptureQueriesContext(connection) as many:
            self.client.get(self.url)
        self.assertLessEqual(len(many), len(one))
