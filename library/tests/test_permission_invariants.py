import io
import json
import tarfile
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from library.api.serializers import serialize_annotation, serialize_material_detail_for_user
from library.models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialVersion,
    PersonalAccessToken,
    UserAccountState,
)
from library.permissions import (
    can_annotate_material,
    can_modify_material_content,
    is_unrestricted_staff,
)
from library.services.material_ops import (
    BulkOrganizeValidationError,
    manage_group_membership,
)
from library.services.material_ops.reextract import is_reextractable_version
from library.views._helpers import _version_token

User = get_user_model()


def _create_user(
    username: str,
    *,
    is_staff: bool = False,
    is_superuser: bool = False,
    security_role: str = UserAccountState.SecurityRole.STANDARD,
):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(
        user=user,
        must_change_password=False,
        security_role=security_role,
    )
    return user


def _make_tar_gz_bytes(filename: str = "hello.txt", content: bytes = b"archive body") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name=filename)
        info.size = len(content)
        tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _minimal_png_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


class PermissionInvariantsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.override = override_settings(
            MEDIA_ROOT=self.tmp_dir.name,
            MEILI_ENABLED=False,
            DEV_SYNC_FILE_PROCESSING=True,
        )
        self.override.enable()
        self.addCleanup(self.override.disable)

        self.staff = _create_user("inv_staff", is_staff=True)
        self.manager = _create_user("inv_manager")
        self.editor = _create_user("inv_editor")
        self.contrib = _create_user("inv_contrib")
        self.viewer = _create_user("inv_viewer")
        self.ops_admin = _create_user(
            "inv_ops",
            is_staff=True,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
        )
        self.auditor = _create_user(
            "inv_auditor",
            is_staff=True,
            security_role=UserAccountState.SecurityRole.AUDITOR,
        )

        self.group_a = ArchiveGroup.objects.create(name="Inv Group A", is_active=True, is_public=False)
        self.group_b = ArchiveGroup.objects.create(name="Inv Group B", is_active=True, is_public=False)
        self.secret_group = ArchiveGroup.objects.create(
            name="Inv Secret Group",
            is_active=True,
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
        )
        self.folder_a = Folder.objects.create(group=self.group_a, name="Folder A", created_by=self.manager)
        self.folder_b = Folder.objects.create(group=self.group_b, name="Folder B", created_by=self.manager)

        GroupMembership.objects.create(group=self.group_a, user=self.manager, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.group_a, user=self.editor, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(group=self.group_a, user=self.contrib, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(group=self.group_a, user=self.viewer, role=GroupMembership.Role.VIEWER)
        GroupMembership.objects.create(group=self.group_b, user=self.editor, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(group=self.secret_group, user=self.manager, role=GroupMembership.Role.MANAGER)

        _, self.staff_unscoped_raw = PersonalAccessToken.create_token(
            user=self.staff,
            name="staff-unscoped",
            scopes=["read", "write"],
        )
        self.staff_scoped_obj, self.staff_scoped_raw = PersonalAccessToken.create_token(
            user=self.staff,
            name="staff-scoped-a",
            scopes=["read", "write"],
            allowed_groups=[self.group_a],
        )
        _, self.mgr_raw = PersonalAccessToken.create_token(
            user=self.manager,
            name="mgr-tok",
            scopes=["read", "write"],
        )
        _, self.editor_raw = PersonalAccessToken.create_token(
            user=self.editor,
            name="editor-tok",
            scopes=["read", "write"],
        )
        _, self.contrib_raw = PersonalAccessToken.create_token(
            user=self.contrib,
            name="contrib-tok",
            scopes=["read", "write"],
        )

    def _auth(self, raw_token: str) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {raw_token}"}

    def _make_material(
        self,
        *,
        title: str = "Sample Material",
        uploaded_by=None,
        groups=None,
        folder=None,
        lifecycle_status: str = Material.LifecycleStatus.DRAFT,
        is_locked: bool = False,
        record_type: str = Material.RecordType.PUBLICATION,
        filename: str = "sample.pdf",
        content: bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n",
        extension: str = ".pdf",
        content_type: str = "application/pdf",
        suggested_metadata: dict | None = None,
        preview_bytes: bytes | None = None,
    ) -> tuple[Material, MaterialVersion]:
        uploader = uploaded_by or self.contrib
        mat = Material.objects.create(
            title=title,
            folder=folder,
            uploaded_by=uploader,
            lifecycle_status=lifecycle_status,
            is_locked=is_locked,
            record_type=record_type,
        )
        mat.groups.set(groups or [self.group_a])
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile(filename, content, content_type=content_type),
            original_name=filename,
            extension=extension,
            content_type=content_type,
            file_size=len(content),
            status=MaterialVersion.Status.READY,
            created_by=uploader,
            suggested_metadata=suggested_metadata or {},
        )
        if preview_bytes is not None:
            ver.preview_file.save(f"{ver.pk}.pdf", SimpleUploadedFile(f"{ver.pk}.pdf", preview_bytes), save=True)
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_group_scoped_staff_pat_denied_journal_admin_and_other_annotations(self):
        self.assertTrue(is_unrestricted_staff(self.staff))
        self.assertFalse(is_unrestricted_staff(self.staff, token=self.staff_scoped_obj))

        active_j = Journal.objects.create(name="Active Venue", cas_partition="1区", is_active=True)
        inactive_j = Journal.objects.create(name="Inactive Venue", cas_partition="2区", is_active=False)

        # Journal writes must be denied (403) for group-scoped staff PAT
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/",
                data=json.dumps({"name": "Blocked Scoped Journal", "cas_partition": "1区"}),
                content_type="application/json",
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/journals/{active_j.pk}/",
                data=json.dumps({"ccf_rank": "A"}),
                content_type="application/json",
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/journals/{active_j.pk}/",
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/sync/",
                data=json.dumps({"dry_run": True}),
                content_type="application/json",
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/merge/",
                data=json.dumps({"target_id": active_j.pk, "source_ids": [inactive_j.pk]}),
                content_type="application/json",
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            403,
        )
        csv_upload = SimpleUploadedFile(
            "j.csv",
            "name,cas_partition\nX,1区\n".encode(),
            content_type="text/csv",
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/journals/io/",
                data={"file": csv_upload, "dry_run": "true"},
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            403,
        )

        # Journal reads must NOT expose inactive journals to group-scoped staff PAT
        r_list = self.client.get(
            "/api/v1/journals/?include_inactive=true",
            **self._auth(self.staff_scoped_raw),
        )
        self.assertEqual(r_list.status_code, 200)
        listed_ids = {item["id"] for item in r_list.json()["items"]}
        self.assertIn(active_j.pk, listed_ids)
        self.assertNotIn(inactive_j.pk, listed_ids)

        self.assertEqual(
            self.client.get(
                f"/api/v1/journals/{inactive_j.pk}/",
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            404,
        )
        r_export = self.client.get(
            "/api/v1/journals/io/?include_inactive=true&format=csv",
            **self._auth(self.staff_scoped_raw),
        )
        self.assertEqual(r_export.status_code, 200)
        self.assertNotIn("Inactive Venue", r_export.content.decode("utf-8"))

        # Unrestricted staff PAT still has full journal read/write access
        self.assertEqual(
            self.client.get(
                f"/api/v1/journals/{inactive_j.pk}/",
                **self._auth(self.staff_unscoped_raw),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/journals/{active_j.pk}/",
                data=json.dumps({"ccf_rank": "A"}),
                content_type="application/json",
                **self._auth(self.staff_unscoped_raw),
            ).status_code,
            200,
        )

        # Annotations: group-scoped staff PAT cannot edit/delete others' annotations, and can_modify=False
        mat, ver = self._make_material(title="Annotated Mat", folder=self.folder_a)
        other_ann = MaterialAnnotation.objects.create(
            material=mat,
            version=ver,
            version_number=ver.version_number,
            author=self.editor,
            body="Editor note",
        )
        own_ann = MaterialAnnotation.objects.create(
            material=mat,
            version=ver,
            version_number=ver.version_number,
            author=self.staff,
            body="Staff own note",
        )

        self.assertFalse(serialize_annotation(other_ann, user=self.staff, token=self.staff_scoped_obj)["can_modify"])
        self.assertTrue(serialize_annotation(other_ann, user=self.staff)["can_modify"])
        detail_serialized = serialize_material_detail_for_user(mat, user=self.staff, token=self.staff_scoped_obj)
        ann_map = {a["id"]: a for a in detail_serialized["annotations"]}
        self.assertFalse(ann_map[other_ann.pk]["can_modify"])
        self.assertTrue(ann_map[own_ann.pk]["can_modify"])

        r_detail_api = self.client.get(f"/api/v1/materials/{mat.pk}/", **self._auth(self.staff_scoped_raw))
        self.assertEqual(r_detail_api.status_code, 200)
        api_ann_map = {a["id"]: a for a in r_detail_api.json()["annotations"]}
        self.assertFalse(api_ann_map[other_ann.pk]["can_modify"])
        self.assertTrue(api_ann_map[own_ann.pk]["can_modify"])

        self.assertEqual(
            self.client.patch(
                f"/api/v1/annotations/{other_ann.pk}/",
                data=json.dumps({"body": "Hijack", "expected_updated_at": _version_token(other_ann.updated_at)}),
                content_type="application/json",
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/annotations/{other_ann.pk}/",
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            403,
        )

        # Own annotation remains editable by group-scoped staff PAT; others' remains editable by unrestricted staff PAT
        self.assertEqual(
            self.client.patch(
                f"/api/v1/annotations/{own_ann.pk}/",
                data=json.dumps({"body": "Staff updated", "expected_updated_at": _version_token(own_ann.updated_at)}),
                content_type="application/json",
                **self._auth(self.staff_scoped_raw),
            ).status_code,
            200,
        )
        other_ann.refresh_from_db()
        self.assertEqual(
            self.client.patch(
                f"/api/v1/annotations/{other_ann.pk}/",
                data=json.dumps({"body": "Admin edit", "expected_updated_at": _version_token(other_ann.updated_at)}),
                content_type="application/json",
                **self._auth(self.staff_unscoped_raw),
            ).status_code,
            200,
        )

    def test_secret_group_sod_enforced_in_service_and_membership_api(self):
        for restricted_user in (self.ops_admin, self.auditor):
            with self.assertRaises(BulkOrganizeValidationError):
                manage_group_membership(self.staff, self.secret_group, restricted_user, GroupMembership.Role.VIEWER)

            r_post = self.client.post(
                f"/api/v1/projects/{self.secret_group.pk}/memberships/",
                data=json.dumps({"user_id": restricted_user.pk, "role": "contributor"}),
                content_type="application/json",
                **self._auth(self.mgr_raw),
            )
            self.assertEqual(r_post.status_code, 400)
            self.assertEqual(r_post.json()["error"]["code"], "VALIDATION_ERROR")

            r_patch = self.client.patch(
                f"/api/v1/projects/{self.secret_group.pk}/memberships/{restricted_user.pk}/",
                data=json.dumps({"role": "viewer"}),
                content_type="application/json",
                **self._auth(self.staff_unscoped_raw),
            )
            self.assertEqual(r_patch.status_code, 400)
            self.assertEqual(r_patch.json()["error"]["code"], "VALIDATION_ERROR")

        # Removing an existing legacy/stale membership remains allowed
        GroupMembership.objects.create(
            group=self.secret_group,
            user=self.auditor,
            role=GroupMembership.Role.VIEWER,
        )
        r_del = self.client.delete(
            f"/api/v1/projects/{self.secret_group.pk}/memberships/{self.auditor.pk}/",
            **self._auth(self.mgr_raw),
        )
        self.assertEqual(r_del.status_code, 200)
        self.assertFalse(GroupMembership.objects.filter(group=self.secret_group, user=self.auditor).exists())

    def test_can_modify_material_content_archived_matrix(self):
        mat_arch, _ = self._make_material(
            title="Archived Matrix",
            uploaded_by=self.contrib,
            groups=[self.group_a],
            folder=self.folder_a,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
        )
        # Contributor-uploader (not manager) and editor cannot modify ARCHIVED content
        self.assertFalse(can_modify_material_content(self.contrib, mat_arch))
        self.assertFalse(can_modify_material_content(self.editor, mat_arch))
        self.assertFalse(can_modify_material_content(self.viewer, mat_arch))
        self.assertFalse(can_modify_material_content(self.ops_admin, mat_arch))
        self.assertFalse(can_modify_material_content(self.auditor, mat_arch))
        self.assertTrue(can_modify_material_content(self.manager, mat_arch))
        self.assertTrue(can_modify_material_content(self.staff, mat_arch))
        self.assertTrue(can_modify_material_content(self.staff, mat_arch, token=self.staff_scoped_obj))

        # Shared across group_a + group_b: manager of only group_a is denied on ARCHIVED
        mat_shared, _ = self._make_material(
            title="Archived Shared",
            uploaded_by=self.manager,
            groups=[self.group_a, self.group_b],
            folder=self.folder_a,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
        )
        self.assertFalse(can_modify_material_content(self.manager, mat_shared))
        self.assertFalse(can_modify_material_content(self.staff, mat_shared, token=self.staff_scoped_obj))
        self.assertTrue(can_modify_material_content(self.staff, mat_shared))

        # Folder group mismatch: material only in group_a but folder in group_b -> manager of only group_a denied
        mat_folder_mismatch, _ = self._make_material(
            title="Archived Folder Mismatch",
            uploaded_by=self.manager,
            groups=[self.group_a],
            folder=self.folder_b,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
        )
        self.assertFalse(can_modify_material_content(self.manager, mat_folder_mismatch))

        # Collaborators retain annotation rights on ARCHIVED
        self.assertTrue(can_annotate_material(self.contrib, mat_arch))
        self.assertTrue(can_annotate_material(self.editor, mat_arch))

    def test_archived_enforced_across_all_web_and_api_write_entries_and_preserves_locked_302(self):
        mat_arch, ver_arch = self._make_material(
            title="raw.pdf",
            uploaded_by=self.contrib,
            folder=self.folder_a,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
            suggested_metadata={"source": "pdf", "title": "Adopted Title", "author": "Alice Chen"},
        )
        mat_arch_tgz, _ = self._make_material(
            title="arch.tar.gz",
            uploaded_by=self.contrib,
            folder=self.folder_a,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
            filename="arch.tar.gz",
            content=_make_tar_gz_bytes(),
            extension=".tar.gz",
            content_type="application/gzip",
        )
        mat_locked, _ = self._make_material(
            title="Locked Draft",
            uploaded_by=self.contrib,
            folder=self.folder_a,
            lifecycle_status=Material.LifecycleStatus.DRAFT,
            is_locked=True,
        )

        # Preserve 302 redirect for non-ARCHIVED locked material on Web edit_material & replace_material
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(reverse("edit_material", args=[mat_locked.pk])).status_code, 302)
        self.assertEqual(
            self.client.post(
                reverse("replace_material", args=[mat_locked.pk]),
                {"file": SimpleUploadedFile("x.pdf", b"%PDF-1.4\n", content_type="application/pdf")},
            ).status_code,
            302,
        )

        # Both editor and contributor-uploader get 403 on all ARCHIVED Web & API content-mutation endpoints
        for web_user, api_tok in ((self.editor, self.editor_raw), (self.contrib, self.contrib_raw)):
            self.client.force_login(web_user)

            # Web detail context gates buttons off while preserving can_annotate=True
            r_det = self.client.get(reverse("material_detail", args=[mat_arch.pk]))
            self.assertEqual(r_det.status_code, 200)
            self.assertFalse(r_det.context["can_edit"])
            self.assertFalse(r_det.context["can_reextract"])
            self.assertFalse(r_det.context["can_convert_archive_to_zip"])
            self.assertFalse(r_det.context["can_enrich_metadata"])
            self.assertIsNone(r_det.context["suggested_metadata_card"])
            self.assertTrue(r_det.context["can_annotate"])

            # Web 403s
            self.assertEqual(self.client.get(reverse("edit_material", args=[mat_arch.pk])).status_code, 403)
            self.assertEqual(
                self.client.post(reverse("edit_material", args=[mat_arch.pk]), {"title": "Hack"}).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("replace_material", args=[mat_arch.pk]),
                    {"file": SimpleUploadedFile("new.pdf", b"%PDF-1.4\n", content_type="application/pdf")},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("replace_material", args=[mat_arch.pk]),
                    {"file": SimpleUploadedFile("new.pdf", b"%PDF-1.4\n", content_type="application/pdf")},
                    HTTP_ACCEPT="application/json",
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(reverse("reextract_material", args=[mat_arch.pk])).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("reextract_material", args=[mat_arch.pk]),
                    HTTP_ACCEPT="application/json",
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("material_adopt_metadata", args=[mat_arch.pk]),
                    {"mode": "blank_only"},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("material_adopt_metadata", args=[mat_arch.pk]),
                    {"mode": "blank_only"},
                    HTTP_ACCEPT="application/json",
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(reverse("material_convert_to_zip", args=[mat_arch_tgz.pk])).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("material_convert_to_zip", args=[mat_arch_tgz.pk]),
                    HTTP_ACCEPT="application/json",
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("material_detail", args=[mat_arch.pk]),
                    {"action": "quick_edit", "title": "Hack"},
                ).status_code,
                403,
            )
            with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
                self.assertEqual(
                    self.client.post(
                        reverse("material_detail", args=[mat_arch.pk]),
                        {"action": "enrich_metadata", "doi": "10.1000/test"},
                        HTTP_ACCEPT="application/json",
                    ).status_code,
                    403,
                )

            # API 403s
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/materials/{mat_arch.pk}/",
                    data=json.dumps({"title": "Hack", "expected_updated_at": _version_token(mat_arch.updated_at)}),
                    content_type="application/json",
                    **self._auth(api_tok),
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    f"/api/v1/materials/{mat_arch.pk}/replace/",
                    data={"file": SimpleUploadedFile("r.pdf", b"%PDF-1.4\n", content_type="application/pdf")},
                    **self._auth(api_tok),
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    f"/api/v1/materials/{mat_arch.pk}/adopt-metadata/",
                    data=json.dumps({"mode": "blank_only", "expected_updated_at": _version_token(mat_arch.updated_at)}),
                    content_type="application/json",
                    **self._auth(api_tok),
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    f"/api/v1/materials/{mat_arch_tgz.pk}/convert-to-zip/",
                    data=json.dumps({"expected_updated_at": _version_token(mat_arch_tgz.updated_at)}),
                    content_type="application/json",
                    **self._auth(api_tok),
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    f"/api/v1/materials/{mat_arch.pk}/reextract/",
                    **self._auth(api_tok),
                ).status_code,
                403,
            )
            r_rev = self.client.post(
                "/api/v1/materials/suggested-metadata/review/",
                data=json.dumps({"action": "accept", "material_id": mat_arch.pk}),
                content_type="application/json",
                **self._auth(api_tok),
            )
            self.assertEqual(r_rev.status_code, 403)
            self.assertEqual(
                r_rev.json()["error"]["message"],
                "Material is archived and locked; only managers or staff can edit.",
            )

        # Suggested metadata queue marks ARCHIVED as is_locked=True for contributor-uploader
        r_queue_api = self.client.get("/api/v1/materials/suggested-metadata/", **self._auth(self.contrib_raw))
        self.assertEqual(r_queue_api.status_code, 200)
        q_items = {item["material_id"]: item for item in r_queue_api.json()["items"]}
        self.assertTrue(q_items[mat_arch.pk]["is_locked"])

        # Collaborators CAN still annotate on ARCHIVED material
        r_ann = self.client.post(
            f"/api/v1/materials/{mat_arch.pk}/annotations/",
            data=json.dumps({"body": "Archived discussion comment"}),
            content_type="application/json",
            **self._auth(self.contrib_raw),
        )
        self.assertEqual(r_ann.status_code, 201)

        # Manager CAN modify ARCHIVED material
        self.assertEqual(
            self.client.patch(
                f"/api/v1/materials/{mat_arch.pk}/",
                data=json.dumps(
                    {"title": "Manager Updated", "expected_updated_at": _version_token(mat_arch.updated_at)}
                ),
                content_type="application/json",
                **self._auth(self.mgr_raw),
            ).status_code,
            200,
        )

    def test_reextract_cooldown_lock_and_office_preview_image_formats(self):
        pdf_mat, pdf_ver = self._make_material(title="PDF Reextract", folder=self.folder_a)
        docx_with_preview, docx_ver = self._make_material(
            title="Docx With Preview",
            folder=self.folder_a,
            filename="report.docx",
            content=b"PK\x03\x04dummy",
            extension=".docx",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            preview_bytes=b"%PDF-1.4\n%%EOF\n",
        )
        docx_no_preview, docx_no_prev_ver = self._make_material(
            title="Docx Without Preview",
            folder=self.folder_a,
            filename="no_prev.docx",
            content=b"PK\x03\x04dummy",
            extension=".docx",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        png_mat, png_ver = self._make_material(
            title="Scan Image",
            folder=self.folder_a,
            filename="scan.png",
            content=_minimal_png_bytes(),
            extension=".png",
            content_type="image/png",
        )
        txt_mat, txt_ver = self._make_material(
            title="Plain Text",
            folder=self.folder_a,
            filename="note.txt",
            content=b"hello",
            extension=".txt",
            content_type="text/plain",
        )

        self.assertTrue(is_reextractable_version(pdf_ver))
        self.assertTrue(is_reextractable_version(docx_ver))
        self.assertFalse(is_reextractable_version(docx_no_prev_ver))
        self.assertTrue(is_reextractable_version(png_ver))
        self.assertFalse(is_reextractable_version(txt_ver))

        # Detail context exposes can_reextract for previewed Office & OCR image
        self.client.force_login(self.editor)
        self.assertTrue(
            self.client.get(reverse("material_detail", args=[docx_with_preview.pk])).context["can_reextract"]
        )
        self.assertFalse(
            self.client.get(reverse("material_detail", args=[docx_no_preview.pk])).context["can_reextract"]
        )
        self.assertTrue(self.client.get(reverse("material_detail", args=[png_mat.pk])).context["can_reextract"])
        self.assertFalse(self.client.get(reverse("material_detail", args=[txt_mat.pk])).context["can_reextract"])

        # Office without preview_file & plain text return 400
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{docx_no_preview.pk}/reextract/", **self._auth(self.editor_raw)
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/materials/{txt_mat.pk}/reextract/", **self._auth(self.editor_raw)).status_code,
            400,
        )

        # First reextract succeeds (202); immediate repeat on same version hits 60s cache lock (429)
        with mock.patch("library.views._helpers._enqueue_processing") as mock_enq:
            with self.captureOnCommitCallbacks(execute=True):
                r_first = self.client.post(
                    f"/api/v1/materials/{pdf_mat.pk}/reextract/",
                    **self._auth(self.editor_raw),
                )
                self.assertEqual(r_first.status_code, 202)
                r_dup_api = self.client.post(
                    f"/api/v1/materials/{pdf_mat.pk}/reextract/",
                    **self._auth(self.editor_raw),
                )
                self.assertEqual(r_dup_api.status_code, 429)
                self.assertEqual(r_dup_api.json()["error"]["code"], "RATE_LIMITED")
                r_dup_web = self.client.post(
                    reverse("reextract_material", args=[pdf_mat.pk]),
                    HTTP_ACCEPT="application/json",
                )
                self.assertEqual(r_dup_web.status_code, 429)
            mock_enq.assert_called_once_with(pdf_ver.pk, force=True, force_ocr=True)

        # Office with preview_file and OCR image enqueue independently without being blocked by pdf_ver's lock
        with mock.patch("library.views._helpers._enqueue_processing") as mock_enq:
            with self.captureOnCommitCallbacks(execute=True):
                r_docx = self.client.post(
                    f"/api/v1/materials/{docx_with_preview.pk}/reextract/",
                    **self._auth(self.editor_raw),
                )
                self.assertEqual(r_docx.status_code, 202)
                r_png = self.client.post(
                    reverse("reextract_material", args=[png_mat.pk]),
                    HTTP_ACCEPT="application/json",
                )
                self.assertEqual(r_png.status_code, 200)
            self.assertEqual(
                mock_enq.call_args_list,
                [
                    mock.call(docx_ver.pk, force=True, force_ocr=True),
                    mock.call(png_ver.pk, force=True, force_ocr=True),
                ],
            )

    def test_bulk_metadata_review_chunked_and_restore_reject_archived_non_managers(self):
        from library.services.exports import preview_and_apply_bulk_metadata
        from library.services.material_ops import BulkOrganizePermissionError, update_material_review_metadata
        from library.services.uploads import ChunkUploadPermissionError, init_chunked_upload

        mat_arch, v1 = self._make_material(
            title="Archived Bulk Target",
            uploaded_by=self.contrib,
            groups=[self.group_a],
            folder=self.folder_a,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
        )
        # Grant editor manager role in group_b only so bulk-metadata scope_group_ids is non-empty,
        # yet mat_arch belongs to group_a where editor is NOT a manager.
        GroupMembership.objects.filter(group=self.group_b, user=self.editor).update(role=GroupMembership.Role.MANAGER)

        # 1) preview_and_apply_bulk_metadata rejects/skips ARCHIVED material for non-manager contributor & editor
        for actor in (self.contrib, self.editor):
            dry_res = preview_and_apply_bulk_metadata(
                actor,
                [{"material_id": mat_arch.pk, "title": "Tampered Title"}],
                dry_run=True,
            )
            self.assertEqual(dry_res["acl_error_count"], 1)
            self.assertEqual(dry_res["updated_count"], 0)
            self.assertEqual(dry_res["rows"][0]["status"], "acl_error")

            apply_res = preview_and_apply_bulk_metadata(
                actor,
                [{"material_id": mat_arch.pk, "title": "Tampered Title"}],
                dry_run=False,
            )
            self.assertEqual(apply_res["acl_error_count"], 1)
            self.assertEqual(apply_res["updated_count"], 0)
        mat_arch.refresh_from_db()
        self.assertEqual(mat_arch.title, "Archived Bulk Target")

        # Manager CAN update via bulk metadata
        mgr_res = preview_and_apply_bulk_metadata(
            self.manager,
            [{"material_id": mat_arch.pk, "title": "Manager Bulk Title"}],
            dry_run=False,
        )
        self.assertEqual(mgr_res["updated_count"], 1)
        mat_arch.refresh_from_db()
        self.assertEqual(mat_arch.title, "Manager Bulk Title")

        # 2) update_material_review_metadata & init_chunked_upload reject ARCHIVED non-managers
        for actor in (self.contrib, self.editor):
            with self.assertRaises(BulkOrganizePermissionError):
                update_material_review_metadata(actor, mat_arch, due_note="tamper")
            with self.assertRaises(ChunkUploadPermissionError):
                init_chunked_upload(
                    actor,
                    filename="replace.pdf",
                    total_size=10,
                    material=mat_arch,
                )

        # 3) Web restore_version returns 403 for ARCHIVED non-managers
        for actor in (self.contrib, self.editor):
            self.client.force_login(actor)
            resp = self.client.post(
                reverse("restore_version", args=[mat_arch.pk, v1.pk]),
                {"change_note": "tamper"},
            )
            self.assertEqual(resp.status_code, 403)
