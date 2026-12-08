"""Opaque-box E2E tests for Feature F4: Project Spaces, Hierarchical Folders & Batch Ops / ZIP."""

from __future__ import annotations

import io
import re
import unittest
import zipfile

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_text_bytes,
)

ensure_e2e_django()

from django.core.files.base import ContentFile  # noqa: E402
from django.db import transaction  # noqa: E402

from library.models import Folder, Material, MaterialVersion, StoredFile  # noqa: E402


class F4FoldersAndProjectsTests(unittest.TestCase):
    """Tier 1 & Tier 2 opaque-box tests for projects, folder trees, batch ops, and ZIP exports."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.member = SeedFactory.create_user(
            "f4_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="Folder",
            last_name="Member",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "f4_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            must_change_password=False,
        )
        cls.hidden_user = SeedFactory.create_user(
            "f4_hidden",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        cls.group_a = SeedFactory.create_group(
            "F4 Project Alpha",
            description="Alpha project space",
            members=[cls.member],
            managers=[cls.member],
        )
        cls.public_group = SeedFactory.seed_public_group("F4 Public Space")
        cls.hidden_group = SeedFactory.create_group(
            "F4 Hidden Omega",
            members=[cls.hidden_user],
            managers=[cls.hidden_user],
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1: Category-Partition Tests (5)
    # ------------------------------------------------------------------

    def test_f4_t1_project_list_detail_and_folder_browse_scopes(self) -> None:
        top = SeedFactory.create_folder(self.group_a, "BrowseTop", created_by=self.member)
        sub = SeedFactory.create_folder(self.group_a, "BrowseSub", parent=top, created_by=self.member)
        other_root = SeedFactory.create_folder(self.group_a, "BrowseOther", created_by=self.member)

        SeedFactory.create_material_with_version(
            title="ScopeToken_InTop",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=top,
            file_name="top.txt",
            file_bytes=make_text_bytes("ScopeToken top"),
        )
        SeedFactory.create_material_with_version(
            title="ScopeToken_InSub",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=sub,
            file_name="sub.txt",
            file_bytes=make_text_bytes("ScopeToken sub"),
        )
        SeedFactory.create_material_with_version(
            title="ScopeToken_InOther",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=other_root,
            file_name="other.txt",
            file_bytes=make_text_bytes("ScopeToken other"),
        )
        SeedFactory.create_material_with_version(
            title="Hidden_Omega_File",
            uploaded_by=self.hidden_user,
            groups=[self.hidden_group],
            file_name="hidden.txt",
            file_bytes=make_text_bytes("hidden"),
        )

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            projects_resp = client.get("/projects/", allow_redirects=False)
            self.assertEqual(projects_resp.status_code, 200)
            self.assertIn(self.group_a.name, projects_resp.text)
            self.assertIn(self.public_group.name, projects_resp.text)
            self.assertNotIn(self.hidden_group.name, projects_resp.text)

            detail_a = client.get(f"/projects/{self.group_a.pk}/", allow_redirects=False)
            self.assertEqual(detail_a.status_code, 200)
            self.assertIn(self.group_a.name, detail_a.text)
            self.assertEqual(client.get(f"/projects/{self.hidden_group.pk}/", allow_redirects=False).status_code, 404)

            root_view = client.get(f"/projects/{self.group_a.pk}/files/", allow_redirects=False)
            self.assertEqual(root_view.status_code, 200)
            self.assertIn("BrowseTop", root_view.text)

            # Scope: current vs subtree vs all
            scope_current = client.get(
                f"/projects/{self.group_a.pk}/files/{top.pk}/",
                params={"q": "ScopeToken", "scope": "current"},
                allow_redirects=False,
            )
            self.assertEqual(scope_current.status_code, 200)
            self.assertIn("ScopeToken_InTop", scope_current.text)
            self.assertNotIn("ScopeToken_InSub", scope_current.text)
            self.assertNotIn("ScopeToken_InOther", scope_current.text)

            scope_subtree = client.get(
                f"/projects/{self.group_a.pk}/files/{top.pk}/",
                params={"q": "ScopeToken", "scope": "subtree"},
                allow_redirects=False,
            )
            self.assertEqual(scope_subtree.status_code, 200)
            self.assertIn("ScopeToken_InTop", scope_subtree.text)
            self.assertIn("ScopeToken_InSub", scope_subtree.text)
            self.assertNotIn("ScopeToken_InOther", scope_subtree.text)

            scope_all = client.get(
                f"/projects/{self.group_a.pk}/files/{top.pk}/",
                params={"q": "ScopeToken", "scope": "all"},
                allow_redirects=False,
            )
            self.assertEqual(scope_all.status_code, 200)
            self.assertIn("ScopeToken_InTop", scope_all.text)
            self.assertIn("ScopeToken_InSub", scope_all.text)
            self.assertIn("ScopeToken_InOther", scope_all.text)
            self.assertNotIn("Hidden_Omega_File", scope_all.text)
        finally:
            client.close()

    def test_f4_t1_folder_create_rename_soft_delete_and_restore(self) -> None:
        client = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Create root folder
            client.get(f"/projects/{self.group_a.pk}/folders/new/")
            create_root = client.post(
                f"/projects/{self.group_a.pk}/folders/new/",
                data={"name": "LifecycleRoot", "description": "root desc"},
                allow_redirects=False,
            )
            self.assertEqual(create_root.status_code, 302)
            root_match = re.match(rf"^/projects/{self.group_a.pk}/files/(\d+)/$", create_root.headers["Location"])
            self.assertIsNotNone(root_match)
            assert root_match is not None
            root_id = int(root_match.group(1))
            root_folder = Folder.objects.get(pk=root_id)

            # Create child folder
            client.get(f"/projects/{self.group_a.pk}/folders/{root_id}/new/")
            create_child = client.post(
                f"/projects/{self.group_a.pk}/folders/{root_id}/new/",
                data={"name": "LifecycleChild", "description": "child desc"},
                allow_redirects=False,
            )
            self.assertEqual(create_child.status_code, 302)
            child_id = int(
                re.match(rf"^/projects/{self.group_a.pk}/files/(\d+)/$", create_child.headers["Location"]).group(1)
            )
            child_folder = Folder.objects.get(pk=child_id)

            # Rename child folder
            client.get(f"/projects/{self.group_a.pk}/folders/{child_id}/rename/")
            rename_resp = client.post(
                f"/projects/{self.group_a.pk}/folders/{child_id}/rename/",
                data={"name": "LifecycleRenamed", "description": "updated desc"},
                allow_redirects=False,
            )
            self.assertEqual(rename_resp.status_code, 302)
            child_folder.refresh_from_db()
            self.assertEqual(child_folder.name, "LifecycleRenamed")
            self.assertEqual(child_folder.description, "updated desc")

            mat, _ = SeedFactory.create_material_with_version(
                title="Lifecycle_Material_Inside_Child",
                uploaded_by=self.member,
                groups=[self.group_a],
                folder=child_folder,
                file_name="lc.txt",
                file_bytes=make_text_bytes("lc"),
            )

            # Soft-delete root folder -> hides subtree folders & materials
            client.get(f"/projects/{self.group_a.pk}/folders/{root_id}/delete/")
            del_resp = client.post(
                f"/projects/{self.group_a.pk}/folders/{root_id}/delete/",
                data={},
                allow_redirects=False,
            )
            self.assertEqual(del_resp.status_code, 302)
            self.assertEqual(del_resp.headers.get("Location"), f"/projects/{self.group_a.pk}/files/")

            root_folder.refresh_from_db()
            child_folder.refresh_from_db()
            mat.refresh_from_db()
            self.assertIsNotNone(root_folder.deleted_at)
            self.assertIsNotNone(child_folder.deleted_at)
            self.assertIsNotNone(mat.deleted_at)
            self.assertEqual(
                client.get(f"/projects/{self.group_a.pk}/files/{root_id}/", allow_redirects=False).status_code,
                404,
            )
            home_after_del = client.get("/", allow_redirects=False)
            self.assertEqual(home_after_del.status_code, 200)
            self.assertIn("资料检索", home_after_del.text)
            self.assertNotIn("Lifecycle_Material_Inside_Child", home_after_del.text)

            # Staff restores root folder -> child folder and material reappear
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            staff_client.get(f"/folders/{root_id}/restore/")
            restore_resp = staff_client.post(
                f"/folders/{root_id}/restore/",
                data={"name": "LifecycleRoot", "parent": ""},
                allow_redirects=False,
            )
            self.assertEqual(restore_resp.status_code, 302)
            root_folder.refresh_from_db()
            child_folder.refresh_from_db()
            mat.refresh_from_db()
            self.assertIsNone(root_folder.deleted_at)
            self.assertIsNone(child_folder.deleted_at)
            self.assertIsNone(mat.deleted_at)
            home_after_restore = client.get("/", allow_redirects=False)
            self.assertEqual(home_after_restore.status_code, 200)
            self.assertIn("Lifecycle_Material_Inside_Child", home_after_restore.text)
        finally:
            client.close()
            staff_client.close()

    def test_f4_t1_intra_project_folder_move_and_material_move(self) -> None:
        src_parent = SeedFactory.create_folder(self.group_a, "MoveSrcParent", created_by=self.member)
        moving_sub = SeedFactory.create_folder(self.group_a, "MovingSub", parent=src_parent, created_by=self.member)
        dst_parent = SeedFactory.create_folder(self.group_a, "MoveDstParent", created_by=self.member)

        mat_in_sub, ver_sub = SeedFactory.create_material_with_version(
            title="MatInMovingSub",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=moving_sub,
            file_name="insub.txt",
            file_bytes=make_text_bytes("sub payload"),
        )
        mat_direct, ver_direct = SeedFactory.create_material_with_version(
            title="MatDirectMove",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=src_parent,
            file_name="direct.txt",
            file_bytes=make_text_bytes("direct payload"),
        )

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Move folder intra-project
            client.get(f"/projects/{self.group_a.pk}/folders/{moving_sub.pk}/move/")
            fmove = client.post(
                f"/projects/{self.group_a.pk}/folders/{moving_sub.pk}/move/",
                data={"name": "MovingSub", "parent": str(dst_parent.pk)},
                allow_redirects=False,
            )
            self.assertEqual(fmove.status_code, 302)
            moving_sub.refresh_from_db()
            self.assertEqual(moving_sub.parent_id, dst_parent.pk)
            mat_in_sub.refresh_from_db()
            self.assertEqual(mat_in_sub.current_version_id, ver_sub.pk)

            # Move material intra-project (two-step: preview confirmation then confirmed="yes")
            mmove_preview = client.post(
                "/materials/move/",
                data={"materials": [str(mat_direct.pk)], "folder": str(dst_parent.pk)},
                csrf_from=f"/projects/{self.group_a.pk}/files/{src_parent.pk}/",
            )
            self.assertEqual(mmove_preview.status_code, 200)
            self.assertIn("确认移动资料", mmove_preview.text)

            mmove_ok = client.post(
                "/materials/move/",
                data={
                    "materials": [str(mat_direct.pk)],
                    "folder": str(dst_parent.pk),
                    "confirmed": "yes",
                },
                allow_redirects=False,
            )
            self.assertEqual(mmove_ok.status_code, 302)
            self.assertEqual(mmove_ok.headers.get("Location"), f"/projects/{self.group_a.pk}/files/{dst_parent.pk}/")

            mat_direct.refresh_from_db()
            self.assertEqual(mat_direct.folder_id, dst_parent.pk)
            self.assertEqual(mat_direct.current_version_id, ver_direct.pk)
        finally:
            client.close()

    def test_f4_t1_batch_folders_move_download_and_delete(self) -> None:
        f1 = SeedFactory.create_folder(self.group_a, "BatchRoot1", created_by=self.member)
        f1_child = SeedFactory.create_folder(self.group_a, "BatchChild1", parent=f1, created_by=self.member)
        f2 = SeedFactory.create_folder(self.group_a, "BatchRoot2", created_by=self.member)
        target = SeedFactory.create_folder(self.group_a, "BatchTarget", created_by=self.member)

        SeedFactory.create_material_with_version(
            title="BatchMat1",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=f1_child,
            file_name="b1.txt",
            file_bytes=make_text_bytes("b1 content"),
        )
        SeedFactory.create_material_with_version(
            title="BatchMat2",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=f2,
            file_name="b2.txt",
            file_bytes=make_text_bytes("b2 content"),
        )

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Without confirmed="yes", renders confirmation page (deduplicating f1 + f1_child)
            confirm_page = client.post(
                "/folders/batch/",
                data={"folders": [str(f1.pk), str(f1_child.pk), str(f2.pk)], "operation": "move"},
                csrf_from=f"/projects/{self.group_a.pk}/files/",
            )
            self.assertEqual(confirm_page.status_code, 200)
            self.assertIn("确认批量文件夹操作", confirm_page.text)

            # Confirmed batch move
            move_ok = client.post(
                "/folders/batch/",
                data={
                    "folders": [str(f1.pk), str(f2.pk)],
                    "operation": "move",
                    "parent": str(target.pk),
                    "confirmed": "yes",
                },
                allow_redirects=False,
            )
            self.assertEqual(move_ok.status_code, 302)
            self.assertEqual(move_ok.headers.get("Location"), f"/projects/{self.group_a.pk}/files/")
            f1.refresh_from_db()
            f2.refresh_from_db()
            self.assertEqual(f1.parent_id, target.pk)
            self.assertEqual(f2.parent_id, target.pk)

            # Batch download ZIP prefixes multiple roots with 目录<id>/
            dl_zip = client.post(
                "/folders/batch/",
                data={"folders": [str(f1.pk), str(f2.pk)], "operation": "download"},
                csrf_from=f"/projects/{self.group_a.pk}/files/{target.pk}/",
            )
            self.assertEqual(dl_zip.status_code, 200)
            self.assertEqual(dl_zip.headers.get("Content-Type"), "application/zip")
            with zipfile.ZipFile(io.BytesIO(dl_zip.content)) as zf:
                names = zf.namelist()
                self.assertIn(f"目录{f1.pk}/BatchRoot1/BatchChild1/b1.txt", names)
                self.assertIn(f"目录{f2.pk}/BatchRoot2/b2.txt", names)
                self.assertEqual(zf.read(f"目录{f1.pk}/BatchRoot1/BatchChild1/b1.txt"), b"b1 content")
                self.assertEqual(zf.read(f"目录{f2.pk}/BatchRoot2/b2.txt"), b"b2 content")

            # Batch delete soft-deletes selected subtrees
            del_ok = client.post(
                "/folders/batch/",
                data={"folders": [str(f1.pk), str(f2.pk)], "operation": "delete", "confirmed": "yes"},
                csrf_from=f"/projects/{self.group_a.pk}/files/{target.pk}/",
                allow_redirects=False,
            )
            self.assertEqual(del_ok.status_code, 302)
            f1.refresh_from_db()
            f1_child.refresh_from_db()
            f2.refresh_from_db()
            self.assertIsNotNone(f1.deleted_at)
            self.assertIsNotNone(f1_child.deleted_at)
            self.assertIsNotNone(f2.deleted_at)
        finally:
            client.close()

    def test_f4_t1_subtree_zip_download(self) -> None:
        top = SeedFactory.create_folder(self.group_a, "ZipTop", created_by=self.member)
        sub = SeedFactory.create_folder(self.group_a, "ZipSub", parent=top, created_by=self.member)
        SeedFactory.create_material_with_version(
            title="ZipFileTop",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=top,
            file_name="top_doc.txt",
            file_bytes=b"top-bytes-123",
        )
        SeedFactory.create_material_with_version(
            title="ZipFileSub",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=sub,
            file_name="sub_doc.txt",
            file_bytes=b"sub-bytes-456",
        )

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get(f"/folders/{top.pk}/download/", allow_redirects=False)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "application/zip")
            self.assertIn("no-store", resp.headers.get("Cache-Control", "").lower())
            self.assertIn("ZipTop.zip", resp.headers.get("Content-Disposition", ""))

            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                names = zf.namelist()
                self.assertIn("ZipTop/", names)
                self.assertIn("ZipTop/ZipSub/", names)
                self.assertEqual(zf.read("ZipTop/top_doc.txt"), b"top-bytes-123")
                self.assertEqual(zf.read("ZipTop/ZipSub/sub_doc.txt"), b"sub-bytes-456")
        finally:
            client.close()

    # ------------------------------------------------------------------
    # Tier 2: Boundary Value Analysis & Error Paths (5)
    # ------------------------------------------------------------------

    def test_f4_t2_duplicate_sibling_folder_case_insensitive_nfc_rejected(self) -> None:
        parent = SeedFactory.create_folder(self.group_a, "DupCheckParent", created_by=self.member)
        sibling = SeedFactory.create_folder(self.group_a, "OtherSibling", parent=parent, created_by=self.member)
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Create NFC "Café"
            client.get(f"/projects/{self.group_a.pk}/folders/{parent.pk}/new/")
            created = client.post(
                f"/projects/{self.group_a.pk}/folders/{parent.pk}/new/",
                data={"name": "Café"},
                allow_redirects=False,
            )
            self.assertEqual(created.status_code, 302)
            cafe_id = int(
                re.match(rf"^/projects/{self.group_a.pk}/files/(\d+)/$", created.headers["Location"]).group(1)
            )

            # Duplicate case-insensitive ("café") and NFD ("Cafe\u0301") rejected
            for dup_name in ("café", "Cafe\u0301"):
                dup = client.post(
                    f"/projects/{self.group_a.pk}/folders/{parent.pk}/new/",
                    data={"name": dup_name},
                )
                self.assertEqual(dup.status_code, 200)
                self.assertIn("同级目录已有相同名称", dup.text)

            # Rename sibling to "CAFÉ" rejected
            client.get(f"/projects/{self.group_a.pk}/folders/{sibling.pk}/rename/")
            dup_rename = client.post(
                f"/projects/{self.group_a.pk}/folders/{sibling.pk}/rename/",
                data={"name": "CAFÉ"},
            )
            self.assertEqual(dup_rename.status_code, 200)
            self.assertIn("目标位置已有同名文件夹", dup_rename.text)

            # Soft-delete original "Café" -> creating new "Café" succeeds
            client.post(f"/projects/{self.group_a.pk}/folders/{cafe_id}/delete/", data={}, allow_redirects=False)
            recreate = client.post(
                f"/projects/{self.group_a.pk}/folders/{parent.pk}/new/",
                data={"name": "Café"},
                allow_redirects=False,
            )
            self.assertEqual(recreate.status_code, 302)
        finally:
            client.close()

    def test_f4_t2_invalid_folder_names_rejected_and_160_boundary_succeeds(self) -> None:
        parent = SeedFactory.create_folder(self.group_a, "NameBoundsParent", created_by=self.member)
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            before_count = Folder.objects.filter(parent=parent).count()

            invalid_names = ["", "   ", ".", "..", "a/b", "a\\b", "a\x00b", "a\nb", "x" * 161]
            client.get(f"/projects/{self.group_a.pk}/folders/{parent.pk}/new/")
            for bad in invalid_names:
                resp = client.post(
                    f"/projects/{self.group_a.pk}/folders/{parent.pk}/new/",
                    data={"name": bad},
                )
                self.assertEqual(resp.status_code, 200, f"Expected 200 error for folder name {bad!r}")
                self.assertIn("名称须为 1–160 个字符", resp.text)

            self.assertEqual(Folder.objects.filter(parent=parent).count(), before_count)

            # Exact 160 chars succeeds
            ok_160 = client.post(
                f"/projects/{self.group_a.pk}/folders/{parent.pk}/new/",
                data={"name": "k" * 160},
                allow_redirects=False,
            )
            self.assertEqual(ok_160.status_code, 302)
            self.assertEqual(Folder.objects.filter(parent=parent).count(), before_count + 1)
        finally:
            client.close()

    def test_f4_t2_self_and_descendant_folder_move_cycle_prevented(self) -> None:
        parent = SeedFactory.create_folder(self.group_a, "CycleParent", created_by=self.member)
        child = SeedFactory.create_folder(self.group_a, "CycleChild", parent=parent, created_by=self.member)
        grandchild = SeedFactory.create_folder(self.group_a, "CycleGrand", parent=child, created_by=self.member)

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            client.get(f"/projects/{self.group_a.pk}/folders/{parent.pk}/move/")

            for bad_target in (parent.pk, grandchild.pk):
                resp = client.post(
                    f"/projects/{self.group_a.pk}/folders/{parent.pk}/move/",
                    data={"name": "CycleParent", "parent": str(bad_target)},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("不能移动到自身或自己的子文件夹", resp.text)
                parent.refresh_from_db()
                self.assertIsNone(parent.parent_id)

            batch_cycle = client.post(
                "/folders/batch/",
                data={
                    "folders": [str(parent.pk)],
                    "operation": "move",
                    "parent": str(grandchild.pk),
                    "confirmed": "yes",
                },
                csrf_from=f"/projects/{self.group_a.pk}/files/",
            )
            self.assertEqual(batch_cycle.status_code, 200)
            self.assertIn("不能移动到所选文件夹或其子目录", batch_cycle.text)
            parent.refresh_from_db()
            self.assertIsNone(parent.parent_id)
        finally:
            client.close()

    def test_f4_t2_cross_project_folder_and_material_move_gates(self) -> None:
        dual_manager = SeedFactory.create_user("f4_dual_mgr", is_staff=False, must_change_password=False)
        single_mgr_a = SeedFactory.create_user("f4_single_mgr_a", is_staff=False, must_change_password=False)
        member_a = SeedFactory.create_user("f4_only_a", is_staff=False, must_change_password=False)
        member_b = SeedFactory.create_user("f4_only_b", is_staff=False, must_change_password=False)

        grp_a = SeedFactory.create_group(
            "F4 Cross A", members=[member_a, dual_manager, single_mgr_a], managers=[dual_manager, single_mgr_a]
        )
        grp_b = SeedFactory.create_group(
            "F4 Cross B", members=[member_b, dual_manager, single_mgr_a], managers=[dual_manager]
        )

        folder_a = SeedFactory.create_folder(grp_a, "CrossSrcFolder", created_by=dual_manager)
        folder_b = SeedFactory.create_folder(grp_b, "CrossDstFolder", created_by=dual_manager)
        col_a = SeedFactory.create_collection("CrossColA", groups=[grp_a], created_by=dual_manager)

        mat_direct, _ = SeedFactory.create_material_with_version(
            title="CrossMoveMatDirect",
            uploaded_by=dual_manager,
            groups=[grp_a],
            folder=folder_a,
            collections=[col_a],
            file_name="cross_m.txt",
            file_bytes=make_text_bytes("cross material"),
        )
        folder_subtree = SeedFactory.create_folder(grp_a, "CrossSubtreeFolder", created_by=dual_manager)
        mat_in_folder, _ = SeedFactory.create_material_with_version(
            title="CrossMoveMatFolder",
            uploaded_by=dual_manager,
            groups=[grp_a],
            folder=folder_subtree,
            collections=[col_a],
            file_name="cross_f.txt",
            file_bytes=make_text_bytes("cross folder"),
        )

        mgr_client = self.server.make_client()
        dual_mgr_client = self.server.make_client()
        staff_client = self.server.make_client()
        a_client = self.server.make_client()
        b_client = self.server.make_client()
        try:
            mgr_client.login(single_mgr_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Single-group manager (not manager of target grp_b) cannot cross-project move materials or folders
            mgr_mat = mgr_client.post(
                "/materials/move/",
                data={
                    "materials": [str(mat_direct.pk)],
                    "folder": str(folder_b.pk),
                    "confirmed": "yes",
                    "authorization_confirmed": "yes",
                },
                csrf_from=f"/projects/{grp_a.pk}/files/{folder_a.pk}/",
            )
            self.assertEqual(mgr_mat.status_code, 200)
            self.assertIn("跨项目移动需要同时具备源项目与目标项目负责人权限，或由系统管理员操作", mgr_mat.text)

            mgr_fld = mgr_client.post(
                f"/projects/{grp_a.pk}/folders/{folder_subtree.pk}/move/",
                data={"name": "CrossSubtreeFolder", "parent": str(folder_b.pk), "authorization_confirmed": "yes"},
            )
            self.assertEqual(mgr_fld.status_code, 200)
            self.assertIn("跨项目移动需要管理员或双方项目负责人明确确认授权变化", mgr_fld.text)

            # Dual manager without authorization_confirmed="yes" is also rejected
            dual_mgr_client.login(dual_manager.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            dual_no_auth = dual_mgr_client.post(
                "/materials/move/",
                data={"materials": [str(mat_direct.pk)], "folder": str(folder_b.pk), "confirmed": "yes"},
                csrf_from=f"/projects/{grp_a.pk}/files/{folder_a.pk}/",
            )
            self.assertEqual(dual_no_auth.status_code, 200)
            self.assertIn("请明确确认后再操作", dual_no_auth.text)

            # Staff without authorization_confirmed="yes" rejected
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            no_auth_mat = staff_client.post(
                "/materials/move/",
                data={"materials": [str(mat_direct.pk)], "folder": str(folder_b.pk), "confirmed": "yes"},
                csrf_from=f"/projects/{grp_a.pk}/files/{folder_a.pk}/",
            )
            self.assertEqual(no_auth_mat.status_code, 200)
            self.assertIn("请明确确认后再操作", no_auth_mat.text)

            no_auth_fld = staff_client.post(
                f"/projects/{grp_a.pk}/folders/{folder_subtree.pk}/move/",
                data={"name": "CrossSubtreeFolder", "parent": str(folder_b.pk)},
            )
            self.assertEqual(no_auth_fld.status_code, 200)
            self.assertIn("需要管理员或双方项目负责人明确确认授权变化", no_auth_fld.text)

            # Batch folder cross-project move always rejected even for staff
            batch_cross = staff_client.post(
                "/folders/batch/",
                data={
                    "folders": [str(folder_subtree.pk)],
                    "operation": "move",
                    "parent": str(folder_b.pk),
                    "confirmed": "yes",
                },
                csrf_from=f"/projects/{grp_a.pk}/files/",
            )
            self.assertEqual(batch_cross.status_code, 200)
            self.assertIn("批量目录移动仅限同一项目", batch_cross.text)

            # Staff with authorization_confirmed="yes" succeeds -> replaces groups & clears collections
            ok_mat = staff_client.post(
                "/materials/move/",
                data={
                    "materials": [str(mat_direct.pk)],
                    "folder": str(folder_b.pk),
                    "confirmed": "yes",
                    "authorization_confirmed": "yes",
                },
                allow_redirects=False,
            )
            self.assertEqual(ok_mat.status_code, 302)

            ok_fld = staff_client.post(
                f"/projects/{grp_a.pk}/folders/{folder_subtree.pk}/move/",
                data={
                    "name": "CrossSubtreeFolder",
                    "parent": str(folder_b.pk),
                    "authorization_confirmed": "yes",
                },
                allow_redirects=False,
            )
            self.assertEqual(ok_fld.status_code, 302)

            mat_direct.refresh_from_db()
            mat_in_folder.refresh_from_db()
            folder_subtree.refresh_from_db()
            self.assertEqual(folder_subtree.group_id, grp_b.pk)
            self.assertEqual(list(mat_direct.groups.values_list("id", flat=True)), [grp_b.pk])
            self.assertEqual(list(mat_in_folder.groups.values_list("id", flat=True)), [grp_b.pk])
            self.assertEqual(mat_direct.collections.count(), 0)
            self.assertEqual(mat_in_folder.collections.count(), 0)

            # Member A loses access (404); Member B gains access (200)
            a_client.login(member_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            b_client.login(member_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(a_client.get(f"/materials/{mat_direct.pk}/", allow_redirects=False).status_code, 404)
            self.assertEqual(a_client.get(f"/materials/{mat_in_folder.pk}/", allow_redirects=False).status_code, 404)
            b_direct = b_client.get(f"/materials/{mat_direct.pk}/", allow_redirects=False)
            self.assertEqual(b_direct.status_code, 200)
            self.assertIn(mat_direct.title, b_direct.text)
            b_folder = b_client.get(f"/materials/{mat_in_folder.pk}/", allow_redirects=False)
            self.assertEqual(b_folder.status_code, 200)
            self.assertIn(mat_in_folder.title, b_folder.text)
        finally:
            mgr_client.close()
            dual_mgr_client.close()
            staff_client.close()
            a_client.close()
            b_client.close()

    def test_f4_t2_batch_limits_zip_disambiguation_and_2000_item_cap(self) -> None:
        dup_folder = SeedFactory.create_folder(self.group_a, "ZipDupFolder", created_by=self.member)
        m1, _ = SeedFactory.create_material_with_version(
            title="Dup1",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=dup_folder,
            file_name="report.txt",
            file_bytes=b"payload-one",
        )
        m2, _ = SeedFactory.create_material_with_version(
            title="Dup2",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=dup_folder,
            file_name="report.txt",
            file_bytes=b"payload-two",
        )
        m3, _ = SeedFactory.create_material_with_version(
            title="Dup3",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=dup_folder,
            file_name="Report.TXT",
            file_bytes=b"payload-three",
        )

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Method guards: /folders/batch/ GET->404, /materials/bulk/ GET->405, /materials/move/ GET->404
            self.assertEqual(client.get("/folders/batch/", allow_redirects=False).status_code, 404)
            self.assertEqual(client.get("/materials/bulk/", allow_redirects=False).status_code, 405)
            self.assertEqual(client.get("/materials/move/", allow_redirects=False).status_code, 404)

            # >100 folders rejected cleanly on /folders/batch/
            over_folders = client.post(
                "/folders/batch/",
                data={"folders": [str(i) for i in range(1, 102)], "operation": "delete", "confirmed": "yes"},
                csrf_from=f"/projects/{self.group_a.pk}/files/",
            )
            self.assertEqual(over_folders.status_code, 200)
            self.assertIn("请选择 1–100 个文件夹", over_folders.text)

            # >200 materials rejected cleanly on /materials/bulk/
            over_materials = client.post(
                "/materials/bulk/",
                data={"materials": [str(i) for i in range(1, 202)], "action": "download"},
                csrf_from="/",
            )
            self.assertEqual(over_materials.status_code, 200)
            self.assertIn("请先选择 1–200 份资料", over_materials.text)

            # ZIP filename collision disambiguation preserves all 3 payloads
            zip_resp = client.get(f"/folders/{dup_folder.pk}/download/", allow_redirects=False)
            self.assertEqual(zip_resp.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
                file_entries = [n for n in zf.namelist() if not n.endswith("/")]
                self.assertEqual(len(file_entries), 3)
                self.assertEqual(len({e.casefold() for e in file_entries}), 3)
                payloads = {zf.read(name) for name in file_entries}
                self.assertEqual(payloads, {b"payload-one", b"payload-two", b"payload-three"})
        finally:
            client.close()

        # >2000 items ZIP limit in dedicated isolated server
        with LiveE2EServer(isolated=True) as srv:
            u = SeedFactory.create_user("f4_2001_user", must_change_password=False)
            g = SeedFactory.create_group("F4 2001 Group", members=[u], managers=[u])
            big_folder = SeedFactory.create_folder(g, "TooManyZipItems", created_by=u)

            sf = StoredFile(sha256="a" * 64, file_size=5, content_type="text/plain")
            sf.file.save("a" * 64, ContentFile(b"hello"), save=False)
            sf.save()

            with transaction.atomic():
                mats = Material.objects.bulk_create(
                    [Material(title=f"Item {i}", folder=big_folder, uploaded_by=u) for i in range(2001)]
                )
                Material.groups.through.objects.bulk_create(
                    [Material.groups.through(material_id=m.pk, archivegroup_id=g.pk) for m in mats]
                )
                vers = MaterialVersion.objects.bulk_create(
                    [
                        MaterialVersion(
                            material=m,
                            version_number=1,
                            original_file=sf.file.name,
                            stored_file=sf,
                            original_name=f"f{i}.txt",
                            extension=".txt",
                            content_type="text/plain",
                            file_size=5,
                            sha256=sf.sha256,
                            status=MaterialVersion.Status.READY,
                            created_by=u,
                        )
                        for i, m in enumerate(mats)
                    ]
                )
                for m, v in zip(mats, vers, strict=True):
                    m.current_version_id = v.pk
                Material.objects.bulk_update(mats, ["current_version_id"], batch_size=500)

            big_client = srv.make_client()
            try:
                big_client.login(u.username, DEFAULT_E2E_PASSWORD, expect_success=True)
                no_redir = big_client.get(f"/folders/{big_folder.pk}/download/", allow_redirects=False)
                self.assertEqual(no_redir.status_code, 302)
                self.assertEqual(no_redir.headers.get("Location"), f"/projects/{g.pk}/files/{big_folder.pk}/")

                with_msg = big_client.get(f"/folders/{big_folder.pk}/download/")
                self.assertEqual(with_msg.status_code, 200)
                self.assertNotIn("/login/", with_msg.url)
                self.assertIn("目录打包超过 2000 份或 1 GB", with_msg.text)
            finally:
                big_client.close()


if __name__ == "__main__":
    unittest.main()
