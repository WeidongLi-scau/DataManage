import json
from unittest.mock import patch
import uuid

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from ..forms import ArchiveGroupForm, ManagedUserEditForm
from ..models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    PersonalAccessToken,
    UserAccountState,
)
from ..permissions import (
    accessible_collections,
    accessible_groups,
    accessible_materials,
    can_access_recycle_bin,
    can_manage_collection,
    can_manage_material,
    manageable_groups,
    managed_group_id_set,
    requires_public_exposure_confirmation,
    requires_public_upload_confirmation,
    visible_collection_id_set,
    visible_group_id_set,
)
from ..services.audit import (
    AUDIT_ACTION_GROUPS,
    AUDIT_ACTION_LABELS,
    build_audit_diff,
    scrub_sensitive_audit_value,
)
from ..services.folders import can_create, can_manage_folder

User = get_user_model()


def _verified_user(username: str, *, is_staff=False, is_superuser=False, is_active=True):
    user = User.objects.create_user(
        username=username,
        password="StrongPassword!123",
        is_staff=is_staff,
        is_superuser=is_superuser,
        is_active=is_active,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_material(title: str, uploaded_by, groups: list[ArchiveGroup], *, folder: Folder | None = None, deleted=False):
    mat = Material.objects.create(
        title=title,
        uploaded_by=uploaded_by,
        folder=folder,
        deleted_at=timezone.now() if deleted else None,
        deleted_by=uploaded_by if deleted else None,
    )
    mat.groups.set(groups)
    ver = MaterialVersion.objects.create(
        material=mat,
        version_number=1,
        original_file=SimpleUploadedFile("doc.txt", b"sample body"),
        original_name="doc.txt",
        extension=".txt",
        content_type="text/plain",
        file_size=11,
        sha256="b" * 64,
        status=MaterialVersion.Status.READY,
        created_by=uploaded_by,
    )
    mat.current_version = ver
    mat.save(update_fields=["current_version"])
    return mat, ver


class Batch2ManagerOption1AndAdminTests(TestCase):
    def setUp(self):
        self.superuser = _verified_user("b2_su", is_staff=True, is_superuser=True)
        self.staff = _verified_user("b2_staff", is_staff=True)
        self.mgr_only = _verified_user("b2_mgr_only")
        self.member_only = _verified_user("b2_member_only")
        self.inactive_mgr = _verified_user("b2_inactive_mgr", is_active=False)

        self.group_a = ArchiveGroup.objects.create(name="B2 Group Alpha", is_active=True, is_public=False)
        self.group_a.managers.add(self.mgr_only, self.inactive_mgr)
        self.group_a.members.add(self.member_only)

        self.inactive_group = ArchiveGroup.objects.create(name="B2 Inactive Group", is_active=False, is_public=False)
        self.inactive_group.managers.add(self.mgr_only)
        self.inactive_group.members.add(self.mgr_only)

        self.pub_group = ArchiveGroup.objects.create(name="B2 Public", is_active=True, is_public=True)
        self.col_a = MaterialCollection.objects.create(name="B2 Col A", created_by=self.mgr_only)
        self.col_a.groups.add(self.group_a)
        self.col_inactive = MaterialCollection.objects.create(name="B2 Col Inactive", created_by=self.mgr_only)
        self.col_inactive.groups.add(self.inactive_group)

        self.folder_a = Folder.objects.create(group=self.group_a, name="FolderA", created_by=self.member_only)
        self.mat_member, _ = _make_material("MemberDoc", self.member_only, [self.group_a], folder=self.folder_a)

    def test_option1_manager_only_access_and_inactive_checks(self):
        # Manager who is NOT in members still sees, browses, manages collections/folders, accesses recycle bin
        self.assertIn(self.group_a, accessible_groups(self.mgr_only))
        self.assertIn(self.group_a, manageable_groups(self.mgr_only))
        self.assertIn(self.mat_member, accessible_materials(self.mgr_only))
        self.assertTrue(can_manage_material(self.mgr_only, self.mat_member))
        self.assertTrue(can_manage_collection(self.mgr_only, self.col_a))
        self.assertFalse(can_manage_collection(self.mgr_only, self.col_inactive))
        self.assertTrue(can_create(self.mgr_only, self.group_a))
        self.assertFalse(can_create(self.mgr_only, self.inactive_group))
        self.assertTrue(can_manage_folder(self.mgr_only, self.folder_a))
        self.assertTrue(can_access_recycle_bin(self.mgr_only))
        self.assertTrue(can_access_recycle_bin(self.member_only))

        # Inactive user denied everywhere even if still attached as manager/member/uploader
        self.assertEqual(accessible_groups(self.inactive_mgr).count(), 0)
        self.assertEqual(accessible_materials(self.inactive_mgr).count(), 0)
        self.assertEqual(manageable_groups(self.inactive_mgr).count(), 0)
        self.assertEqual(accessible_collections(self.inactive_mgr).count(), 0)
        self.assertFalse(can_manage_material(self.inactive_mgr, self.mat_member))
        self.assertFalse(can_manage_collection(self.inactive_mgr, self.col_a))
        self.assertFalse(can_access_recycle_bin(self.inactive_mgr))
        self.assertEqual(visible_group_id_set(self.inactive_mgr), set())
        self.assertEqual(visible_collection_id_set(self.inactive_mgr), set())
        self.assertEqual(managed_group_id_set(self.inactive_mgr), set())
        self.assertFalse(can_create(self.inactive_mgr, self.group_a))
        self.assertFalse(can_manage_folder(self.inactive_mgr, self.folder_a))

    def test_archive_group_form_option1_candidate_filtering_and_public_metadata_edit(self):
        # Option 1: manager does not have to be in members
        create_form = ArchiveGroupForm(
            data={
                "name": "B2 Pure Manager Group",
                "description": "Option 1",
                "members": [str(self.member_only.pk)],
                "managers": [str(self.mgr_only.pk)],
                "is_active": "on",
            }
        )
        self.assertTrue(create_form.is_valid(), create_form.errors)
        created = create_form.save()
        self.assertFalse(created.members.filter(pk=self.mgr_only.pk).exists())
        self.assertTrue(created.managers.filter(pk=self.mgr_only.pk).exists())

        # New group form excludes inactive users and superusers from candidates
        member_pks = set(create_form.fields["members"].queryset.values_list("pk", flat=True))
        manager_pks = set(create_form.fields["managers"].queryset.values_list("pk", flat=True))
        self.assertNotIn(self.inactive_mgr.pk, member_pks)
        self.assertNotIn(self.superuser.pk, member_pks)
        self.assertNotIn(self.inactive_mgr.pk, manager_pks)
        self.assertNotIn(self.superuser.pk, manager_pks)

        # Existing group preserves already-selected historical inactive user in queryset
        existing_form = ArchiveGroupForm(instance=self.group_a)
        existing_mgr_pks = set(existing_form.fields["managers"].queryset.values_list("pk", flat=True))
        self.assertIn(self.inactive_mgr.pk, existing_mgr_pks)
        self.assertNotIn(self.superuser.pk, existing_mgr_pks)

        # Public group form exposes ONLY name, description & default_lifecycle_status (no membership/active flags)
        pub_form = ArchiveGroupForm(instance=self.pub_group)
        self.assertEqual(list(pub_form.fields.keys()), ["name", "description", "default_lifecycle_status"])

        self.client.force_login(self.staff)
        resp = self.client.post(
            reverse("edit_managed_group", args=[self.pub_group.pk]),
            {
                "name": "Renamed Public Group",
                "description": "Public Metadata Updated",
                "members": [str(self.member_only.pk)],
                "managers": [str(self.mgr_only.pk)],
                "is_active": "",
                "is_public": "",
            },
        )
        self.assertRedirects(resp, reverse("manage_groups"), fetch_redirect_response=False)
        self.pub_group.refresh_from_db()
        self.assertEqual(self.pub_group.name, "Renamed Public Group")
        self.assertEqual(self.pub_group.description, "Public Metadata Updated")
        self.assertTrue(self.pub_group.is_public)
        self.assertTrue(self.pub_group.is_active)
        self.assertEqual(self.pub_group.members.count(), 0)
        self.assertEqual(self.pub_group.managers.count(), 0)

    def test_archive_group_admin_exposes_managers_and_logs_manager_ids(self):
        group_admin = admin.site._registry[ArchiveGroup]
        rf = RequestFactory()
        req = rf.post("/admin/library/archivegroup/")
        req.user = self.superuser
        fields = group_admin.get_fields(req, self.group_a)
        self.assertIn("managers", fields)

        ModelFormClass = group_admin.get_form(req)
        form = ModelFormClass(
            instance=self.group_a,
            data={
                "name": self.group_a.name,
                "description": self.group_a.description,
                "sensitivity": self.group_a.sensitivity,
                "members": [str(self.member_only.pk)],
                "managers": [str(self.mgr_only.pk)],
                "is_active": "on",
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save(commit=False)
        group_admin.save_related(req, form, [], change=True)
        entry = AuditLog.objects.filter(action="group.members.update", object_id=str(self.group_a.pk)).latest("pk")
        self.assertIn("manager_ids", entry.details)
        self.assertIn("member_ids", entry.details)

    def test_manage_users_query_budget_managed_search_effective_access_and_warning(self):
        # Create 12 extra users + PATs + memberships to verify O(1) query count <= 10
        for idx in range(12):
            u = _verified_user(f"b2_bulk_u_{idx}")
            self.group_a.members.add(u)
            if idx % 3 == 0:
                self.group_a.managers.add(u)
            PersonalAccessToken.create_token(user=u, name=f"Tok{idx}", scopes=["read"])

        self.client.force_login(self.staff)
        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get(reverse("manage_users"))
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(queries), 10, msg=f"manage_users ran {len(queries)} queries")

        # ?q= matches via managers relation too (b2_mgr_only is NOT in members of group_a!)
        q_resp = self.client.get(reverse("manage_users"), {"q": "B2 Group Alpha"})
        self.assertEqual(q_resp.status_code, 200)
        q_html = q_resp.content.decode()
        self.assertIn("b2_mgr_only", q_html)
        self.assertIn("负责人", q_html)
        self.assertIn("公开", q_html)
        self.assertIn("已停用（无访问权）", q_html)

        # Edit user who is both member and manager; unchecking membership of managed group emits warning
        both_user = _verified_user("b2_both_user")
        self.group_a.members.add(both_user)
        self.group_a.managers.add(both_user)

        edit_get = self.client.get(reverse("edit_managed_user", args=[both_user.pk]))
        self.assertEqual(edit_get.status_code, 200)
        edit_html = edit_get.content.decode()
        self.assertIn("当前负责分组（隐式拥有访问与管理权）", edit_html)
        self.assertIn(reverse("edit_managed_group", args=[self.group_a.pk]), edit_html)

        edit_post = self.client.post(
            reverse("edit_managed_user", args=[both_user.pk]),
            {
                "username": both_user.username,
                "last_name": "测",
                "first_name": "试",
                "email": "both@example.org",
                "is_active": "on",
                "archive_groups": [],
            },
        )
        self.assertRedirects(edit_post, reverse("manage_users"), fetch_redirect_response=False)
        msg_texts = [str(m) for m in get_messages(edit_post.wsgi_request)]
        self.assertTrue(any("负责人" in text and "B2 Group Alpha" in text for text in msg_texts), msg_texts)
        self.assertTrue(self.group_a.managers.filter(pk=both_user.pk).exists())
        self.assertFalse(self.group_a.members.filter(pk=both_user.pk).exists())


class Batch2ManagerBoundariesAndRecycleBinTests(TestCase):
    def setUp(self):
        self.staff = _verified_user("mb_staff", is_staff=True)
        self.mgr_a = _verified_user("mb_mgr_a")
        self.member_a = _verified_user("mb_member_a")
        self.member_b = _verified_user("mb_member_b")

        self.group_a = ArchiveGroup.objects.create(name="MB Group A")
        self.group_a.managers.add(self.mgr_a)
        self.group_a.members.add(self.mgr_a, self.member_a)

        self.group_a2 = ArchiveGroup.objects.create(name="MB Group A2")
        self.group_a2.managers.add(self.mgr_a)
        self.group_a2.members.add(self.mgr_a, self.member_a)

        self.group_b = ArchiveGroup.objects.create(name="MB Group B")
        self.group_b.managers.add(self.member_b)
        self.group_b.members.add(self.member_b)

        self.pub_group = ArchiveGroup.objects.create(name="MB Public", is_public=True)
        self.inactive_group = ArchiveGroup.objects.create(name="MB Inactive", is_active=False)

    def test_can_manage_material_matrix(self):
        peer_a = _verified_user("mb_peer_a")
        self.group_a.members.add(peer_a)
        m_sole, _ = _make_material("SoleA", self.member_a, [self.group_a])
        m_multi_managed, _ = _make_material("MultiManaged", self.member_a, [self.group_a, self.group_a2])
        m_cross_unmanaged, _ = _make_material("CrossAB", self.member_a, [self.group_a, self.group_b])
        m_member_only_b, _ = _make_material("MemberOnlyB", self.member_b, [self.group_b])
        m_unmanaged_pub, _ = _make_material("PublicOnly", self.member_b, [self.pub_group])
        m_inactive_only, _ = _make_material("InactiveOnly", self.member_b, [self.inactive_group])
        m_self_uploaded_pub, _ = _make_material("SelfPub", self.mgr_a, [self.pub_group])

        # With precomputed managed_group_ids and without
        for m_ids in (managed_group_id_set(self.mgr_a),):
            self.assertTrue(can_manage_material(self.mgr_a, m_sole, managed_group_ids=m_ids))
            self.assertTrue(can_manage_material(self.mgr_a, m_multi_managed, managed_group_ids=m_ids))
            self.assertFalse(can_manage_material(self.mgr_a, m_cross_unmanaged, managed_group_ids=m_ids))
            self.assertFalse(can_manage_material(self.mgr_a, m_member_only_b, managed_group_ids=m_ids))
            self.assertFalse(can_manage_material(self.mgr_a, m_unmanaged_pub, managed_group_ids=m_ids))
            self.assertFalse(can_manage_material(self.mgr_a, m_inactive_only, managed_group_ids=m_ids))
            self.assertTrue(can_manage_material(self.mgr_a, m_self_uploaded_pub, managed_group_ids=m_ids))
            self.assertFalse(can_manage_material(peer_a, m_sole))
            self.assertTrue(can_manage_material(self.member_a, m_sole))

        # Mixed active + inactive unmanaged group: active subset matches managed_group_ids -> True
        m_with_inactive, _ = _make_material("WithInactive", self.member_a, [self.group_a, self.inactive_group])
        self.assertTrue(can_manage_material(self.mgr_a, m_with_inactive))

    def test_folder_batch_recycle_bin_restore_and_purge_boundaries(self):
        root_a = Folder.objects.create(group=self.group_a, name="RootA", created_by=self.mgr_a)
        sub_same = Folder.objects.create(group=self.group_a, parent=root_a, name="SameGroup", created_by=self.member_a)
        sub_cross = Folder.objects.create(
            group=self.group_a, parent=root_a, name="CrossGroup", created_by=self.member_a
        )
        mat_same, _ = _make_material("SameDoc", self.member_a, [self.group_a], folder=sub_same)
        mat_cross, _ = _make_material("CrossDoc", self.member_a, [self.group_a, self.group_b], folder=sub_cross)

        # Regular member sees 回收站 link and can access /recycle-bin/ for own deleted items only (no folders/purge)
        self.client.force_login(self.member_a)
        home_member = self.client.get(reverse("home")).content.decode()
        self.assertIn('href="/recycle-bin/"', home_member)
        rb_member = self.client.get(reverse("recycle_bin"))
        self.assertEqual(rb_member.status_code, 200)
        rb_member_html = rb_member.content.decode()
        self.assertNotIn('value="purge_folder"', rb_member_html)
        self.assertNotIn('value="purge_materials"', rb_member_html)
        self.assertNotIn("已删除文件夹", rb_member_html)
        self.assertEqual(
            self.client.post(
                reverse("recycle_bin_batch"), {"operation": "purge_materials", "materials": [str(mat_same.pk)]}
            ).status_code,
            404,
        )

        # Manager sees 回收站 link; can delete/restore same-group folder & material; blocked on cross-group
        self.client.force_login(self.mgr_a)
        home_mgr = self.client.get(reverse("home")).content.decode()
        self.assertIn('href="/recycle-bin/"', home_mgr)

        # Cross-group folder delete/batch blocked
        del_cross = self.client.post(
            reverse("folder_delete", args=[self.group_a.pk, sub_cross.pk]),
            {},
        )
        self.assertRedirects(
            del_cross,
            reverse("folder_browse", args=[self.group_a.pk, sub_cross.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.client.post(
                reverse("batch_folders"),
                {"folders": [str(sub_cross.pk)], "operation": "delete"},
            ).status_code,
            404,
        )

        # Same-group folder delete succeeds via batch_folders (2-step confirmed), then restore via folder_restore
        self.assertRedirects(
            self.client.post(
                reverse("batch_folders"),
                {"folders": [str(sub_same.pk)], "operation": "delete", "confirmed": "yes"},
            ),
            reverse("folder_root", args=[self.group_a.pk]),
            fetch_redirect_response=False,
        )
        sub_same.refresh_from_db()
        self.assertIsNotNone(sub_same.deleted_at)

        # Simulate staff soft-deleting sub_cross (with mat_cross in its deletion batch), an unmanaged group_b folder,
        # and soft-deleted cross/same materials
        sub_cross.deleted_at = timezone.now()
        sub_cross.deletion_batch = uuid.uuid4()
        sub_cross.save(update_fields=["deleted_at", "deletion_batch"])
        mat_cross.deleted_at = timezone.now()
        mat_cross.deleted_by = self.staff
        mat_cross.folder_deletion_batch = sub_cross.deletion_batch
        mat_cross.save(update_fields=["deleted_at", "deleted_by", "folder_deletion_batch"])
        folder_b_del = Folder.objects.create(
            group=self.group_b,
            name="GroupBFolder",
            created_by=self.member_b,
            deleted_at=timezone.now(),
            deletion_batch=uuid.uuid4(),
        )
        mat_cross_del, _ = _make_material("CrossDeletedDoc", self.member_a, [self.group_a, self.group_b], deleted=True)
        mat_same_del, _ = _make_material("SameDeletedDoc", self.member_a, [self.group_a], deleted=True)

        rb_resp = self.client.get(reverse("recycle_bin"))
        self.assertEqual(rb_resp.status_code, 200)
        rb_html = rb_resp.content.decode()
        self.assertIn("SameGroup", rb_html)
        self.assertIn("SameDeletedDoc", rb_html)
        self.assertNotIn("CrossDeletedDoc", rb_html)
        self.assertNotIn("GroupBFolder", rb_html)
        self.assertNotIn('value="purge_folder"', rb_html)
        self.assertNotIn('value="purge_materials"', rb_html)
        self.assertNotIn("确认彻底清理", rb_html)

        # Unmanaged group folder_restore -> 404; managed group folder_restore with cross-group material -> blocked;
        # cross-group restore_material -> 404
        self.assertEqual(self.client.post(reverse("folder_restore", args=[folder_b_del.pk]), {}).status_code, 404)
        cross_folder_restore = self.client.post(reverse("folder_restore", args=[sub_cross.pk]), {})
        self.assertEqual(cross_folder_restore.status_code, 200)
        self.assertIn("包含跨其他分组共享或你无权恢复的资料", cross_folder_restore.content.decode())
        sub_cross.refresh_from_db()
        self.assertIsNotNone(sub_cross.deleted_at)
        self.assertEqual(
            self.client.post(reverse("restore_material", args=[mat_cross_del.pk]), {}).status_code,
            404,
        )

        # Purge strictly forbidden (404) for mgr_a
        self.assertEqual(
            self.client.post(
                reverse("recycle_bin_batch"), {"operation": "purge_materials", "materials": [str(mat_same_del.pk)]}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("recycle_bin_batch"), {"operation": "purge_folder", "folder_id": str(sub_same.pk)}
            ).status_code,
            404,
        )

        # Same-group folder_restore & recycle_bin_batch restore_materials succeed for mgr_a
        self.assertRedirects(
            self.client.post(reverse("folder_restore", args=[sub_same.pk]), {}),
            reverse("folder_browse", args=[self.group_a.pk, sub_same.pk]),
            fetch_redirect_response=False,
        )
        sub_same.refresh_from_db()
        self.assertIsNone(sub_same.deleted_at)

        self.assertRedirects(
            self.client.post(
                reverse("recycle_bin_batch"),
                {"operation": "restore_materials", "materials": [str(mat_same_del.pk)]},
            ),
            reverse("recycle_bin"),
            fetch_redirect_response=False,
        )
        mat_same_del.refresh_from_db()
        self.assertIsNone(mat_same_del.deleted_at)

        # Staff DOES see purge UI & cross-group items and can purge
        self.client.force_login(self.staff)
        rb_staff_html = self.client.get(reverse("recycle_bin")).content.decode()
        self.assertIn("CrossDeletedDoc", rb_staff_html)
        self.assertIn('value="purge_materials"', rb_staff_html)
        self.assertIn("确认彻底清理", rb_staff_html)

    def test_folder_restore_web_and_api_parity_for_non_manager_creator(self):
        mgr_only = _verified_user("mb_mgr_only_restore")
        self.group_a.managers.add(mgr_only)
        member_folder = Folder.objects.create(group=self.group_a, name="MemberOwnedFolder", created_by=self.member_a)
        _, member_tok = PersonalAccessToken.create_token(
            user=self.member_a, name="MemberRestoreTok", scopes=["read", "write", "delete"]
        )
        _, mgr_tok = PersonalAccessToken.create_token(
            user=mgr_only, name="MgrRestoreTok", scopes=["read", "write", "delete"]
        )

        # Member soft-deletes their own empty folder via Web
        self.client.force_login(self.member_a)
        self.assertEqual(
            self.client.post(reverse("folder_delete", args=[self.group_a.pk, member_folder.pk]), {}).status_code,
            302,
        )
        member_folder.refresh_from_db()
        self.assertIsNotNone(member_folder.deleted_at)

        # Non-manager folder creator is blocked on BOTH Web (404) and API (403)
        self.assertEqual(self.client.get(reverse("folder_restore", args=[member_folder.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("folder_restore", args=[member_folder.pk]), {}).status_code, 404)
        api_member_resp = self.client.post(
            f"/api/v1/folders/{member_folder.pk}/restore/",
            data=json.dumps({}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {member_tok}",
        )
        self.assertEqual(api_member_resp.status_code, 403)
        self.assertEqual(api_member_resp.json()["error"]["code"], "PERMISSION_DENIED")
        member_folder.refresh_from_db()
        self.assertIsNotNone(member_folder.deleted_at)

        # Group manager (non-member mgr_only) succeeds on Web (302) and API (200)
        self.client.force_login(mgr_only)
        web_mgr_resp = self.client.post(reverse("folder_restore", args=[member_folder.pk]), {})
        self.assertEqual(web_mgr_resp.status_code, 302)
        member_folder.refresh_from_db()
        self.assertIsNone(member_folder.deleted_at)

        # Soft-delete again and verify API restore succeeds for mgr_only (200)
        self.assertEqual(
            self.client.post(reverse("folder_delete", args=[self.group_a.pk, member_folder.pk]), {}).status_code,
            302,
        )
        member_folder.refresh_from_db()
        self.assertIsNotNone(member_folder.deleted_at)
        api_mgr_resp = self.client.post(
            f"/api/v1/folders/{member_folder.pk}/restore/",
            data=json.dumps({}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {mgr_tok}",
        )
        self.assertEqual(api_mgr_resp.status_code, 200)
        self.assertTrue(api_mgr_resp.json()["restored"])
        member_folder.refresh_from_db()
        self.assertIsNone(member_folder.deleted_at)


class Batch2IsStaffHorizontalGuardTests(TestCase):
    def setUp(self):
        self.superuser = _verified_user("hg_su", is_staff=True, is_superuser=True)
        self.staff_a = _verified_user("hg_staff_a", is_staff=True)
        self.staff_b = _verified_user("hg_staff_b", is_staff=True)
        self.member = _verified_user("hg_member")
        _, self.staff_b_tok = PersonalAccessToken.create_token(user=self.staff_b, name="BToken", scopes=["read"])

    def test_staff_cannot_edit_reset_or_revoke_peer_staff_but_can_self_edit_and_superuser_can_all(self):
        self.client.force_login(self.staff_a)

        # Peer staff stays visible in manage_users list with read-only indicator, no edit button
        list_html = self.client.get(reverse("manage_users")).content.decode()
        self.assertIn("hg_staff_b", list_html)
        self.assertIn("同级管理员（仅超管可改）", list_html)
        self.assertNotIn(reverse("edit_managed_user", args=[self.staff_b.pk]), list_html)

        # Peer staff endpoints return 404 and mutate nothing
        self.assertEqual(self.client.get(reverse("edit_managed_user", args=[self.staff_b.pk])).status_code, 404)
        self.assertEqual(
            self.client.post(
                reverse("edit_managed_user", args=[self.staff_b.pk]),
                {"last_name": "Hack", "first_name": "X", "is_active": ""},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse("reset_member_password", args=[self.staff_b.pk]), {}).status_code, 404
        )
        self.assertEqual(self.client.post(reverse("revoke_member_tokens", args=[self.staff_b.pk]), {}).status_code, 404)
        self.staff_b.refresh_from_db()
        self.assertTrue(self.staff_b.is_active)
        self.assertTrue(PersonalAccessToken.objects.filter(user=self.staff_b, revoked_at__isnull=True).exists())

        # Direct form level check
        form = ManagedUserEditForm(
            {"last_name": "X", "first_name": "Y", "is_active": "on"},
            instance=self.staff_b,
            actor=self.staff_a,
        )
        self.assertFalse(form.is_valid())

        # Self-edit succeeds for staff_a
        self_resp = self.client.post(
            reverse("edit_managed_user", args=[self.staff_a.pk]),
            {
                "username": self.staff_a.username,
                "last_name": "Self",
                "first_name": "Edit",
                "email": "sa@example.org",
                "is_active": "on",
            },
        )
        self.assertRedirects(self_resp, reverse("manage_users"), fetch_redirect_response=False)
        self.staff_a.refresh_from_db()
        self.assertEqual(self.staff_a.last_name, "Self")

        # Superuser CAN edit, reset password, and revoke tokens of staff_b
        self.client.force_login(self.superuser)
        self.assertRedirects(
            self.client.post(
                reverse("revoke_member_tokens", args=[self.staff_b.pk]),
                {"next": reverse("edit_managed_user", args=[self.staff_b.pk])},
            ),
            reverse("edit_managed_user", args=[self.staff_b.pk]),
            fetch_redirect_response=False,
        )
        self.assertFalse(PersonalAccessToken.objects.filter(user=self.staff_b, revoked_at__isnull=True).exists())
        self.assertEqual(
            self.client.post(reverse("reset_member_password", args=[self.staff_b.pk]), {}).status_code, 200
        )


class Batch2PublicExposureConfirmationAndAuditDiffTests(TestCase):
    def setUp(self):
        self.staff = _verified_user("pe_staff", is_staff=True)
        self.private_user = _verified_user("pe_priv")
        self.public_only_user = _verified_user("pe_pubonly")

        self.priv_group = ArchiveGroup.objects.create(name="PE Private Group", is_public=False)
        self.priv_group.managers.add(self.private_user)
        self.priv_group.members.add(self.private_user)

        self.pub_group = ArchiveGroup.objects.create(name="PE Public Group", is_public=True)
        self.cat = MaterialCategory.objects.create(name="PE Papers")
        self.journal = Journal.objects.create(name="Nature Physics", abbreviation="NP")

        _, self.priv_token = PersonalAccessToken.create_token(
            user=self.private_user, name="PrivTok", scopes=["read", "write", "delete"]
        )
        _, self.pubonly_token = PersonalAccessToken.create_token(
            user=self.public_only_user, name="PubTok", scopes=["read", "write"]
        )

    def test_permission_confirmation_helpers(self):
        all_priv_and_pub = [self.priv_group, self.pub_group]
        pub_only = [self.pub_group]
        self.assertTrue(requires_public_upload_confirmation(all_priv_and_pub, [self.pub_group]))
        self.assertFalse(requires_public_upload_confirmation(all_priv_and_pub, [self.priv_group]))
        self.assertFalse(requires_public_upload_confirmation(pub_only, [self.pub_group]))

        self.assertTrue(requires_public_exposure_confirmation([self.priv_group], [self.priv_group, self.pub_group]))
        self.assertFalse(requires_public_exposure_confirmation([self.priv_group, self.pub_group], [self.pub_group]))
        self.assertFalse(requires_public_exposure_confirmation([self.priv_group], [self.priv_group]))

    def test_web_upload_edit_bib_import_and_bulk_public_confirmation(self):
        # 1) Public-only user uploads cleanly WITHOUT confirmation
        self.client.force_login(self.public_only_user)
        with patch("library.views._helpers._enqueue_processing"), patch("library.views.enqueue_index_versions"):
            pub_up = self.client.post(
                reverse("upload"),
                {
                    "record_type": "material",
                    "title": "Public Only Upload",
                    "groups": [str(self.pub_group.pk)],
                    "files": SimpleUploadedFile("pub.txt", b"pub content", content_type="text/plain"),
                },
            )
        self.assertEqual(pub_up.status_code, 302)
        self.assertTrue(Material.objects.filter(title="Public Only Upload").exists())

        # 2) Private user uploading to public group triggers No-JS warning & JSON 400 confirm_public_required
        self.client.force_login(self.private_user)
        nojs_warn = self.client.post(
            reverse("upload"),
            {
                "record_type": "material",
                "title": "Preserve My Title",
                "description": "Preserve My Desc",
                "tags": "alpha, beta",
                "groups": [str(self.pub_group.pk)],
                "files": SimpleUploadedFile("leak.txt", b"secret", content_type="text/plain"),
            },
        )
        self.assertEqual(nojs_warn.status_code, 200)
        warn_html = nojs_warn.content.decode()
        self.assertIn('id="public-confirm-box"', warn_html)
        self.assertIn('role="alert"', warn_html)
        self.assertIn('name="confirm_public"', warn_html)
        self.assertIn("Preserve My Title", warn_html)
        self.assertFalse(Material.objects.filter(title="Preserve My Title").exists())

        ajax_warn = self.client.post(
            reverse("upload"),
            {
                "record_type": "material",
                "title": "Ajax Blocked",
                "groups": [str(self.pub_group.pk)],
                "files": SimpleUploadedFile("leak2.txt", b"secret2", content_type="text/plain"),
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(ajax_warn.status_code, 400)
        ajax_payload = ajax_warn.json()
        self.assertTrue(ajax_payload.get("confirm_public_required"))
        self.assertIn("confirm_public", ajax_payload.get("field_errors", {}))

        with patch("library.views._helpers._enqueue_processing"), patch("library.views.enqueue_index_versions"):
            confirmed_up = self.client.post(
                reverse("upload"),
                {
                    "record_type": "material",
                    "title": "Confirmed Public Upload",
                    "groups": [str(self.pub_group.pk)],
                    "confirm_public": "yes",
                    "files": SimpleUploadedFile("ok.txt", b"public ok", content_type="text/plain"),
                },
            )
        self.assertEqual(confirmed_up.status_code, 302)
        self.assertTrue(Material.objects.filter(title="Confirmed Public Upload").exists())

        # 3) edit_material: private -> public requires confirm_public; already public does not
        priv_mat, _ = _make_material("PrivDoc", self.private_user, [self.priv_group])
        with patch("library.views.enqueue_index_versions"):
            edit_warn = self.client.post(
                reverse("edit_material", args=[priv_mat.pk]),
                {
                    "record_type": "material",
                    "title": "Edited Preserved Title",
                    "description": "Updated desc",
                    "tags": "t1",
                    "groups": [str(self.priv_group.pk), str(self.pub_group.pk)],
                },
            )
            self.assertEqual(edit_warn.status_code, 200)
            self.assertIn('name="confirm_public"', edit_warn.content.decode())
            priv_mat.refresh_from_db()
            self.assertFalse(priv_mat.groups.filter(pk=self.pub_group.pk).exists())

            edit_ok = self.client.post(
                reverse("edit_material", args=[priv_mat.pk]),
                {
                    "record_type": "material",
                    "title": "Edited Preserved Title",
                    "description": "Updated desc",
                    "tags": "t1",
                    "groups": [str(self.priv_group.pk), str(self.pub_group.pk)],
                    "confirm_public": "yes",
                },
            )
            self.assertEqual(edit_ok.status_code, 302)
            priv_mat.refresh_from_db()
            self.assertTrue(priv_mat.groups.filter(pk=self.pub_group.pk).exists())

            # Already-public material updates cleanly without confirm_public
            edit_already_pub = self.client.post(
                reverse("edit_material", args=[priv_mat.pk]),
                {
                    "record_type": "material",
                    "title": "Edited Twice No Friction",
                    "description": "Updated desc 2",
                    "tags": "t2",
                    "groups": [str(self.pub_group.pk)],
                },
            )
            self.assertEqual(edit_already_pub.status_code, 302)

        # 4) BibTeX import confirmation (step=confirm)
        bib_confirm_data = {
            "step": "confirm",
            "entry_indices": ["0"],
            "selected_entries": ["0"],
            "entry_0_title": "Bib Public Exposure",
            "entry_0_authors": "Alice",
            "entry_0_publication_year": "2026",
            "groups": [str(self.pub_group.pk)],
        }
        bib_warn = self.client.post(reverse("publications_import_bib"), bib_confirm_data)
        self.assertEqual(bib_warn.status_code, 200)
        self.assertIn('name="confirm_public"', bib_warn.content.decode())
        self.assertIn("Bib Public Exposure", bib_warn.content.decode())
        self.assertFalse(Material.objects.filter(title="Bib Public Exposure").exists())

        with patch("library.views.enqueue_index_versions"):
            bib_ok = self.client.post(
                reverse("publications_import_bib"),
                {**bib_confirm_data, "confirm_public": "yes"},
            )
        self.assertEqual(bib_ok.status_code, 302)
        self.assertTrue(Material.objects.filter(title="Bib Public Exposure").exists())

        # 5) bulk_materials add_group shows role="alert" + confirm_public checkbox when exposing private material to public
        priv_mat2, _ = _make_material("PrivBulkDoc", self.private_user, [self.priv_group])
        bulk_confirm = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(priv_mat2.pk)],
                "action": "add_group",
                "target": str(self.pub_group.pk),
            },
        )
        self.assertEqual(bulk_confirm.status_code, 200)
        bulk_html = bulk_confirm.content.decode()
        self.assertIn('class="alert warning" role="alert"', bulk_html)
        self.assertIn("公开访问确认：所选记录中包含仅限私有项目组可见的资料，加入公共资料组", bulk_html)
        self.assertIn('id="id_confirm_public"', bulk_html)
        self.assertIn('name="confirm_public"', bulk_html)

        # Confirmed=yes WITHOUT confirm_public=yes MUST be blocked (200, no mutation, no audit)
        bulk_blocked = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(priv_mat2.pk)],
                "action": "add_group",
                "target": str(self.pub_group.pk),
                "confirmed": "yes",
            },
        )
        self.assertEqual(bulk_blocked.status_code, 200)
        blocked_html = bulk_blocked.content.decode()
        self.assertIn('class="alert error" role="alert"', blocked_html)
        self.assertIn('id="id_confirm_public"', blocked_html)
        self.assertFalse(priv_mat2.groups.filter(pk=self.pub_group.pk).exists())
        self.assertFalse(
            AuditLog.objects.filter(action="material.bulk.add_group", object_id=str(priv_mat2.pk)).exists()
        )

        # Confirmed=yes WITH confirm_public=yes succeeds (302)
        with patch("library.views.enqueue_index_versions"):
            bulk_ok = self.client.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(priv_mat2.pk)],
                    "action": "add_group",
                    "target": str(self.pub_group.pk),
                    "confirmed": "yes",
                    "confirm_public": "yes",
                },
            )
        self.assertEqual(bulk_ok.status_code, 302)
        self.assertTrue(priv_mat2.groups.filter(pk=self.pub_group.pk).exists())
        self.assertTrue(AuditLog.objects.filter(action="material.bulk.add_group", object_id=str(priv_mat2.pk)).exists())

        # Already-public material bulk add_group to another public group does NOT require confirm_public
        pub_group2 = ArchiveGroup.objects.create(name="PE Public Group 2", is_public=True)
        already_pub_mat, _ = _make_material("AlreadyPubBulkDoc", self.private_user, [self.priv_group, self.pub_group])
        already_pub_preview = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(already_pub_mat.pk)],
                "action": "add_group",
                "target": str(pub_group2.pk),
            },
        )
        self.assertEqual(already_pub_preview.status_code, 200)
        self.assertNotIn('id="id_confirm_public"', already_pub_preview.content.decode())
        with patch("library.views.enqueue_index_versions"):
            already_pub_ok = self.client.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(already_pub_mat.pk)],
                    "action": "add_group",
                    "target": str(pub_group2.pk),
                    "confirmed": "yes",
                },
            )
        self.assertEqual(already_pub_ok.status_code, 302)
        self.assertTrue(already_pub_mat.groups.filter(pk=pub_group2.pk).exists())

    def test_api_v1_public_exposure_confirmation_and_dry_run_and_openapi(self):
        priv_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.priv_token}"}
        pub_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.pubonly_token}"}

        # OpenAPI mentions confirm_public
        schema = self.client.get("/api/v1/openapi.json", **priv_headers).json()
        patch_props = schema["paths"]["/api/v1/materials/{material_id}/"]["patch"]["requestBody"]["content"][
            "application/json"
        ]["schema"]["properties"]
        batch_props = schema["paths"]["/api/v1/materials/batch-organize/"]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]["properties"]
        bib_props = schema["paths"]["/api/v1/publications/import-bib/"]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]["properties"]
        self.assertIn("confirm_public", patch_props)
        self.assertIn("confirm_public", batch_props)
        self.assertIn("confirm_public", bib_props)

        # API upload dry_run indicates public_exposure_confirmation_required=True, and real upload rejects 400
        resp_dry = self.client.post(
            "/api/v1/materials/upload/",
            {
                "title": "API Dry Public",
                "group_ids": str(self.pub_group.pk),
                "dry_run": "true",
                "file": SimpleUploadedFile("api.txt", b"api text", content_type="text/plain"),
            },
            **priv_headers,
        )
        self.assertEqual(resp_dry.status_code, 200)
        self.assertTrue(resp_dry.json()["dry_run"])
        self.assertTrue(resp_dry.json()["public_exposure_confirmation_required"])

        resp_blocked = self.client.post(
            "/api/v1/materials/upload/",
            {
                "title": "API Unconfirmed Public",
                "group_ids": str(self.pub_group.pk),
                "file": SimpleUploadedFile("api2.txt", b"api text 2", content_type="text/plain"),
            },
            **priv_headers,
        )
        self.assertEqual(resp_blocked.status_code, 400)
        self.assertEqual(resp_blocked.json()["error"]["details"]["reason"], "public_exposure_confirmation_required")

        # Public-only user API upload succeeds without confirm_public
        with patch("library.views._helpers._enqueue_processing"), patch("library.views.enqueue_index_versions"):
            resp_pubonly = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "title": "API PubOnly Upload",
                    "group_ids": str(self.pub_group.pk),
                    "file": SimpleUploadedFile("apipub.txt", b"pub only", content_type="text/plain"),
                },
                **pub_headers,
            )
        self.assertEqual(resp_pubonly.status_code, 201)

        # API PATCH & batch-organize private -> public
        priv_mat, _ = _make_material("APIPriv", self.private_user, [self.priv_group])
        expected_ts = priv_mat.updated_at.isoformat()
        patch_blocked = self.client.patch(
            f"/api/v1/materials/{priv_mat.pk}/",
            data=json.dumps(
                {
                    "expected_updated_at": expected_ts,
                    "group_ids": [self.priv_group.pk, self.pub_group.pk],
                }
            ),
            content_type="application/json",
            **priv_headers,
        )
        self.assertEqual(patch_blocked.status_code, 400)
        self.assertEqual(patch_blocked.json()["error"]["details"]["reason"], "public_exposure_confirmation_required")

        batch_blocked = self.client.post(
            "/api/v1/materials/batch-organize/",
            data=json.dumps(
                {
                    "items": [{"material_id": priv_mat.pk, "expected_updated_at": expected_ts}],
                    "operations": {"add_group_ids": [self.pub_group.pk]},
                }
            ),
            content_type="application/json",
            **priv_headers,
        )
        self.assertEqual(batch_blocked.status_code, 400)
        self.assertEqual(batch_blocked.json()["error"]["details"]["reason"], "public_exposure_confirmation_required")

        with patch("library.views.enqueue_index_versions"):
            patch_ok = self.client.patch(
                f"/api/v1/materials/{priv_mat.pk}/",
                data=json.dumps(
                    {
                        "expected_updated_at": expected_ts,
                        "group_ids": [self.priv_group.pk, self.pub_group.pk],
                        "confirm_public": True,
                    }
                ),
                content_type="application/json",
                **priv_headers,
            )
            self.assertEqual(patch_ok.status_code, 200)

        # API import-bib blocked without confirm_public, succeeds with confirm_public
        bib_raw = "@article{api2026, title={API Bib Public}, author={Bob}, year={2026}}"
        bib_blocked = self.client.post(
            "/api/v1/publications/import-bib/",
            data=json.dumps({"bibtex": bib_raw, "group_ids": [self.pub_group.pk]}),
            content_type="application/json",
            **priv_headers,
        )
        self.assertEqual(bib_blocked.status_code, 400)
        self.assertEqual(bib_blocked.json()["error"]["details"]["reason"], "public_exposure_confirmation_required")

        with patch("library.views.enqueue_index_versions"):
            bib_ok = self.client.post(
                "/api/v1/publications/import-bib/",
                data=json.dumps({"bibtex": bib_raw, "group_ids": [self.pub_group.pk], "confirm_public": True}),
                content_type="application/json",
                **priv_headers,
            )
        self.assertEqual(bib_ok.status_code, 201)

    def test_structured_audit_diffs_and_secret_scrubbing(self):
        diff = build_audit_diff({"name": "Old", "active": True}, {"name": "New", "active": True})
        self.assertEqual(diff["changed_fields"], ["name"])
        self.assertEqual(diff["before"], {"name": "Old"})
        self.assertEqual(diff["after"], {"name": "New"})
        self.assertEqual(build_audit_diff({"x": 1}, {"x": 1}), {"changed_fields": [], "before": {}, "after": {}})

        scrubbed = scrub_sensitive_audit_value(
            {
                "before": {"username": "alice", "password": "raw", "initial_password": "init"},
                "after": {"password_hash": "pbkdf2", "token": "pat_secret", "email": "a@b.c"},
                "token_prefix": "ti_pat_1234",
            }
        )
        self.assertEqual(scrubbed["before"], {"username": "alice"})
        self.assertEqual(scrubbed["after"], {"email": "a@b.c"})
        self.assertEqual(scrubbed["token_prefix"], "ti_pat_1234")
        self.assertIn("group.managers.update", AUDIT_ACTION_GROUPS["permission"])
        self.assertIn("group.managers.update", AUDIT_ACTION_LABELS)

        # Live audit diffs via management, auth, materials, directories
        self.client.force_login(self.staff)
        # Group update + member/manager diffs
        group = ArchiveGroup.objects.create(name="Diff Group", description="old")
        group.members.add(self.private_user)
        self.client.post(
            reverse("edit_managed_group", args=[group.pk]),
            {
                "name": "Diff Group v2",
                "description": "new",
                "members": [str(self.public_only_user.pk)],
                "managers": [str(self.private_user.pk)],
                "is_active": "on",
            },
        )
        g_upd = AuditLog.objects.filter(action="group.update", object_id=str(group.pk)).latest("pk")
        self.assertEqual(g_upd.details["changed_fields"], ["name", "description"])
        self.assertEqual(g_upd.details["before"]["name"], "Diff Group")
        self.assertEqual(g_upd.details["after"]["name"], "Diff Group v2")

        g_mem = AuditLog.objects.filter(action="group.members.update", object_id=str(group.pk)).latest("pk")
        self.assertEqual(g_mem.details["added"], [self.public_only_user.username])
        self.assertEqual(g_mem.details["removed"], [self.private_user.username])

        g_mgr = AuditLog.objects.filter(action="group.managers.update", object_id=str(group.pk)).latest("pk")
        self.assertEqual(g_mgr.details["added"], [self.private_user.username])

        # Password reset logs NO raw password/hash in details
        self.client.post(reverse("reset_member_password", args=[self.private_user.pk]), {})
        pw_reset = AuditLog.objects.filter(action="account.password.reset", object_id=str(self.private_user.pk)).latest(
            "pk"
        )
        serialized = json.dumps(pw_reset.details, ensure_ascii=False)
        self.assertNotIn("initial_password", pw_reset.details)
        self.assertNotIn("password_hash", pw_reset.details)
        self.assertNotIn("pbkdf2", serialized)
        self.assertEqual(pw_reset.details["after"]["must_change_password"], True)

        # Audit center UI renders cleanly
        audit_resp = self.client.get(reverse("manage_audit"), {"action_group": "permission"})
        self.assertEqual(audit_resp.status_code, 200)
        self.assertIn("变更分组负责人", audit_resp.content.decode())
