from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from ..models import ArchiveGroup, Folder, FolderTemplate, GroupMembership, Material, MaterialVersion, UserAccountState
from ..services.material_ops import version_token_for_datetime


@override_settings(MEILI_ENABLED=False)
class ProjectFilesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user("files-member")
        cls.group = ArchiveGroup.objects.create(name="项目甲")
        cls.group.members.add(cls.member)
        cls.root = Folder.objects.create(group=cls.group, name="阶段汇报")
        cls.sub = Folder.objects.create(group=cls.group, name="中期", parent=cls.root)
        cls.source = ArchiveGroup.objects.create(name="私有来源")
        cls.hidden = Folder.objects.create(group=cls.source, name="不可见位置", is_locked=True)
        cls.url = reverse("project_files", args=[cls.group.pk])

    def setUp(self):
        self.client.force_login(self.member)

    def item(self, title, folder=None, **kwargs):
        item = Material.objects.create(uploaded_by=self.member, title=title, folder=folder, **kwargs)
        item.groups.add(self.group)
        if folder and folder.group_id != self.group.pk:
            item.groups.add(folder.group)
        return item

    def get(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200)
        return response

    def ids(self, **params):
        return [item.pk for item in self.get(**params).context["page_obj"]]

    def test_scope_partition_and_entry_points(self):
        default = Folder.objects.create(group=self.group, name="待整理资料")
        nested = Folder.objects.create(group=self.group, parent=default, name=default.name)
        other = Folder.objects.create(group=self.source, name=default.name)
        a, b, c, d = (
            self.item("未指定"),
            self.item("暂存", default),
            self.item("已归档", nested),
            self.item("共享", other),
        )
        self.item("回收站", deleted_at=timezone.now())
        self.item("其他项目").groups.set([self.source])
        self.item("已删除目录", Folder.objects.create(group=self.group, name="旧资料", deleted_at=timezone.now()))
        response = self.get()
        self.assertEqual(response.context["counts"], {"all": 4, "inbox": 2, "filed": 1, "shared": 1})
        self.assertCountEqual(self.ids(location="inbox"), [a.pk, b.pk])
        self.assertEqual(self.ids(location="filed"), [c.pk])
        self.assertEqual(self.ids(location="shared"), [d.pk])
        self.assertContains(response, "待整理资料 / 待整理资料")
        self.assertContains(response, "未指定文件夹")
        self.assertContains(
            response, f'name="expected_updated_at_{b.pk}" value="{version_token_for_datetime(b.updated_at)}"'
        )
        self.assertContains(self.client.get(reverse("folder_root", args=[self.group.pk])), self.url)
        self.assertContains(
            self.client.get(reverse("folder_browse", args=[self.group.pk, nested.pk])), f"{self.url}?folder={nested.pk}"
        )
        self.assertContains(self.client.get(reverse("project_detail", args=[self.group.pk])), self.url)
        self.source.members.add(self.member)
        projects = self.client.get(reverse("projects"))
        self.assertContains(projects, f"{self.url}?location=inbox")
        self.assertEqual(
            {g.pk: g.inbox_count for g in projects.context["groups"]}, {self.group.pk: 2, self.source.pk: 2}
        )

    def test_shared_paths_and_actions_require_source_access(self):
        shared = self.item("共享内容", self.hidden)
        response = self.get()
        self.assertContains(response, shared.title)
        self.assertNotContains(response, self.hidden.name)
        self.assertNotContains(response, self.source.name)
        self.assertContains(response, "来源目录受限")
        self.assertNotContains(response, 'name="materials"')
        self.assertEqual(self.ids(q=self.hidden.name), [])
        self.assertEqual(self.ids(lock="locked"), [])
        self.assertEqual(self.ids(lock="unlocked"), [])
        self.source.members.add(self.member)
        response = self.get()
        self.assertContains(response, "私有来源 / 不可见位置")
        self.assertContains(response, reverse("folder_browse", args=[self.source.pk, self.hidden.pk]))
        self.assertNotContains(response, 'name="materials"')

    def test_scoping_and_authentication(self):
        for folder in [self.hidden.pk, "xx", "9" * 200, "-1"]:
            self.assertEqual(self.client.get(self.url, {"folder": folder}).status_code, 404)
        self.assertEqual(self.client.get(reverse("project_files", args=[self.source.pk])).status_code, 404)
        self.assertContains(self.get(), "项目暂无资料")
        self.assertIn("no-store", self.get().headers["Cache-Control"])
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_no_selection_without_scripts_returns_to_files(self):
        response = self.client.post(reverse("move_materials"), {"project_files_group": self.group.pk}, follow=True)
        self.assertRedirects(response, self.url)
        self.assertContains(response, "请先选择至少一份可移动资料")

    def test_no_move_if_project_has_no_destination(self):
        group = ArchiveGroup.objects.create(name="新项目")
        group.members.add(self.member)
        item = self.item("尚未整理")
        item.groups.set([group])
        url = reverse("project_files", args=[group.pk])
        response = self.client.get(url)
        self.assertContains(response, "尚未整理")
        self.assertNotContains(response, 'name="materials"')
        self.assertContains(response, "暂无可移入的文件夹")
        Folder.objects.create(group=group, name="新建目录")
        self.assertContains(self.client.get(url), f'name="materials" value="{item.pk}"')

    def test_overview_and_directory_preview_share_permissions_and_folder_scope(self):
        template = FolderTemplate.objects.create(
            group=self.group, name="归档规则", structure_json=[{"name": self.root.name, "required": True}]
        )
        params = {"preview_template_id": template.pk}
        urls = [reverse(name, args=[self.group.pk]) for name in ("project_detail", "folder_root")]
        for url in urls:
            self.assertIsNone(self.client.get(url, params).context["template_preview"])
        self.group.managers.add(self.member)
        previews = [self.client.get(url, params).context["template_preview"] for url in urls]
        self.assertIsNotNone(previews[0])
        self.assertEqual(previews[0], previews[1])
        child = self.client.get(reverse("folder_browse", args=[self.group.pk, self.sub.pk]), params)
        self.assertNotEqual(previews[0], child.context["template_preview"])

    def test_directory_tree_and_material_locks(self):
        self.root.is_locked = True
        self.root.save()
        nested = self.item("来自上级", self.sub)
        direct = self.item("本级", self.root)
        locked = self.item("锁定资料", is_locked=True)
        free = self.item("可整理")
        response = self.get(lock="locked")
        self.assertContains(response, "上级目录锁定")
        self.assertContains(response, "资料锁定")
        self.assertNotContains(response, 'name="materials"')
        self.assertCountEqual(self.ids(lock="locked"), [direct.pk, nested.pk, locked.pk])
        self.assertEqual(self.ids(lock="unlocked"), [free.pk])
        self.assertCountEqual(self.ids(folder=self.root.pk), [direct.pk, nested.pk])
        self.assertEqual(self.ids(folder=self.root.pk, scope="direct"), [direct.pk])
        self.assertNotContains(self.get(), 'name="materials"')
        Folder.objects.create(group=self.group, name="开放目录")
        self.assertContains(self.get(), f'name="materials" value="{free.pk}"')
        GroupMembership.objects.create(user=self.member, group=self.group, role="viewer")
        self.assertNotContains(self.get(), 'name="materials"')

    def test_restricted_user_counts_exclude_secret_materials(self):
        self.source.sensitivity = "secret"
        self.source.save()
        self.member.is_staff = True
        self.member.save()
        UserAccountState.objects.update_or_create(
            user=self.member, defaults={"security_role": "auditor", "must_change_password": False}
        )
        self.item("保密资料", self.sub).groups.add(self.source)
        self.item("保密位置", self.hidden)
        self.item("普通资料")
        response = self.get()
        self.assertEqual(response.context["counts"]["all"], 1)
        self.assertNotContains(response, "保密")
        self.assertNotContains(response, 'name="materials"')

    def test_search_and_sort(self):
        a = self.item("Article", self.sub, record_type="publication", tags="中期,Alpha")
        b = self.item("B", self.root)
        a.current_version = MaterialVersion.objects.create(
            material=a,
            version_number=1,
            original_name="Draft42.pdf",
            original_file="paper.pdf",
            extension=".pdf",
            file_size=123,
            created_by=self.member,
            status="ready",
        )
        a.save()
        for query in ("中期", "阶段汇报 / 中期", "draft42", "ALPHA", "art\x00icle"):
            self.assertEqual(self.ids(q=query), [a.pk])
        self.assertEqual(self.ids(q="阶段汇报", record_type="publication"), [a.pk])
        self.assertEqual(self.ids(sort="title"), [a.pk, b.pk])
        self.assertEqual(self.ids(sort="-file_size"), [a.pk, b.pk])
        self.assertContains(self.get(), reverse("preview_material", args=[a.pk]))
        self.assertContains(self.get(), reverse("download_material", args=[a.pk]))
        self.assertContains(self.get(q="无匹配"), "没有符合条件的资料")

    def test_pagination_query_count_and_signed_return(self):
        self.item("文档 00", self.sub)
        params = {"q": "文档", "folder": self.root.pk, "sort": "title", "location": "filed"}
        self.get(**params)
        with CaptureQueriesContext(connection) as single:
            self.get(**params)
        for i in range(1, 27):
            self.item(f"文档 {i:02}", self.sub)
        with CaptureQueriesContext(connection) as many:
            response = self.get(**params)
        self.assertLessEqual(len(many), len(single) + 1)
        self.assertNotIn("extracted_text", " ".join(q["sql"] for q in many))
        self.assertContains(response, "下一页")
        second = self.get(**params, page=2, next="https://example.org")
        row = second.context["page_obj"][0]
        detail = reverse("material_detail", args=[row.pk])
        self.assertContains(second, f"{detail}?files={row.files_token}")
        back = self.client.get(detail, {"files": row.files_token}).context["files_back"]
        url = urlsplit(back)
        self.assertEqual(url.path, self.url)
        self.assertEqual(url.fragment, f"file-{row.pk}")
        self.assertEqual(parse_qs(url.query), {k: [str(v)] for k, v in dict(params, page=2).items()})
        self.assertIsNone(self.client.get(detail, {"files": row.files_token + "x"}).context["files_back"])
        other = reverse("material_detail", args=[response.context["page_obj"][0].pk])
        self.assertIsNone(self.client.get(other, {"files": row.files_token}).context["files_back"])
