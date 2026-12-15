from datetime import timedelta
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
from unittest.mock import patch
import zipfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.utils import timezone

from library.api.openapi import build_openapi_schema
from library.models import (
    ArchiveGroup,
    AuditLog,
    ExternalShareLink,
    Folder,
    GroupMembership,
    Material,
    MaterialTextChunk,
    MaterialVersion,
    PersonalAccessToken,
    UserAccountState,
)
from library.services.search import chunk_search_tokens
from library.services.shares import create_external_share_link

User = get_user_model()


def _create_user(username: str, *, is_staff: bool = False, is_superuser: bool = False):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_tar_gz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in files.items():
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _make_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, content in files.items():
            zf.writestr(rel_path, content)
    return buf.getvalue()


class TrackFAPIBase(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.tmp_dir.name, MEILI_ENABLED=False)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.owner = _create_user("f2_owner")
        self.manager_a = _create_user("f2_mgr_a")
        self.viewer_a = _create_user("f2_viewer_a")
        self.outsider = _create_user("f2_outsider")
        self.auditor_staff = _create_user("f2_auditor", is_staff=True)
        self.auditor_staff.account_state.security_role = UserAccountState.SecurityRole.AUDITOR
        self.auditor_staff.account_state.save(update_fields=["security_role"])

        self.group_a = ArchiveGroup.objects.create(name="F2 Group A", is_public=False, allow_external_share=True)
        self.group_b = ArchiveGroup.objects.create(name="F2 Group B", is_public=False, allow_external_share=True)
        self.blocked_group = ArchiveGroup.objects.create(
            name="F2 No Share", is_public=False, allow_external_share=False
        )
        self.secret_group = ArchiveGroup.objects.create(
            name="F2 Secret",
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
            allow_external_share=True,
        )

        GroupMembership.objects.create(user=self.manager_a, group=self.group_a, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.manager_a, group=self.group_b, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.manager_a, group=self.blocked_group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.manager_a, group=self.secret_group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.owner, group=self.group_a, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.viewer_a, group=self.group_a, role=GroupMembership.Role.VIEWER)
        GroupMembership.objects.create(user=self.auditor_staff, group=self.group_a, role=GroupMembership.Role.MANAGER)

        self.folder_a = Folder.objects.create(name="RootA", group=self.group_a, created_by=self.manager_a)
        self.folder_b = Folder.objects.create(name="RootB", group=self.group_b, created_by=self.manager_a)

        _, self.mgr_write_raw = PersonalAccessToken.create_token(
            user=self.manager_a, name="mgr_rw", scopes=["read", "write"]
        )
        _, self.mgr_read_raw = PersonalAccessToken.create_token(user=self.manager_a, name="mgr_ro", scopes=["read"])
        self.mgr_scoped_a, self.mgr_scoped_a_raw = PersonalAccessToken.create_token(
            user=self.manager_a, name="mgr_scoped_a", scopes=["read", "write"]
        )
        self.mgr_scoped_a.allowed_groups.add(self.group_a)

        _, self.viewer_raw = PersonalAccessToken.create_token(
            user=self.viewer_a, name="viewer_rw", scopes=["read", "write"]
        )
        _, self.outsider_raw = PersonalAccessToken.create_token(
            user=self.outsider, name="outsider_rw", scopes=["read", "write"]
        )
        _, self.auditor_raw = PersonalAccessToken.create_token(
            user=self.auditor_staff, name="auditor_rw", scopes=["read", "write"]
        )

    @staticmethod
    def _auth(raw_token: str) -> dict:
        return {"HTTP_AUTHORIZATION": f"Bearer {raw_token}"}

    def _create_material(
        self,
        *,
        title: str,
        groups: list[ArchiveGroup],
        folder: Folder | None = None,
        uploaded_by=None,
        filename: str = "paper.pdf",
        content: bytes = b"%PDF-1.4\n%sample\n",
        extension: str = ".pdf",
        content_type: str = "application/pdf",
        with_file: bool = True,
    ) -> tuple[Material, MaterialVersion | None]:
        uploader = uploaded_by or self.owner
        mat = Material.objects.create(
            title=title,
            folder=folder,
            uploaded_by=uploader,
        )
        mat.groups.set(groups)
        ver = None
        if with_file:
            ver = MaterialVersion.objects.create(
                material=mat,
                version_number=1,
                original_file=SimpleUploadedFile(filename, content, content_type=content_type),
                original_name=filename,
                extension=extension,
                content_type=content_type,
                file_size=len(content),
                sha256="b" * 64,
                status=MaterialVersion.Status.READY,
                created_by=uploader,
            )
            mat.current_version = ver
            mat.save(update_fields=["current_version"])
        return mat, ver


class ExternalShareAPIParityTests(TrackFAPIBase):
    def setUp(self):
        super().setUp()
        self.mat_a, _ = self._create_material(title="Group A Doc", groups=[self.group_a], folder=self.folder_a)
        self.mat_b, _ = self._create_material(title="Group B Doc", groups=[self.group_b], folder=self.folder_b)
        self.mat_ab, _ = self._create_material(title="Shared AB Doc", groups=[self.group_a, self.group_b])
        self.mat_blocked, _ = self._create_material(title="Blocked Doc", groups=[self.blocked_group])
        self.mat_secret, _ = self._create_material(title="Secret Doc", groups=[self.secret_group])

    def test_share_acl_404_concealment_403_permissions_and_pat_group_scoping(self):
        # Outsider gets 404 concealment on all endpoints
        self.assertEqual(
            self.client.get(f"/api/v1/materials/{self.mat_a.pk}/shares/", **self._auth(self.outsider_raw)).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{self.mat_a.pk}/shares/",
                data="{}",
                content_type="application/json",
                **self._auth(self.outsider_raw),
            ).status_code,
            404,
        )

        # Viewer (read-only group member) gets 403 PERMISSION_DENIED on GET/POST
        r_view_get = self.client.get(f"/api/v1/materials/{self.mat_a.pk}/shares/", **self._auth(self.viewer_raw))
        self.assertEqual(r_view_get.status_code, 403)
        self.assertEqual(r_view_get.json()["error"]["code"], "PERMISSION_DENIED")

        r_view_post = self.client.post(
            f"/api/v1/materials/{self.mat_a.pk}/shares/",
            data="{}",
            content_type="application/json",
            **self._auth(self.viewer_raw),
        )
        self.assertEqual(r_view_post.status_code, 403)
        self.assertEqual(r_view_post.json()["error"]["code"], "PERMISSION_DENIED")

        # Auditor with is_staff=True is restricted by SoD -> 403 PERMISSION_DENIED
        r_aud = self.client.get(f"/api/v1/materials/{self.mat_a.pk}/shares/", **self._auth(self.auditor_raw))
        self.assertEqual(r_aud.status_code, 403)
        self.assertEqual(r_aud.json()["error"]["code"], "PERMISSION_DENIED")

        # Read-only PAT cannot POST, DELETE, or revoke
        link, _ = create_external_share_link(material=self.mat_a, created_by=self.manager_a)
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{self.mat_a.pk}/shares/",
                data="{}",
                content_type="application/json",
                **self._auth(self.mgr_read_raw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/materials/{self.mat_a.pk}/shares/{link.pk}/",
                **self._auth(self.mgr_read_raw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{self.mat_a.pk}/shares/{link.pk}/revoke/",
                **self._auth(self.mgr_read_raw),
            ).status_code,
            403,
        )

        # PAT allowed_groups isolation: group_b material -> 404; multi-group AB -> 403
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{self.mat_b.pk}/shares/", **self._auth(self.mgr_scoped_a_raw)
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{self.mat_ab.pk}/shares/", **self._auth(self.mgr_scoped_a_raw)
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/materials/{self.mat_ab.pk}/shares/",
                data="{}",
                content_type="application/json",
                **self._auth(self.mgr_scoped_a_raw),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{self.mat_a.pk}/shares/", **self._auth(self.mgr_scoped_a_raw)
            ).status_code,
            200,
        )

    def test_share_create_list_revoke_and_single_audit_with_secret_masking(self):
        AuditLog.objects.all().delete()

        # Create share with ttl_days, passcode, label, max_views, allow_download=False
        resp_create = self.client.post(
            f"/api/v1/materials/{self.mat_a.pk}/shares/",
            data=json.dumps(
                {
                    "ttl_days": 3,
                    "max_views": 5,
                    "passcode": "S3cr3t!",
                    "allow_download": False,
                    "label": "External Reviewer",
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_write_raw),
        )
        self.assertEqual(resp_create.status_code, 201)
        self.assertEqual(resp_create["Cache-Control"], "private, no-store")
        self.assertEqual(resp_create["X-Content-Type-Options"], "nosniff")
        body = resp_create.json()
        self.assertEqual(body["material_id"], self.mat_a.pk)
        self.assertTrue(body["raw_token"].startswith("ti_shr_"))
        self.assertTrue(body["share_path"].startswith("/s/ti_shr_"))
        self.assertEqual(body["max_views"], 5)
        self.assertFalse(body["allow_download"])
        self.assertTrue(body["has_passcode"])
        self.assertEqual(body["label"], "External Reviewer")

        link = ExternalShareLink.objects.get(pk=body["id"])
        delta_hours = (link.expires_at - timezone.now()).total_seconds() / 3600
        self.assertGreater(delta_hours, 71.0)
        self.assertLess(delta_hours, 73.0)

        # Single canonical agent_api AuditLog without raw_token or passcode
        create_logs = list(AuditLog.objects.filter(action="share_link.create", object_id=str(link.pk)))
        self.assertEqual(len(create_logs), 1)
        log_details = create_logs[0].details
        self.assertEqual(log_details["source"], "agent_api")
        self.assertTrue(log_details["token_prefix"])
        self.assertIn("remote_ip", log_details)
        serialized_details = json.dumps(log_details)
        self.assertNotIn(body["raw_token"], serialized_details)
        self.assertNotIn("S3cr3t!", serialized_details)

        # GET shares list hides token_hash and passcode_hash
        resp_list = self.client.get(
            f"/api/v1/materials/{self.mat_a.pk}/shares/",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(resp_list.status_code, 200)
        list_body = resp_list.json()
        self.assertEqual(list_body["material_id"], self.mat_a.pk)
        self.assertFalse(list_body["blocked"])
        self.assertEqual(len(list_body["links"]), 1)
        row = list_body["links"][0]
        self.assertEqual(row["id"], link.pk)
        self.assertTrue(row["has_passcode"])
        self.assertFalse(row["is_revoked"])
        self.assertNotIn("token_hash", row)
        self.assertNotIn("passcode_hash", row)
        self.assertNotIn("raw_token", row)
        self.assertIn("last_accessed_at", row)
        self.assertIn("revoked_at", row)

        # Revoke via DELETE
        resp_del = self.client.delete(
            f"/api/v1/materials/{self.mat_a.pk}/shares/{link.pk}/",
            **self._auth(self.mgr_write_raw),
        )
        self.assertEqual(resp_del.status_code, 200)
        del_body = resp_del.json()
        self.assertTrue(del_body["is_revoked"])
        self.assertIsNotNone(del_body["revoked_at"])
        revoke_logs = list(AuditLog.objects.filter(action="share_link.revoke", object_id=str(link.pk)))
        self.assertEqual(len(revoke_logs), 1)
        self.assertEqual(revoke_logs[0].details["source"], "agent_api")

        # Create second link with expires_at and revoke via POST .../revoke/
        future_iso = (timezone.now() + timedelta(hours=12)).isoformat()
        resp_create2 = self.client.post(
            f"/api/v1/materials/{self.mat_a.pk}/shares/",
            data=json.dumps({"expires_at": future_iso}),
            content_type="application/json",
            **self._auth(self.mgr_write_raw),
        )
        self.assertEqual(resp_create2.status_code, 201)
        link2_id = resp_create2.json()["id"]

        resp_rev = self.client.post(
            f"/api/v1/materials/{self.mat_a.pk}/shares/{link2_id}/revoke/",
            **self._auth(self.mgr_write_raw),
        )
        self.assertEqual(resp_rev.status_code, 200)
        self.assertTrue(resp_rev.json()["is_revoked"])
        self.assertEqual(
            AuditLog.objects.filter(action="share_link.revoke", object_id=str(link2_id)).count(),
            1,
        )

        # Cross-material share_id -> 404
        self.assertEqual(
            self.client.delete(
                f"/api/v1/materials/{self.mat_b.pk}/shares/{link2_id}/",
                **self._auth(self.mgr_write_raw),
            ).status_code,
            404,
        )

    def test_share_validation_bool_null_byte_passcode_and_blocked_groups(self):
        # Null byte rejected
        r_nul = self.client.post(
            f"/api/v1/materials/{self.mat_a.pk}/shares/",
            data='{"label": "bad\\u0000label"}',
            content_type="application/json",
            **self._auth(self.mgr_write_raw),
        )
        self.assertEqual(r_nul.status_code, 400)
        self.assertEqual(r_nul.json()["error"]["code"], "VALIDATION_ERROR")

        # Booleans rejected for int fields
        for field in ("ttl_hours", "ttl_days", "max_views"):
            r_bool = self.client.post(
                f"/api/v1/materials/{self.mat_a.pk}/shares/",
                data=json.dumps({field: True}),
                content_type="application/json",
                **self._auth(self.mgr_write_raw),
            )
            self.assertEqual(r_bool.status_code, 400, field)
            self.assertEqual(r_bool.json()["error"]["code"], "VALIDATION_ERROR")

        # Non-string / oversized passcode & label rejected
        for bad_payload in (
            {"passcode": 123456},
            {"passcode": "p" * 65},
            {"label": 999},
            {"label": "x" * 121},
            {"expires_at": "not-a-datetime"},
            {"expires_at": 12345},
            {"allow_download": 123},
        ):
            r_bad = self.client.post(
                f"/api/v1/materials/{self.mat_a.pk}/shares/",
                data=json.dumps(bad_payload),
                content_type="application/json",
                **self._auth(self.mgr_write_raw),
            )
            self.assertEqual(r_bad.status_code, 400, bad_payload)
            self.assertEqual(r_bad.json()["error"]["code"], "VALIDATION_ERROR")

        # Blocked group & secret group
        for blocked_mat in (self.mat_blocked, self.mat_secret):
            r_get = self.client.get(
                f"/api/v1/materials/{blocked_mat.pk}/shares/",
                **self._auth(self.mgr_read_raw),
            )
            self.assertEqual(r_get.status_code, 200)
            self.assertTrue(r_get.json()["blocked"])
            self.assertTrue(r_get.json()["blocked_reason"])

            r_post = self.client.post(
                f"/api/v1/materials/{blocked_mat.pk}/shares/",
                data="{}",
                content_type="application/json",
                **self._auth(self.mgr_write_raw),
            )
            self.assertEqual(r_post.status_code, 400)
            self.assertEqual(r_post.json()["error"]["code"], "VALIDATION_ERROR")


class PreviewPageMatchesAPIParityTests(TrackFAPIBase):
    def setUp(self):
        super().setUp()
        self.mat_pdf, self.ver1 = self._create_material(title="PDF Pages", groups=[self.group_a], folder=self.folder_a)
        self.ver2 = MaterialVersion.objects.create(
            material=self.mat_pdf,
            version_number=2,
            original_file=SimpleUploadedFile("paper_v2.pdf", b"%PDF-1.4\n", content_type="application/pdf"),
            original_name="paper_v2.pdf",
            extension=".pdf",
            content_type="application/pdf",
            file_size=10,
            sha256="c" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.owner,
        )
        self.mat_pdf.current_version = self.ver2
        self.mat_pdf.save(update_fields=["current_version"])

        v1_text = "Legacy v1 transformer baseline text"
        MaterialTextChunk.objects.create(
            version=self.ver1,
            seq=0,
            page_number=1,
            char_start=0,
            char_end=35,
            content=v1_text,
            search_tokens=chunk_search_tokens(v1_text),
        )
        v2_p2_text = "Quantum attention architecture on page two."
        MaterialTextChunk.objects.create(
            version=self.ver2,
            seq=0,
            page_number=2,
            char_start=0,
            char_end=45,
            content=v2_p2_text,
            search_tokens=chunk_search_tokens(v2_p2_text),
        )
        v2_p5_text = "Experimental attention ablation results on page 5."
        MaterialTextChunk.objects.create(
            version=self.ver2,
            seq=1,
            page_number=5,
            char_start=46,
            char_end=95,
            content=v2_p5_text,
            search_tokens=chunk_search_tokens(v2_p5_text),
        )

        self.mat_meta_only, _ = self._create_material(title="Metadata Only", groups=[self.group_a], with_file=False)
        self.mat_other_b, _ = self._create_material(title="Private B", groups=[self.group_b], folder=self.folder_b)

    def test_preview_page_matches_acl_validation_empty_and_hits(self):
        # ACL 404 concealment for outsider & scoped PAT
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{self.mat_pdf.pk}/preview/page-matches/?q=attention",
                **self._auth(self.outsider_raw),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{self.mat_other_b.pk}/preview/page-matches/?q=attention",
                **self._auth(self.mgr_scoped_a_raw),
            ).status_code,
            404,
        )

        # Invalid version_id -> 400
        r_bad_vid = self.client.get(
            f"/api/v1/materials/{self.mat_pdf.pk}/preview/page-matches/?version_id=abc&q=attention",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_bad_vid.status_code, 400)
        self.assertEqual(r_bad_vid.json()["error"]["code"], "VALIDATION_ERROR")

        # Version belonging to another material -> 404
        other_vid = self.mat_other_b.current_version_id
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{self.mat_pdf.pk}/preview/page-matches/?version_id={other_vid}&q=attention",
                **self._auth(self.mgr_read_raw),
            ).status_code,
            404,
        )

        # Metadata-only material returns 200 with version_id=None and empty matches
        r_meta = self.client.get(
            f"/api/v1/materials/{self.mat_meta_only.pk}/preview/page-matches/?q=attention",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_meta.status_code, 200)
        self.assertEqual(
            r_meta.json(),
            {
                "material_id": self.mat_meta_only.pk,
                "version_id": None,
                "query": "attention",
                "total_matched_pages": 0,
                "matches": [],
            },
        )

        # Empty query -> empty matches
        r_empty = self.client.get(
            f"/api/v1/materials/{self.mat_pdf.pk}/preview/page-matches/",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_empty.status_code, 200)
        self.assertEqual(r_empty.json()["total_matched_pages"], 0)
        self.assertEqual(r_empty.json()["matches"], [])

        # Current version hits
        r_hits = self.client.get(
            f"/api/v1/materials/{self.mat_pdf.pk}/preview/page-matches/?q=attention",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_hits.status_code, 200)
        hits_body = r_hits.json()
        self.assertEqual(hits_body["material_id"], self.mat_pdf.pk)
        self.assertEqual(hits_body["version_id"], self.ver2.pk)
        self.assertEqual(hits_body["total_matched_pages"], 2)
        self.assertEqual([m["page_number"] for m in hits_body["matches"]], [2, 5])

        # Specific version_id override
        r_v1 = self.client.get(
            f"/api/v1/materials/{self.mat_pdf.pk}/preview/page-matches/?version_id={self.ver1.pk}&q=transformer",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_v1.status_code, 200)
        self.assertEqual(r_v1.json()["version_id"], self.ver1.pk)
        self.assertEqual([m["page_number"] for m in r_v1.json()["matches"]], [1])


class ArchiveMemberAPIParityTests(TrackFAPIBase):
    def setUp(self):
        super().setUp()
        tgz_bytes = _make_tar_gz_bytes({"docs/readme.txt": b"tar-gz-hello", "data/num.txt": b"42"})
        self.tgz_mat, _ = self._create_material(
            title="TarGz Bundle",
            groups=[self.group_a],
            folder=self.folder_a,
            filename="bundle.tar.gz",
            content=tgz_bytes,
            extension=".gz",
            content_type="application/gzip",
        )
        zip_bytes = _make_zip_bytes({"sub/a.txt": b"zip-hello"})
        self.zip_mat, _ = self._create_material(
            title="Zip Bundle",
            groups=[self.group_a],
            folder=self.folder_a,
            filename="bundle.zip",
            content=zip_bytes,
            extension=".zip",
            content_type="application/zip",
        )

    def test_tar_gz_entries_listing_and_member_download(self):
        r_list = self.client.get(
            f"/api/v1/materials/{self.tgz_mat.pk}/zip-entries/",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_list.status_code, 200)
        body = r_list.json()
        self.assertEqual(body["archive_format"], "tar.gz")
        self.assertEqual(body["total_files"], 2)
        paths = {e["path"] for e in body["entries"]}
        self.assertEqual(paths, {"docs/readme.txt", "data/num.txt"})

        r_dl = self.client.get(
            f"/api/v1/materials/{self.tgz_mat.pk}/zip-entries/download/?path=docs/readme.txt",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.content, b"tar-gz-hello")
        self.assertEqual(r_dl["Cache-Control"], "private, no-store")
        self.assertEqual(r_dl["X-Content-Type-Options"], "nosniff")
        self.assertTrue(
            AuditLog.objects.filter(
                action="material.zip.member_download",
                object_id=str(self.tgz_mat.pk),
            ).exists()
        )

        # Traversal -> 400, missing member -> 404
        r_trav = self.client.get(
            f"/api/v1/materials/{self.tgz_mat.pk}/zip-entries/download/?path=../etc/passwd",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_trav.status_code, 400)
        self.assertEqual(r_trav.json()["error"]["code"], "VALIDATION_ERROR")

        r_miss = self.client.get(
            f"/api/v1/materials/{self.tgz_mat.pk}/zip-entries/download/?path=missing.txt",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_miss.status_code, 404)
        self.assertEqual(r_miss.json()["error"]["code"], "NOT_FOUND")

    def test_7z_entries_listing_and_member_download(self):
        cli_7z = shutil.which("7z")
        if not cli_7z:
            self.skipTest("7z binary not available in test environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            src_dir = tmp_path / "src"
            (src_dir / "nested").mkdir(parents=True)
            (src_dir / "nested" / "note.txt").write_bytes(b"sevenz-payload")
            archive_path = tmp_path / "sample.7z"
            subprocess.run(
                [cli_7z, "a", str(archive_path), "nested/note.txt"],
                cwd=src_dir,
                check=True,
                capture_output=True,
            )
            sevenz_bytes = archive_path.read_bytes()

        mat_7z, _ = self._create_material(
            title="7z Bundle",
            groups=[self.group_a],
            folder=self.folder_a,
            filename="sample.7z",
            content=sevenz_bytes,
            extension=".7z",
            content_type="application/x-7z-compressed",
        )

        r_list = self.client.get(
            f"/api/v1/materials/{mat_7z.pk}/zip-entries/",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_list.status_code, 200)
        body = r_list.json()
        self.assertEqual(body["archive_format"], "7z")
        self.assertEqual(body["entries"][0]["path"], "nested/note.txt")

        r_dl = self.client.get(
            f"/api/v1/materials/{mat_7z.pk}/zip-entries/download/?path=nested/note.txt",
            **self._auth(self.mgr_read_raw),
        )
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.content, b"sevenz-payload")
        self.assertEqual(r_dl["Cache-Control"], "private, no-store")
        self.assertEqual(r_dl["X-Content-Type-Options"], "nosniff")

    def test_zip_monkeypatch_seams_and_runtime_error_mapping(self):
        fake_listing = {
            "total_files": 1,
            "dir_count": 0,
            "total_uncompressed_size": 3,
            "total_compressed_size": 3,
            "truncated": False,
            "max_entries": 500,
            "top_extensions": [],
            "entries": [{"path": "patched.txt", "size": 3, "is_safe": True}],
        }
        with patch("library.api.views_read.list_zip_entries", return_value=fake_listing) as m_list:
            r_zip = self.client.get(
                f"/api/v1/materials/{self.zip_mat.pk}/zip-entries/",
                **self._auth(self.mgr_read_raw),
            )
        self.assertEqual(r_zip.status_code, 200)
        self.assertEqual(r_zip.json()["entries"][0]["path"], "patched.txt")
        m_list.assert_called_once()

        fake_resp = HttpResponse(b"patched-bytes", content_type="application/octet-stream")
        with patch("library.api.views_read.build_zip_member_response", return_value=fake_resp) as m_dl:
            r_zip_dl = self.client.get(
                f"/api/v1/materials/{self.zip_mat.pk}/zip-entries/download/?path=sub/a.txt",
                **self._auth(self.mgr_read_raw),
            )
        self.assertEqual(r_zip_dl.status_code, 200)
        self.assertEqual(r_zip_dl.content, b"patched-bytes")
        m_dl.assert_called_once()

        # RuntimeError from missing RAR CLI tool maps to 400 VALIDATION_ERROR
        mat_rar, _ = self._create_material(
            title="RAR Bundle",
            groups=[self.group_a],
            filename="sample.rar",
            content=b"Rar!\x1a\x07\x01\x00" + b"\x00" * 16,
            extension=".rar",
            content_type="application/vnd.rar",
        )
        with patch("library.api.views_read.inspect_archive", side_effect=RuntimeError("no rar tool")):
            r_rar = self.client.get(
                f"/api/v1/materials/{mat_rar.pk}/zip-entries/",
                **self._auth(self.mgr_read_raw),
            )
        self.assertEqual(r_rar.status_code, 400)
        self.assertEqual(r_rar.json()["error"]["code"], "VALIDATION_ERROR")


class TrackFOpenAPIParityTests(TrackFAPIBase):
    def test_openapi_includes_f2_endpoints_archive_docs_and_no_purge(self):
        schema = build_openapi_schema()
        paths = schema["paths"]

        for expected_path in (
            "/api/v1/materials/{material_id}/shares/",
            "/api/v1/materials/{material_id}/shares/{share_id}/",
            "/api/v1/materials/{material_id}/shares/{share_id}/revoke/",
            "/api/v1/materials/{material_id}/preview/page-matches/",
        ):
            self.assertIn(expected_path, paths)

        self.assertEqual(
            paths["/api/v1/materials/{material_id}/shares/"]["get"]["x-required-scope"],
            "read",
        )
        self.assertEqual(
            paths["/api/v1/materials/{material_id}/shares/"]["post"]["x-required-scope"],
            "write",
        )
        self.assertEqual(
            paths["/api/v1/materials/{material_id}/shares/{share_id}/"]["delete"]["x-required-scope"],
            "write",
        )
        self.assertEqual(
            paths["/api/v1/materials/{material_id}/shares/{share_id}/revoke/"]["post"]["x-required-scope"],
            "write",
        )

        pm_op = paths["/api/v1/materials/{material_id}/preview/page-matches/"]["get"]
        self.assertEqual(pm_op["x-required-scope"], "read")
        pm_qparams = {p["name"] for p in pm_op["parameters"] if p["in"] == "query"}
        self.assertEqual(pm_qparams, {"q", "version_id"})

        zip_entries_summary = paths["/api/v1/materials/{material_id}/zip-entries/"]["get"]["summary"]
        zip_dl_summary = paths["/api/v1/materials/{material_id}/zip-entries/download/"]["get"]["summary"]
        self.assertIn(".7z", zip_entries_summary)
        self.assertIn(".rar", zip_entries_summary)
        self.assertIn(".7z", zip_dl_summary)
        self.assertIn(".rar", zip_dl_summary)

        for p in paths:
            self.assertNotIn("purge", p.lower())

        cap = self.client.get("/api/v1/capabilities/", **self._auth(self.mgr_read_raw))
        self.assertEqual(cap.status_code, 200)
        self.assertIs(cap.json()["features"]["hard_purge_exposed"], False)
