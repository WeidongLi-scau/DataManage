"""Opaque-box E2E tests for F6: Access Control & Account/Group Isolation."""

from __future__ import annotations

import io
import unittest
import zipfile

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
    make_text_bytes,
)

ensure_e2e_django()


class F6IsolationTests(unittest.TestCase):
    """Category-partition (Tier 1) and boundary/error-path (Tier 2) E2E tests for F6."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.superuser = SeedFactory.create_user(
            "f6_super",
            password=DEFAULT_E2E_PASSWORD,
            is_superuser=True,
            first_name="超",
            last_name="王",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "f6_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="李",
            must_change_password=False,
        )
        cls.owner_a = SeedFactory.create_user(
            "f6_owner_a",
            password=DEFAULT_E2E_PASSWORD,
            first_name="甲",
            last_name="张",
            must_change_password=False,
        )
        cls.peer_a = SeedFactory.create_user(
            "f6_peer_a",
            password=DEFAULT_E2E_PASSWORD,
            first_name="乙",
            last_name="张",
            must_change_password=False,
        )
        cls.manager_a = SeedFactory.create_user(
            "f6_manager_a",
            password=DEFAULT_E2E_PASSWORD,
            first_name="负",
            last_name="赵",
            must_change_password=False,
        )
        cls.member_b = SeedFactory.create_user(
            "f6_member_b",
            password=DEFAULT_E2E_PASSWORD,
            first_name="丙",
            last_name="陈",
            must_change_password=False,
        )
        cls.outsider = SeedFactory.create_user(
            "f6_outsider",
            password=DEFAULT_E2E_PASSWORD,
            first_name="外",
            last_name="周",
            must_change_password=False,
        )

        cls.public_group = SeedFactory.seed_public_group("F6 公共资料")
        cls.group_a = SeedFactory.create_group(
            "F6 私有组 A",
            members=[cls.owner_a, cls.peer_a],
            managers=[cls.manager_a],
            with_default_folder=True,
            created_by=cls.manager_a,
        )
        cls.group_b = SeedFactory.create_group(
            "F6 私有组 B",
            members=[cls.member_b],
            with_default_folder=True,
            created_by=cls.member_b,
        )
        cls.group_c = SeedFactory.create_group(
            "F6 私有组 C",
            members=[cls.owner_a],
            with_default_folder=True,
            created_by=cls.owner_a,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1: Category-Partition Tests (>= 5)
    # ------------------------------------------------------------------

    def test_tier1_public_group_visible_to_all_active_users(self) -> None:
        pub_folder = SeedFactory.create_folder(self.public_group, "F6 公开目录", created_by=self.staff)
        pub_bytes = make_text_bytes("public group payload")
        pub_mat, _ = SeedFactory.create_material_with_version(
            title="F6 Public Visible Material",
            uploaded_by=self.owner_a,
            groups=[self.public_group],
            folder=pub_folder,
            file_name="public.txt",
            file_bytes=pub_bytes,
        )

        outsider_client = self.server.make_client()
        try:
            outsider_client.login(self.outsider.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            home = outsider_client.get("/", params={"q": "F6 Public Visible Material"})
            self.assertEqual(home.status_code, 200)
            self.assertIn("F6 Public Visible Material", home.text)

            detail = outsider_client.get(f"/materials/{pub_mat.pk}/")
            self.assertEqual(detail.status_code, 200)

            dl = outsider_client.get(f"/materials/{pub_mat.pk}/download/")
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.content, pub_bytes)

            proj = outsider_client.get(f"/projects/{self.public_group.pk}/")
            self.assertEqual(proj.status_code, 200)
            self.assertIn(self.public_group.name, proj.text)

            files = outsider_client.get(f"/projects/{self.public_group.pk}/files/")
            self.assertEqual(files.status_code, 200)

            # Non-member cannot create folders in public group
            create_folder = outsider_client.post(
                f"/projects/{self.public_group.pk}/folders/new/",
                data={"name": "Unauthorized Public Subfolder"},
                csrf_from=f"/projects/{self.public_group.pk}/files/",
            )
            self.assertEqual(create_folder.status_code, 404)
        finally:
            outsider_client.close()

    def test_tier1_private_group_isolated_to_members_and_managers(self) -> None:
        folder_a = SeedFactory.create_folder(self.group_a, "F6 A专属目录", created_by=self.manager_a)
        priv_bytes = make_text_bytes("private group A payload")
        priv_mat, _ = SeedFactory.create_material_with_version(
            title="F6 Private A Secret Doc",
            uploaded_by=self.owner_a,
            groups=[self.group_a],
            folder=folder_a,
            file_name="secret_a.txt",
            file_bytes=priv_bytes,
        )

        for allowed_user in (self.peer_a, self.manager_a):
            c = self.server.make_client()
            try:
                c.login(allowed_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
                self.assertIn(
                    "F6 Private A Secret Doc",
                    c.get("/", params={"q": "F6 Private A Secret Doc"}).text,
                )
                self.assertEqual(c.get(f"/projects/{self.group_a.pk}/").status_code, 200)
                self.assertEqual(c.get(f"/materials/{priv_mat.pk}/download/").content, priv_bytes)
            finally:
                c.close()

        b_client = self.server.make_client()
        try:
            b_client.login(self.member_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            home = b_client.get("/", params={"q": "F6 Private A Secret Doc"})
            self.assertEqual(home.status_code, 200)
            self.assertIn("0 项资料", home.text)
            self.assertNotIn('class="material-card"', home.text)
            results_before_relax = home.text.split('class="results-section"')[1].split('class="empty-relax-row"')[0]
            self.assertNotIn("F6 Private A Secret Doc", results_before_relax)

            projects = b_client.get("/projects/")
            self.assertEqual(projects.status_code, 200)
            self.assertNotIn(self.group_a.name, projects.text)
            self.assertEqual(b_client.get(f"/projects/{self.group_a.pk}/").status_code, 404)
        finally:
            b_client.close()

    def test_tier1_collection_never_grants_access_beyond_material_groups(self) -> None:
        shared_col = SeedFactory.create_collection(
            "F6 跨组集合",
            groups=[self.group_a, self.group_b],
            created_by=self.staff,
        )
        mat_a, _ = SeedFactory.create_material_with_version(
            title="F6 Col Visible A",
            uploaded_by=self.owner_a,
            groups=[self.group_a],
            file_name="col_a.txt",
            file_bytes=make_text_bytes("col a"),
            collections=[shared_col],
        )
        mat_b, _ = SeedFactory.create_material_with_version(
            title="F6 Col Hidden B Only",
            uploaded_by=self.member_b,
            groups=[self.group_b],
            file_name="col_b.pdf",
            file_bytes=make_pdf_bytes("col b secret"),
            collections=[shared_col],
        )

        a_client = self.server.make_client()
        try:
            a_client.login(self.peer_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            filtered = a_client.get("/", params={"collection": str(shared_col.pk)})
            self.assertEqual(filtered.status_code, 200)
            self.assertIn("F6 Col Visible A", filtered.text)
            self.assertNotIn("F6 Col Hidden B Only", filtered.text)

            self.assertEqual(a_client.get(f"/materials/{mat_a.pk}/").status_code, 200)
            self.assertEqual(a_client.get(f"/materials/{mat_b.pk}/").status_code, 404)
            self.assertEqual(a_client.get(f"/materials/{mat_b.pk}/download/").status_code, 404)
            self.assertEqual(a_client.get(f"/materials/{mat_b.pk}/preview/content/").status_code, 404)
        finally:
            a_client.close()

    def test_tier1_non_uploader_isolation_within_shared_group(self) -> None:
        from library.models import MaterialVersion

        folder_a = SeedFactory.create_folder(self.group_a, "F6 Peer Isolation Dir", created_by=self.owner_a)
        other_folder_a = SeedFactory.create_folder(self.group_a, "F6 Peer Move Target", created_by=self.owner_a)
        pdf_bytes = make_pdf_bytes("Owner PDF")
        mat, ver1 = SeedFactory.create_material_with_version(
            title="F6 Owner Protected Material",
            uploaded_by=self.owner_a,
            groups=[self.group_a],
            folder=folder_a,
            file_name="owner_doc.pdf",
            file_bytes=pdf_bytes,
            status=MaterialVersion.Status.FAILED,
        )
        deleted_mat, _ = SeedFactory.create_material_with_version(
            title="F6 Owner Deleted Material",
            uploaded_by=self.owner_a,
            groups=[self.group_a],
            file_name="deleted_doc.txt",
            file_bytes=make_text_bytes("deleted"),
        )

        owner_client = self.server.make_client()
        peer_client = self.server.make_client()
        try:
            owner_client.login(self.owner_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            owner_client.post(
                f"/materials/{deleted_mat.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{deleted_mat.pk}/",
            )

            peer_client.login(self.peer_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            detail = peer_client.get(f"/materials/{mat.pk}/")
            self.assertEqual(detail.status_code, 200)
            self.assertNotIn("编辑资料信息", detail.text)
            self.assertNotIn("替换文件", detail.text)
            self.assertNotIn("移动到文件夹", detail.text)
            self.assertNotIn("data-open-delete-dialog", detail.text)

            # edit / replace / delete -> 302 + error flash
            edit_get = peer_client.get(f"/materials/{mat.pk}/edit/", allow_redirects=False)
            self.assertEqual(edit_get.status_code, 302)
            self.assertEqual(edit_get.headers.get("Location"), f"/materials/{mat.pk}/")
            self.assertIn(
                "只有上传者、分组编辑者或管理员可以编辑该资料。",
                peer_client.get(f"/materials/{mat.pk}/").text,
            )

            edit_post = peer_client.post(
                f"/materials/{mat.pk}/edit/",
                data={"record_type": "material", "title": "Hijacked"},
                allow_redirects=False,
                csrf_from="/",
            )
            self.assertEqual(edit_post.status_code, 302)
            mat.refresh_from_db()
            self.assertEqual(mat.title, "F6 Owner Protected Material")

            rep_post = peer_client.post_multipart(
                f"/materials/{mat.pk}/replace/",
                files={"file": ("hijack.pdf", make_pdf_bytes("hijack"), "application/pdf")},
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(rep_post.status_code, 302)
            self.assertIn(
                "只有上传者、分组编辑者或管理员可以替换文件。",
                peer_client.get(f"/materials/{mat.pk}/").text,
            )

            del_post = peer_client.post(
                f"/materials/{mat.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/",
            )
            self.assertEqual(del_post.status_code, 302)
            self.assertEqual(del_post.headers.get("Location"), "/")
            self.assertIn("只有上传者或管理员可以移入回收站。", peer_client.get("/").text)
            mat.refresh_from_db()
            self.assertIsNone(mat.deleted_at)

            # move / retry / restore_version / restore_material / bulk mutations -> 404
            self.assertEqual(
                peer_client.post(
                    "/materials/move/",
                    data={"materials": [str(mat.pk)], "target_folder": str(other_folder_a.pk)},
                    csrf_from="/",
                ).status_code,
                404,
            )
            self.assertEqual(
                peer_client.post(
                    f"/materials/{mat.pk}/versions/{ver1.pk}/retry/",
                    data={},
                    csrf_from=f"/materials/{mat.pk}/",
                ).status_code,
                404,
            )
            self.assertEqual(
                peer_client.get(f"/materials/{mat.pk}/versions/{ver1.pk}/restore/").status_code,
                404,
            )
            self.assertEqual(
                peer_client.post(
                    f"/materials/{deleted_mat.pk}/restore/",
                    data={},
                    csrf_from="/",
                ).status_code,
                404,
            )
            self.assertEqual(
                peer_client.post(
                    "/materials/bulk/",
                    data={"materials": [str(mat.pk)], "action": "delete", "confirmed": "yes"},
                    csrf_from="/",
                ).status_code,
                404,
            )

            # bulk download succeeds for reader
            bulk_dl = peer_client.post(
                "/materials/bulk/",
                data={"materials": [str(mat.pk)], "action": "download"},
                csrf_from="/",
            )
            self.assertEqual(bulk_dl.status_code, 200)
            self.assertIn("application/zip", bulk_dl.headers.get("Content-Type", ""))
            with zipfile.ZipFile(io.BytesIO(bulk_dl.content)) as zf:
                self.assertEqual(len(zf.namelist()), 1)
        finally:
            owner_client.close()
            peer_client.close()

    def test_tier1_multigroup_material_access_until_last_shared_group_removed(self) -> None:
        mat, _ = SeedFactory.create_material_with_version(
            title="F6 Multi-Group Access",
            uploaded_by=self.owner_a,
            groups=[self.group_a, self.group_b],
            file_name="multi.txt",
            file_bytes=make_text_bytes("shared across A and B"),
        )

        b_client = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            b_client.login(self.member_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            self.assertEqual(b_client.get(f"/materials/{mat.pk}/").status_code, 200)

            # Remove group_a, keep group_b -> member_b still has access
            r1 = staff_client.post(
                f"/materials/{mat.pk}/edit/",
                data={
                    "record_type": "material",
                    "title": mat.title,
                    "groups": [str(self.group_b.pk)],
                },
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/edit/",
            )
            self.assertEqual(r1.status_code, 302)
            self.assertEqual(b_client.get(f"/materials/{mat.pk}/").status_code, 200)

            # Replace group_b with group_c -> member_b loses access (404)
            r2 = staff_client.post(
                f"/materials/{mat.pk}/edit/",
                data={
                    "record_type": "material",
                    "title": mat.title,
                    "groups": [str(self.group_c.pk)],
                },
                allow_redirects=False,
                csrf_from=f"/materials/{mat.pk}/edit/",
            )
            self.assertEqual(r2.status_code, 302)
            self.assertEqual(b_client.get(f"/materials/{mat.pk}/").status_code, 404)
            self.assertEqual(b_client.get(f"/materials/{mat.pk}/download/").status_code, 404)
        finally:
            b_client.close()
            staff_client.close()

    # ------------------------------------------------------------------
    # Tier 2: Boundary Value & Error Paths (>= 5)
    # ------------------------------------------------------------------

    def test_tier2_non_member_404_across_all_private_endpoints_and_anon_302(self) -> None:
        from library.models import UploadBatch

        folder_a = SeedFactory.create_folder(self.group_a, "F6 NonMember Probe Dir", created_by=self.owner_a)
        mat_a, ver_a = SeedFactory.create_material_with_version(
            title="F6 Private Probe Target",
            uploaded_by=self.owner_a,
            groups=[self.group_a],
            folder=folder_a,
            file_name="probe.pdf",
            file_bytes=make_pdf_bytes("private probe"),
        )
        batch_a = UploadBatch.objects.create(created_by=self.owner_a, title="F6 Probe Batch")

        outsider_mat, _ = SeedFactory.create_material_with_version(
            title="F6 Outsider Own Material",
            uploaded_by=self.outsider,
            groups=[self.group_c],
            file_name="own.txt",
            file_bytes=make_text_bytes("own"),
        )
        # Ensure outsider is in group_c for cross-material version_id check
        self.group_c.members.add(self.outsider)

        anon_client = self.server.make_client()
        out_client = self.server.make_client()
        try:
            # Unauthenticated redirects to /login/
            for route in (
                f"/materials/{mat_a.pk}/",
                f"/materials/{mat_a.pk}/download/",
                f"/projects/{self.group_a.pk}/",
                "/manage/",
                "/recycle-bin/",
            ):
                anon_resp = anon_client.get(route, allow_redirects=False)
                self.assertEqual(anon_resp.status_code, 302, f"Expected 302 for {route}")
                self.assertTrue(
                    anon_resp.headers.get("Location", "").startswith("/login/"),
                    f"Unexpected redirect for {route}: {anon_resp.headers.get('Location')}",
                )

            out_client.login(self.outsider.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # GET endpoints -> 404
            get_404_routes = [
                f"/materials/{mat_a.pk}/",
                f"/materials/{mat_a.pk}/download/",
                f"/materials/{mat_a.pk}/versions/{ver_a.pk}/download/",
                f"/materials/{mat_a.pk}/preview/",
                f"/materials/{mat_a.pk}/versions/{ver_a.pk}/preview/",
                f"/materials/{mat_a.pk}/preview/content/",
                f"/materials/{mat_a.pk}/versions/{ver_a.pk}/preview/content/",
                f"/materials/{mat_a.pk}/edit/",
                f"/materials/{mat_a.pk}/versions/{ver_a.pk}/restore/",
                f"/projects/{self.group_a.pk}/",
                f"/projects/{self.group_a.pk}/files/",
                f"/projects/{self.group_a.pk}/files/{folder_a.pk}/",
                f"/folders/{folder_a.pk}/download/",
                f"/batches/{batch_a.pk}/",
                # Cross-material version_id on outsider's own material -> 404
                f"/materials/{outsider_mat.pk}/versions/{ver_a.pk}/download/",
                f"/materials/{outsider_mat.pk}/versions/{ver_a.pk}/preview/",
                f"/materials/{outsider_mat.pk}/versions/{ver_a.pk}/preview/content/",
                f"/materials/{outsider_mat.pk}/versions/{ver_a.pk}/restore/",
            ]
            for route in get_404_routes:
                resp = out_client.get(route)
                self.assertEqual(resp.status_code, 404, f"Expected 404 for GET {route}")

            # POST endpoints -> 404
            post_404_routes = [
                (f"/materials/{mat_a.pk}/edit/", {"record_type": "material", "title": "x"}),
                (f"/materials/{mat_a.pk}/delete/", {}),
                (f"/materials/{mat_a.pk}/restore/", {}),
                (f"/materials/{mat_a.pk}/versions/{ver_a.pk}/retry/", {}),
                (f"/materials/{mat_a.pk}/versions/{ver_a.pk}/restore/", {}),
                (f"/projects/{self.group_a.pk}/folders/new/", {"name": "hack"}),
                (f"/projects/{self.group_a.pk}/folders/{folder_a.pk}/new/", {"name": "hack"}),
                (f"/projects/{self.group_a.pk}/folders/{folder_a.pk}/rename/", {"name": "hack"}),
                (f"/projects/{self.group_a.pk}/folders/{folder_a.pk}/move/", {"target_parent": ""}),
                (f"/projects/{self.group_a.pk}/folders/{folder_a.pk}/delete/", {}),
                ("/folders/batch/", {"folders": [str(folder_a.pk)], "action": "delete"}),
            ]
            for route, payload in post_404_routes:
                resp = out_client.post(route, data=payload, csrf_from="/")
                self.assertEqual(resp.status_code, 404, f"Expected 404 for POST {route}")
        finally:
            anon_client.close()
            out_client.close()

    def test_tier2_inactive_archive_group_revokes_member_access(self) -> None:
        ephemeral_group = SeedFactory.create_group(
            "F6 即将停用组",
            members=[self.owner_a],
            managers=[self.owner_a],
            with_default_folder=True,
            created_by=self.owner_a,
        )
        folder = SeedFactory.create_folder(ephemeral_group, "Sub", created_by=self.owner_a)
        mat, _ = SeedFactory.create_material_with_version(
            title="F6 Deactivated Group Doc",
            uploaded_by=self.owner_a,
            groups=[ephemeral_group],
            folder=folder,
            file_name="ephemeral.txt",
            file_bytes=make_text_bytes("ephemeral"),
        )

        client = self.server.make_client()
        try:
            client.login(self.owner_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(client.get(f"/materials/{mat.pk}/").status_code, 200)
            self.assertEqual(client.get(f"/projects/{ephemeral_group.pk}/").status_code, 200)

            ephemeral_group.is_active = False
            ephemeral_group.save(update_fields=["is_active"])

            self.assertEqual(client.get(f"/materials/{mat.pk}/").status_code, 404)
            self.assertEqual(client.get(f"/materials/{mat.pk}/download/").status_code, 404)
            self.assertEqual(client.get(f"/projects/{ephemeral_group.pk}/").status_code, 404)
            self.assertEqual(client.get(f"/projects/{ephemeral_group.pk}/files/").status_code, 404)
            inactive_search = client.get("/", params={"q": "F6 Deactivated Group Doc"})
            self.assertIn("0 项资料", inactive_search.text)
            self.assertNotIn('class="material-card"', inactive_search.text)
            inactive_before_relax = inactive_search.text.split('class="results-section"')[1].split(
                'class="empty-relax-row"'
            )[0]
            self.assertNotIn("F6 Deactivated Group Doc", inactive_before_relax)
        finally:
            client.close()

    def test_tier2_be02_staff_blocked_superuser_escalation_self_disable_restricted_groups(self) -> None:
        from django.contrib.auth import get_user_model

        from library.models import UserAccountState

        user_model = get_user_model()
        inactive_group = SeedFactory.create_group("F6 停用不可分配组", is_active=False)
        target_member = SeedFactory.create_user(
            "f6_target_member",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        target_member.archive_groups.add(self.public_group, inactive_group)

        staff_client = self.server.make_client()
        try:
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Superuser hidden from non-superuser staff list & 404 on edit/reset
            users_list = staff_client.get("/manage/users/")
            self.assertEqual(users_list.status_code, 200)
            self.assertNotIn(self.superuser.username, users_list.text)
            self.assertEqual(staff_client.get(f"/manage/users/{self.superuser.pk}/").status_code, 404)
            self.assertEqual(
                staff_client.post(
                    f"/manage/users/{self.superuser.pk}/",
                    data={"username": self.superuser.username, "is_active": "on"},
                    csrf_from="/manage/users/",
                ).status_code,
                404,
            )
            self.assertEqual(
                staff_client.get(f"/manage/users/{self.superuser.pk}/reset-password/").status_code,
                404,
            )
            self.assertEqual(
                staff_client.post(
                    f"/manage/users/{self.superuser.pk}/reset-password/",
                    data={},
                    csrf_from="/manage/users/",
                ).status_code,
                404,
            )

            # Cannot promote member to is_staff=True
            promote_resp = staff_client.post(
                f"/manage/users/{target_member.pk}/",
                data={
                    "username": target_member.username,
                    "first_name": "改",
                    "last_name": "测",
                    "email": "target@example.com",
                    "is_active": "on",
                    "is_staff": "on",
                    "archive_groups": [str(self.group_a.pk)],
                },
                allow_redirects=False,
                csrf_from=f"/manage/users/{target_member.pk}/",
            )
            self.assertEqual(promote_resp.status_code, 302)
            target_member.refresh_from_db()
            self.assertFalse(target_member.is_staff)
            # Preserved historical public/inactive group memberships
            self.assertIn(self.public_group, target_member.archive_groups.all())
            self.assertIn(inactive_group, target_member.archive_groups.all())

            # Cannot assign is_public or is_active=False group in POST
            for bad_group in (self.public_group, inactive_group):
                bad_assign = staff_client.post(
                    f"/manage/users/{target_member.pk}/",
                    data={
                        "username": target_member.username,
                        "is_active": "on",
                        "archive_groups": [str(bad_group.pk)],
                    },
                    csrf_from=f"/manage/users/{target_member.pk}/",
                )
                self.assertEqual(bad_assign.status_code, 200)

            # Cannot self-deactivate
            self_disable = staff_client.post(
                f"/manage/users/{self.staff.pk}/",
                data={
                    "username": self.staff.username,
                    "first_name": self.staff.first_name,
                    "last_name": self.staff.last_name,
                    "email": "",
                },
                csrf_from=f"/manage/users/{self.staff.pk}/",
            )
            self.assertEqual(self_disable.status_code, 200)
            self.assertIn("不能停用当前登录账户。", self_disable.text)
            self.assertTrue(user_model.objects.get(pk=self.staff.pk).is_active)

            # Cannot self-reset password
            self_reset = staff_client.post(
                f"/manage/users/{self.staff.pk}/reset-password/",
                data={},
                allow_redirects=False,
                csrf_from="/manage/users/",
            )
            self.assertEqual(self_reset.status_code, 302)
            self.assertEqual(self_reset.headers.get("Location"), "/account/")
            self.assertFalse(UserAccountState.objects.get(user=self.staff).must_change_password)
        finally:
            staff_client.close()

    def test_tier2_be01_collection_manager_preserves_unmanaged_vs_staff_removes_any(self) -> None:
        col = SeedFactory.create_collection(
            "F6 BE-01 集合",
            groups=[self.group_a, self.group_b],
            created_by=self.staff,
        )

        mgr_client = self.server.make_client()
        outsider_client = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            outsider_client.login(self.outsider.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(outsider_client.get(f"/manage/collections/{col.pk}/").status_code, 404)
            self.assertEqual(
                outsider_client.post(
                    f"/manage/collections/{col.pk}/",
                    data={"name": "Hijack"},
                    csrf_from="/manage/collections/",
                ).status_code,
                404,
            )

            # Non-staff manager_a edits collection -> unmanaged group_b is preserved
            mgr_client.login(self.manager_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            mgr_save = mgr_client.post(
                f"/manage/collections/{col.pk}/",
                data={
                    "name": "F6 BE-01 集合 (已更新)",
                    "description": "manager updated",
                    "groups": [str(self.group_a.pk)],
                    "is_active": "on",
                },
                allow_redirects=False,
                csrf_from=f"/manage/collections/{col.pk}/",
            )
            self.assertEqual(mgr_save.status_code, 302)
            col.refresh_from_db()
            self.assertEqual(
                set(col.groups.values_list("pk", flat=True)),
                {self.group_a.pk, self.group_b.pk},
            )

            # Staff can remove unmanaged group_b (BE-01) while keeping group_a
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            staff_save = staff_client.post(
                f"/manage/collections/{col.pk}/",
                data={
                    "name": col.name,
                    "description": col.description,
                    "groups": [str(self.group_a.pk)],
                    "is_active": "on",
                },
                allow_redirects=False,
                csrf_from=f"/manage/collections/{col.pk}/",
            )
            self.assertEqual(staff_save.status_code, 302)
            col.refresh_from_db()
            self.assertEqual(list(col.groups.values_list("pk", flat=True)), [self.group_a.pk])
        finally:
            mgr_client.close()
            outsider_client.close()
            staff_client.close()

    def test_tier2_admin_endpoints_return_404_for_regular_members(self) -> None:
        folder_a = SeedFactory.create_folder(self.group_a, "F6 Admin Route Probe", created_by=self.owner_a)
        cat = SeedFactory.create_category("F6 Admin Probe Cat")
        journal = SeedFactory.create_journal("F6 Admin Probe Journal")

        member_client = self.server.make_client()
        try:
            member_client.login(self.owner_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            rb_member = member_client.get("/recycle-bin/")
            self.assertEqual(rb_member.status_code, 200)
            self.assertNotIn('value="purge_materials"', rb_member.text)
            self.assertNotIn('value="purge_folder"', rb_member.text)

            admin_get_routes = [
                f"/folders/{folder_a.pk}/restore/",
                "/system/",
                "/manage/",
                "/manage/users/",
                f"/manage/users/{self.owner_a.pk}/",
                f"/manage/users/{self.peer_a.pk}/reset-password/",
                "/manage/groups/",
                f"/manage/groups/{self.group_a.pk}/",
                "/manage/categories/",
                f"/manage/categories/{cat.pk}/",
                "/manage/journals/",
                f"/manage/journals/{journal.pk}/",
            ]
            for route in admin_get_routes:
                resp = member_client.get(route)
                self.assertEqual(resp.status_code, 404, f"Expected 404 for member GET {route}")
        finally:
            member_client.close()


if __name__ == "__main__":
    unittest.main()
