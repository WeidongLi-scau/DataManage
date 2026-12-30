from datetime import timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.http import HttpResponse
from django.shortcuts import render
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from library.api.auth import _authenticate_agent_request
from library.middleware import AgentAPIMiddleware, PasswordChangeRequiredMiddleware
from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    SavedFilter,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from library.services.folders import can_create as can_create_folder
from library.services.material_ops import can_retry_material_version
from library.services.material_query import annotate_material_display_flags
from library.services.preview import (
    IMAGE_PREVIEW_FORMATS,
    PreviewRateLimitError,
    render_image_thumbnail,
    validate_image_stream,
)
from library.services.storage_governance import estimate_orphan_storage, run_storage_gc
from library.services.tasks import process_version
from library.views._helpers import _version_token
from library.views.auth import _is_login_throttled, first_password_change
from library.views.files import _preview_asset
from library.views.search import get_facet_catalog_version

User = get_user_model()


def _create_user(username: str, *, is_staff: bool = False, is_superuser: bool = False, is_active: bool = True):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
        is_active=is_active,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_png_bytes(*, size=(64, 48), mode="RGB", color=(40, 120, 200)) -> bytes:
    buf = BytesIO()
    img = Image.new(mode, size, color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_material(
    *,
    title: str,
    uploaded_by,
    groups: list[ArchiveGroup],
    folder: Folder | None = None,
    filename: str = "doc.txt",
    content: bytes = b"hello world",
    extension: str = ".txt",
    content_type: str = "text/plain",
    status: str = MaterialVersion.Status.READY,
):
    mat = Material.objects.create(
        title=title,
        uploaded_by=uploaded_by,
        folder=folder,
    )
    mat.groups.set(groups)
    digest = "a" * 64
    if content:
        import hashlib

        digest = hashlib.sha256(content).hexdigest()
    ver = MaterialVersion.objects.create(
        material=mat,
        version_number=1,
        original_file=SimpleUploadedFile(filename, content, content_type=content_type),
        original_name=filename,
        extension=extension,
        content_type=content_type,
        file_size=len(content),
        sha256=digest,
        status=status,
        created_by=uploaded_by,
    )
    mat.current_version = ver
    mat.save(update_fields=["current_version"])
    return mat, ver


class SchemeAPublicGroupPublishingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self.tmpdir.name), DEV_SYNC_FILE_PROCESSING=True)
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _create_user("p0_staff", is_staff=True)
        self.priv_user = _create_user("p0_priv_user")
        self.pub_only_user = _create_user("p0_pub_only")
        self.inactive_user = _create_user("p0_inactive", is_active=False)

        self.priv_group = ArchiveGroup.objects.create(name="P0 Private Group", is_public=False)
        self.priv_group.members.add(self.priv_user)
        self.priv_folder = Folder.objects.create(group=self.priv_group, name="PrivDir", created_by=self.priv_user)

        self.pub_group = ArchiveGroup.objects.create(name="P0 Public Commons", is_public=True)
        self.pub_folder = Folder.objects.create(group=self.pub_group, name="PubDir", created_by=self.staff)

        self.inactive_pub_group = ArchiveGroup.objects.create(
            name="P0 Inactive Public", is_public=True, is_active=False
        )

    def test_can_publish_to_group_vs_folder_can_create(self):
        from library.permissions import can_publish_to_group

        # Active non-member CAN publish to active public group, CANNOT create folders there
        self.assertTrue(can_publish_to_group(self.pub_only_user, self.pub_group))
        self.assertFalse(can_create_folder(self.pub_only_user, self.pub_group))

        # Active non-member CANNOT publish to private or inactive group
        self.assertFalse(can_publish_to_group(self.pub_only_user, self.priv_group))
        self.assertFalse(can_publish_to_group(self.pub_only_user, self.inactive_pub_group))
        self.assertFalse(can_publish_to_group(self.inactive_user, self.pub_group))

        # Scoped PAT restricts can_publish_to_group to configured allowed_groups
        tok_priv_only, _ = PersonalAccessToken.create_token(
            user=self.priv_user,
            name="PrivOnlyScope",
            scopes=["read", "write"],
            allowed_groups=[self.priv_group],
        )
        self.assertTrue(can_publish_to_group(self.priv_user, self.priv_group, token=tok_priv_only))
        self.assertFalse(can_publish_to_group(self.priv_user, self.pub_group, token=tok_priv_only))

    def test_directory_html_shows_upload_cta_but_hides_new_folder_for_non_member_public_group(self):
        self.client.force_login(self.pub_only_user)
        resp = self.client.get(reverse("folder_browse", args=[self.pub_group.pk, self.pub_folder.pk]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("上传到此目录", html)
        self.assertIn("data-drop-upload-url=", html)
        self.assertNotIn("新建文件夹", html)
        self.assertNotIn('id="new-folder-dialog"', html)

        # Folder creation endpoint still 404 for non-member
        create_resp = self.client.get(reverse("folder_create", args=[self.pub_group.pk, self.pub_folder.pk]))
        self.assertEqual(create_resp.status_code, 404)

    def test_web_upload_to_public_folder_by_non_member_and_confirm_public(self):
        # Public-only user uploads directly into public folder without confirm_public
        self.client.force_login(self.pub_only_user)
        with patch("library.views.enqueue_index_versions"):
            resp_pub = self.client.post(
                reverse("upload"),
                {
                    "folder": str(self.pub_folder.pk),
                    "groups": [str(self.pub_group.pk)],
                    "title": "PubOnly NonMember Upload",
                    "record_type": Material.RecordType.MATERIAL,
                    "files": SimpleUploadedFile("pub_only.txt", b"public only content"),
                },
            )
        self.assertEqual(resp_pub.status_code, 302)
        self.assertTrue(Material.objects.filter(title="PubOnly NonMember Upload", folder=self.pub_folder).exists())

        # User with private group uploading to public folder must supply confirm_public=yes
        self.client.force_login(self.priv_user)
        resp_blocked = self.client.post(
            reverse("upload"),
            {
                "folder": str(self.pub_folder.pk),
                "groups": [str(self.pub_group.pk)],
                "title": "PrivUser Missing Confirm",
                "record_type": Material.RecordType.MATERIAL,
                "files": SimpleUploadedFile("need_confirm.txt", b"need confirm"),
            },
        )
        self.assertEqual(resp_blocked.status_code, 200)
        self.assertIn('id="id_confirm_public"', resp_blocked.content.decode())
        self.assertFalse(Material.objects.filter(title="PrivUser Missing Confirm").exists())

        with patch("library.views.enqueue_index_versions"):
            resp_ok = self.client.post(
                reverse("upload"),
                {
                    "folder": str(self.pub_folder.pk),
                    "groups": [str(self.pub_group.pk)],
                    "title": "PrivUser Confirmed Upload",
                    "record_type": Material.RecordType.MATERIAL,
                    "confirm_public": "yes",
                    "files": SimpleUploadedFile("confirmed.txt", b"confirmed content"),
                },
            )
        self.assertEqual(resp_ok.status_code, 302)
        self.assertTrue(Material.objects.filter(title="PrivUser Confirmed Upload", folder=self.pub_folder).exists())

    def test_web_move_materials_folder_none_to_public_enforces_confirm_public_and_permission(self):
        unfoldered_priv, _ = _make_material(
            title="Unfoldered Private",
            uploaded_by=self.priv_user,
            groups=[self.priv_group],
            folder=None,
        )
        self.client.force_login(self.priv_user)

        # Without confirm_public -> renders alert + checkbox, no DB mutation or audit
        resp_blocked = self.client.post(
            reverse("move_materials"),
            {
                "materials": [str(unfoldered_priv.pk)],
                "folder": str(self.pub_folder.pk),
                "confirmed": "yes",
            },
        )
        self.assertEqual(resp_blocked.status_code, 200)
        blocked_html = resp_blocked.content.decode()
        self.assertIn('role="alert"', blocked_html)
        self.assertIn('id="id_confirm_public"', blocked_html)
        unfoldered_priv.refresh_from_db()
        self.assertIsNone(unfoldered_priv.folder)
        self.assertEqual(list(unfoldered_priv.groups.values_list("pk", flat=True)), [self.priv_group.pk])
        self.assertFalse(
            AuditLog.objects.filter(action="material.folder.move", object_id=str(unfoldered_priv.pk)).exists()
        )

        # With confirm_public=yes -> succeeds (302) and adds public_group
        with patch("library.views.enqueue_index_versions"):
            resp_ok = self.client.post(
                reverse("move_materials"),
                {
                    "materials": [str(unfoldered_priv.pk)],
                    "folder": str(self.pub_folder.pk),
                    "confirmed": "yes",
                    "confirm_public": "yes",
                },
            )
        self.assertEqual(resp_ok.status_code, 302)
        unfoldered_priv.refresh_from_db()
        self.assertEqual(unfoldered_priv.folder_id, self.pub_folder.pk)
        self.assertEqual(
            set(unfoldered_priv.groups.values_list("pk", flat=True)), {self.priv_group.pk, self.pub_group.pk}
        )
        self.assertTrue(
            AuditLog.objects.filter(action="material.folder.move", object_id=str(unfoldered_priv.pk)).exists()
        )

        # Non-member cannot move into an unauthorized private group folder (404 concealment)
        other_priv_group = ArchiveGroup.objects.create(name="P0 Other Private Group", is_public=False)
        other_priv_folder = Folder.objects.create(group=other_priv_group, name="OtherPrivDir", created_by=self.staff)
        unfoldered_priv2, _ = _make_material(
            title="Unfoldered Denied",
            uploaded_by=self.priv_user,
            groups=[self.priv_group],
            folder=None,
        )
        resp_denied = self.client.post(
            reverse("move_materials"),
            {
                "materials": [str(unfoldered_priv2.pk)],
                "folder": str(other_priv_folder.pk),
                "confirmed": "yes",
                "confirm_public": "yes",
            },
        )
        self.assertEqual(resp_denied.status_code, 404)
        unfoldered_priv2.refresh_from_db()
        self.assertIsNone(unfoldered_priv2.folder)

    def test_edit_material_and_bulk_materials_allow_public_and_reject_unauthorized_private(self):
        other_priv_group = ArchiveGroup.objects.create(name="P0 Secret Private Group", is_public=False)
        unfoldered_priv, _ = _make_material(
            title="Edit/Bulk Target",
            uploaded_by=self.priv_user,
            groups=[self.priv_group],
            folder=None,
        )
        self.client.force_login(self.priv_user)

        # edit_material adding unauthorized private group is rejected
        resp_edit_denied = self.client.post(
            reverse("edit_material", args=[unfoldered_priv.pk]),
            {
                "title": "Edit/Bulk Target",
                "description": "",
                "tags": "",
                "record_type": Material.RecordType.MATERIAL,
                "groups": [str(self.priv_group.pk), str(other_priv_group.pk)],
                "expected_updated_at": _version_token(unfoldered_priv.updated_at),
            },
        )
        self.assertEqual(resp_edit_denied.status_code, 200)
        unfoldered_priv.refresh_from_db()
        self.assertEqual(list(unfoldered_priv.groups.values_list("pk", flat=True)), [self.priv_group.pk])

        # edit_material succeeds with Scheme A + confirm_public=yes
        with patch("library.views.enqueue_index_versions"):
            resp_edit_ok = self.client.post(
                reverse("edit_material", args=[unfoldered_priv.pk]),
                {
                    "title": "Edit/Bulk Target",
                    "description": "",
                    "tags": "",
                    "record_type": Material.RecordType.MATERIAL,
                    "groups": [str(self.priv_group.pk), str(self.pub_group.pk)],
                    "confirm_public": "yes",
                    "expected_updated_at": _version_token(unfoldered_priv.updated_at),
                },
            )
        self.assertEqual(resp_edit_ok.status_code, 302)
        self.assertEqual(
            set(unfoldered_priv.groups.values_list("pk", flat=True)), {self.priv_group.pk, self.pub_group.pk}
        )

        # bulk_materials add_group to unauthorized private group returns 404; to public group succeeds with confirm_public=yes
        unfoldered_priv2, _ = _make_material(
            title="Bulk Target",
            uploaded_by=self.priv_user,
            groups=[self.priv_group],
            folder=None,
        )
        resp_bulk_denied = self.client.post(
            reverse("bulk_materials"),
            {
                "materials": [str(unfoldered_priv2.pk)],
                "action": "add_group",
                "target": str(other_priv_group.pk),
                "confirmed": "yes",
            },
        )
        self.assertEqual(resp_bulk_denied.status_code, 404)
        self.assertFalse(unfoldered_priv2.groups.filter(pk=other_priv_group.pk).exists())

        with patch("library.views.enqueue_index_versions"):
            resp_bulk_ok = self.client.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(unfoldered_priv2.pk)],
                    "action": "add_group",
                    "target": str(self.pub_group.pk),
                    "confirmed": "yes",
                    "confirm_public": "yes",
                },
            )
        self.assertEqual(resp_bulk_ok.status_code, 302)
        self.assertTrue(unfoldered_priv2.groups.filter(pk=self.pub_group.pk).exists())


class WebReplaceOptimisticLockTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self.tmpdir.name), DEV_SYNC_FILE_PROCESSING=True)
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.user = _create_user("replace_owner")
        self.group = ArchiveGroup.objects.create(name="Replace Group", is_public=False)
        self.group.members.add(self.user)
        self.folder = Folder.objects.create(group=self.group, name="ReplaceDir", created_by=self.user)
        self.material, self.v1 = _make_material(
            title="Optimistic Replace Doc",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            content=b"v1-payload",
        )

    def test_detail_renders_expected_updated_at_and_stale_replace_returns_409(self):
        self.client.force_login(self.user)
        detail = self.client.get(reverse("material_detail", args=[self.material.pk]))
        self.assertEqual(detail.status_code, 200)
        token = _version_token(self.material.updated_at)
        self.assertIn(f'name="expected_updated_at" value="{token}"', detail.content.decode())

        # Simulate concurrent modification advancing updated_at
        stale_token = str(int(token) - 5_000_000)
        before_versions = self.material.versions.count()
        before_audits = AuditLog.objects.filter(action="material.replace", object_id=str(self.material.pk)).count()

        resp_409 = self.client.post(
            reverse("replace_material", args=[self.material.pk]),
            {
                "expected_updated_at": stale_token,
                "file": SimpleUploadedFile("v2.txt", b"v2-payload"),
            },
        )
        self.assertEqual(resp_409.status_code, 409)
        html_409 = resp_409.content.decode()
        self.assertIn('class="alert error" role="alert"', html_409)
        self.assertIn('name="force_overwrite"', html_409)
        self.assertEqual(self.material.versions.count(), before_versions)
        self.assertEqual(
            AuditLog.objects.filter(action="material.replace", object_id=str(self.material.pk)).count(),
            before_audits,
        )

        # force_overwrite=1 succeeds
        with patch("library.views.enqueue_index_versions"):
            resp_force = self.client.post(
                reverse("replace_material", args=[self.material.pk]),
                {
                    "expected_updated_at": stale_token,
                    "force_overwrite": "1",
                    "file": SimpleUploadedFile("v2.txt", b"v2-payload"),
                },
            )
        self.assertEqual(resp_force.status_code, 302)
        self.material.refresh_from_db()
        self.assertEqual(self.material.versions.count(), before_versions + 1)
        self.assertEqual(self.material.current_version.version_number, 2)
        self.assertEqual(
            AuditLog.objects.filter(action="material.replace", object_id=str(self.material.pk)).count(),
            before_audits + 1,
        )

    def test_replace_without_expected_updated_at_remains_backward_compatible(self):
        self.client.force_login(self.user)
        with patch("library.views.enqueue_index_versions"):
            resp = self.client.post(
                reverse("replace_material", args=[self.material.pk]),
                {"file": SimpleUploadedFile("compat_v2.txt", b"compat-v2")},
            )
        self.assertEqual(resp.status_code, 302)
        self.material.refresh_from_db()
        self.assertEqual(self.material.current_version.version_number, 2)


class PATDeactivationAndCapTests(TestCase):
    def setUp(self):
        cache.clear()
        self.staff = _create_user("pat_staff", is_staff=True)
        self.member = _create_user("pat_member")
        self.group = ArchiveGroup.objects.create(name="PAT Cap Group", is_public=False)
        self.group.members.add(self.member)

    def test_manage_users_deactivation_revokes_active_pats_and_audits(self):
        now = timezone.now()
        active_tok, _ = PersonalAccessToken.create_token(user=self.member, name="Active1", scopes=["read"])
        active_tok2, _ = PersonalAccessToken.create_token(
            user=self.member,
            name="Active2",
            scopes=["read", "write"],
            expires_at=now + timedelta(days=30),
        )
        already_revoked, _ = PersonalAccessToken.create_token(user=self.member, name="OldRevoked", scopes=["read"])
        already_revoked.revoke(now=now - timedelta(days=2))
        old_revoked_at = already_revoked.revoked_at
        expired_tok, _ = PersonalAccessToken.create_token(
            user=self.member,
            name="ExpiredTok",
            scopes=["read"],
            expires_at=now - timedelta(minutes=5),
        )

        self.client.force_login(self.staff)
        resp = self.client.post(
            reverse("edit_managed_user", args=[self.member.pk]),
            {
                "username": self.member.username,
                "first_name": "",
                "last_name": "",
                "email": "",
                "archive_groups": [str(self.group.pk)],
                # omit is_active -> False
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_active)

        active_tok.refresh_from_db()
        active_tok2.refresh_from_db()
        already_revoked.refresh_from_db()
        expired_tok.refresh_from_db()
        self.assertIsNotNone(active_tok.revoked_at)
        self.assertIsNotNone(active_tok2.revoked_at)
        self.assertEqual(already_revoked.revoked_at, old_revoked_at)
        self.assertIsNone(expired_tok.revoked_at)

        audit_entry = AuditLog.objects.filter(
            action="token.force_revoke",
            object_type="User",
            object_id=str(self.member.pk),
        ).first()
        self.assertIsNotNone(audit_entry)
        self.assertEqual(audit_entry.details["reason"], "account_deactivated")
        self.assertEqual(audit_entry.details["revoked_count"], 2)
        self.assertEqual(set(audit_entry.details["revoked_token_ids"]), {active_tok.pk, active_tok2.pk})

    def test_max_active_pats_per_user_cap_enforced_in_model_form_and_race(self):
        self.assertEqual(getattr(settings, "MAX_ACTIVE_PATS_PER_USER", None), 50)

        with override_settings(MAX_ACTIVE_PATS_PER_USER=3):
            from library.forms import PersonalAccessTokenCreateForm

            # Revoked and expired tokens do not count against active cap
            rev_tok, _ = PersonalAccessToken.create_token(user=self.member, name="Revoked", scopes=["read"])
            rev_tok.revoke()
            PersonalAccessToken.create_token(
                user=self.member,
                name="Expired",
                scopes=["read"],
                expires_at=timezone.now() - timedelta(minutes=1),
            )

            t1, _ = PersonalAccessToken.create_token(user=self.member, name="Act1", scopes=["read"])
            PersonalAccessToken.create_token(user=self.member, name="Act2", scopes=["read"])
            PersonalAccessToken.create_token(user=self.member, name="Act3", scopes=["read"])

            with self.assertRaises(ValidationError):
                PersonalAccessToken.create_token(user=self.member, name="Act4", scopes=["read"])

            form = PersonalAccessTokenCreateForm(
                data={"name": "FormOverCap", "scopes": ["read"]},
                user=self.member,
            )
            self.assertFalse(form.is_valid())

            self.client.force_login(self.member)
            for route_name in ("personal_settings", "agent_skill"):
                resp = self.client.post(
                    reverse(route_name),
                    {"section": "pat_create", "name": "WebOverCap", "scopes": ["read"]},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(
                    PersonalAccessToken.objects.filter(
                        user=self.member, revoked_at__isnull=True, expires_at__isnull=True
                    ).count(),
                    3,
                )

            # Simulate concurrent race: form validates when count==2, but another request creates the 3rd before create_token
            t1.revoke()
            with patch(
                "library.forms.PersonalAccessTokenCreateForm.clean",
                return_value={"name": "RaceCap", "scopes": ["read"], "allowed_groups": [], "expires_in_days": None},
            ):
                # Fill back up to 3 active tokens so create_token hits cap inside _handle_pat_post
                PersonalAccessToken.create_token(user=self.member, name="RaceFiller", scopes=["read"])
                race_resp = self.client.post(
                    reverse("personal_settings"),
                    {"section": "pat_create", "name": "RaceCap", "scopes": ["read"]},
                )
            self.assertEqual(race_resp.status_code, 200)


class ThumbnailHardeningAndDiskCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self.tmpdir.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.user = _create_user("thumb_user")
        self.group = ArchiveGroup.objects.create(name="Thumb Group", is_public=False)
        self.group.members.add(self.user)
        self.folder = Folder.objects.create(group=self.group, name="Imgs", created_by=self.user)

    def test_material_thumbnail_rate_limit_304_headers_and_corrupt_payload(self):
        png_bytes = _make_png_bytes(size=(120, 80), mode="RGBA", color=(10, 20, 30, 180))
        mat, ver = _make_material(
            title="PNG Image",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            filename="pic.png",
            content=png_bytes,
            extension=".png",
            content_type="image/png",
            status=MaterialVersion.Status.READY,
        )
        self.client.force_login(self.user)
        url = reverse("material_thumbnail", args=[mat.pk])

        # Rate limit enforced
        with patch("library.views.files.check_preview_rate_limit", side_effect=PreviewRateLimitError("too fast")):
            resp_429 = self.client.get(url)
        self.assertEqual(resp_429.status_code, 429)
        self.assertIn("Retry-After", resp_429)
        self.assertIn("default-src 'none'", resp_429["Content-Security-Policy"])

        # 200 writes disk cache without touching Django Redis/LocMem cache
        with patch("library.services.preview.cache") as mock_cache:
            resp_200 = self.client.get(url)
            self.assertEqual(resp_200.status_code, 200)
            self.assertEqual(resp_200["Content-Type"], "image/webp")
            mock_cache.get.assert_not_called()
            mock_cache.set.assert_not_called()

        expected_thumb_path = Path(settings.MEDIA_ROOT) / "thumbnails" / ver.sha256[:2] / f"{ver.sha256}_480x300.webp"
        self.assertTrue(expected_thumb_path.is_file())

        # Subsequent thumbnail render serves directly from disk cache even if original blob is removed
        Path(ver.original_file.path).unlink()
        cached_payload, cached_mime = render_image_thumbnail(ver.original_file, ".png", sha256=ver.sha256)
        self.assertEqual(cached_mime, "image/webp")
        self.assertGreater(len(cached_payload), 0)

        # 304 preserves nosniff and sandbox CSP
        etag = resp_200["ETag"]
        resp_304 = self.client.get(url, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(resp_304.status_code, 304)
        self.assertEqual(resp_304["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'none'", resp_304["Content-Security-Policy"])

        # Corrupt PNG with valid magic signature returns 404 (not 500)
        corrupt_mat, _ = _make_material(
            title="Corrupt PNG",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            filename="bad.png",
            content=b"\x89PNG\r\n\x1a\n" + b"corrupt-truncated-body",
            extension=".png",
            content_type="image/png",
            status=MaterialVersion.Status.READY,
        )
        resp_bad = self.client.get(reverse("material_thumbnail", args=[corrupt_mat.pk]))
        self.assertEqual(resp_bad.status_code, 404)

    def test_preview_asset_skips_full_decode_only_when_ready(self):
        png_bytes = _make_png_bytes()
        _, ready_ver = _make_material(
            title="Ready IMG",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            filename="ready.png",
            content=png_bytes,
            extension=".png",
            content_type="image/png",
            status=MaterialVersion.Status.READY,
        )
        _, pending_ver = _make_material(
            title="Pending IMG",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            filename="pending.png",
            content=png_bytes,
            extension=".png",
            content_type="image/png",
            status=MaterialVersion.Status.PENDING,
        )
        with patch("library.views.files.validate_image_stream", wraps=validate_image_stream) as spy:
            _preview_asset(ready_ver)
            self.assertEqual(spy.call_args.kwargs.get("full_decode"), False)
        with patch("library.views.files.validate_image_stream", wraps=validate_image_stream) as spy:
            _preview_asset(pending_ver)
            self.assertEqual(spy.call_args.kwargs.get("full_decode"), True)
        self.assertIn(".png", IMAGE_PREVIEW_FORMATS)

    def test_storage_governance_estimates_and_cleans_orphan_thumbnails(self):
        png_bytes = _make_png_bytes(mode="RGBA", color=(10, 20, 30, 180))
        _, ver = _make_material(
            title="Kept Thumb",
            uploaded_by=self.user,
            groups=[self.group],
            folder=self.folder,
            filename="kept.png",
            content=png_bytes,
            extension=".png",
            content_type="image/png",
        )
        render_image_thumbnail(ver.original_file, ".png", sha256=ver.sha256)
        kept_thumb = Path(settings.MEDIA_ROOT) / "thumbnails" / ver.sha256[:2] / f"{ver.sha256}_480x300.webp"
        self.assertTrue(kept_thumb.is_file())

        # StoredFile sha256 reference also protects thumbnail
        sf_sha = "b" * 64
        StoredFile.objects.create(
            sha256=sf_sha,
            file_size=10,
            content_type="image/png",
            file="objects/bb/bbbb",
        )
        sf_thumb = Path(settings.MEDIA_ROOT) / "thumbnails" / "bb" / f"{sf_sha}_480x300.jpg"
        sf_thumb.parent.mkdir(parents=True, exist_ok=True)
        sf_thumb.write_bytes(b"sf-thumb")

        # Unreferenced orphan thumbnail past grace period
        orphan_sha = "c" * 64
        orphan_thumb = Path(settings.MEDIA_ROOT) / "thumbnails" / "cc" / f"{orphan_sha}_480x300.png"
        orphan_thumb.parent.mkdir(parents=True, exist_ok=True)
        orphan_thumb.write_bytes(b"orphan-thumbnail-bytes")
        old_ts = time.time() - 7200
        os.utime(orphan_thumb, (old_ts, old_ts))

        est = estimate_orphan_storage(grace_hours=None)
        self.assertEqual(est["orphan_thumbnail_count"], 1)
        self.assertEqual(est["orphan_thumbnail_bytes"], len(b"orphan-thumbnail-bytes"))
        self.assertGreaterEqual(est["orphan_file_count"], 1)
        self.assertGreaterEqual(est["orphan_reclaimable_bytes"], len(b"orphan-thumbnail-bytes"))

        gc_stats = run_storage_gc(dry_run=False, grace_hours=1.0)
        self.assertEqual(gc_stats["orphan_thumbnails_deleted"], 1)
        self.assertGreaterEqual(gc_stats["reclaimed_bytes"], len(b"orphan-thumbnail-bytes"))
        self.assertFalse(orphan_thumb.exists())
        self.assertTrue(kept_thumb.is_file())
        self.assertTrue(sf_thumb.is_file())


class AgentAPIAuthIPThrottleAndMiddlewareTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _create_user("api_ip_user")
        _, self.raw_token = PersonalAccessToken.create_token(user=self.user, name="Valid", scopes=["read"])

    @override_settings(AGENT_API_IP_FAIL_LIMIT=3, AGENT_API_IP_FAIL_WINDOW_SECONDS=60)
    def test_pre_db_ip_fail_rate_limit_blocks_with_zero_db_queries(self):
        rf = RequestFactory()
        ip = "198.51.100.77"
        for _ in range(3):
            req = rf.get(
                "/api/v1/capabilities/",
                HTTP_AUTHORIZATION="Bearer ti_pat_deadbeef_invalidtokenvalue1234567890",
                REMOTE_ADDR=ip,
            )
            _, _, _, err = _authenticate_agent_request(req)
            self.assertIsNotNone(err)
            self.assertEqual(err.status_code, 401)

        # 4th attempt (even with valid Bearer token) is rejected pre-DB with 0 DB queries
        blocked_req = rf.get("/api/v1/capabilities/", HTTP_AUTHORIZATION=f"Bearer {self.raw_token}", REMOTE_ADDR=ip)
        with CaptureQueriesContext(connection) as queries:
            _, _, _, err_429 = _authenticate_agent_request(blocked_req)
        self.assertEqual(len(queries), 0)
        self.assertIsNotNone(err_429)
        self.assertEqual(err_429.status_code, 429)
        self.assertIn("Retry-After", err_429)
        payload = json.loads(err_429.content.decode())
        self.assertEqual(payload["error"]["code"], "RATE_LIMITED")

    def test_agent_api_middleware_converts_non_json_400_403_429(self):
        rf = RequestFactory()
        cases = [
            (400, "VALIDATION_ERROR", {}),
            (403, "PERMISSION_DENIED", {}),
            (429, "RATE_LIMITED", {"Retry-After": "42"}),
        ]
        for status_code, expected_code, extra_headers in cases:

            def inner(_request, sc=status_code, hdrs=extra_headers):
                resp = HttpResponse("plain text error", status=sc, content_type="text/plain")
                for k, v in hdrs.items():
                    resp[k] = v
                return resp

            mw = AgentAPIMiddleware(inner)
            resp = mw(rf.get("/api/v1/capabilities/"))
            self.assertEqual(resp.status_code, status_code)
            self.assertEqual(resp["Content-Type"].split(";")[0].strip().lower(), "application/json")
            body = json.loads(resp.content.decode())
            self.assertEqual(body["error"]["code"], expected_code)
            self.assertIn("message", body["error"])
            self.assertIsInstance(body["error"]["details"], dict)
            if status_code == 429:
                self.assertEqual(resp["Retry-After"], "42")


class PasswordChangeMiddlewareAndCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _create_user("pw_mw_user")
        self.staff = _create_user("pw_mw_staff", is_staff=True)

    def test_non_template_paths_skip_user_account_state_query(self):
        self.client.force_login(self.user)
        for path in ("/health/", "/favicon.ico", "/api/v1/capabilities/"):
            with CaptureQueriesContext(connection) as queries:
                self.client.get(path)
            uas_queries = [q["sql"] for q in queries if "library_useraccountstate" in q["sql"].lower()]
            self.assertEqual(uas_queries, [], f"Unexpected UserAccountState query on {path}: {uas_queries}")

    def test_logout_path_populates_must_change_password_for_403_nav_hiding(self):
        UserAccountState.objects.update_or_create(user=self.user, defaults={"must_change_password": True})
        rf = RequestFactory()
        req = rf.post("/logout/")
        req.user = self.user
        req.session = {}

        mw = PasswordChangeRequiredMiddleware(lambda r: render(r, "403.html", {"is_csrf_failure": True}, status=403))
        resp = mw(req)
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(req.must_change_password)
        html = resp.content.decode()
        self.assertIn("is-auth-shell", html)
        self.assertNotIn('href="/upload/"', html)

    @override_settings(
        TESTING=False,
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "pw-mw-test"}},
    )
    def test_middleware_cache_hit_and_immediate_invalidation_on_account_state_update(self):
        cache.clear()
        self.client.force_login(self.user)

        # 1st request populates cache
        with CaptureQueriesContext(connection) as q1:
            r1 = self.client.get(reverse("home"))
        self.assertEqual(r1.status_code, 200)
        uas_q1 = [q["sql"] for q in q1 if "library_useraccountstate" in q["sql"].lower()]
        self.assertEqual(len(uas_q1), 1)

        # 2nd request hits cache -> 0 UserAccountState queries
        with CaptureQueriesContext(connection) as q2:
            r2 = self.client.get(reverse("home"))
        self.assertEqual(r2.status_code, 200)
        uas_q2 = [q["sql"] for q in q2 if "library_useraccountstate" in q["sql"].lower()]
        self.assertEqual(uas_q2, [])

        # Updating UserAccountState immediately invalidates cache
        with self.captureOnCommitCallbacks(execute=True):
            UserAccountState.objects.update_or_create(user=self.user, defaults={"must_change_password": True})
        r3 = self.client.get(reverse("home"))
        self.assertEqual(r3.status_code, 302)
        self.assertIn("/password/change/", r3["Location"])

    def test_first_password_change_reuses_middleware_false_and_falls_back_when_absent(self):
        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get(reverse("first_password_change"))
        self.assertEqual(resp.status_code, 302)
        # Middleware ran once; view itself must NOT issue a second UserAccountState query
        uas_queries = [q["sql"] for q in queries if "library_useraccountstate" in q["sql"].lower()]
        self.assertLessEqual(len(uas_queries), 1)

        # Direct RequestFactory call with must_change_password=False skips DB completely
        rf = RequestFactory()
        req_false = rf.get("/password/change/")
        req_false.user = self.user
        req_false.session = {}
        req_false.must_change_password = False
        with CaptureQueriesContext(connection) as direct_false_queries:
            direct_false_resp = first_password_change(req_false)
        self.assertEqual(direct_false_resp.status_code, 302)
        self.assertEqual(
            [q["sql"] for q in direct_false_queries if "library_useraccountstate" in q["sql"].lower()],
            [],
        )

        # Direct RequestFactory call without middleware falls back to DB
        UserAccountState.objects.update_or_create(user=self.user, defaults={"must_change_password": True})
        req = rf.get("/password/change/")
        req.user = self.user
        req.session = {}
        direct_resp = first_password_change(req)
        self.assertEqual(direct_resp.status_code, 200)


class RuntimeSignalsThrottleAndSQLitePragmasTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _create_user("runtime_user")

    @override_settings(
        TESTING=False,
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "facet-sig-test"}},
    )
    def test_user_post_save_signal_skips_last_login_and_bumps_facet_fields(self):
        cache.clear()
        v0 = get_facet_catalog_version()

        # last_login update must NOT bump version
        self.user.last_login = timezone.now()
        self.user.save(update_fields=["last_login"])
        self.assertEqual(get_facet_catalog_version(), v0)

        # username / is_active / full save / created DO bump version
        self.user.username = "runtime_user_renamed"
        self.user.save(update_fields=["username"])
        v1 = get_facet_catalog_version()
        self.assertGreater(v1, v0)

        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        v2 = get_facet_catalog_version()
        self.assertGreater(v2, v1)

        self.user.is_active = True
        self.user.save()
        v3 = get_facet_catalog_version()
        self.assertGreater(v3, v2)

        _create_user("runtime_user_2")
        v4 = get_facet_catalog_version()
        self.assertGreater(v4, v3)

    def test_is_login_throttled_sqlite_and_postgres_json_contains_branch(self):
        ip = "203.0.113.9"
        for _ in range(5):
            AuditLog.objects.create(action="login.failure", details={"username": "throttle_u", "remote_ip": ip})
        self.assertTrue(_is_login_throttled("throttle_u", ip))
        self.assertFalse(_is_login_throttled("other_user", ip))

        AuditLog.objects.create(actor=self.user, action="login.success", details={"remote_ip": ip})
        for _ in range(5):
            AuditLog.objects.create(action="login.failure", details={"username": self.user.username, "remote_ip": ip})
        self.assertTrue(_is_login_throttled(self.user.username, ip))
        AuditLog.objects.create(actor=self.user, action="login.success", details={"remote_ip": ip})
        self.assertFalse(_is_login_throttled(self.user.username, ip))

        # Verify indexed remote_ip column is used for both ip_limit and user_limit queries
        with patch("library.views.auth.AuditLog.objects.filter") as mock_filter:
            mock_filter.return_value.count.return_value = 999
            self.assertTrue(_is_login_throttled("someone", ip))
            self.assertEqual(mock_filter.call_args.kwargs.get("remote_ip"), ip)
            self.assertNotIn("details__contains", mock_filter.call_args.kwargs)

    def test_sqlite_connection_created_pragmas(self):
        if connection.vendor == "sqlite":
            with connection.cursor() as cur:
                cur.execute("PRAGMA busy_timeout;")
                busy_timeout = cur.fetchone()[0]
                cur.execute("PRAGMA foreign_keys;")
                foreign_keys = cur.fetchone()[0]
            self.assertEqual(busy_timeout, 15000)
            self.assertEqual(foreign_keys, 1)

        # File-backed SQLite wrapper also enables WAL mode
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pragma_test.sqlite3"
            settings_dict = {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": str(db_path),
                "ATOMIC_REQUESTS": False,
                "AUTOCOMMIT": True,
                "CONN_MAX_AGE": 0,
                "CONN_HEALTH_CHECKS": False,
                "OPTIONS": {"timeout": 15, "transaction_mode": "IMMEDIATE"},
                "TIME_ZONE": None,
            }
            wrapper = DatabaseWrapper(settings_dict, alias="pragma_check")
            try:
                wrapper.ensure_connection()
                with wrapper.cursor() as cur:
                    cur.execute("PRAGMA busy_timeout;")
                    file_busy = cur.fetchone()[0]
                    cur.execute("PRAGMA foreign_keys;")
                    file_fk = cur.fetchone()[0]
                    cur.execute("PRAGMA journal_mode;")
                    file_journal = str(cur.fetchone()[0]).lower()
                    cur.execute("PRAGMA mmap_size;")
                    mapped = cur.fetchone()
                    if mapped and sys.maxsize > 2**32:
                        # SQLite can clamp the requested size to a smaller compile-time limit.
                        cur.execute("PRAGMA mmap_size=1073741824;")
                        self.assertEqual(mapped, cur.fetchone())
                self.assertEqual(file_busy, 15000)
                self.assertEqual(file_fk, 1)
                self.assertEqual(file_journal, "wal")
            finally:
                wrapper.close()


def _build_minimal_docx_bytes(document_xml: bytes, *, compress_type: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = BytesIO()
    content_types = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        b'<Default Extension="xml" ContentType="application/xml"/>'
        b'<Override PartName="/word/document.xml" '
        b'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        b"</Types>"
    )
    rels = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId1" '
        b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        b'Target="word/document.xml"/>'
        b"</Relationships>"
    )
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", content_types, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("_rels/.rels", rels, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("word/document.xml", document_xml, compress_type=compress_type)
    return buf.getvalue()


class Phase0SentinelAndSecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self._media = override_settings(
            MEDIA_ROOT=Path(self.tmpdir.name),
            DEV_SYNC_FILE_PROCESSING=True,
            MEILI_ENABLED=False,
        )
        self._media.enable()
        self.addCleanup(self._media.disable)

    def test_p0_1_sentinel_group_manager_retry_annotate_and_batch_isolation(self):
        uploader = _create_user("p0_1_uploader")
        manager = _create_user("p0_1_manager")
        group = ArchiveGroup.objects.create(name="P0-1 Group", is_active=True)
        group.members.add(uploader, manager)
        group.managers.add(manager)

        m1, v1 = _make_material(
            title="Mgr Mat 1",
            uploaded_by=uploader,
            groups=[group],
            status=MaterialVersion.Status.FAILED,
        )
        m2, v2 = _make_material(
            title="Mgr Mat 2",
            uploaded_by=uploader,
            groups=[group],
            status=MaterialVersion.Status.FAILED,
        )

        # Group manager who is NOT uploaded_by and NOT is_staff can retry and manage
        self.assertTrue(can_retry_material_version(manager, m1, v1))

        # Re-fetch with groups prefetched so only managed_group_id_set queries are measured
        items = list(
            Material.objects.select_related("folder", "current_version").prefetch_related("groups").order_by("pk")
        )
        with CaptureQueriesContext(connection) as ctx:
            annotate_material_display_flags(items, manager)
        self.assertTrue(all(item.can_manage for item in items))
        mgr_queries = [q["sql"] for q in ctx.captured_queries if "archivegroup_managers" in q["sql"]]
        self.assertLessEqual(len(mgr_queries), 1, f"Expected <=1 manager group query, got {len(mgr_queries)}")

        # retry_processing lock query must defer extracted_text
        self.client.force_login(manager)
        with patch("library.views.materials._call_enqueue_processing"):
            with CaptureQueriesContext(connection) as retry_ctx:
                resp = self.client.post(reverse("retry_processing", args=[m1.pk, v1.pk]))
        self.assertEqual(resp.status_code, 302)
        v1.refresh_from_db()
        self.assertEqual(v1.status, MaterialVersion.Status.PENDING)
        mv_selects = [
            q["sql"]
            for q in retry_ctx.captured_queries
            if q["sql"].lstrip().upper().startswith("SELECT") and "library_materialversion" in q["sql"]
        ]
        self.assertTrue(mv_selects)
        self.assertFalse(
            any("extracted_text" in sql for sql in mv_selects),
            f"retry_processing selected extracted_text: {mv_selects}",
        )

        # Non-owner non-staff gets 404 on upload_batch_detail & upload_batch_status
        batch = UploadBatch.objects.create(created_by=uploader, title="Uploader Batch")
        UploadBatchItem.objects.create(batch=batch, material=m1, original_name="doc.txt")
        self.assertEqual(self.client.get(reverse("upload_batch_detail", args=[batch.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("upload_batch_status", args=[batch.pk])).status_code, 404)

    def test_p0_2_nginx_forwarded_proto_map_and_realip_config(self):
        import re

        snippets_dir = Path(settings.BASE_DIR) / "deploy" / "snippets"
        raw_conf = (Path(settings.BASE_DIR) / "deploy" / "nginx.conf").read_text(encoding="utf-8")
        conf = re.sub(
            r"include\s+/etc/nginx/snippets/([A-Za-z0-9_.-]+\.conf)\s*;",
            lambda m: (snippets_dir / m.group(1)).read_text(encoding="utf-8"),
            raw_conf,
        )
        self.assertRegex(
            conf,
            r"geo\s+\$realip_remote_addr\s+\$teaminfo_trusted_proxy\s*\{[^}]*"
            r"default\s+0;\s*127\.0\.0\.1/32\s+1;\s*::1/128\s+1;[^}]*\}",
        )
        self.assertRegex(
            conf,
            r"map\s+\$http_x_forwarded_proto\s+\$teaminfo_candidate_proto\s*\{[^}]*"
            r"default\s+\$scheme;\s*https\s+https;\s*http\s+http;\s*\}",
        )
        self.assertRegex(
            conf,
            r'map\s+"\$teaminfo_trusted_proxy:\$teaminfo_candidate_proto"\s+\$teaminfo_forwarded_proto\s*\{[^}]*'
            r'default\s+\$scheme;\s*"1:https"\s+https;\s*"1:http"\s+http;\s*\}',
        )
        self.assertGreaterEqual(conf.count("proxy_set_header X-Forwarded-Proto $teaminfo_forwarded_proto;"), 10)
        for chunked_loc in ("location ^~ /upload/chunked/", "location ^~ /api/v1/uploads/chunked/"):
            self.assertIn(chunked_loc, conf)
            chunked_block = conf.split(chunked_loc, 1)[1].split("location ", 1)[0]
            self.assertIn("proxy_set_header X-Forwarded-Proto $teaminfo_forwarded_proto;", chunked_block)
            self.assertIn("proxy_set_header X-Request-ID $request_id;", chunked_block)
            self.assertIn("client_max_body_size 205m;", chunked_block)
        self.assertNotIn("proxy_set_header X-Forwarded-Proto $scheme;", conf)
        self.assertIn("include /etc/nginx/realip*.conf;", conf)
        self.assertNotIn("/etc/nginx/conf.d/realip", conf)
        self.assertNotIn("$proxy_add_x_forwarded_for", conf)

    def test_p0_3_confirm_public_toctou_race_across_web_and_api(self):
        user = _create_user("p0_3_race_user")
        priv_group = ArchiveGroup.objects.create(name="P0-3 Private", is_active=True, is_public=False)
        target_group = ArchiveGroup.objects.create(name="P0-3 Target", is_active=True, is_public=False)
        priv_group.members.add(user)
        target_group.members.add(user)
        _, raw_pat = PersonalAccessToken.create_token(user=user, name="P0-3 Race", scopes=["read", "write"])
        auth_headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}

        # 1. API /api/v1/materials/upload/ race
        from library.services.uploads import rollback_blob_cleanup as real_rollback_cleanup

        def _flip_on_rollback():
            ArchiveGroup.objects.filter(pk=target_group.pk).update(is_public=True)
            return real_rollback_cleanup()

        with patch("library.api.views_write.materials.rollback_blob_cleanup", side_effect=_flip_on_rollback):
            resp = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "group_ids": str(target_group.pk),
                    "files": SimpleUploadedFile("race.txt", b"race body", content_type="text/plain"),
                },
                **auth_headers,
            )
        self.assertEqual(resp.status_code, 400, resp.content)
        body = resp.json()
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")
        self.assertEqual(body["error"]["details"]["reason"], "public_exposure_confirmation_required")
        self.assertEqual(Material.objects.count(), 0)
        self.assertEqual(UploadBatch.objects.count(), 0)

        # 2. API /api/v1/publications/import-bib/ race
        ArchiveGroup.objects.filter(pk=target_group.pk).update(is_public=False)
        real_sfu = ArchiveGroup.objects.select_for_update
        flipped = {"done": False}

        def _flip_before_sfu(*args, **kwargs):
            if not flipped["done"]:
                flipped["done"] = True
                ArchiveGroup.objects.filter(pk=target_group.pk).update(is_public=True)
            return real_sfu(*args, **kwargs)

        with patch.object(ArchiveGroup.objects, "select_for_update", side_effect=_flip_before_sfu):
            resp = self.client.post(
                "/api/v1/publications/import-bib/",
                data=json.dumps(
                    {
                        "bibtex": "@article{race2025, title={Race Bib API}, author={Ada}, year={2025}}",
                        "group_ids": [target_group.pk],
                    }
                ),
                content_type="application/json",
                **auth_headers,
            )
        self.assertEqual(resp.status_code, 400, resp.content)
        body = resp.json()
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")
        self.assertEqual(body["error"]["details"]["reason"], "public_exposure_confirmation_required")
        self.assertEqual(Material.objects.count(), 0)

        # 3. Web upload race (AJAX)
        ArchiveGroup.objects.filter(pk=target_group.pk).update(is_public=False)
        folder = Folder.objects.create(
            group=target_group, name="RaceFolder", normalized_name="racefolder", created_by=user
        )
        self.client.force_login(user)
        with patch("library.views.uploads.rollback_blob_cleanup", side_effect=_flip_on_rollback):
            resp = self.client.post(
                reverse("upload"),
                {
                    "folder": str(folder.pk),
                    "groups": [str(target_group.pk)],
                    "record_type": Material.RecordType.MATERIAL,
                    "files": SimpleUploadedFile("web_race.txt", b"web race", content_type="text/plain"),
                },
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(resp.status_code, 400, resp.content)
        web_body = resp.json()
        self.assertTrue(web_body.get("confirm_public_required"), web_body)
        self.assertIn("confirm_public", web_body.get("field_errors", {}))
        self.assertEqual(Material.objects.count(), 0)
        self.assertEqual(UploadBatch.objects.count(), 0)

        # 4. Web publications_import_bib race
        ArchiveGroup.objects.filter(pk=target_group.pk).update(is_public=False)
        flipped_web = {"done": False}

        def _flip_before_web_sfu(*args, **kwargs):
            if not flipped_web["done"]:
                flipped_web["done"] = True
                ArchiveGroup.objects.filter(pk=target_group.pk).update(is_public=True)
            return real_sfu(*args, **kwargs)

        with patch.object(ArchiveGroup.objects, "select_for_update", side_effect=_flip_before_web_sfu):
            resp = self.client.post(
                reverse("publications_import_bib"),
                {
                    "step": "confirm",
                    "groups": [str(target_group.pk)],
                    "entry_indices": ["0"],
                    "selected_entries": ["0"],
                    "entry_0_title": "Race Bib Web",
                },
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["public_confirm_required"])
        self.assertEqual(Material.objects.count(), 0)

    def test_p0_3_saved_filter_edit_integrity_error_returns_400_json(self):
        user = _create_user("p0_3_sf_user")
        sf = SavedFilter.objects.create(
            user=user,
            name="Orig Filter",
            query_string="q=test",
            query_params={"q": "test"},
        )
        self.client.force_login(user)
        with patch.object(SavedFilter, "save", side_effect=IntegrityError("UNIQUE constraint failed")):
            resp = self.client.post(
                reverse("saved_filter_edit", args=[sf.pk]),
                data=json.dumps({"name": "Duplicate Name"}),
                content_type="application/json",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.json()["ok"])

    def test_p0_3_manage_categories_and_journals_rollback_skips_enqueue(self):
        staff = _create_user("p0_3_staff", is_staff=True)
        group = ArchiveGroup.objects.create(name="P0-3 Mgmt Group", is_active=True)
        cat = MaterialCategory.objects.create(name="OldCat", sort_order=1, is_active=True)
        mat, _ = _make_material(title="Cat Mat", uploaded_by=staff, groups=[group])
        mat.category = cat
        mat.save(update_fields=["category"])

        journal = Journal.objects.create(name="OldJournal", abbreviation="OJ", is_active=True)
        pub_mat, _ = _make_material(title="Journal Pub", uploaded_by=staff, groups=[group])
        pub_mat.record_type = Material.RecordType.PUBLICATION
        pub_mat.save(update_fields=["record_type"])
        PublicationMetadata.objects.create(material=pub_mat, journal=journal, authors="Alice")

        self.client.force_login(staff)
        with (
            patch("library.views.management.AuditLog.objects.create", side_effect=RuntimeError("audit failure")),
            patch("library.views.management._call_enqueue_index_materials") as mock_enqueue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse("edit_category", args=[cat.pk]),
                    {"name": "NewCat", "description": "", "sort_order": "1", "is_active": "on"},
                )
        mock_enqueue.assert_not_called()
        cat.refresh_from_db()
        self.assertEqual(cat.name, "OldCat")

        with (
            patch("library.views.management.AuditLog.objects.create", side_effect=RuntimeError("audit failure")),
            patch("library.views.management._call_enqueue_index_materials") as mock_enqueue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse("edit_journal", args=[journal.pk]),
                    {"name": "NewJournal", "abbreviation": "NJ", "is_active": "on"},
                )
        mock_enqueue.assert_not_called()
        journal.refresh_from_db()
        self.assertEqual(journal.name, "OldJournal")

    def test_p0_4_legacy_deletion_batch_none_subfolders_recycle_restore_and_purge(self):
        staff = _create_user("p0_4_staff", is_staff=True)
        manager = _create_user("p0_4_manager")
        group = ArchiveGroup.objects.create(name="P0-4 Group", is_active=True)
        group.members.add(manager)
        group.managers.add(manager)
        _, raw_pat = PersonalAccessToken.create_token(user=manager, name="P0-4 PAT", scopes=["read", "write", "delete"])
        auth_headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}

        parent_folder = Folder.objects.create(
            group=group, name="ActiveParent", normalized_name="activeparent", created_by=manager
        )
        legacy_sub = Folder.objects.create(
            group=group,
            parent=parent_folder,
            name="LegacySub",
            normalized_name="legacysub",
            created_by=manager,
            deleted_at=timezone.now(),
            deletion_batch=None,
        )
        unrelated_mat, _ = _make_material(title="UnrelatedDeleted", uploaded_by=manager, groups=[group])
        unrelated_mat.deleted_at = timezone.now()
        unrelated_mat.folder_deletion_batch = None
        unrelated_mat.deleted_by = manager
        unrelated_mat.save(update_fields=["deleted_at", "folder_deletion_batch", "deleted_by"])

        # 1. GET /recycle-bin/ lists legacy_sub
        self.client.force_login(manager)
        rb_resp = self.client.get(reverse("recycle_bin"))
        self.assertEqual(rb_resp.status_code, 200)
        listed_folder_ids = [f.pk for f in rb_resp.context["folders"]]
        self.assertIn(legacy_sub.pk, listed_folder_ids)

        # 2. Web POST folder_restore restores legacy_sub without restoring unrelated material
        res_resp = self.client.post(
            reverse("folder_restore", args=[legacy_sub.pk]),
            {"parent": str(parent_folder.pk), "name": "LegacySub"},
        )
        self.assertEqual(res_resp.status_code, 302)
        legacy_sub.refresh_from_db()
        unrelated_mat.refresh_from_db()
        self.assertIsNone(legacy_sub.deleted_at)
        self.assertEqual(legacy_sub.parent_id, parent_folder.pk)
        self.assertIsNotNone(unrelated_mat.deleted_at)

        # 3. API POST /api/v1/folders/<id>/restore/ restores legacy_sub, and rejects if parent is also deleted
        legacy_sub.deleted_at = timezone.now()
        legacy_sub.deletion_batch = None
        legacy_sub.save(update_fields=["deleted_at", "deletion_batch"])

        api_res = self.client.post(
            f"/api/v1/folders/{legacy_sub.pk}/restore/",
            data=json.dumps({}),
            content_type="application/json",
            **auth_headers,
        )
        self.assertEqual(api_res.status_code, 200, api_res.content)
        legacy_sub.refresh_from_db()
        self.assertIsNone(legacy_sub.deleted_at)

        parent_folder.deleted_at = timezone.now()
        parent_folder.deletion_batch = None
        parent_folder.save(update_fields=["deleted_at", "deletion_batch"])
        legacy_sub.deleted_at = timezone.now()
        legacy_sub.deletion_batch = None
        legacy_sub.save(update_fields=["deleted_at", "deletion_batch"])

        api_blocked = self.client.post(
            f"/api/v1/folders/{legacy_sub.pk}/restore/",
            data=json.dumps({}),
            content_type="application/json",
            **auth_headers,
        )
        self.assertEqual(api_blocked.status_code, 400, api_blocked.content)
        self.assertEqual(api_blocked.json()["error"]["details"]["reason"], "parent_folder_deleted")

        # 4. POST /recycle-bin/batch/ purge_folder purges legacy_sub
        parent_folder.deleted_at = None
        parent_folder.save(update_fields=["deleted_at"])
        self.client.force_login(staff)
        purge_resp = self.client.post(
            reverse("recycle_bin_batch"),
            {"operation": "purge_folder", "folder_id": str(legacy_sub.pk), "confirmed": "yes"},
        )
        self.assertEqual(purge_resp.status_code, 302)
        self.assertFalse(Folder.objects.filter(pk=legacy_sub.pk).exists())

    @override_settings(
        AGENT_API_RATE_LIMIT=2,
        AGENT_API_RATE_WINDOW_SECONDS=60,
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "p0-5-rl"}},
    )
    def test_p0_5_pat_rate_limit_no_double_count_and_403_405_throttling(self):
        # All requests in each group must fall in the same fixed rate-limit window.
        clock = self.enterContext(patch("library.api.auth.time"))
        clock.time.return_value = 1_700_000_000.0
        user = _create_user("p0_5_rl_user")
        group = ArchiveGroup.objects.create(name="P0-5 RL Group", is_active=True)
        group.members.add(user)
        mat, _ = _make_material(title="RL Mat", uploaded_by=user, groups=[group])
        _, raw_read = PersonalAccessToken.create_token(user=user, name="P0-5 Read", scopes=["read"])
        headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_read}"}

        # 2 valid requests succeed (no double-counting); 3rd returns 429
        cache.clear()
        self.assertEqual(self.client.get("/api/v1/me/", **headers).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/me/", **headers).status_code, 200)
        r3 = self.client.get("/api/v1/me/", **headers)
        self.assertEqual(r3.status_code, 429)
        self.assertEqual(r3.json()["error"]["code"], "RATE_LIMITED")

        # 403 SCOPE_INSUFFICIENT consumes 1 token each and 3rd returns 429
        cache.clear()
        for _ in range(2):
            r_403 = self.client.post(
                "/api/v1/filters/saved/",
                data=json.dumps({"name": "F", "query_string": "q=a"}),
                content_type="application/json",
                **headers,
            )
            self.assertEqual(r_403.status_code, 403)
            self.assertEqual(r_403.json()["error"]["code"], "SCOPE_INSUFFICIENT")
        r_403_limited = self.client.post(
            "/api/v1/filters/saved/",
            data=json.dumps({"name": "F", "query_string": "q=a"}),
            content_type="application/json",
            **headers,
        )
        self.assertEqual(r_403_limited.status_code, 429)
        self.assertEqual(r_403_limited.json()["error"]["code"], "RATE_LIMITED")

        # 405 METHOD_NOT_ALLOWED consumes 1 token each and 3rd returns 429
        cache.clear()
        for _ in range(2):
            r_405 = self.client.put(
                f"/api/v1/materials/{mat.pk}/", data="{}", content_type="application/json", **headers
            )
            self.assertEqual(r_405.status_code, 405)
            self.assertEqual(r_405.json()["error"]["code"], "METHOD_NOT_ALLOWED")
        r_405_limited = self.client.put(
            f"/api/v1/materials/{mat.pk}/", data="{}", content_type="application/json", **headers
        )
        self.assertEqual(r_405_limited.status_code, 429)
        self.assertEqual(r_405_limited.json()["error"]["code"], "RATE_LIMITED")

    def test_p0_5_text_offset_max_int32_minus_1_and_strip_nul(self):
        user = _create_user("p0_5_query_user")
        group = ArchiveGroup.objects.create(name="P0-5 Query Group", is_active=True)
        group.members.add(user)
        mat, _ = _make_material(title="AlphaBeta", uploaded_by=user, groups=[group], content=b"sample body")
        _, raw_read = PersonalAccessToken.create_token(user=user, name="P0-5 Query Read", scopes=["read"])
        headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_read}"}

        # offset=2147483647 must be rejected with 400 VALIDATION_ERROR
        r_off = self.client.get(f"/api/v1/materials/{mat.pk}/text/?offset=2147483647", **headers)
        self.assertEqual(r_off.status_code, 400)
        self.assertEqual(r_off.json()["error"]["code"], "VALIDATION_ERROR")

        # %00 in Web and API GET queries must be stripped cleanly without 500
        self.client.force_login(user)
        web_resp = self.client.get(f"{reverse('home')}?q=Alpha%00Beta")
        self.assertEqual(web_resp.status_code, 200)
        self.assertEqual(web_resp.context["query"], "AlphaBeta")
        self.assertIn(mat.pk, [m.pk for m in web_resp.context["page_obj"]])

        api_resp = self.client.get("/api/v1/materials/?q=Alpha%00Beta", **headers)
        self.assertEqual(api_resp.status_code, 200)
        self.assertEqual([item["id"] for item in api_resp.json()["items"]], [mat.pk])

        api_filters = self.client.get(
            "/api/v1/materials/?author=Alice%00Smith&journal=Nature%00Rev&doi=10.1000%00/1&tag=ml%00ai",
            **headers,
        )
        self.assertEqual(api_filters.status_code, 200)

    def test_p0_5_image_pixel_limit_25_million(self):
        user = _create_user("p0_5_img_user")
        group = ArchiveGroup.objects.create(name="P0-5 Img Group", is_active=True)
        group.members.add(user)

        buf = BytesIO()
        Image.new("L", (6000, 5000), 0).save(buf, format="PNG")
        big_png = buf.getvalue()

        with self.assertRaises(ValueError):
            validate_image_stream(BytesIO(big_png), ".png", full_decode=True)

        _, ver = _make_material(
            title="Huge PNG",
            uploaded_by=user,
            groups=[group],
            filename="huge.png",
            content=big_png,
            extension=".png",
            content_type="image/png",
        )
        with self.assertRaises(ValueError):
            render_image_thumbnail(ver.original_file, ".png", sha256=ver.sha256)

    def test_p0_5_docx_xml_limits_xxe_ratio_and_1m_char_truncation(self):
        user = _create_user("p0_5_docx_user")
        group = ArchiveGroup.objects.create(name="P0-5 DOCX Group", is_active=True)
        group.members.add(user)
        ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'

        # 1. word/document.xml > 20 MiB across multi-paragraph nodes (stored -> ratio 1.0, total < 50 MB)
        chunk_para = f"<w:p><w:r><w:t>{'A' * 99_000}</w:t></w:r></w:p>"
        xml_over_20m = (
            f'<?xml version="1.0" encoding="UTF-8"?><w:document {ns}><w:body>'
            + (chunk_para * 220)
            + "</w:body></w:document>"
        ).encode()
        docx_over_20m = _build_minimal_docx_bytes(xml_over_20m, compress_type=zipfile.ZIP_STORED)
        _, ver_over_20m = _make_material(
            title="Over 20MB XML",
            uploaded_by=user,
            groups=[group],
            filename="over20m.docx",
            content=docx_over_20m,
            extension=".docx",
            status=MaterialVersion.Status.PENDING,
        )
        with patch("library.tasks._create_docx_preview"), patch("library.tasks.index_version"):
            process_version(ver_over_20m.pk, force=True)
        ver_over_20m.refresh_from_db()
        self.assertEqual(ver_over_20m.status, MaterialVersion.Status.FAILED)

        # 2. Compression ratio > 100 (~2 MiB spaces across paragraphs -> < 50 MB old ratio threshold)
        space_para = f"<w:p><w:r><w:t>{' ' * 2000}</w:t></w:r></w:p>"
        xml_high_ratio = (
            f'<?xml version="1.0" encoding="UTF-8"?><w:document {ns}><w:body>'
            + (space_para * 1000)
            + "</w:body></w:document>"
        ).encode()
        docx_high_ratio = _build_minimal_docx_bytes(xml_high_ratio, compress_type=zipfile.ZIP_DEFLATED)
        _, ver_high_ratio = _make_material(
            title="High Ratio DOCX",
            uploaded_by=user,
            groups=[group],
            filename="ratio.docx",
            content=docx_high_ratio,
            extension=".docx",
            status=MaterialVersion.Status.PENDING,
        )
        with patch("library.tasks._create_docx_preview"), patch("library.tasks.index_version"):
            process_version(ver_high_ratio.pk, force=True)
        ver_high_ratio.refresh_from_db()
        self.assertEqual(ver_high_ratio.status, MaterialVersion.Status.FAILED)

        # 3. <!DOCTYPE / <!ENTITY in word/document.xml
        xml_xxe = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<!DOCTYPE foo [<!ENTITY xxe "boom">]>'
            f"<w:document {ns}><w:body>"
            f"<w:p><w:r><w:t>&xxe;</w:t></w:r></w:p>"
            f"</w:body></w:document>"
        ).encode()
        docx_xxe = _build_minimal_docx_bytes(xml_xxe, compress_type=zipfile.ZIP_DEFLATED)
        _, ver_xxe = _make_material(
            title="XXE DOCX",
            uploaded_by=user,
            groups=[group],
            filename="xxe.docx",
            content=docx_xxe,
            extension=".docx",
            status=MaterialVersion.Status.PENDING,
        )
        with patch("library.tasks._create_docx_preview"), patch("library.tasks.index_version"):
            process_version(ver_xxe.pk, force=True)
        ver_xxe.refresh_from_db()
        self.assertEqual(ver_xxe.status, MaterialVersion.Status.FAILED)

        # 4. Valid .docx > 1,000,000 chars truncates/stops at 1,000,000 chars
        para = "<w:p><w:r><w:t>" + ("X" * 1000) + "</w:t></w:r></w:p>"
        xml_1m = (
            f'<?xml version="1.0" encoding="UTF-8"?><w:document {ns}><w:body>'
            + (para * 1100)
            + "</w:body></w:document>"
        ).encode("utf-8")
        docx_1m = _build_minimal_docx_bytes(xml_1m, compress_type=zipfile.ZIP_STORED)
        _, ver_1m = _make_material(
            title="1M Chars DOCX",
            uploaded_by=user,
            groups=[group],
            filename="bigtext.docx",
            content=docx_1m,
            extension=".docx",
            status=MaterialVersion.Status.PENDING,
        )
        with patch("library.tasks._create_docx_preview"), patch("library.tasks.index_version"):
            process_version(ver_1m.pk, force=True)
        ver_1m.refresh_from_db()
        self.assertEqual(ver_1m.status, MaterialVersion.Status.READY)
        self.assertEqual(len(ver_1m.extracted_text), 1_000_000)

    def test_p0_6_process_version_clears_stale_extracted_text_without_lazy_select(self):
        user = _create_user("p0_6_user")
        group = ArchiveGroup.objects.create(name="P0-6 Group", is_active=True)
        group.members.add(user)

        cases = [
            ("img.png", _make_png_bytes(), ".png", "image/png", MaterialVersion.Status.READY),
            ("blob.bin", b"\x01\x02\x03\x04binary", ".bin", "application/octet-stream", MaterialVersion.Status.READY),
            ("bad.pdf", b"NOT_A_VALID_PDF", ".pdf", "application/pdf", MaterialVersion.Status.FAILED),
        ]
        for fname, content, ext, ctype, expected_status in cases:
            with self.subTest(fname=fname):
                _, ver = _make_material(
                    title=f"Stale {fname}",
                    uploaded_by=user,
                    groups=[group],
                    filename=fname,
                    content=content,
                    extension=ext,
                    content_type=ctype,
                    status=MaterialVersion.Status.READY,
                )
                MaterialVersion.objects.filter(pk=ver.pk).update(extracted_text="STALE_DIRTY_TEXT")

                with patch("library.tasks.index_version"):
                    with CaptureQueriesContext(connection) as ctx:
                        process_version(ver.pk, force=True)

                mv_selects = [
                    q["sql"]
                    for q in ctx.captured_queries
                    if q["sql"].lstrip().upper().startswith("SELECT") and "library_materialversion" in q["sql"]
                ]
                self.assertFalse(
                    any("extracted_text" in sql for sql in mv_selects),
                    f"Lazy SELECT on extracted_text detected for {fname}: {mv_selects}",
                )
                ver.refresh_from_db()
                self.assertEqual(ver.status, expected_status)
                self.assertEqual(ver.extracted_text, "")
