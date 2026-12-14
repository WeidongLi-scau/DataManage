"""Gate 2 Challenger Shard 1 — Empirical Security & Boundary Adversarial Regression Tests (Track C4 / R6)."""

from __future__ import annotations

from datetime import timedelta
import gzip
import hashlib
import io
import json
import stat
import tarfile
import time
import zipfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
import openpyxl
from pypdf import PdfReader, PdfWriter

from library.models import (
    ArchiveGroup,
    AuditLog,
    ExternalShareLink,
    Folder,
    GroupMembership,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    NotificationWebhook,
    PersonalAccessToken,
    PublicationMetadata,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
    UserTOTPDevice,
)
from library.services.archives import (
    convert_archive_to_zip_bytes,
    extract_archive_to_folder,
    inspect_archive,
)
from library.services.preview import (
    extract_zip_to_folder,
    inspect_zip_archive,
    preflight_zip_extraction,
    read_zip_member_bytes,
)
from library.services.totp import (
    decrypt_totp_secret,
    totp_code,
    verify_device_totp,
)

User = get_user_model()


def _make_pdf_bytes(*, extra_raw: bytes = b"") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=400, height=400)
    buf = io.BytesIO()
    writer.write(buf)
    data = buf.getvalue()
    if extra_raw:
        data = data + b"\n" + extra_raw
    return data


def _make_docm_bytes(*, with_macro: bool = True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>',
        )
        zf.writestr(
            "word/document.xml", "<w:document><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>"
        )
        if with_macro:
            zf.writestr("word/vbaProject.bin", b"VBA-MACRO-PAYLOAD")
    return buf.getvalue()


def _make_tgz_bytes(entries: list[tuple[str, bytes | str, str]]) -> bytes:
    """Create a .tar.gz in memory. Each entry is (name, data_or_linkname, kind: 'file'|'symlink')."""
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            for name, payload, kind in entries:
                info = tarfile.TarInfo(name=name)
                if kind == "symlink":
                    info.type = tarfile.SYMTYPE
                    info.linkname = str(payload)
                    info.size = 0
                    tf.addfile(info)
                else:
                    raw = payload if isinstance(payload, bytes) else payload.encode("utf-8")
                    info.type = tarfile.REGTYPE
                    info.size = len(raw)
                    tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def _attach_version(material: Material, user, filename: str, payload: bytes, content_type: str = "application/pdf"):
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    ver = MaterialVersion.objects.create(
        material=material,
        version_number=1,
        original_name=filename,
        extension=ext,
        file_size=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
        content_type=content_type,
        status=MaterialVersion.Status.READY,
        created_by=user,
    )
    ver.original_file.save(filename, SimpleUploadedFile(filename, payload, content_type=content_type))
    material.current_version = ver
    material.save(update_fields=["current_version"])
    return ver


class R6SoDACLConcealmentTests(TestCase):
    """Probe SoD & ACL concealment boundaries for ops_admin and auditor (with is_staff=True)."""

    def setUp(self):
        self.superuser = User.objects.create_user(
            username="r6_super",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(
            user=self.superuser,
            security_role=UserAccountState.SecurityRole.STANDARD,
            must_change_password=False,
        )

        # Explicitly set is_staff=True on ops_admin & auditor to probe SoD enforcement
        self.ops = User.objects.create_user(
            username="r6_ops_staff",
            password="Password123!",
            is_staff=True,
            is_superuser=False,
        )
        UserAccountState.objects.create(
            user=self.ops,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
            must_change_password=False,
        )

        self.auditor = User.objects.create_user(
            username="r6_auditor_staff",
            password="Password123!",
            is_staff=True,
            is_superuser=False,
        )
        UserAccountState.objects.create(
            user=self.auditor,
            security_role=UserAccountState.SecurityRole.AUDITOR,
            must_change_password=False,
        )

        self.normal_user = User.objects.create_user(
            username="r6_normal_u",
            password="Password123!",
            is_staff=False,
            is_superuser=False,
        )
        UserAccountState.objects.create(
            user=self.normal_user,
            security_role=UserAccountState.SecurityRole.STANDARD,
            must_change_password=False,
        )

        self.category = MaterialCategory.objects.create(name="R6SecCat", is_active=True)

        self.normal_grp = ArchiveGroup.objects.create(
            name="R6 Normal Lab",
            is_active=True,
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.NORMAL,
        )
        self.normal_grp.members.add(self.superuser, self.normal_user)
        self.normal_grp.managers.add(self.superuser)
        GroupMembership.objects.create(user=self.superuser, group=self.normal_grp, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(
            user=self.normal_user, group=self.normal_grp, role=GroupMembership.Role.CONTRIBUTOR
        )

        self.public_grp = ArchiveGroup.objects.create(
            name="R6 Public Open Lab",
            is_active=True,
            is_public=True,
            sensitivity=ArchiveGroup.Sensitivity.NORMAL,
        )
        self.public_grp.members.add(self.superuser)
        self.public_grp.managers.add(self.superuser)
        GroupMembership.objects.create(user=self.superuser, group=self.public_grp, role=GroupMembership.Role.MANAGER)

        self.secret_grp = ArchiveGroup.objects.create(
            name="R6 Top Secret Vault",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
            allow_external_share=False,
        )
        self.secret_grp.members.add(self.superuser)
        self.secret_grp.managers.add(self.superuser)
        GroupMembership.objects.create(user=self.superuser, group=self.secret_grp, role=GroupMembership.Role.MANAGER)

        self.secret_folder = Folder.objects.create(
            group=self.secret_grp,
            name="SecretFolderActive",
            created_by=self.superuser,
        )
        self.secret_deleted_folder = Folder.objects.create(
            group=self.secret_grp,
            name="SecretFolderDeleted",
            created_by=self.superuser,
            deleted_at=timezone.now(),
        )

        pdf_bytes = _make_pdf_bytes()
        self.normal_mat = Material.objects.create(
            title="NORMAL_PRIVATE_NOTE",
            tags="shared_tag_probe",
            category=self.category,
            uploaded_by=self.superuser,
        )
        self.normal_mat.groups.add(self.normal_grp)
        _attach_version(self.normal_mat, self.superuser, "normal_doc.pdf", pdf_bytes)

        self.public_mat = Material.objects.create(
            title="PUBLIC_OPEN_NOTE",
            tags="shared_tag_probe",
            category=self.category,
            uploaded_by=self.superuser,
        )
        self.public_mat.groups.add(self.public_grp)
        _attach_version(self.public_mat, self.superuser, "public_doc.pdf", pdf_bytes)

        self.secret_mat = Material.objects.create(
            title="TOP_SECRET_QUANTUM_KEY_991",
            description="SECRET_DESC_991",
            tags="shared_tag_probe, secret_only_tag",
            category=self.category,
            folder=self.secret_folder,
            uploaded_by=self.superuser,
        )
        self.secret_mat.groups.add(self.secret_grp)
        _attach_version(self.secret_mat, self.superuser, "secret_payload_123.pdf", pdf_bytes)

        self.secret_deleted_mat = Material.objects.create(
            title="DELETED_SECRET_BLUEPRINT_882",
            category=self.category,
            uploaded_by=self.superuser,
            deleted_at=timezone.now(),
            deleted_by=self.superuser,
        )
        self.secret_deleted_mat.groups.add(self.secret_grp)
        _attach_version(self.secret_deleted_mat, self.superuser, "deleted_secret.pdf", pdf_bytes)

        self.secret_col = MaterialCollection.objects.create(
            name="Secret Collection 773",
            created_by=self.superuser,
            is_active=True,
        )
        self.secret_col.groups.add(self.secret_grp)
        self.secret_mat.collections.add(self.secret_col)

        self.secret_batch = UploadBatch.objects.create(title="Secret Batch 554", created_by=self.superuser)
        UploadBatchItem.objects.create(
            batch=self.secret_batch,
            material=self.secret_mat,
            original_name="secret_payload_123.pdf",
            status=MaterialVersion.Status.READY,
        )

        self.secret_webhook = NotificationWebhook.objects.create(
            name="Secret Hook",
            provider=NotificationWebhook.Provider.GENERIC_JSON,
            url="https://hooks.example.invalid/secret",
            group=self.secret_grp,
            created_by=self.superuser,
            is_active=True,
        )

        _, self.ops_pat = PersonalAccessToken.create_token(
            user=self.ops,
            name="Ops Full Scope PAT",
            scopes=["read", "write", "delete"],
        )
        _, self.auditor_pat = PersonalAccessToken.create_token(
            user=self.auditor,
            name="Auditor Full Scope PAT",
            scopes=["read", "write", "delete"],
        )

    def _assert_web_direct_and_batch_concealed(self, actor: User, label: str):
        client = Client()
        client.force_login(actor)

        # Direct material access / download / preview / edit / delete / share
        for url in (
            reverse("material_detail", args=[self.secret_mat.pk]),
            reverse("download_material", args=[self.secret_mat.pk]),
            reverse("preview_content", args=[self.secret_mat.pk]),
            reverse("edit_material", args=[self.secret_mat.pk]),
            reverse("material_shares", args=[self.secret_mat.pk]),
            reverse("project_detail", args=[self.secret_grp.pk]),
            reverse("folder_root", args=[self.secret_grp.pk]),
            reverse("folder_browse", args=[self.secret_grp.pk, self.secret_folder.pk]),
            reverse("collection_detail", args=[self.secret_col.pk]),
            reverse("collection_export", args=[self.secret_col.pk]),
            reverse("group_membership_manage", args=[self.secret_grp.pk]),
        ):
            resp = client.get(url)
            self.assertEqual(resp.status_code, 404, f"[{label}] GET {url} leaked status {resp.status_code}")

        for post_url in (
            reverse("edit_material", args=[self.secret_mat.pk]),
            reverse("delete_material", args=[self.secret_mat.pk]),
            reverse("material_shares", args=[self.secret_mat.pk]),
            reverse("restore_material", args=[self.secret_deleted_mat.pk]),
            reverse("folder_restore", args=[self.secret_deleted_folder.pk]),
            reverse("group_membership_manage", args=[self.secret_grp.pk]),
        ):
            resp = client.post(post_url, {"title": "Hijacked"})
            self.assertEqual(resp.status_code, 404, f"[{label}] POST {post_url} leaked status {resp.status_code}")

        # Search & export must NOT leak secret or non-member private material (use non-title queries so search input echo cannot mask results)
        for q_val, expect_public in (("SECRET_DESC_991", False), ("shared_tag_probe", True)):
            r_search = client.get(reverse("home"), {"q": q_val})
            self.assertEqual(r_search.status_code, 200)
            search_html = r_search.content.decode("utf-8")
            self.assertNotIn("TOP_SECRET_QUANTUM_KEY_991", search_html, f"[{label}] search leak ({q_val})")
            self.assertNotIn("NORMAL_PRIVATE_NOTE", search_html, f"[{label}] private group search leak ({q_val})")
            if expect_public:
                self.assertIn("PUBLIC_OPEN_NOTE", search_html, f"[{label}] public search recall ({q_val})")

            r_export = client.get(reverse("export_search"), {"q": q_val, "format": "csv"})
            self.assertEqual(r_export.status_code, 200)
            export_csv = r_export.content.decode("utf-8")
            self.assertNotIn("TOP_SECRET_QUANTUM_KEY_991", export_csv, f"[{label}] export leak ({q_val})")
            self.assertNotIn("NORMAL_PRIVATE_NOTE", export_csv, f"[{label}] private group export leak ({q_val})")
            if expect_public:
                self.assertIn("PUBLIC_OPEN_NOTE", export_csv, f"[{label}] public export recall ({q_val})")

        # /manage/groups/ must conceal secret group
        r_mg = client.get(reverse("manage_groups"))
        if r_mg.status_code == 200:
            self.assertNotIn(self.secret_grp.name, r_mg.content.decode("utf-8"))
        r_mg_edit = client.get(reverse("edit_managed_group", args=[self.secret_grp.pk]))
        self.assertEqual(r_mg_edit.status_code, 404, f"[{label}] manage_groups_edit leaked secret group")

    def _assert_web_webhooks_and_batch_status_concealed(self, actor: User, label: str):
        client = Client()
        client.force_login(actor)
        with self.subTest(probe="webhooks"):
            self.assertEqual(
                client.get(reverse("manage_webhooks")).status_code,
                404,
                f"[{label}] GET manage_webhooks",
            )
            self.assertEqual(
                client.post(
                    reverse("manage_webhooks"),
                    {"action": "delete", "webhook_id": self.secret_webhook.pk},
                ).status_code,
                404,
                f"[{label}] POST manage_webhooks delete",
            )
            self.assertTrue(NotificationWebhook.objects.filter(pk=self.secret_webhook.pk).exists())
        with self.subTest(probe="upload_batch_detail"):
            r_batch = client.get(reverse("upload_batch_detail", args=[self.secret_batch.pk]))
            self.assertEqual(r_batch.status_code, 404, f"[{label}] upload_batch_detail leaked {r_batch.status_code}")
        with self.subTest(probe="upload_batch_status"):
            r_bstat = client.get(reverse("upload_batch_status", args=[self.secret_batch.pk]))
            self.assertEqual(r_bstat.status_code, 404, f"[{label}] upload_batch_status leaked {r_bstat.status_code}")

    def _assert_web_edit_restore_bulk_concealed(self, actor: User, label: str):
        client = Client()
        client.force_login(actor)

        with self.subTest(probe="edit_normal_and_public_material_blocked_by_sod"):
            r_edit_norm = client.get(reverse("edit_material", args=[self.normal_mat.pk]))
            self.assertEqual(r_edit_norm.status_code, 404, f"[{label}] GET edit_material(normal_mat) leaked")
            r_edit_pub = client.get(reverse("edit_material", args=[self.public_mat.pk]))
            self.assertEqual(r_edit_pub.status_code, 404, f"[{label}] GET edit_material(public_mat) leaked")

        with self.subTest(probe="edit_normal_material_post_blocked_and_cannot_attach_secret_group"):
            r_post_norm = client.post(
                reverse("edit_material", args=[self.normal_mat.pk]),
                {
                    "title": "Hijacked Normal",
                    "record_type": Material.RecordType.MATERIAL,
                    "groups": [self.normal_grp.pk, self.secret_grp.pk],
                    "tags": self.normal_mat.tags,
                },
            )
            self.assertEqual(r_post_norm.status_code, 404, f"[{label}] POST edit_material(normal_mat) leaked")
            self.normal_mat.refresh_from_db()
            self.assertEqual(self.normal_mat.title, "NORMAL_PRIVATE_NOTE")
            self.assertFalse(
                self.normal_mat.groups.filter(pk=self.secret_grp.pk).exists(),
                f"[{label}] attached secret_grp via normal material edit",
            )

        with self.subTest(probe="recycle_bin_list_and_restore"):
            r_bin = client.get(reverse("recycle_bin"))
            self.assertEqual(r_bin.status_code, 200)
            bin_html = r_bin.content.decode("utf-8")
            self.assertNotIn("DELETED_SECRET_BLUEPRINT_882", bin_html, f"[{label}] recycle_bin leaked secret material")
            self.assertNotIn("SecretFolderDeleted", bin_html, f"[{label}] recycle_bin leaked secret folder")

            client.post(
                reverse("recycle_bin_batch"),
                {"operation": "restore_materials", "materials": [self.secret_deleted_mat.pk]},
            )
            self.secret_deleted_mat.refresh_from_db()
            self.assertIsNotNone(
                self.secret_deleted_mat.deleted_at,
                f"[{label}] recycle_bin_batch restored deleted secret material!",
            )

        with self.subTest(probe="recycle_bin_purge_materials"):
            # Ensure item is deleted before probing purge
            if self.secret_deleted_mat.deleted_at is None:
                self.secret_deleted_mat.deleted_at = timezone.now()
                self.secret_deleted_mat.save(update_fields=["deleted_at"])
            client.post(
                reverse("recycle_bin_batch"),
                {"operation": "purge_materials", "confirmed": "yes", "materials": [self.secret_deleted_mat.pk]},
            )
            self.assertTrue(
                Material.objects.filter(pk=self.secret_deleted_mat.pk).exists(),
                f"[{label}] recycle_bin_batch purged deleted secret material!",
            )

        with self.subTest(probe="recycle_bin_purge_folder"):
            client.post(
                reverse("recycle_bin_batch"),
                {"operation": "purge_folder", "confirmed": "yes", "folder_id": self.secret_deleted_folder.pk},
            )
            self.assertTrue(
                Folder.objects.filter(pk=self.secret_deleted_folder.pk).exists(),
                f"[{label}] recycle_bin_batch purged deleted secret folder!",
            )

        with self.subTest(probe="bulk_organize"):
            client.post(
                reverse("bulk_materials"),
                {"action": "organize", "materials": [self.secret_mat.pk], "set_tags": "pwned"},
            )
            self.secret_mat.refresh_from_db()
            self.assertEqual(self.secret_mat.title, "TOP_SECRET_QUANTUM_KEY_991")
            self.assertNotIn("pwned", self.secret_mat.tags)

        with self.subTest(probe="manage_tags_mutation"):
            client.post(
                reverse("manage_tags"),
                {
                    "source_tag_id": self.secret_mat.tag_items.get(name="shared_tag_probe").pk,
                    "target_name": "hijacked_tag",
                },
            )
            self.secret_mat.refresh_from_db()
            self.assertNotIn(
                "hijacked_tag",
                self.secret_mat.tags,
                f"[{label}] manage_tags mutated tags on secret material!",
            )

    def _assert_admin_secret_concealed(self, actor: User, label: str):
        from django.contrib.auth.models import Permission

        # Grant Django Admin model permissions to verify library/admin.py itself enforces SoD concealment
        perms = Permission.objects.filter(
            content_type__app_label="library",
            codename__in=[
                "view_archivegroup",
                "change_archivegroup",
                "view_groupmembership",
                "add_groupmembership",
                "change_groupmembership",
                "view_materialcollection",
                "view_uploadbatch",
                "view_externalsharelink",
            ],
        )
        actor.user_permissions.add(*perms)
        # Refresh permission cache
        actor = User.objects.get(pk=actor.pk)

        client = Client()
        client.force_login(actor)

        with self.subTest(probe="admin_archivegroup_list"):
            r_ag_list = client.get("/admin/library/archivegroup/")
            if r_ag_list.status_code == 200:
                self.assertNotIn(
                    self.secret_grp.name,
                    r_ag_list.content.decode("utf-8"),
                    f"[{label}] Django Admin ArchiveGroup list leaked secret group",
                )

        with self.subTest(probe="admin_archivegroup_change"):
            r_ag_chg = client.get(f"/admin/library/archivegroup/{self.secret_grp.pk}/change/")
            self.assertIn(
                r_ag_chg.status_code,
                {302, 403, 404},
                f"[{label}] Django Admin ArchiveGroup change returned {r_ag_chg.status_code}",
            )
            client.post(
                f"/admin/library/archivegroup/{self.secret_grp.pk}/change/",
                {
                    "name": self.secret_grp.name,
                    "sensitivity": ArchiveGroup.Sensitivity.NORMAL,
                    "is_active": "on",
                },
            )
            self.secret_grp.refresh_from_db()
            self.assertEqual(
                self.secret_grp.sensitivity,
                ArchiveGroup.Sensitivity.SECRET,
                f"[{label}] Django Admin downgraded secret group sensitivity!",
            )

        with self.subTest(probe="admin_groupmembership_list"):
            r_gm_list = client.get("/admin/library/groupmembership/")
            if r_gm_list.status_code == 200:
                self.assertNotIn(
                    self.secret_grp.name,
                    r_gm_list.content.decode("utf-8"),
                    f"[{label}] Django Admin GroupMembership list leaked secret group",
                )

        with self.subTest(probe="admin_groupmembership_add"):
            client.post(
                "/admin/library/groupmembership/add/",
                {
                    "user": self.normal_user.pk,
                    "group": self.secret_grp.pk,
                    "role": GroupMembership.Role.MANAGER,
                },
            )
            self.assertFalse(
                GroupMembership.objects.filter(user=self.normal_user, group=self.secret_grp).exists(),
                f"[{label}] Django Admin allowed adding accomplice user to secret group!",
            )

        with self.subTest(probe="admin_collections"):
            resp = client.get("/admin/library/materialcollection/")
            if resp.status_code == 200:
                self.assertNotIn(
                    self.secret_col.name,
                    resp.content.decode("utf-8"),
                    f"[{label}] Django Admin materialcollection leaked {self.secret_col.name}",
                )

        with self.subTest(probe="admin_batches"):
            resp = client.get("/admin/library/uploadbatch/")
            if resp.status_code == 200:
                self.assertNotIn(
                    "Secret Batch 554",
                    resp.content.decode("utf-8"),
                    f"[{label}] Django Admin uploadbatch leaked Secret Batch 554",
                )

    def _assert_api_secret_concealed(self, raw_pat: str, label: str):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}

        with self.subTest(probe="api_capabilities"):
            r_caps = self.client.get("/api/v1/capabilities/", **headers)
            self.assertEqual(r_caps.status_code, 200)
            caps_json = r_caps.json()
            group_ids = [g["id"] for g in caps_json.get("groups", [])]
            self.assertNotIn(self.secret_grp.pk, group_ids, f"[{label}] /api/v1/capabilities/ leaked secret_grp")

        with self.subTest(probe="api_direct_404s"):
            for path in (
                f"/api/v1/projects/{self.secret_grp.pk}/tree/",
                f"/api/v1/materials/{self.secret_mat.pk}/",
                f"/api/v1/materials/{self.secret_mat.pk}/download/",
                f"/api/v1/materials/{self.secret_mat.pk}/similar/",
                f"/api/v1/materials/{self.secret_mat.pk}/graph/",
                f"/api/v1/materials/{self.secret_mat.pk}/diff/",
                f"/api/v1/batches/{self.secret_batch.pk}/",
                f"/api/v1/batches/{self.secret_batch.pk}/status/",
                f"/api/v1/collections/{self.secret_col.pk}/",
                f"/api/v1/collections/{self.secret_col.pk}/export/",
                f"/api/v1/folders/{self.secret_folder.pk}/download/",
            ):
                resp = self.client.get(path, **headers)
                self.assertEqual(resp.status_code, 404, f"[{label}] API GET {path} leaked status {resp.status_code}")

        with self.subTest(probe="api_search_deleted_export_passages"):
            r_mat_search = self.client.get("/api/v1/materials/?q=TOP_SECRET_QUANTUM_KEY_991", **headers)
            self.assertEqual(r_mat_search.status_code, 200)
            self.assertEqual(r_mat_search.json().get("items"), [], f"[{label}] API search leaked secret material")

            r_del = self.client.get("/api/v1/materials/deleted/", **headers)
            self.assertEqual(r_del.status_code, 200)
            del_ids = [m["id"] for m in r_del.json().get("items", [])]
            self.assertNotIn(self.secret_deleted_mat.pk, del_ids, f"[{label}] API deleted leaked secret material")

            r_mat_exp = self.client.get("/api/v1/materials/export/?q=TOP_SECRET_QUANTUM_KEY_991&format=csv", **headers)
            self.assertEqual(r_mat_exp.status_code, 200)
            self.assertNotIn("TOP_SECRET_QUANTUM_KEY_991", r_mat_exp.content.decode("utf-8"))

            r_pass = self.client.get("/api/v1/search/passages/?q=TOP_SECRET", **headers)
            self.assertEqual(r_pass.status_code, 200)
            self.assertEqual(r_pass.json().get("items"), [])

        with self.subTest(probe="api_mutations_404"):
            for path, body in (
                (f"/api/v1/materials/{self.secret_deleted_mat.pk}/restore/", {}),
                (f"/api/v1/folders/{self.secret_deleted_folder.pk}/restore/", {}),
                (f"/api/v1/folders/{self.secret_folder.pk}/", {"name": "Hacked"}),
                (f"/api/v1/projects/{self.secret_grp.pk}/folders/", {"name": "Intruder"}),
                (
                    f"/api/v1/projects/{self.secret_grp.pk}/memberships/",
                    {"user_id": self.normal_user.pk, "role": "manager"},
                ),
                (
                    f"/api/v1/materials/{self.secret_mat.pk}/lock/",
                    {"is_locked": True},
                ),
                (
                    f"/api/v1/materials/{self.secret_mat.pk}/lifecycle/",
                    {"lifecycle_status": "approved"},
                ),
                (
                    "/api/v1/materials/batch-organize/",
                    {"items": [{"material_id": self.secret_mat.pk}], "operations": {"add_tags": ["pwn"]}},
                ),
                (
                    "/api/v1/materials/bulk/lifecycle/",
                    {"items": [{"material_id": self.secret_mat.pk}], "lifecycle_status": "approved"},
                ),
            ):
                method = self.client.patch if path == f"/api/v1/folders/{self.secret_folder.pk}/" else self.client.post
                resp = method(path, data=json.dumps(body), content_type="application/json", **headers)
                self.assertEqual(resp.status_code, 404, f"[{label}] API {path} returned {resp.status_code}")

        with self.subTest(probe="api_tags_merge_and_bulk_metadata"):
            r_tmerge = self.client.post(
                "/api/v1/tags/merge/",
                data=json.dumps({"source_tag": "shared_tag_probe", "target_name": "api_hijacked_tag"}),
                content_type="application/json",
                **headers,
            )
            self.secret_mat.refresh_from_db()
            self.assertNotIn(
                "api_hijacked_tag",
                self.secret_mat.tags,
                f"[{label}] API /tags/merge/ mutated secret material tags! resp={r_tmerge.status_code}",
            )

            r_bmeta = self.client.post(
                "/api/v1/materials/bulk-metadata/",
                data=json.dumps({"dry_run": False, "rows": [{"material_id": self.secret_mat.pk, "title": "Pwned"}]}),
                content_type="application/json",
                **headers,
            )
            self.secret_mat.refresh_from_db()
            self.assertEqual(self.secret_mat.title, "TOP_SECRET_QUANTUM_KEY_991")
            if r_bmeta.status_code == 200:
                self.assertEqual(r_bmeta.json().get("applied_count", 0), 0)

    def test_ops_admin_web_direct_and_search_concealment(self):
        self._assert_web_direct_and_batch_concealed(self.ops, "ops_admin")

    def test_auditor_web_direct_and_search_concealment(self):
        self._assert_web_direct_and_batch_concealed(self.auditor, "auditor")

    def test_ops_admin_web_webhooks_and_batch_status_concealment(self):
        self._assert_web_webhooks_and_batch_status_concealed(self.ops, "ops_admin")

    def test_auditor_web_webhooks_and_batch_status_concealment(self):
        self._assert_web_webhooks_and_batch_status_concealed(self.auditor, "auditor")

    def test_ops_admin_web_edit_restore_purge_and_bulk_concealment(self):
        self._assert_web_edit_restore_bulk_concealed(self.ops, "ops_admin")

    def test_auditor_web_edit_restore_purge_and_bulk_concealment(self):
        self._assert_web_edit_restore_bulk_concealed(self.auditor, "auditor")

    def test_ops_admin_django_admin_sod_concealment(self):
        self._assert_admin_secret_concealed(self.ops, "ops_admin")

    def test_auditor_django_admin_sod_concealment(self):
        self._assert_admin_secret_concealed(self.auditor, "auditor")

    def test_ops_admin_api_v1_sod_concealment(self):
        self._assert_api_secret_concealed(self.ops_pat, "ops_admin")

    def test_auditor_api_v1_sod_concealment(self):
        self._assert_api_secret_concealed(self.auditor_pat, "auditor")


class R6ExternalShareAdversarialTests(TestCase):
    """Adversarial probes for ExternalShareLink TTL, revocation, passcode RL, max_views, secret upgrade, headers, watermark."""

    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(
            username="r6_share_owner",
            first_name="张",
            last_name="博士",
            password="Password123!",
        )
        UserAccountState.objects.create(user=self.owner, must_change_password=False)

        self.conf_grp = ArchiveGroup.objects.create(
            name="R6 Confidential Share Group",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.CONFIDENTIAL,
            allow_external_share=True,
        )
        self.conf_grp.members.add(self.owner)
        self.conf_grp.managers.add(self.owner)
        GroupMembership.objects.create(user=self.owner, group=self.conf_grp, role=GroupMembership.Role.MANAGER)

        self.secret_grp = ArchiveGroup.objects.create(
            name="R6 Secret Upgrade Group",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
            allow_external_share=False,
        )
        self.secret_grp.members.add(self.owner)
        self.secret_grp.managers.add(self.owner)
        GroupMembership.objects.create(user=self.owner, group=self.secret_grp, role=GroupMembership.Role.MANAGER)

        self.raw_pdf = _make_pdf_bytes()
        self.conf_mat = Material.objects.create(title="Confidential Dataset PDF", uploaded_by=self.owner)
        self.conf_mat.groups.add(self.conf_grp)
        self.conf_ver = _attach_version(self.conf_mat, self.owner, "conf_report.pdf", self.raw_pdf)

    def tearDown(self):
        cache.clear()

    def _create_link(self, **kwargs) -> tuple[ExternalShareLink, str]:
        self.client.force_login(self.owner)
        payload = {"action": "create", "ttl_hours": "24", **kwargs}
        resp = self.client.post(
            reverse("material_shares", args=[self.conf_mat.pk]),
            payload,
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(resp.status_code, 201, resp.content.decode("utf-8"))
        data = resp.json()
        return ExternalShareLink.objects.get(pk=data["id"]), data["share_path"]

    def test_expired_and_revoked_tokens_return_404_and_audit(self):
        link, path = self._create_link()
        anon = Client()

        # Expired
        link.expires_at = timezone.now() - timedelta(minutes=1)
        link.save(update_fields=["expires_at"])
        self.assertEqual(anon.get(path).status_code, 404)
        self.assertEqual(anon.get(f"{path}?download=1").status_code, 404)
        self.assertTrue(AuditLog.objects.filter(action="share_link.access_denied", details__reason="expired").exists())

        # Revoked
        link.expires_at = timezone.now() + timedelta(hours=12)
        link.is_revoked = True
        link.revoked_at = timezone.now()
        link.save(update_fields=["expires_at", "is_revoked", "revoked_at"])
        self.assertEqual(anon.get(path).status_code, 404)
        self.assertTrue(AuditLog.objects.filter(action="share_link.access_denied", details__reason="revoked").exists())

    def test_passcode_rate_limit_and_max_views_1_across_two_sessions(self):
        link, path = self._create_link(max_views="1", passcode="Alpha99")
        s1 = Client()
        s2 = Client()

        # 5 wrong passcodes -> 403, 6th -> 429 from same IP
        for _ in range(5):
            r_bad = s1.post(path, {"passcode": "wrong"}, REMOTE_ADDR="198.51.100.10")
            self.assertEqual(r_bad.status_code, 403)
        r_rl = s1.post(path, {"passcode": "Alpha99"}, REMOTE_ADDR="198.51.100.10")
        self.assertEqual(r_rl.status_code, 429)

        # Independent IP unlocks and consumes the single view (max_views=1)
        r_unlock = s1.post(path, {"passcode": "Alpha99"}, REMOTE_ADDR="198.51.100.11")
        self.assertEqual(r_unlock.status_code, 302)
        r_view1 = s1.get(path, REMOTE_ADDR="198.51.100.11")
        self.assertEqual(r_view1.status_code, 200)
        link.refresh_from_db()
        self.assertEqual(link.view_count, 1)

        # Session 2 cannot bypass max_views=1 via page, download, or preview
        self.assertEqual(s2.get(path, REMOTE_ADDR="198.51.100.12").status_code, 404)
        self.assertEqual(s2.get(f"{path}?download=1", REMOTE_ADDR="198.51.100.12").status_code, 404)
        self.assertEqual(s2.get(f"{path}?preview=1", REMOTE_ADDR="198.51.100.12").status_code, 404)

    def test_cross_group_secret_upgrade_retroactively_blocks_unlocked_share_link(self):
        _, path = self._create_link(passcode="Secret77")
        anon = Client()
        self.assertEqual(anon.post(path, {"passcode": "Secret77"}).status_code, 302)
        self.assertEqual(anon.get(path).status_code, 200)

        # Retroactively attach material to a SECRET group
        self.conf_mat.groups.add(self.secret_grp)
        for url in (path, f"{path}?preview=1", f"{path}?download=1"):
            self.assertEqual(anon.get(url).status_code, 404)

    def test_share_path_and_header_injection_hardening(self):
        # Malicious filename on MaterialVersion must not inject CRLF or raw path traversal into Content-Disposition
        self.conf_ver.original_name = "../../etc/passwd\r\nX-Injected: pwn.pdf"
        self.conf_ver.save(update_fields=["original_name"])
        _, path = self._create_link()
        anon = Client()
        r_dl = anon.get(f"{path}?download=1")
        self.assertEqual(r_dl.status_code, 200)
        self.assertNotIn("X-Injected", r_dl.headers)
        cd = r_dl.headers.get("Content-Disposition", "")
        self.assertNotIn("\r", cd)
        self.assertNotIn("\n", cd)

        # Path/CRLF injection in share token URL
        self.assertEqual(anon.get("/s/../../admin/").status_code, 404)
        r_crlf = anon.get("/s/ti_shr_evil%0d%0aSet-Cookie:pwn=1/")
        self.assertEqual(r_crlf.status_code, 404)
        self.assertNotIn("pwn=1", r_crlf.headers.get("Set-Cookie", ""))

    def test_confidential_share_download_enforces_pdf_watermark_and_no_cache(self):
        _, path = self._create_link()
        anon = Client()
        with override_settings(NGINX_ACCEL_REDIRECT=True, NGINX_ACCEL_INTERNAL_PREFIX="/_protected_media/"):
            r_dl = anon.get(f"{path}?download=1")
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.headers.get("X-Watermark-Applied"), "1")
        self.assertNotIn("X-Accel-Redirect", r_dl.headers)
        self.assertNotIn("ETag", r_dl.headers)
        cache_ctrl = r_dl.headers.get("Cache-Control", "")
        self.assertIn("private", cache_ctrl)
        self.assertIn("no-store", cache_ctrl)
        self.assertEqual(r_dl.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertNotEqual(r_dl.content, self.raw_pdf)
        reader = PdfReader(io.BytesIO(r_dl.content))
        self.assertEqual(len(reader.pages), 1)
        self.assertTrue(reader.pages[0].get_contents() is not None)


class R6TotpAndPatAdversarialTests(TestCase):
    """Adversarial probes for TOTP step anti-replay, recovery single-use, secret tampering, PAT IPv4/IPv6 CIDR & TTL."""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="r6_auth_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)

    def tearDown(self):
        cache.clear()

    def test_totp_step_replay_previous_step_rejection_and_recovery_code_replay(self):
        self.client.force_login(self.user)
        self.client.post(reverse("account_security"), {"action": "enroll_start"})
        device = UserTOTPDevice.objects.get(user=self.user)
        secret = decrypt_totp_secret(device.secret_encrypted)

        now_ts = int(time.time())
        step = now_ts // 30
        cur_code = totp_code(secret, for_time=now_ts)
        prev_code = totp_code(secret, for_time=now_ts - 30)

        r_conf = self.client.post(reverse("account_security"), {"action": "enroll_confirm", "code": cur_code})
        self.assertEqual(r_conf.status_code, 200)
        device.refresh_from_db()
        self.assertTrue(device.is_confirmed)
        self.assertEqual(device.last_verified_step, step)

        import re

        recovery_codes = [
            c.strip()
            for c in re.findall(r'<li><code class="pat-prefix">([^<]+)</code></li>', r_conf.content.decode("utf-8"))
        ]
        self.assertEqual(len(recovery_codes), 8)

        # Replay exact same code or previous step (even inside -1 window) MUST be rejected
        self.assertFalse(verify_device_totp(device, cur_code, for_time=now_ts))
        self.assertFalse(verify_device_totp(device, prev_code, for_time=now_ts))

        # Next time step succeeds and advances last_verified_step
        next_code = totp_code(secret, for_time=now_ts + 30)
        self.assertTrue(verify_device_totp(device, next_code, for_time=now_ts + 30))
        device.refresh_from_db()
        self.assertEqual(device.last_verified_step, step + 1)

        # Recovery code works once then fails even with normalized formatting
        c1 = Client()
        c1.post(reverse("login"), {"username": self.user.username, "password": "Password123!"})
        r_ok = c1.post(reverse("login_2fa"), {"code": recovery_codes[0]})
        self.assertEqual(r_ok.status_code, 302)

        c2 = Client()
        c2.post(reverse("login"), {"username": self.user.username, "password": "Password123!"})
        reused_variant = recovery_codes[0].replace("-", "").lower()
        r_replay = c2.post(reverse("login_2fa"), {"code": reused_variant})
        self.assertEqual(r_replay.status_code, 200)
        self.assertFalse(c2.session.get("_auth_user_id"))

    def test_totp_encrypted_secret_tampering_rejected_without_500(self):
        self.client.force_login(self.user)
        self.client.post(reverse("account_security"), {"action": "enroll_start"})
        device = UserTOTPDevice.objects.get(user=self.user)
        secret = decrypt_totp_secret(device.secret_encrypted)
        code = totp_code(secret)
        self.client.post(reverse("account_security"), {"action": "enroll_confirm", "code": code})
        device.refresh_from_db()

        # Tamper ciphertext/MAC
        tampered = device.secret_encrypted[:-4] + ("AAAA" if not device.secret_encrypted.endswith("AAAA") else "BBBB")
        with self.assertRaises(ValueError):
            decrypt_totp_secret(tampered)

        device.secret_encrypted = tampered
        device.save(update_fields=["secret_encrypted"])

        c = Client()
        c.post(reverse("login"), {"username": self.user.username, "password": "Password123!"})
        r_tampered = c.post(reverse("login_2fa"), {"code": "123456"})
        self.assertEqual(r_tampered.status_code, 200)
        self.assertFalse(c.session.get("_auth_user_id"))

    def test_pat_cidr_ipv4_ipv6_boundaries_audit_sanitization_and_max_ttl(self):
        _, raw_v4 = PersonalAccessToken.create_token(
            user=self.user,
            name="IPv4 CIDR PAT",
            scopes=["read"],
            allowed_cidrs=["10.99.0.0/24"],
        )
        _, raw_v6 = PersonalAccessToken.create_token(
            user=self.user,
            name="IPv6 CIDR PAT",
            scopes=["read"],
            allowed_cidrs=["2001:db8:abcd::/48"],
        )

        # IPv4 boundary checks
        for allowed_ip in ("10.99.0.0", "10.99.0.255"):
            r = self.client.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {raw_v4}", REMOTE_ADDR=allowed_ip)
            self.assertEqual(r.status_code, 200, f"IPv4 {allowed_ip} unexpectedly rejected")
        for blocked_ip in ("10.99.1.0", "10.98.255.255"):
            r = self.client.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {raw_v4}", REMOTE_ADDR=blocked_ip)
            self.assertEqual(r.status_code, 401, f"IPv4 {blocked_ip} unexpectedly allowed")

        # IPv6 boundary checks
        for allowed_ip in ("2001:db8:abcd::1", "2001:db8:abcd:ffff::1"):
            r = self.client.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {raw_v6}", REMOTE_ADDR=allowed_ip)
            self.assertEqual(r.status_code, 200, f"IPv6 {allowed_ip} unexpectedly rejected")
        r_v6_bad = self.client.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {raw_v6}", REMOTE_ADDR="2001:db8:abce::1")
        self.assertEqual(r_v6_bad.status_code, 401)

        # Audit log recorded token_cidr_not_allowed and NEVER stored raw ti_pat_* secrets
        cidr_logs = AuditLog.objects.filter(
            action="api.auth.denied",
            actor=self.user,
            details__reason="token_cidr_not_allowed",
        )
        self.assertTrue(cidr_logs.exists())
        for log in AuditLog.objects.all():
            serialized = json.dumps(log.details, ensure_ascii=False)
            self.assertNotIn(raw_v4, serialized)
            self.assertNotIn(raw_v6, serialized)

        # MAX_PAT_TTL_DAYS enforcement (explicit > max rejected; blank defaults to max)
        self.client.force_login(self.user)
        with override_settings(MAX_PAT_TTL_DAYS=30):
            r_over = self.client.post(
                reverse("personal_settings"),
                {"section": "pat_create", "name": "Exceeds30", "scopes": ["read"], "expires_in_days": "31"},
            )
            self.assertEqual(r_over.status_code, 200)
            self.assertFalse(PersonalAccessToken.objects.filter(user=self.user, name="Exceeds30").exists())

            r_blank = self.client.post(
                reverse("personal_settings"),
                {"section": "pat_create", "name": "BlankDefault30", "scopes": ["read"], "expires_in_days": ""},
            )
            self.assertEqual(r_blank.status_code, 200)
            tok = PersonalAccessToken.objects.get(user=self.user, name="BlankDefault30")
            self.assertIsNotNone(tok.expires_at)
            self.assertLessEqual(tok.expires_at, timezone.now() + timedelta(days=31))


class R6ArchiveAndContentSecurityTests(TestCase):
    """Adversarial probes for archive traversal/symlink/bombs, macro/PDF active content blocking, and CSV/XLSX formula injection."""

    def setUp(self):
        self.user = User.objects.create_user(username="r6_sec_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="R6 Archive Group", is_active=True)
        self.group.members.add(self.user)
        self.group.managers.add(self.user)
        GroupMembership.objects.create(user=self.user, group=self.group, role=GroupMembership.Role.MANAGER)
        self.folder = Folder.objects.create(group=self.group, name="SecDir", created_by=self.user)
        _, self.pat = PersonalAccessToken.create_token(user=self.user, name="SecWrite", scopes=["read", "write"])

    def test_zip_traversal_symlink_and_zip_bomb_rejected(self):
        # 1. Path traversal ../../etc/passwd
        buf_trav = io.BytesIO()
        with zipfile.ZipFile(buf_trav, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("../../etc/passwd", b"root:x:0:0")
        f_trav = SimpleUploadedFile("trav.zip", buf_trav.getvalue(), content_type="application/zip")

        insp = inspect_zip_archive(f_trav)
        self.assertFalse(insp["entries"][0]["is_safe"])
        with self.assertRaises(ValueError):
            read_zip_member_bytes(f_trav, "../../etc/passwd")
        with self.assertRaises(ValidationError):
            preflight_zip_extraction(f_trav)
        with self.assertRaises(ValidationError):
            extract_zip_to_folder(self.user, f_trav, group=self.group, target_folder=self.folder)
        self.assertEqual(Material.objects.count(), 0)

        # 2. Symlink entry
        buf_sym = io.BytesIO()
        with zipfile.ZipFile(buf_sym, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            info = zipfile.ZipInfo("link.txt")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/passwd")
        f_sym = SimpleUploadedFile("sym.zip", buf_sym.getvalue(), content_type="application/zip")

        insp_sym = inspect_zip_archive(f_sym)
        self.assertTrue(insp_sym["entries"][0]["is_symlink"])
        self.assertFalse(insp_sym["entries"][0]["is_safe"])
        with self.assertRaises(ValueError):
            read_zip_member_bytes(f_sym, "link.txt")
        with self.assertRaises(ValidationError):
            extract_zip_to_folder(self.user, f_sym, group=self.group, target_folder=self.folder)

        # 3. Zip bomb (compression ratio > 100)
        buf_bomb = io.BytesIO()
        with zipfile.ZipFile(buf_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("zeros.bin", b"\x00" * (256 * 1024))
        f_bomb = SimpleUploadedFile("bomb.zip", buf_bomb.getvalue(), content_type="application/zip")
        with self.assertRaises(ValueError):
            read_zip_member_bytes(f_bomb, "zeros.bin")
        with self.assertRaises(ValidationError):
            preflight_zip_extraction(f_bomb)

    def test_targz_traversal_symlink_and_compression_bomb_rejected(self):
        # 1. tar.gz path traversal + symlink
        tgz_trav = _make_tgz_bytes([("../../etc/passwd", b"root:x:0:0", "file")])
        f_trav = SimpleUploadedFile("trav.tar.gz", tgz_trav, content_type="application/gzip")
        insp_trav = inspect_archive(f_trav, filename="trav.tar.gz", extension=".gz")
        self.assertFalse(insp_trav["entries"][0]["is_safe"])
        with self.assertRaises(ValidationError):
            extract_archive_to_folder(self.user, f_trav, filename="trav.tar.gz", group=self.group)
        with self.assertRaises(ValidationError):
            convert_archive_to_zip_bytes(f_trav, filename="trav.tar.gz")

        tgz_sym = _make_tgz_bytes([("evil_link", "/etc/passwd", "symlink")])
        f_sym = SimpleUploadedFile("sym.tar.gz", tgz_sym, content_type="application/gzip")
        insp_sym = inspect_archive(f_sym, filename="sym.tar.gz", extension=".gz")
        self.assertTrue(insp_sym["entries"][0]["is_symlink"])
        self.assertFalse(insp_sym["entries"][0]["is_safe"])
        with self.assertRaises(ValidationError):
            extract_archive_to_folder(self.user, f_sym, filename="sym.tar.gz", group=self.group)

        # 2. tar.gz compression bomb (ratio > 100)
        tgz_bomb = _make_tgz_bytes([("zeros.bin", b"\x00" * (512 * 1024), "file")])
        f_bomb = SimpleUploadedFile("bomb.tar.gz", tgz_bomb, content_type="application/gzip")
        insp_bomb = inspect_archive(f_bomb, filename="bomb.tar.gz", extension=".gz")
        self.assertFalse(insp_bomb["entries"][0]["is_safe"])
        with self.assertRaises(ValidationError):
            extract_archive_to_folder(self.user, f_bomb, filename="bomb.tar.gz", group=self.group)

    def test_docm_macro_and_pdf_js_launch_flagged_and_blocked_across_web_and_api(self):
        docm_bytes = _make_docm_bytes(with_macro=True)
        evil_pdf = _make_pdf_bytes(
            extra_raw=b"1 0 obj\n<< /Type /Action /S /JavaScript /JS (app.alert(1)) >>\nendobj\n2 0 obj\n<< /S /Launch /F (cmd.exe) >>\nendobj"
        )

        # UPLOAD_BLOCK_MACROS=False -> warning flags recorded & audited
        self.client.force_login(self.user)
        with override_settings(UPLOAD_BLOCK_MACROS=False, DEV_SYNC_FILE_PROCESSING=True):
            r_docm = self.client.post(
                reverse("upload"),
                {
                    "title": "Macro Docm Warn",
                    "record_type": Material.RecordType.MATERIAL,
                    "groups": [self.group.pk],
                    "files": SimpleUploadedFile(
                        "macro.docm",
                        docm_bytes,
                        content_type="application/vnd.ms-word.document.macroEnabled.12",
                    ),
                },
            )
            self.assertEqual(r_docm.status_code, 302)
            mat_docm = Material.objects.get(title="Macro Docm Warn")
            self.assertTrue(mat_docm.current_version.security_flags.get("has_macro"))
            self.assertEqual(mat_docm.current_version.security_flags.get("risk_level"), "warning")

            r_pdf = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "title": "Evil PDF Warn",
                    "group_ids": str(self.group.pk),
                    "file": SimpleUploadedFile("evil.pdf", evil_pdf, content_type="application/pdf"),
                },
                HTTP_AUTHORIZATION=f"Bearer {self.pat}",
            )
            self.assertEqual(r_pdf.status_code, 201)
            mat_pdf = Material.objects.get(title="Evil PDF Warn")
            self.assertTrue(mat_pdf.current_version.security_flags.get("pdf_js"))
            self.assertTrue(mat_pdf.current_version.security_flags.get("pdf_launch"))

        # UPLOAD_BLOCK_MACROS=True -> blocked on both web and API (use fresh bytes to avoid hash dedup)
        evil_pdf_blk = _make_pdf_bytes(
            extra_raw=b"1 0 obj\n<< /Type /Action /S /JavaScript /JS (app.alert(2)) >>\nendobj\n2 0 obj\n<< /S /Launch /F (cmd.exe) >>\nendobj"
        )
        with override_settings(UPLOAD_BLOCK_MACROS=True, DEV_SYNC_FILE_PROCESSING=True):
            r_blk_web = self.client.post(
                reverse("upload"),
                {
                    "title": "Macro Docm Blocked",
                    "record_type": Material.RecordType.MATERIAL,
                    "groups": [self.group.pk],
                    "files": SimpleUploadedFile(
                        "blocked.docm",
                        docm_bytes,
                        content_type="application/vnd.ms-word.document.macroEnabled.12",
                    ),
                },
            )
            self.assertEqual(r_blk_web.status_code, 200)
            self.assertFalse(Material.objects.filter(title="Macro Docm Blocked").exists())

            r_blk_api = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "title": "Evil PDF Blocked",
                    "group_ids": str(self.group.pk),
                    "file": SimpleUploadedFile("blocked.pdf", evil_pdf_blk, content_type="application/pdf"),
                },
                HTTP_AUTHORIZATION=f"Bearer {self.pat}",
            )
            self.assertEqual(r_blk_api.status_code, 400)
            self.assertFalse(Material.objects.filter(title="Evil PDF Blocked").exists())

    def test_csv_and_xlsx_formula_injection_neutralized_in_all_exports(self):
        m1 = Material.objects.create(
            title="=CMD('calc')",
            description="+1+1",
            tags="@SUM(A1:A2)",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.user,
        )
        m1.groups.add(self.group)
        PublicationMetadata.objects.create(
            material=m1,
            authors="-2+3",
            journal_name='\t=HYPERLINK("http://evil")',
            doi=" =10+10",
            publication_year=2025,
        )
        m2 = Material.objects.create(
            title="+1+1",
            description="-3+4",
            tags="=IMPORTXML()",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.user,
        )
        m2.groups.add(self.group)
        PublicationMetadata.objects.create(material=m2, authors="@SUM(B1:B2)", publication_year=2025)

        self.client.force_login(self.user)
        dangerous_prefixes = ("=CMD('calc')", "+1+1", "@SUM(A1:A2)", "-2+3", '\t=HYPERLINK("http://evil")', " =10+10")

        # 1. Search CSV + XLSX
        r_scsv = self.client.get(reverse("export_search"), {"format": "csv"})
        self.assertEqual(r_scsv.status_code, 200)
        scsv_text = r_scsv.content.decode("utf-8-sig")
        for payload in ("=CMD('calc')", "+1+1", "@SUM(A1:A2)"):
            self.assertIn("'" + payload, scsv_text)

        r_sxlsx = self.client.get(reverse("export_search"), {"format": "xlsx"})
        self.assertEqual(r_sxlsx.status_code, 200)
        wb_search = openpyxl.load_workbook(io.BytesIO(r_sxlsx.content))
        ws_search = wb_search.active
        search_vals = [cell.value for row in ws_search.iter_rows(min_row=2) for cell in row if cell.value is not None]
        for row in ws_search.iter_rows(min_row=2):
            for cell in row:
                self.assertNotEqual(cell.data_type, "f")
        self.assertIn("'=CMD('calc')", search_vals)

        # 2. Publications CSV + XLSX
        r_pcsv = self.client.get(reverse("publications"), {"format": "csv"})
        self.assertEqual(r_pcsv.status_code, 200)
        pcsv_text = r_pcsv.content.decode("utf-8-sig")
        for payload in ("=CMD('calc')", "+1+1", "-2+3", " =10+10"):
            self.assertIn("'" + payload, pcsv_text)

        r_pxlsx = self.client.get(reverse("publications"), {"format": "xlsx"})
        self.assertEqual(r_pxlsx.status_code, 200)
        wb_pub = openpyxl.load_workbook(io.BytesIO(r_pxlsx.content))
        pub_vals = [cell.value for row in wb_pub.active.iter_rows(min_row=2) for cell in row if cell.value is not None]
        for row in wb_pub.active.iter_rows(min_row=2):
            for cell in row:
                self.assertNotEqual(cell.data_type, "f")
        self.assertIn("'=CMD('calc')", pub_vals)
        self.assertIn("'+1+1", pub_vals)
        self.assertIn("'-2+3", pub_vals)

        # 3. API search & publications CSV/XLSX exports
        api_hdr = {"HTTP_AUTHORIZATION": f"Bearer {self.pat}"}
        r_api_scsv = self.client.get("/api/v1/materials/export/", {"format": "csv"}, **api_hdr)
        self.assertEqual(r_api_scsv.status_code, 200)
        self.assertIn("'=CMD('calc')", r_api_scsv.content.decode("utf-8-sig"))

        r_api_pxlsx = self.client.get("/api/v1/publications/", {"format": "xlsx"}, **api_hdr)
        self.assertEqual(r_api_pxlsx.status_code, 200)
        wb_apipub = openpyxl.load_workbook(io.BytesIO(r_api_pxlsx.content))
        apipub_vals = [
            cell.value for row in wb_apipub.active.iter_rows(min_row=2) for cell in row if cell.value is not None
        ]
        self.assertIn("'=CMD('calc')", apipub_vals)
        self.assertIn("'+1+1", apipub_vals)

        # 4. Bulk Metadata template CSV + XLSX
        r_bcsv = self.client.get(reverse("manage_bulk_metadata"), {"download_template": "csv"})
        self.assertEqual(r_bcsv.status_code, 200)
        bcsv_text = r_bcsv.content.decode("utf-8-sig")
        for payload in dangerous_prefixes[:4]:
            self.assertIn("'" + payload, bcsv_text)

        r_bxlsx = self.client.get(reverse("manage_bulk_metadata"), {"download_template": "xlsx"})
        self.assertEqual(r_bxlsx.status_code, 200)
        wb_bulk = openpyxl.load_workbook(io.BytesIO(r_bxlsx.content))
        bulk_vals = [
            cell.value for row in wb_bulk.active.iter_rows(min_row=2) for cell in row if cell.value is not None
        ]
        for row in wb_bulk.active.iter_rows(min_row=2):
            for cell in row:
                self.assertNotEqual(cell.data_type, "f")
        self.assertIn("'=CMD('calc')", bulk_vals)
        self.assertIn("'+1+1", bulk_vals)
        self.assertIn("'@SUM(A1:A2)", bulk_vals)
