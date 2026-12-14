import csv
from datetime import date
import io
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    FolderTemplate,
    GroupMembership,
    Material,
    MaterialVersion,
    Notification,
    UserAccountState,
)
from library.services.exports import BULK_METADATA_TEMPLATE_HEADERS, HEADERS
from library.services.folders import (
    apply_folder_template,
    preview_folder_template_application,
)
from library.services.material_ops import (
    BulkOrganizeConflictError,
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizeValidationError,
    execute_bulk_organize,
)

User = get_user_model()


class BulkReviewGovernanceTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("p3_admin", "p3_admin@example.com", "pw123456")
        self.manager = User.objects.create_user("p3_mgr", "p3_mgr@example.com", "pw123456")
        self.reviewer = User.objects.create_user(
            "p3_rev", "p3_rev@example.com", "pw123456", first_name="审阅", last_name="王"
        )
        self.outsider = User.objects.create_user("p3_out", "p3_out@example.com", "pw123456")
        self.auditor = User.objects.create_user("p3_aud", "p3_aud@example.com", "pw123456")
        UserAccountState.objects.create(
            user=self.auditor,
            security_role=UserAccountState.SecurityRole.AUDITOR,
            must_change_password=False,
        )
        self.ops_admin = User.objects.create_user("p3_ops", "p3_ops@example.com", "pw123456", is_staff=True)
        UserAccountState.objects.create(
            user=self.ops_admin,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
            must_change_password=False,
        )
        self.inactive_user = User.objects.create_user("p3_inact", "p3_inact@example.com", "pw123456", is_active=False)

        self.group = ArchiveGroup.objects.create(name="P3研发组", is_public=False)
        self.other_group = ArchiveGroup.objects.create(name="P3外部保密组", is_public=False)
        GroupMembership.objects.create(group=self.group, user=self.manager, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.group, user=self.reviewer, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(group=self.other_group, user=self.outsider, role=GroupMembership.Role.MANAGER)

        self.folder = Folder.objects.create(group=self.group, name="实验记录", created_by=self.manager)
        self.mat1 = Material.objects.create(
            title="P3测试资料一",
            folder=self.folder,
            uploaded_by=self.manager,
            lifecycle_status=Material.LifecycleStatus.DRAFT,
        )
        self.mat1.groups.add(self.group)
        self.mat2 = Material.objects.create(
            title="P3测试资料二",
            folder=self.folder,
            uploaded_by=self.reviewer,
            lifecycle_status=Material.LifecycleStatus.DRAFT,
        )
        self.mat2.groups.add(self.group)

    def test_execute_bulk_organize_review_governance_and_notifications(self):
        result = execute_bulk_organize(
            self.manager,
            [
                {"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()},
                {"material_id": self.mat2.pk, "expected_updated_at": self.mat2.updated_at.isoformat()},
            ],
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            assigned_reviewer=self.reviewer,
            due_date=date(2026, 12, 31),
            due_note="请核对附录公式",
        )
        self.assertEqual(result["updated_count"], 2)
        self.mat1.refresh_from_db()
        self.mat2.refresh_from_db()
        self.assertEqual(self.mat1.lifecycle_status, Material.LifecycleStatus.IN_REVIEW)
        self.assertEqual(self.mat1.assigned_reviewer_id, self.reviewer.pk)
        self.assertEqual(self.mat1.due_date, date(2026, 12, 31))
        self.assertEqual(self.mat1.due_note, "请核对附录公式")
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.reviewer,
                material=self.mat1,
                kind=Notification.Kind.REVIEW_ASSIGNED,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.manager,
                action="material.reviewer.assign",
                object_id=str(self.mat1.pk),
            ).exists()
        )

        # Clear reviewer, due_date, due_note
        execute_bulk_organize(
            self.manager,
            [{"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()}],
            assigned_reviewer=None,
            due_date=None,
            due_note="",
        )
        self.mat1.refresh_from_db()
        self.assertIsNone(self.mat1.assigned_reviewer_id)
        self.assertIsNone(self.mat1.due_date)
        self.assertEqual(self.mat1.due_note, "")

    def test_execute_bulk_organize_rejects_invalid_reviewers_conflicts_and_permissions(self):
        with self.assertRaises(BulkOrganizeValidationError):
            execute_bulk_organize(
                self.manager,
                [{"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()}],
                assigned_reviewer=self.outsider,
            )
        with self.assertRaises(BulkOrganizeValidationError):
            execute_bulk_organize(
                self.manager,
                [{"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()}],
                assigned_reviewer=self.auditor,
            )
        with self.assertRaises(BulkOrganizeValidationError):
            execute_bulk_organize(
                self.manager,
                [{"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()}],
                assigned_reviewer=self.inactive_user,
            )

        # Stale optimistic token -> conflict
        stale = self.mat1.updated_at.replace(year=2020).isoformat()
        with self.assertRaises(BulkOrganizeConflictError):
            execute_bulk_organize(
                self.manager,
                [{"material_id": self.mat1.pk, "expected_updated_at": stale}],
                due_note="stale update",
            )

        # Regular member cannot approve material in review
        self.mat2.lifecycle_status = Material.LifecycleStatus.IN_REVIEW
        self.mat2.save(update_fields=["lifecycle_status"])
        with self.assertRaises(BulkOrganizePermissionError):
            execute_bulk_organize(
                self.reviewer,
                [{"material_id": self.mat2.pk, "expected_updated_at": self.mat2.updated_at.isoformat()}],
                lifecycle_status=Material.LifecycleStatus.APPROVED,
            )

    def test_bulk_materials_web_409_and_directory_quick_governance(self):
        self.client.force_login(self.manager)
        dir_url = reverse("folder_browse", args=[self.group.pk, self.folder.pk])
        dir_resp = self.client.get(dir_url)
        self.assertEqual(dir_resp.status_code, 200)
        self.assertContains(dir_resp, 'name="assigned_reviewer"')
        self.assertContains(dir_resp, 'name="lifecycle_status"')
        self.assertContains(dir_resp, 'name="due_date"')

        # Stale expected_updated_at -> 409
        stale_resp = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(self.mat1.pk)],
                "action": "organize",
                "confirmed": "yes",
                "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                f"expected_updated_at_{self.mat1.pk}": self.mat1.updated_at.replace(year=2020).isoformat(),
            },
        )
        self.assertEqual(stale_resp.status_code, 409)

        # Dry-run from directory quick toolbar -> confirm -> redirect back to dir_url
        preview_resp = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(self.mat1.pk)],
                "action": "organize",
                "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                "assigned_reviewer": str(self.reviewer.pk),
                "due_date": "2026-12-25",
                "next": dir_url,
                f"expected_updated_at_{self.mat1.pk}": self.mat1.updated_at.isoformat(),
            },
        )
        self.assertEqual(preview_resp.status_code, 200)
        self.assertContains(preview_resp, "确认执行")

        confirm_resp = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(self.mat1.pk)],
                "action": "organize",
                "confirmed": "yes",
                "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                "assigned_reviewer": str(self.reviewer.pk),
                "due_date": "2026-12-25",
                "next": dir_url,
                f"expected_updated_at_{self.mat1.pk}": self.mat1.updated_at.isoformat(),
            },
        )
        self.assertRedirects(confirm_resp, dir_url, fetch_redirect_response=False)
        self.mat1.refresh_from_db()
        self.assertEqual(self.mat1.lifecycle_status, Material.LifecycleStatus.IN_REVIEW)
        self.assertEqual(self.mat1.assigned_reviewer_id, self.reviewer.pk)
        self.assertEqual(self.mat1.due_date, date(2026, 12, 25))

    def test_standard_upload_review_governance(self):
        self.client.force_login(self.manager)
        upload_get = self.client.get(reverse("upload"))
        self.assertEqual(upload_get.status_code, 200)
        self.assertContains(upload_get, 'name="assigned_reviewer"')
        self.assertContains(upload_get, 'name="lifecycle_status"')

        # Cross-group reviewer must be rejected cleanly
        bad_file = SimpleUploadedFile("bad_rev.txt", b"hello p3 upload", content_type="text/plain")
        bad_resp = self.client.post(
            reverse("upload"),
            {
                "record_type": Material.RecordType.values[0],
                "title": "越权审阅上传",
                "groups": [str(self.group.pk)],
                "folder": str(self.folder.pk),
                "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                "assigned_reviewer": str(self.outsider.pk),
                "files": bad_file,
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertFalse(Material.objects.filter(title="越权审阅上传").exists())

        good_file = SimpleUploadedFile("good_rev.txt", b"hello p3 upload valid", content_type="text/plain")
        ok_resp = self.client.post(
            reverse("upload"),
            {
                "record_type": Material.RecordType.values[0],
                "title": "直传指派审阅资料",
                "groups": [str(self.group.pk)],
                "folder": str(self.folder.pk),
                "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                "assigned_reviewer": str(self.reviewer.pk),
                "due_date": "2026-12-20",
                "due_note": "初稿送审",
                "files": good_file,
            },
        )
        self.assertEqual(ok_resp.status_code, 302)
        created = Material.objects.get(title="直传指派审阅资料")
        self.assertEqual(created.lifecycle_status, Material.LifecycleStatus.IN_REVIEW)
        self.assertEqual(created.assigned_reviewer_id, self.reviewer.pk)
        self.assertEqual(created.due_date, date(2026, 12, 20))
        self.assertEqual(created.due_note, "初稿送审")
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.reviewer,
                material=created,
                kind=Notification.Kind.REVIEW_ASSIGNED,
            ).exists()
        )
        self.assertTrue(AuditLog.objects.filter(action="material.reviewer.assign", object_id=str(created.pk)).exists())

    def test_bulk_metadata_24_col_template_clear_and_atomic_rollback(self):
        self.assertEqual(len(HEADERS), 15)
        self.assertEqual(len(BULK_METADATA_TEMPLATE_HEADERS), 24)
        self.assertEqual(
            BULK_METADATA_TEMPLATE_HEADERS[8:12],
            ["lifecycle_status", "assigned_reviewer", "due_date", "due_note"],
        )

        self.client.force_login(self.admin)
        tpl_resp = self.client.get(reverse("manage_bulk_metadata"), {"download_template": "csv"})
        self.assertEqual(tpl_resp.status_code, 200)
        header_row = next(csv.reader(io.StringIO(tpl_resp.content.decode("utf-8-sig"))))
        self.assertEqual(len(header_row), 24)

        # Atomic rollback: row 1 valid, row 2 invalid reviewer -> NOTHING committed and ZERO notifications!
        csv_bad = (
            "material_id,title,assigned_reviewer,due_date,due_note\n"
            f"{self.mat1.pk},P3测试资料一,{self.reviewer.username},2026-12-30,原子导入测试\n"
            f"{self.mat2.pk},P3测试资料二,{self.outsider.username},2026-12-30,跨组失败\n"
        )
        upload_bad = SimpleUploadedFile("bulk_atomic_fail.csv", csv_bad.encode("utf-8"), content_type="text/csv")
        preview_bad = self.client.post(
            reverse("manage_bulk_metadata"),
            {"action": "preview", "atomic": "1", "metadata_file": upload_bad},
        )
        self.assertEqual(preview_bad.status_code, 200)
        self.assertContains(preview_bad, 'name="atomic"')
        self.assertContains(preview_bad, 'name="payload_json"')
        payload_json = preview_bad.context["preview_payload_json"]
        confirm_bad = self.client.post(
            reverse("manage_bulk_metadata"),
            {"action": "confirm", "atomic": "1", "payload_json": payload_json},
        )
        self.assertEqual(confirm_bad.status_code, 400)
        self.assertTrue(confirm_bad.context["result"]["rolled_back"])
        self.assertContains(confirm_bad, "全批原子提交已回滚", status_code=400)
        self.mat1.refresh_from_db()
        self.assertIsNone(self.mat1.assigned_reviewer_id)
        self.assertFalse(Notification.objects.filter(material=self.mat1).exists())

        # Valid CSV apply then __CLEAR__ via HTTP view
        csv_ok = (
            "material_id,assigned_reviewer,due_date,due_note\n"
            f"{self.mat1.pk},{self.reviewer.username},2026-12-29,首批送审\n"
        )
        upload_ok = SimpleUploadedFile("bulk_ok.csv", csv_ok.encode("utf-8"), content_type="text/csv")
        res_ok_resp = self.client.post(
            reverse("manage_bulk_metadata"),
            {"action": "apply", "atomic": "1", "metadata_file": upload_ok},
        )
        self.assertEqual(res_ok_resp.status_code, 200)
        self.assertFalse(res_ok_resp.context["result"]["rolled_back"])
        self.assertEqual(res_ok_resp.context["result"]["updated_count"], 1)
        self.mat1.refresh_from_db()
        self.assertEqual(self.mat1.assigned_reviewer_id, self.reviewer.pk)
        self.assertEqual(self.mat1.due_date, date(2026, 12, 29))
        self.assertEqual(self.mat1.due_note, "首批送审")

        csv_clear = f"material_id,assigned_reviewer,due_date,due_note\n{self.mat1.pk},__CLEAR__,__CLEAR__,__CLEAR__\n"
        upload_clear = SimpleUploadedFile("bulk_clear.csv", csv_clear.encode("utf-8"), content_type="text/csv")
        res_clear_resp = self.client.post(
            reverse("manage_bulk_metadata"),
            {"action": "apply", "metadata_file": upload_clear},
        )
        self.assertEqual(res_clear_resp.status_code, 200)
        self.assertEqual(res_clear_resp.context["result"]["updated_count"], 1)
        self.mat1.refresh_from_db()
        self.assertIsNone(self.mat1.assigned_reviewer_id)
        self.assertIsNone(self.mat1.due_date)
        self.assertEqual(self.mat1.due_note, "")

    def test_workbench_unassigned_in_review_queue_acl_isolated(self):
        self.mat1.lifecycle_status = Material.LifecycleStatus.IN_REVIEW
        self.mat1.assigned_reviewer = None
        self.mat1.save(update_fields=["lifecycle_status", "assigned_reviewer"])

        other_folder = Folder.objects.create(group=self.other_group, name="外部目录", created_by=self.outsider)
        other_mat = Material.objects.create(
            title="其他组未指派待审资料",
            folder=other_folder,
            uploaded_by=self.outsider,
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            assigned_reviewer=None,
        )
        other_mat.groups.add(self.other_group)

        # Group manager sees own managed group's unassigned material, NOT other_group's
        self.client.force_login(self.manager)
        mgr_wb = self.client.get(reverse("workbench"))
        self.assertEqual(mgr_wb.status_code, 200)
        self.assertContains(mgr_wb, "未指派审阅人的待审资料")
        self.assertContains(mgr_wb, self.mat1.title)
        self.assertNotContains(mgr_wb, other_mat.title)

        # Regular member (not managing any group) does NOT see the manager card
        self.client.force_login(self.reviewer)
        mem_wb = self.client.get(reverse("workbench"))
        self.assertEqual(mem_wb.status_code, 200)
        self.assertNotContains(mem_wb, "未指派审阅人的待审资料")

        # Auditor does NOT see the manager card
        self.client.force_login(self.auditor)
        aud_wb = self.client.get(reverse("workbench"))
        self.assertEqual(aud_wb.status_code, 200)
        self.assertNotContains(aud_wb, "未指派审阅人的待审资料")

    def test_p3_bulk_review_sod_locks_clear_flags_and_xlsx_atomic_rollback(self):
        # 1) ops_admin SoD blocked as target assigned_reviewer and as actor
        with self.assertRaises(BulkOrganizeValidationError):
            execute_bulk_organize(
                self.manager,
                [{"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()}],
                assigned_reviewer=self.ops_admin,
            )
        with self.assertRaises(BulkOrganizeNotFoundError):
            execute_bulk_organize(
                self.ops_admin,
                [{"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()}],
                due_note="ops hidden",
            )
        pub_grp = ArchiveGroup.objects.create(name="P3 Public SoD", is_public=True)
        pub_mat = Material.objects.create(title="P3 Public Mat", uploaded_by=self.manager)
        pub_mat.groups.add(pub_grp)
        with self.assertRaises(BulkOrganizePermissionError):
            execute_bulk_organize(
                self.ops_admin,
                [{"material_id": pub_mat.pk, "expected_updated_at": pub_mat.updated_at.isoformat()}],
                due_note="ops sod blocked",
            )

        for restricted in (self.auditor, self.ops_admin):
            self.client.force_login(restricted)
            self.assertEqual(
                self.client.post(
                    reverse("bulk_materials"),
                    {"materials": [str(self.mat1.pk)], "action": "organize", "confirmed": "yes"},
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.post(
                    reverse("bulk_materials"),
                    {"materials": [str(pub_mat.pk)], "action": "organize", "confirmed": "yes"},
                ).status_code,
                404,
            )
            r_up_sod = self.client.post(
                reverse("upload"),
                {
                    "record_type": Material.RecordType.MATERIAL,
                    "title": "SoD Upload",
                    "groups": [str(pub_grp.pk)],
                    "confirm_public_upload": "on",
                    "files": SimpleUploadedFile("sod.txt", b"sod", content_type="text/plain"),
                },
            )
            self.assertIn(r_up_sod.status_code, (200, 403, 404))
            self.assertFalse(Material.objects.filter(title="SoD Upload").exists())

        self.client.force_login(self.manager)
        r_rev_sod = self.client.post(
            reverse("upload"),
            {
                "record_type": Material.RecordType.MATERIAL,
                "title": "SoD Reviewer Upload",
                "groups": [str(self.group.pk)],
                "folder": str(self.folder.pk),
                "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                "assigned_reviewer": str(self.auditor.pk),
                "files": SimpleUploadedFile("rev_sod.txt", b"rev sod", content_type="text/plain"),
            },
        )
        self.assertEqual(r_rev_sod.status_code, 200)
        self.assertFalse(Material.objects.filter(title="SoD Reviewer Upload").exists())

        # 2) Folder lock & ARCHIVED lifecycle lock block non-manager contributor
        locked_folder = Folder.objects.create(
            group=self.group, name="LockedP3", is_locked=True, created_by=self.manager
        )
        locked_mat = Material.objects.create(
            title="锁定目录资料",
            folder=locked_folder,
            uploaded_by=self.reviewer,
            lifecycle_status=Material.LifecycleStatus.DRAFT,
        )
        locked_mat.groups.add(self.group)
        archived_by_mgr = Material.objects.create(
            title="已归档资料-管理员",
            folder=self.folder,
            uploaded_by=self.manager,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
        )
        archived_by_mgr.groups.add(self.group)
        archived_own = Material.objects.create(
            title="已归档资料-成员",
            folder=self.folder,
            uploaded_by=self.reviewer,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
        )
        archived_own.groups.add(self.group)

        for blocked_mat in (locked_mat, archived_by_mgr):
            with self.assertRaises(BulkOrganizePermissionError):
                execute_bulk_organize(
                    self.reviewer,
                    [{"material_id": blocked_mat.pk, "expected_updated_at": blocked_mat.updated_at.isoformat()}],
                    due_note="should fail",
                )
        with self.assertRaises(BulkOrganizePermissionError):
            execute_bulk_organize(
                self.reviewer,
                [{"material_id": archived_own.pk, "expected_updated_at": archived_own.updated_at.isoformat()}],
                lifecycle_status=Material.LifecycleStatus.DRAFT,
            )

        # 3) Web /materials/bulk/ clear_assigned_reviewer, clear_due_date, clear_due_note flags
        self.client.force_login(self.manager)
        execute_bulk_organize(
            self.manager,
            [{"material_id": self.mat1.pk, "expected_updated_at": self.mat1.updated_at.isoformat()}],
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
            assigned_reviewer=self.reviewer,
            due_date=date(2026, 12, 31),
            due_note="待清空备注",
        )
        self.mat1.refresh_from_db()
        r_clear = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(self.mat1.pk)],
                "action": "organize",
                "confirmed": "yes",
                "clear_assigned_reviewer": "on",
                "clear_due_date": "on",
                "clear_due_note": "on",
                f"expected_updated_at_{self.mat1.pk}": self.mat1.updated_at.isoformat(),
            },
        )
        self.assertEqual(r_clear.status_code, 302)
        self.mat1.refresh_from_db()
        self.assertIsNone(self.mat1.assigned_reviewer_id)
        self.assertIsNone(self.mat1.due_date)
        self.assertEqual(self.mat1.due_note, "")

        # 4) 24-col XLSX template & atomic=1 rollback creates ZERO AuditLogs
        self.client.force_login(self.admin)
        xlsx_tpl = self.client.get(reverse("manage_bulk_metadata"), {"download_template": "xlsx"})
        self.assertEqual(xlsx_tpl.status_code, 200)
        wb = load_workbook(io.BytesIO(xlsx_tpl.content), read_only=True)
        headers_xlsx = [c for c in next(wb.active.iter_rows(min_row=1, max_row=1, values_only=True)) if c is not None]
        wb.close()
        self.assertEqual(len(headers_xlsx), 24)

        audit_before = AuditLog.objects.count()
        csv_bad = (
            "material_id,assigned_reviewer,due_date\n"
            f"{self.mat1.pk},{self.reviewer.username},2026-12-30\n"
            f"{self.mat2.pk},{self.ops_admin.username},2026-12-30\n"
        )
        r_fail = self.client.post(
            reverse("manage_bulk_metadata"),
            {
                "action": "apply",
                "atomic": "1",
                "metadata_file": SimpleUploadedFile("atomic_sod_fail.csv", csv_bad.encode(), content_type="text/csv"),
            },
        )
        self.assertEqual(r_fail.status_code, 400)
        self.assertTrue(r_fail.context["result"]["rolled_back"])
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # 5) Cross-group manager & ops_admin on /workbench/ unassigned_in_review
        self.mat1.lifecycle_status = Material.LifecycleStatus.IN_REVIEW
        self.mat1.assigned_reviewer = None
        self.mat1.save(update_fields=["lifecycle_status", "assigned_reviewer"])

        self.client.force_login(self.outsider)
        out_wb = self.client.get(reverse("workbench"))
        self.assertEqual(out_wb.status_code, 200)
        self.assertNotContains(out_wb, self.mat1.title)

        self.client.force_login(self.ops_admin)
        ops_wb = self.client.get(reverse("workbench"))
        self.assertEqual(ops_wb.status_code, 200)
        self.assertNotContains(ops_wb, "未指派审阅人的待审资料")


class TemplateBindingAndSensitivityTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("p3t_admin", "p3t_admin@example.com", "pw123456")
        self.manager = User.objects.create_user("p3t_mgr", "p3t_mgr@example.com", "pw123456")
        self.member = User.objects.create_user("p3t_mem", "p3t_mem@example.com", "pw123456")
        self.outsider = User.objects.create_user("p3t_out", "p3t_out@example.com", "pw123456")
        self.auditor = User.objects.create_user("p3t_aud", "p3t_aud@example.com", "pw123456", is_staff=True)
        UserAccountState.objects.create(
            user=self.auditor,
            security_role=UserAccountState.SecurityRole.AUDITOR,
            must_change_password=False,
        )

        self.project = ArchiveGroup.objects.create(
            name="P3既有课题",
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.CONFIDENTIAL,
        )
        self.secret_group = ArchiveGroup.objects.create(
            name="P3绝密项目",
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
            allow_external_share=False,
        )
        self.public_group = ArchiveGroup.objects.create(name="P3公开交流", is_public=True)
        self.mismatch_group = ArchiveGroup.objects.create(
            name="2026机密专项测试组",
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.NORMAL,
        )
        GroupMembership.objects.create(group=self.project, user=self.manager, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.project, user=self.member, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(group=self.secret_group, user=self.manager, role=GroupMembership.Role.MANAGER)

        self.template = FolderTemplate.objects.create(
            name="结题标准模板",
            is_active=True,
            created_by=self.admin,
            structure_json=[
                {"name": "Papers", "required": True, "children": [{"name": "Final", "required": True}]},
                {"name": "Data", "required": False, "children": [{"name": "Raw", "required": True}]},
                {"name": "Report", "required": True},
            ],
        )

        # Existing folders without template binding and mixed casing
        self.existing_papers = Folder.objects.create(group=self.project, name="papers", created_by=self.manager)
        self.existing_data = Folder.objects.create(group=self.project, name="DATA", created_by=self.manager)
        self.existing_raw = Folder.objects.create(
            group=self.project, parent=self.existing_data, name="raw", created_by=self.manager
        )

    def test_preview_apply_bind_and_backfill_existing_project_and_stats(self):
        preview = preview_folder_template_application(self.manager, self.project, self.template)
        # existing: papers, DATA, DATA/raw => 3 matched; missing: papers/Final, Report => 2 missing
        self.assertEqual(preview["matched_count"], 3)
        self.assertEqual(preview["missing_count"], 2)

        with (
            patch("library.views.search.bump_facet_catalog_version") as mock_bump,
            self.captureOnCommitCallbacks(execute=True),
        ):
            res = apply_folder_template(self.manager, self.project, self.template)
        self.assertEqual(res["reused_count"], 3)
        self.assertEqual(res["created_count"], 2)
        self.assertGreaterEqual(mock_bump.call_count, 1)

        self.existing_papers.refresh_from_db()
        self.existing_data.refresh_from_db()
        self.existing_raw.refresh_from_db()
        self.assertEqual(self.existing_papers.template_id, self.template.pk)
        self.assertEqual(self.existing_data.template_id, self.template.pk)
        self.assertEqual(self.existing_raw.template_id, self.template.pk)

        report_folder = Folder.objects.get(group=self.project, name="Report", deleted_at__isnull=True)
        self.assertEqual(report_folder.template_id, self.template.pk)

        # Soft-delete Report folder, then backfill missing required folders via web no-JS UI
        from django.utils import timezone

        report_folder.deleted_at = timezone.now()
        report_folder.save(update_fields=["deleted_at"])

        self.client.force_login(self.manager)
        proj_url = reverse("project_detail", args=[self.project.pk])
        proj_resp = self.client.get(proj_url)
        self.assertEqual(proj_resp.status_code, 200)
        self.assertContains(proj_resp, "应用 / 关联目录模板")
        self.assertContains(proj_resp, "一键补齐缺失必交目录")

        # Preview POST -> redirects with ?preview_template_id=
        prev_post = self.client.post(
            reverse("apply_group_folder_template", args=[self.project.pk]),
            {"template_id": str(self.template.pk), "action": "preview", "next": proj_url},
        )
        self.assertEqual(prev_post.status_code, 302)
        self.assertIn(f"preview_template_id={self.template.pk}", prev_post["Location"])
        prev_page = self.client.get(prev_post["Location"])
        self.assertContains(prev_page, "模板应用预览")

        # Backfill POST recreates Report folder and redirects back
        backfill_resp = self.client.post(
            reverse("backfill_group_folder_template", args=[self.project.pk]),
            {"next": proj_url},
        )
        self.assertRedirects(backfill_resp, proj_url, fetch_redirect_response=False)
        self.assertTrue(
            Folder.objects.filter(
                group=self.project,
                normalized_name="report",
                template=self.template,
                deleted_at__isnull=True,
            ).exists()
        )
        # Non-manager gets 404 on backfill
        self.client.force_login(self.member)
        self.assertEqual(
            self.client.post(reverse("backfill_group_folder_template", args=[self.project.pk])).status_code,
            404,
        )
        mem_proj = self.client.get(proj_url)
        self.assertNotContains(mem_proj, "应用 / 关联目录模板")

        # Verify /publications/stats/ reflects bound template deliverable completeness
        self.client.force_login(self.manager)
        stats_resp = self.client.get(reverse("research_stats"))
        self.assertEqual(stats_resp.status_code, 200)
        self.assertContains(stats_resp, self.project.name)

    def test_sensitivity_badges_acl_isolation_and_manage_groups_mismatch_warning(self):
        mat = Material.objects.create(
            title="跨公开与机密组资料",
            uploaded_by=self.manager,
        )
        mat.groups.add(self.public_group, self.project)
        MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name="acl.txt",
            file_size=10,
            status=MaterialVersion.Status.READY,
            created_by=self.manager,
        )

        # Manager sees confidential badge on projects, project_detail, directory, and detail
        self.client.force_login(self.manager)
        for url in [
            reverse("projects"),
            reverse("project_detail", args=[self.project.pk]),
            reverse("folder_root", args=[self.project.pk]),
            reverse("material_detail", args=[mat.pk]),
        ]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            self.assertContains(resp, "机密（动态水印）", msg_prefix=url)

        proj_list = self.client.get(reverse("projects"))
        self.assertContains(proj_list, "绝密（水印+禁外链）")

        # Outsider can see mat via public_group, MUST NOT see confidential group's name or badge!
        self.client.force_login(self.outsider)
        out_detail = self.client.get(reverse("material_detail", args=[mat.pk]))
        self.assertEqual(out_detail.status_code, 200)
        self.assertNotContains(out_detail, "机密（动态水印）")
        self.assertNotContains(out_detail, self.project.name)

        # Admin manage_groups shows mismatch warning for mismatch_group
        self.client.force_login(self.admin)
        mg_resp = self.client.get(reverse("manage_groups"))
        self.assertEqual(mg_resp.status_code, 200)
        self.assertContains(mg_resp, "data-sensitivity-mismatch-alert")
        self.assertContains(mg_resp, "名称与密级不匹配 · 待核对")
        self.assertContains(mg_resp, self.mismatch_group.name)

        # Fix sensitivity to confidential -> mismatch warning clears
        self.client.post(
            reverse("edit_managed_group", args=[self.mismatch_group.pk]),
            {
                "name": self.mismatch_group.name,
                "description": "",
                "is_active": "on",
                "sensitivity": ArchiveGroup.Sensitivity.CONFIDENTIAL,
                "allow_external_share_present": "1",
            },
        )
        mg_after = self.client.get(reverse("manage_groups"))
        self.assertNotContains(mg_after, "data-sensitivity-mismatch-alert")
        self.assertNotContains(mg_after, "名称与密级不匹配 · 待核对")

    def test_p3_template_directory_ui_audit_stats_and_secret_badge_acl(self):
        # 1) Template apply & backfill via directory.html + AuditLog + stats completeness update
        self.client.force_login(self.manager)
        dir_root_url = reverse("folder_root", args=[self.project.pk])
        r_dir = self.client.get(dir_root_url)
        self.assertEqual(r_dir.status_code, 200)
        self.assertContains(r_dir, "应用 / 关联目录模板")

        r_apply = self.client.post(
            reverse("apply_group_folder_template", args=[self.project.pk]),
            {"template_id": str(self.template.pk), "action": "apply", "next": dir_root_url},
        )
        self.assertRedirects(r_apply, dir_root_url, fetch_redirect_response=False)
        self.assertTrue(
            AuditLog.objects.filter(action="folder.template.apply", object_id=str(self.project.pk)).exists()
        )

        # Put a material inside Papers/Final so 2 required items (Papers + Final) count toward completion
        final_folder = Folder.objects.get(group=self.project, name="Final", deleted_at__isnull=True)
        mat_in_final = Material.objects.create(title="必交定稿", folder=final_folder, uploaded_by=self.manager)
        mat_in_final.groups.add(self.project)
        stats_resp = self.client.get(reverse("research_stats"), {"group": self.project.pk})
        self.assertEqual(stats_resp.status_code, 200)
        overview = stats_resp.context["stats"]["overview"]
        self.assertEqual(overview["template_total_required"], 4)
        self.assertEqual(overview["template_completed_required"], 2)

        # Backfill AuditLog check & auditor SoD 404
        r_backfill = self.client.post(
            reverse("backfill_group_folder_template", args=[self.project.pk]),
            {"next": dir_root_url},
        )
        self.assertRedirects(r_backfill, dir_root_url, fetch_redirect_response=False)
        self.assertTrue(
            AuditLog.objects.filter(action="folder.template.backfill", object_id=str(self.project.pk)).exists()
        )
        self.client.force_login(self.auditor)
        self.assertEqual(
            self.client.post(
                reverse("apply_group_folder_template", args=[self.project.pk]),
                {"template_id": str(self.template.pk), "action": "apply"},
            ).status_code,
            404,
        )

        # 2) Secret group badge across project_detail, directory, detail + 404 existence hiding for outsider
        secret_folder = Folder.objects.create(group=self.secret_group, name="绝密目录", created_by=self.manager)
        secret_mat = Material.objects.create(title="绝密内部文档", folder=secret_folder, uploaded_by=self.manager)
        secret_mat.groups.add(self.secret_group)

        self.client.force_login(self.manager)
        for url in (
            reverse("project_detail", args=[self.secret_group.pk]),
            reverse("folder_root", args=[self.secret_group.pk]),
            reverse("material_detail", args=[secret_mat.pk]),
        ):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
            self.assertContains(r, "绝密（水印+禁外链）", msg_prefix=url)

        self.client.force_login(self.outsider)
        for url in (
            reverse("project_detail", args=[self.secret_group.pk]),
            reverse("folder_root", args=[self.secret_group.pk]),
            reverse("material_detail", args=[secret_mat.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 404, url)

        # 3) manage_groups mismatch warning also flags English "secret" keyword
        ArchiveGroup.objects.create(
            name="Project Top Secret Lab", is_public=False, sensitivity=ArchiveGroup.Sensitivity.NORMAL
        )
        self.client.force_login(self.admin)
        mg_secret = self.client.get(reverse("manage_groups"))
        self.assertEqual(mg_secret.status_code, 200)
        self.assertContains(mg_secret, "Project Top Secret Lab")
        self.assertContains(mg_secret, "data-sensitivity-mismatch-alert")
