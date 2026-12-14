import json
import tempfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from library.models import (
    ArchiveGroup,
    GroupMembership,
    Material,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    UserAccountState,
)
from library.services.bib_import import get_has_file_zero_candidates

User = get_user_model()


def _make_user(username: str) -> object:
    user = User.objects.create_user(username=username, password="Password123!")
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


class ArchivedContentGuardRegressionTests(TestCase):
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

        self.contrib = _make_user("arch_reg_contrib")
        self.editor = _make_user("arch_reg_editor")
        self.manager = _make_user("arch_reg_mgr")
        self.group = ArchiveGroup.objects.create(name="Archived Reg Group", is_active=True)
        GroupMembership.objects.create(group=self.group, user=self.contrib, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(group=self.group, user=self.editor, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(group=self.group, user=self.manager, role=GroupMembership.Role.MANAGER)

        _, self.contrib_raw = PersonalAccessToken.create_token(
            user=self.contrib,
            name="arch-reg-contrib",
            scopes=["read", "write"],
        )
        _, self.editor_raw = PersonalAccessToken.create_token(
            user=self.editor,
            name="arch-reg-editor",
            scopes=["read", "write"],
        )

        self.archived_mat = Material.objects.create(
            title="Archived Regression Target",
            uploaded_by=self.contrib,
            record_type=Material.RecordType.PUBLICATION,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
            is_locked=False,
            tags="initial",
        )
        self.archived_mat.groups.add(self.group)
        PublicationMetadata.objects.create(material=self.archived_mat, authors="Peng, Chao", author_role="")
        self.v1 = MaterialVersion.objects.create(
            material=self.archived_mat,
            version_number=1,
            original_file=SimpleUploadedFile("v1.txt", b"v1", content_type="text/plain"),
            original_name="v1.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=2,
            status=MaterialVersion.Status.READY,
            created_by=self.contrib,
        )
        self.v2 = MaterialVersion.objects.create(
            material=self.archived_mat,
            version_number=2,
            original_file=SimpleUploadedFile("v2.txt", b"v2", content_type="text/plain"),
            original_name="v2.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=2,
            status=MaterialVersion.Status.READY,
            created_by=self.contrib,
        )
        self.archived_mat.current_version = self.v2
        self.archived_mat.save(update_fields=["current_version"])

    def test_api_review_rejects_non_manager_on_archived_material(self):
        for raw_token in (self.contrib_raw, self.editor_raw):
            resp = self.client.post(
                f"/api/v1/materials/{self.archived_mat.pk}/review/",
                data=json.dumps({"due_note": "tampered"}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {raw_token}",
            )
            self.assertEqual(resp.status_code, 403)
        self.archived_mat.refresh_from_db()
        self.assertEqual(self.archived_mat.due_note, "")

    def test_chunked_upload_replace_rejects_non_manager_on_archived_material(self):
        for raw_token in (self.contrib_raw, self.editor_raw):
            resp = self.client.post(
                "/api/v1/uploads/chunked/init/",
                data=json.dumps(
                    {
                        "filename": "v3.txt",
                        "total_size": 3,
                        "material_id": self.archived_mat.pk,
                    }
                ),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {raw_token}",
            )
            self.assertEqual(resp.status_code, 403)

    def test_web_restore_version_rejects_non_manager_on_archived_material(self):
        for actor in (self.contrib, self.editor):
            self.client.force_login(actor)
            resp = self.client.post(
                f"/materials/{self.archived_mat.pk}/versions/{self.v1.pk}/restore/",
                {"change_note": "tampered"},
            )
            self.assertIn(resp.status_code, (403, 404))
        self.assertEqual(self.archived_mat.versions.count(), 2)

    def test_uploader_cannot_mutate_archived_material_via_publications_bulk_or_match_candidates(self):
        self.client.force_login(self.contrib)
        resp = self.client.post(
            "/publications/",
            {
                "action": "bulk_tag_or_collect",
                "material_ids": [str(self.archived_mat.pk)],
                "add_tags": "tampered",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 403)
        self.archived_mat.refresh_from_db()
        self.assertEqual(self.archived_mat.tags, "initial")

        no_file_arch = Material.objects.create(
            title="Archived No File",
            uploaded_by=self.contrib,
            record_type=Material.RecordType.PUBLICATION,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
            is_locked=False,
        )
        no_file_arch.groups.add(self.group)
        candidates = [m.pk for m in get_has_file_zero_candidates(self.contrib)]
        self.assertNotIn(no_file_arch.pk, candidates)
