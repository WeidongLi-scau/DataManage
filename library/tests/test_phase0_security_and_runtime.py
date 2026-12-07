from datetime import timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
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
    Material,
    MaterialVersion,
    PersonalAccessToken,
    StoredFile,
    UserAccountState,
)
from library.services.folders import can_create as can_create_folder
from library.services.preview import (
    IMAGE_PREVIEW_FORMATS,
    PreviewRateLimitError,
    render_image_thumbnail,
    validate_image_stream,
)
from library.services.storage_governance import estimate_orphan_storage, run_storage_gc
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
            self.assertEqual(resp_200["Content-Type"], "image/png")
            mock_cache.get.assert_not_called()
            mock_cache.set.assert_not_called()

        expected_thumb_path = Path(settings.MEDIA_ROOT) / "thumbnails" / ver.sha256[:2] / f"{ver.sha256}_480x300.png"
        self.assertTrue(expected_thumb_path.is_file())

        # Subsequent thumbnail render serves directly from disk cache even if original blob is removed
        Path(ver.original_file.path).unlink()
        cached_payload, cached_mime = render_image_thumbnail(ver.original_file, ".png", sha256=ver.sha256)
        self.assertEqual(cached_mime, "image/png")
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
        kept_thumb = Path(settings.MEDIA_ROOT) / "thumbnails" / ver.sha256[:2] / f"{ver.sha256}_480x300.png"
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

        # Verify supports_json_field_contains=True selects details__contains without breaking query builder
        with patch.object(connection.features, "supports_json_field_contains", True):
            with patch("library.views.auth.AuditLog.objects.filter") as mock_filter:
                mock_filter.return_value.count.return_value = 999
                self.assertTrue(_is_login_throttled("someone", ip))
                self.assertIn("details__contains", mock_filter.call_args.kwargs)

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
                self.assertEqual(file_busy, 15000)
                self.assertEqual(file_fk, 1)
                self.assertEqual(file_journal, "wal")
            finally:
                wrapper.close()
