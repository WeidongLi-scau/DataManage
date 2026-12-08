import json
from pathlib import Path
import re
import tempfile
from unittest.mock import MagicMock, patch
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from ..models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    UploadBatch,
    UserAccountState,
)
from ..services.search import search_materials, update_index_settings


def _extract_main_html(html: str) -> str:
    match = re.search(r"<main\b[^>]*>(.*?)</main>", html, re.S)
    return match.group(1) if match else html


def _assert_no_inline_csp_violations(test_case: TestCase, html: str, *, label: str) -> None:
    main_html = _extract_main_html(html)
    without_allowed_scripts = re.sub(
        r'<script\b[^>]*type=["\']application/json["\'][^>]*>.*?</script>',
        "",
        main_html,
        flags=re.S | re.I,
    )
    without_allowed_scripts = re.sub(
        r'<script\b[^>]*\bsrc=["\'][^"\']+["\'][^>]*>\s*</script>',
        "",
        without_allowed_scripts,
        flags=re.S | re.I,
    )
    test_case.assertNotRegex(main_html, r'\sstyle\s*=\s*["\']', msg=f"Inline style= found in {label}")
    test_case.assertNotRegex(main_html, r'\son[a-z]+\s*=\s*["\']', msg=f"Inline on*= handler found in {label}")
    test_case.assertNotRegex(
        without_allowed_scripts,
        r"<script\b",
        msg=f"Executable inline <script> found in {label}",
    )


class RecycleBinScalePaginationTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(
            username="rb_scale_staff",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.group_a = ArchiveGroup.objects.create(name="回收压测组A")
        self.group_b = ArchiveGroup.objects.create(name="回收压测组B")
        self.group_a.members.add(self.staff)
        self.group_b.members.add(self.staff)

    def _seed_deleted_materials(self, count: int, *, group=None, folder=None, title_prefix="已删资料"):
        group = group or self.group_a
        now = timezone.now()
        materials = Material.objects.bulk_create(
            [
                Material(
                    title=f"{title_prefix}-{idx:03d}",
                    uploaded_by=self.staff,
                    folder=folder,
                    deleted_at=now,
                    deleted_by=self.staff,
                )
                for idx in range(count)
            ]
        )
        through_model = Material.groups.through
        through_model.objects.bulk_create(
            [through_model(material_id=mat.pk, archivegroup_id=group.pk) for mat in materials]
        )
        versions = MaterialVersion.objects.bulk_create(
            [
                MaterialVersion(
                    material_id=mat.pk,
                    version_number=1,
                    original_name=f"file_{idx:03d}.txt",
                    extension=".txt",
                    content_type="text/plain",
                    file_size=128,
                    sha256=f"{idx:064x}",
                    created_by=self.staff,
                    status=MaterialVersion.Status.READY,
                )
                for idx, mat in enumerate(materials)
            ]
        )
        for mat, ver in zip(materials, versions, strict=True):
            mat.current_version_id = ver.pk
        Material.objects.bulk_update(materials, ["current_version"])
        return materials

    def test_recycle_bin_pagination_across_types_and_select_page_batch_cap(self):
        now = timezone.now()
        root_folders = []
        for idx in range(55):
            grp = self.group_b if idx == 0 else self.group_a
            f = Folder.objects.create(
                group=grp,
                name=f"已删目录-{idx:03d}",
                deleted_at=now,
                deletion_batch=uuid.uuid4() if idx == 1 else None,
                created_by=self.staff,
            )
            root_folders.append(f)
        # Nested child sharing deletion_batch must NOT appear as a root folder
        Folder.objects.create(
            group=self.group_a,
            parent=root_folders[1],
            name="子目录应合并显示",
            deleted_at=now,
            deletion_batch=root_folders[1].deletion_batch,
            created_by=self.staff,
        )
        self._seed_deleted_materials(205, group=self.group_a)

        self.client.force_login(self.staff)
        r_p1 = self.client.get(reverse("recycle_bin"))
        self.assertEqual(r_p1.status_code, 200)
        self.assertEqual(r_p1.context["all_material_count"], 205)
        self.assertEqual(r_p1.context["all_folder_count"], 55)
        self.assertEqual(len(r_p1.context["materials"]), 50)
        self.assertEqual(r_p1.context["page_obj"].paginator.num_pages, 5)
        self.assertTrue(r_p1.context["show_folders_section"])
        self.assertEqual(len(r_p1.context["folders"]), 50)
        self.assertEqual(r_p1.context["extra_folders_count"], 5)
        html_p1 = r_p1.content.decode()
        self.assertIn('<h2 id="deleted-materials-heading">已删除资料</h2>', html_p1)
        self.assertIn('href="?page=2"', html_p1)
        self.assertNotIn("?&amp;page=", html_p1)
        checkbox_ids = re.findall(r'name="materials"\s+value="(\d+)"', html_p1)
        self.assertEqual(len(checkbox_ids), 50)

        # Page 2 focuses on materials only (hides folder section)
        r_p2 = self.client.get(reverse("recycle_bin"), {"page": 2})
        self.assertEqual(r_p2.status_code, 200)
        self.assertFalse(r_p2.context["show_folders_section"])
        self.assertEqual(len(r_p2.context["folders"]), 0)
        self.assertEqual(len(r_p2.context["materials"]), 50)

        # Select-all on page 1 submits <= 200 items cleanly to recycle_bin_batch
        r_restore = self.client.post(
            reverse("recycle_bin_batch"),
            {"operation": "restore_materials", "materials": checkbox_ids},
        )
        self.assertRedirects(r_restore, reverse("recycle_bin"))
        self.assertEqual(Material.objects.filter(deleted_at__isnull=False).count(), 155)

        # type=materials page 4 shows remaining 5 items
        r_mat_p4 = self.client.get(reverse("recycle_bin"), {"type": "materials", "page": 4})
        self.assertEqual(r_mat_p4.status_code, 200)
        self.assertEqual(len(r_mat_p4.context["materials"]), 5)
        self.assertEqual(len(r_mat_p4.context["folders"]), 0)
        self.assertIn("type=materials&amp;page=3", r_mat_p4.content.decode())

        # type=folders page 2 shows remaining 5 root folders
        r_fld_p2 = self.client.get(reverse("recycle_bin"), {"type": "folders", "page": 2})
        self.assertEqual(r_fld_p2.status_code, 200)
        self.assertEqual(len(r_fld_p2.context["folders"]), 5)
        self.assertEqual(len(r_fld_p2.context["materials"]), 0)

        # When zero deleted materials remain, type=all paginates root folders
        Material.objects.filter(deleted_at__isnull=False).update(deleted_at=None, deleted_by=None)
        r_folder_only_p2 = self.client.get(reverse("recycle_bin"), {"page": 2})
        self.assertEqual(r_folder_only_p2.status_code, 200)
        self.assertTrue(r_folder_only_p2.context["show_folders_section"])
        self.assertEqual(len(r_folder_only_p2.context["folders"]), 5)

    def test_recycle_bin_search_group_nul_strip_and_csp(self):
        now = timezone.now()
        folder_b = Folder.objects.create(group=self.group_b, name="B组目录", deleted_at=now, created_by=self.staff)
        folder_a = Folder.objects.create(group=self.group_a, name="A组目录", deleted_at=now, created_by=self.staff)
        self._seed_deleted_materials(3, group=self.group_a, folder=folder_a, title_prefix="项目A测试")
        self._seed_deleted_materials(2, group=self.group_b, folder=folder_b, title_prefix="独立资料")

        self.client.force_login(self.staff)
        # Search by group name + NUL byte injection
        resp = self.client.get(reverse("recycle_bin"), {"q": "回收压测组B\x00"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["query"], "回收压测组B")
        self.assertEqual(resp.context["all_material_count"], 5)
        self.assertEqual(resp.context["all_folder_count"], 2)
        self.assertEqual(len(resp.context["materials"]), 2)
        self.assertEqual(len(resp.context["folders"]), 1)
        _assert_no_inline_csp_violations(self, resp.content.decode(), label="recycle_bin.html")


class ManagementTablesScaleTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.superuser = user_model.objects.create_superuser(
            username="mgmt_super",
            password="test-password-!2026",
            email="super@lab.edu",
        )
        UserAccountState.objects.create(user=self.superuser, must_change_password=False)

        self.staff = user_model.objects.create_user(
            username="mgmt_staff",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)

        self.col_manager = user_model.objects.create_user(
            username="col_mgr",
            password="test-password-!2026",
            is_staff=False,
        )
        UserAccountState.objects.create(user=self.col_manager, must_change_password=False)

        self.group_managed = ArchiveGroup.objects.create(name="量子物理组", description="主量子研究")
        self.group_managed.members.add(self.staff, self.col_manager)
        self.group_managed.managers.add(self.col_manager)

        self.group_other = ArchiveGroup.objects.create(name="光学工程组", description="非集合管理员所属")
        self.group_other.members.add(self.staff)

    def test_manage_users_pagination_server_search_boundaries_and_query_count(self):
        user_model = get_user_model()
        created_users = user_model.objects.bulk_create(
            [user_model(username=f"scale_user_{idx:03d}", email=f"u{idx:03d}@lab.edu") for idx in range(58)]
        )
        UserAccountState.objects.bulk_create(
            [UserAccountState(user=u, must_change_password=False) for u in created_users]
        )
        target_user = user_model.objects.create_user(
            username="zzz_target",
            password="test-password-!2026",
            first_name="明",
            last_name="张",
            email="zhangming_unique@lab.edu",
        )
        UserAccountState.objects.create(user=target_user, must_change_password=False)
        self.group_managed.members.add(target_user)

        self.client.force_login(self.staff)
        with CaptureQueriesContext(connection) as ctx:
            r_p1 = self.client.get(reverse("manage_users"))
        self.assertEqual(r_p1.status_code, 200)
        self.assertLessEqual(len(ctx), 10, msg=f"manage_users queries={len(ctx)}")
        self.assertEqual(len(r_p1.context["users"]), 50)
        self.assertEqual(r_p1.context["page_obj"].paginator.num_pages, 2)
        # Non-superuser staff must NOT see superuser
        all_non_super = user_model.objects.filter(is_superuser=False).count()
        self.assertEqual(r_p1.context["page_obj"].paginator.count, all_non_super)

        html_p1 = r_p1.content.decode()
        _assert_no_inline_csp_violations(self, html_p1, label="manage_users.html")
        self.assertIn('data-table-filter="manage-users-table"', html_p1)
        self.assertIn('data-server-query=""', html_p1)
        self.assertIn(f'data-total-count="{all_non_super}"', html_p1)
        self.assertIn('href="?page=2"', html_p1)

        # Page 2 renders remaining users including zzz_target
        r_p2 = self.client.get(reverse("manage_users"), {"page": 2})
        self.assertEqual(r_p2.status_code, 200)
        self.assertEqual(len(r_p2.context["users"]), all_non_super - 50)
        self.assertIn("zzz_target", r_p2.content.decode())

        # Cross-page server-side searches: email, Chinese Concat(last_name, first_name), group name
        for query in ("zhangming_unique@lab.edu", "张明", "量子物理组"):
            resp = self.client.get(reverse("manage_users"), {"q": query})
            self.assertEqual(resp.status_code, 200)
            usernames = [u.username for u in resp.context["users"]]
            self.assertIn("zzz_target", usernames, msg=f"Query {query!r} missed target user")
            self.assertIn(f'data-server-query="{query}"', resp.content.decode())

    def test_manage_groups_collections_categories_journals_pagination_search_and_boundaries(self):
        ArchiveGroup.objects.bulk_create(
            [ArchiveGroup(name=f"分组_{idx:03d}", description=f"描述_{idx:03d}") for idx in range(55)]
        )
        special_group = ArchiveGroup.objects.get(pk=self.group_managed.pk)
        special_group.managers.add(self.superuser)

        MaterialCategory.objects.bulk_create([MaterialCategory(name=f"分类_{idx:03d}") for idx in range(55)])
        Journal.objects.bulk_create(
            [
                Journal(
                    name=f"Journal_{idx:03d}",
                    normalized_name=f"journal_{idx:03d}",
                    abbreviation=f"J{idx:03d}",
                )
                for idx in range(55)
            ]
        )

        # Collections: 55 in group_managed, 5 in group_other
        managed_cols = MaterialCollection.objects.bulk_create(
            [
                MaterialCollection(name=f"集合_{idx:03d}", description=f"说明_{idx:03d}", created_by=self.staff)
                for idx in range(55)
            ]
        )
        col_through = MaterialCollection.groups.through
        col_through.objects.bulk_create(
            [col_through(materialcollection_id=c.pk, archivegroup_id=self.group_managed.pk) for c in managed_cols]
        )
        other_col = MaterialCollection.objects.create(name="光学机密集合", created_by=self.staff)
        other_col.groups.add(self.group_other)

        self.client.force_login(self.staff)

        # 1. manage_groups
        with CaptureQueriesContext(connection) as ctx_grp:
            r_grp = self.client.get(reverse("manage_groups"))
        self.assertEqual(r_grp.status_code, 200)
        self.assertLessEqual(len(ctx_grp), 10, msg=f"manage_groups queries={len(ctx_grp)}")
        self.assertEqual(len(r_grp.context["groups"]), 50)
        self.assertEqual(r_grp.context["page_obj"].paginator.num_pages, 2)
        _assert_no_inline_csp_violations(self, r_grp.content.decode(), label="manage_groups.html")

        r_grp_q = self.client.get(reverse("manage_groups"), {"q": "col_mgr"})
        self.assertEqual([g.name for g in r_grp_q.context["groups"]], ["量子物理组"])

        # 2. manage_collections (staff sees all, collection manager sees only group_managed)
        r_col_p2 = self.client.get(reverse("manage_collections"), {"page": 2})
        self.assertEqual(r_col_p2.status_code, 200)
        self.assertEqual(len(r_col_p2.context["collections"]), 6)
        _assert_no_inline_csp_violations(self, r_col_p2.content.decode(), label="manage_collections.html")

        r_col_q = self.client.get(reverse("manage_collections"), {"q": "集合_054"})
        self.assertEqual([c.name for c in r_col_q.context["collections"]], ["集合_054"])

        self.client.force_login(self.col_manager)
        r_col_mgr = self.client.get(reverse("manage_collections"), {"q": "光学机密集合"})
        self.assertEqual(r_col_mgr.status_code, 200)
        self.assertEqual(r_col_mgr.context["page_obj"].paginator.count, 0)

        # 3. manage_categories
        self.client.force_login(self.staff)
        r_cat_p1 = self.client.get(reverse("manage_categories"))
        self.assertEqual(r_cat_p1.status_code, 200)
        self.assertEqual(len(r_cat_p1.context["categories"]), 50)
        _assert_no_inline_csp_violations(self, r_cat_p1.content.decode(), label="manage_categories.html")
        r_cat_q = self.client.get(reverse("manage_categories"), {"q": "分类_054"})
        self.assertEqual([c.name for c in r_cat_q.context["categories"]], ["分类_054"])

        # 4. manage_journals
        r_jrn_p1 = self.client.get(reverse("manage_journals"))
        self.assertEqual(r_jrn_p1.status_code, 200)
        self.assertEqual(len(r_jrn_p1.context["journals"]), 50)
        _assert_no_inline_csp_violations(self, r_jrn_p1.content.decode(), label="manage_journals.html")
        r_jrn_q = self.client.get(reverse("manage_journals"), {"q": "J054"})
        self.assertEqual([j.name for j in r_jrn_q.context["journals"]], ["Journal_054"])

    def test_manage_audit_strips_nul_bytes_from_active_filters(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse("manage_audit"), {"q": "abc\x00def", "export": "csv"})
        self.assertEqual(resp.status_code, 200)
        log = AuditLog.objects.filter(action="audit.export").order_by("-pk").first()
        self.assertIsNotNone(log)
        self.assertEqual(log.details.get("filters", {}).get("q"), "abcdef")

        page_resp = self.client.get(reverse("manage_audit"), {"q": "xyz\x00123"})
        self.assertEqual(page_resp.status_code, 200)
        self.assertEqual(page_resp.context["filters"]["q"], "xyz123")
        self.assertNotIn("%00", page_resp.context["csv_export_query"])


class SearchScaleLimitsTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(
            username="search_staff",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = user_model.objects.create_user(
            username="search_member",
            password="test-password-!2026",
        )
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="规模检索组")
        self.group.members.add(self.staff, self.member)
        self.other_group = ArchiveGroup.objects.create(name="无权检索组")
        self.folder = Folder.objects.create(group=self.group, name="5200样本目录", created_by=self.staff)

    def test_meili_max_total_hits_setting_and_search_limit(self):
        self.assertEqual(settings.MEILI_MAX_TOTAL_HITS, 50000)
        mock_patch_resp = MagicMock()
        mock_patch_resp.json.return_value = {"taskUid": 1}
        mock_patch_resp.raise_for_status.return_value = None

        mock_post_resp = MagicMock()
        mock_post_resp.json.return_value = {"hits": []}
        mock_post_resp.raise_for_status.return_value = None

        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.patch", return_value=mock_patch_resp) as patch_mock,
            patch("library.search.requests.post", return_value=mock_post_resp) as post_mock,
        ):
            update_index_settings()
            self.assertEqual(patch_mock.call_args.kwargs["json"]["pagination"]["maxTotalHits"], 50000)
            search_materials(self.staff, "实验")
            self.assertEqual(post_mock.call_args.kwargs["json"]["limit"], 50000)

        with (
            override_settings(MEILI_ENABLED=True, MEILI_MAX_TOTAL_HITS=60000),
            patch("library.search.requests.patch", return_value=mock_patch_resp) as patch_mock,
            patch("library.search.requests.post", return_value=mock_post_resp) as post_mock,
        ):
            update_index_settings()
            self.assertEqual(patch_mock.call_args.kwargs["json"]["pagination"]["maxTotalHits"], 60000)
            search_materials(self.staff, "实验")
            self.assertEqual(post_mock.call_args.kwargs["json"]["limit"], 60000)

    def test_search_5200_hits_chunked_hydration_preserves_order_and_browse_safety(self):
        # Seed 5,200 accessible materials + 1 unauthorized material
        materials = Material.objects.bulk_create(
            [
                Material(
                    title=f"规模样本_{idx:04d}",
                    uploaded_by=self.staff,
                    folder=self.folder,
                )
                for idx in range(5200)
            ]
        )
        through_model = Material.groups.through
        through_model.objects.bulk_create(
            [through_model(material_id=mat.pk, archivegroup_id=self.group.pk) for mat in materials]
        )
        versions = MaterialVersion.objects.bulk_create(
            [
                MaterialVersion(
                    material_id=mat.pk,
                    version_number=1,
                    original_name=f"sample_{idx:04d}.txt",
                    extension=".txt",
                    content_type="text/plain",
                    file_size=64,
                    sha256=f"{idx:064x}",
                    created_by=self.staff,
                    status=MaterialVersion.Status.READY,
                )
                for idx, mat in enumerate(materials)
            ]
        )
        for mat, ver in zip(materials, versions, strict=True):
            mat.current_version_id = ver.pk
        Material.objects.bulk_update(materials, ["current_version"])

        forbidden = Material.objects.create(title="规模样本_越权", uploaded_by=self.staff)
        forbidden.groups.add(self.other_group)
        if connection.vendor == "postgresql":
            with connection.cursor() as cur:
                cur.execute(
                    "ANALYZE library_material, library_material_groups, library_materialversion, "
                    "library_folder, library_archivegroup;"
                )

        # Reverse order hits (5,201 IDs > 5,000 old cap and > 900 SQLite chunk cap)
        reverse_ids = [mat.pk for mat in reversed(materials)]
        hits = [{"id": forbidden.pk}, *[{"id": pk} for pk in reverse_ids]]
        mock_post_resp = MagicMock()
        mock_post_resp.json.return_value = {"hits": hits}
        mock_post_resp.raise_for_status.return_value = None

        with override_settings(MEILI_ENABLED=True), patch("library.search.requests.post", return_value=mock_post_resp):
            results = search_materials(self.member, "规模样本")
            self.assertEqual(len(results), 5200)
            self.assertEqual([item.pk for item in results], reverse_ids)

            self.client.force_login(self.member)
            # Home page 260 (20/page -> items 5181..5200)
            home_resp = self.client.get(reverse("home"), {"q": "规模样本", "page": 260})
            self.assertEqual(home_resp.status_code, 200)
            self.assertEqual(home_resp.context["page_obj"].paginator.count, 5200)
            self.assertEqual(len(home_resp.context["page_obj"].object_list), 20)

            # Directory browse with > 900 hits must NOT trigger SQLite variable overflow
            browse_resp = self.client.get(
                reverse("folder_browse", args=[self.group.pk, self.folder.pk]),
                {"q": "规模样本", "scope": "subtree", "page": 174},
            )
            self.assertEqual(browse_resp.status_code, 200)
            self.assertEqual(browse_resp.context["page_obj"].paginator.count, 5200)
            self.assertEqual(len(browse_resp.context["page_obj"].object_list), 10)

        # DB fallback path also paginates all 5,200 hits without truncation
        with override_settings(MEILI_ENABLED=False):
            self.client.force_login(self.member)
            db_resp = self.client.get(reverse("home"), {"q": "规模样本", "page": 260})
            self.assertEqual(db_resp.status_code, 200)
            self.assertEqual(db_resp.context["page_obj"].paginator.count, 5200)


class UploadQueueScaleAndResilienceTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.member = user_model.objects.create_user(
            username="up_member",
            password="test-password-!2026",
        )
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.other_user = user_model.objects.create_user(
            username="up_other",
            password="test-password-!2026",
        )
        UserAccountState.objects.create(user=self.other_user, must_change_password=False)
        self.staff = user_model.objects.create_user(
            username="up_staff",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="上传分片组")
        self.group.members.add(self.member, self.other_user, self.staff)
        self.category = MaterialCategory.objects.create(name="实验数据")

    def test_upload_page_renders_f14_controls_thresholds_and_zero_inline_styles(self):
        self.client.force_login(self.member)
        resp = self.client.get(reverse("upload"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        _assert_no_inline_csp_violations(self, html, label="upload.html")
        for expected in (
            'id="upload-submit-btn"',
            'id="retry-failed-uploads"',
            'id="upload-progress"',
            'data-max-batch-size-mb="1024"',
            'data-max-files="500"',
            'data-chunk-max-files="50"',
            'data-chunk-max-size-mb="200"',
            'data-chunk-concurrency="1"',
            'id="queue-batch-controls"',
            'id="batch-apply-category"',
            'id="batch-apply-tags"',
            'id="batch-apply-date"',
            'id="apply-batch-metadata"',
            'id="batch-metadata-status"',
            'id="upload-progress-meta"',
            'id="upload-chunk-status"',
            'id="upload-transferred"',
            'id="upload-speed"',
            'id="upload-eta"',
        ):
            self.assertIn(expected, html)

    def test_chunked_upload_reuses_owner_batch_id_and_aggregates_partial_failures(self):
        self.client.force_login(self.member)
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(MEDIA_ROOT=Path(tmpdir), DEV_SYNC_FILE_PROCESSING=True),
        ):
            # Chunk 1 creates unified UploadBatch
            with self.captureOnCommitCallbacks(execute=True):
                r1 = self.client.post(
                    reverse("upload"),
                    {
                        "files": [SimpleUploadedFile("chunk1.txt", b"chunk one content", content_type="text/plain")],
                        "relative_paths": json.dumps(["chunk1.txt"]),
                        "file_0_title": "分片一",
                        "file_0_category": str(self.category.pk),
                        "file_0_tags": "batch-tag",
                        "file_0_document_date": "2026-10-01",
                        "record_type": Material.RecordType.MATERIAL,
                        "groups": [self.group.pk],
                    },
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                    HTTP_ACCEPT="application/json",
                )
            self.assertEqual(r1.status_code, 200)
            p1 = r1.json()
            self.assertTrue(p1["ok"])
            batch_id = p1["batch_id"]
            self.assertEqual(UploadBatch.objects.count(), 1)

            # Chunk 2 appends to same UploadBatch with 1 failing file + 1 succeeding file
            from ..services import uploads as uploads_svc

            orig_create_version = uploads_svc.create_version

            def flaky_create_version(*, material, uploaded_file, user, version_number=1):
                if uploaded_file.name == "bad.txt":
                    raise OSError("simulated disk write failure")
                return orig_create_version(
                    material=material, uploaded_file=uploaded_file, user=user, version_number=version_number
                )

            with (
                patch("library.services.uploads.create_version", side_effect=flaky_create_version),
                self.captureOnCommitCallbacks(execute=True),
            ):
                r2 = self.client.post(
                    reverse("upload"),
                    {
                        "batch_id": str(batch_id),
                        "files": [
                            SimpleUploadedFile("bad.txt", b"broken", content_type="text/plain"),
                            SimpleUploadedFile("good.txt", b"good two", content_type="text/plain"),
                        ],
                        "relative_paths": json.dumps(["bad.txt", "good.txt"]),
                        "record_type": Material.RecordType.MATERIAL,
                        "groups": [self.group.pk],
                    },
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                    HTTP_ACCEPT="application/json",
                )
            self.assertEqual(r2.status_code, 200)
            p2 = r2.json()
            self.assertFalse(p2["ok"])
            self.assertTrue(p2["partial"])
            self.assertEqual(p2["batch_id"], batch_id)
            self.assertEqual(p2["success_count"], 1)
            self.assertEqual(p2["failed_count"], 1)
            self.assertEqual(UploadBatch.objects.count(), 1)

            # Chunk 3 retry appends recovered file to the exact same UploadBatch
            with self.captureOnCommitCallbacks(execute=True):
                r3 = self.client.post(
                    reverse("upload"),
                    {
                        "batch_id": str(batch_id),
                        "files": [SimpleUploadedFile("bad.txt", b"recovered", content_type="text/plain")],
                        "relative_paths": json.dumps(["bad.txt"]),
                        "record_type": Material.RecordType.MATERIAL,
                        "groups": [self.group.pk],
                    },
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                    HTTP_ACCEPT="application/json",
                )
            self.assertEqual(r3.status_code, 200)
            p3 = r3.json()
            self.assertTrue(p3["ok"])
            self.assertEqual(p3["batch_id"], batch_id)
            self.assertEqual(UploadBatch.objects.count(), 1)

            detail_resp = self.client.get(reverse("upload_batch_detail", args=[batch_id]))
            self.assertEqual(detail_resp.status_code, 200)
            self.assertEqual(detail_resp.context["total_count"], 4)
            self.assertEqual(detail_resp.context["ready_count"], 3)
            self.assertEqual(detail_resp.context["failed_count"], 1)

    def test_chunk_upload_rejects_foreign_or_invalid_batch_id_and_preserves_legacy_post(self):
        owner_batch = UploadBatch.objects.create(created_by=self.member, title="Owner Batch")
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(MEDIA_ROOT=Path(tmpdir), DEV_SYNC_FILE_PROCESSING=True),
        ):
            # Another member AND staff user cannot append to owner_batch
            for actor in (self.other_user, self.staff):
                self.client.force_login(actor)
                resp = self.client.post(
                    reverse("upload"),
                    {
                        "batch_id": str(owner_batch.pk),
                        "files": [SimpleUploadedFile("hijack.txt", b"x", content_type="text/plain")],
                        "record_type": Material.RecordType.MATERIAL,
                        "groups": [self.group.pk],
                    },
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                    HTTP_ACCEPT="application/json",
                )
                self.assertEqual(resp.status_code, 400)
                self.assertFalse(resp.json()["ok"])
            self.assertEqual(owner_batch.items.count(), 0)

            # Invalid/negative/nonexistent batch_id rejected
            self.client.force_login(self.member)
            for bad_id in ("abc", "0", "-5", "999999"):
                resp = self.client.post(
                    reverse("upload"),
                    {
                        "batch_id": bad_id,
                        "files": [SimpleUploadedFile("x.txt", b"x", content_type="text/plain")],
                        "record_type": Material.RecordType.MATERIAL,
                        "groups": [self.group.pk],
                    },
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                    HTTP_ACCEPT="application/json",
                )
                self.assertEqual(resp.status_code, 400)
                self.assertFalse(resp.json()["ok"])

            # Standard no-JS form POST without batch_id redirects 302 to /batches/<id>/
            legacy_resp = self.client.post(
                reverse("upload"),
                {
                    "files": [SimpleUploadedFile("legacy.txt", b"legacy ok", content_type="text/plain")],
                    "record_type": Material.RecordType.MATERIAL,
                    "groups": [self.group.pk],
                },
            )
            self.assertEqual(legacy_resp.status_code, 302)
            self.assertRegex(legacy_resp["Location"], r"^/batches/\d+/$")

    def test_upload_queue_js_css_and_table_filter_expose_f14_and_preserve_phase2_contracts(self):
        static_root = Path(__file__).resolve().parent.parent / "static" / "library"
        queue_js = (static_root / "js" / "upload-queue.js").read_text(encoding="utf-8")
        upload_css = (static_root / "css" / "upload.css").read_text(encoding="utf-8")
        table_filter_js = (static_root / "js" / "table-filter.js").read_text(encoding="utf-8")

        for token in (
            "planChunks",
            "batch_id",
            "apply-batch-metadata",
            "__clear__",
            '"offline"',
            '"online"',
            "formatSpeed",
            "formatEta",
            "is-queue-empty",
            "retry-failed-uploads",
            "syncSingleParsedTitle",
            "fitTitle",
            "重名文件",
            "空文件",
        ):
            self.assertIn(token, queue_js)

        for token in (".queue-batch-bar", ".upload-progress-meta", ".file-metadata-row.is-paused", "forced-colors"):
            self.assertIn(token, upload_css)

        self.assertIn("serverQuery", table_filter_js)
        self.assertIn("data-table-filter", table_filter_js)
