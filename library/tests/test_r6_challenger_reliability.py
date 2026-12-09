"""Adversarial reliability, boundary, differential & ACL regression tests for R6 (Challenger Shard 2)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
from unittest.mock import patch
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter
import requests

from library.models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Journal,
    Material,
    MaterialCategory,
    MaterialRelation,
    MaterialTextChunk,
    MaterialVersion,
    Notification,
    PersonalAccessToken,
    PublicationMetadata,
    SearchSynonym,
    UserAccountState,
)
from library.services import exports as exports_service
from library.services import notifications as notif_service
from library.services import ocr as ocr_service
from library.services import preview as preview_service
from library.services import tasks as tasks_service
from library.services import uploads as uploads_service
from library.services.search.meili import (
    get_meili_circuit_state,
    reset_meili_circuit,
)
from library.services.storage_governance import run_storage_gc
from library.views._helpers import _version_token

User = get_user_model()


def _make_blank_pdf_bytes(pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_wav_bytes(payload_size: int = 320) -> bytes:
    payload = bytes(i % 251 for i in range(payload_size))
    riff_size = 36 + len(payload)
    header = (
        b"RIFF"
        + riff_size.to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")
        + (1).to_bytes(2, "little")
        + (1).to_bytes(2, "little")
        + (8000).to_bytes(4, "little")
        + (16000).to_bytes(4, "little")
        + (2).to_bytes(2, "little")
        + (16).to_bytes(2, "little")
        + b"data"
        + len(payload).to_bytes(4, "little")
    )
    return header + payload


def _make_targz_bytes(entries: dict[str, bytes]) -> bytes:
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class ChallengerChunkedUploadAndOptimisticLockTests(TestCase):
    def setUp(self):
        cache.clear()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name, MEILI_ENABLED=False)
        self._override.enable()

        self.manager = User.objects.create_user(username="chal_mgr", password="Password123!")
        UserAccountState.objects.create(user=self.manager, must_change_password=False)
        self.foreign = User.objects.create_user(username="chal_foreign", password="Password123!")
        UserAccountState.objects.create(user=self.foreign, must_change_password=False)

        self.group = ArchiveGroup.objects.create(name="Challenger Group", is_public=False, is_active=True)
        GroupMembership.objects.create(group=self.group, user=self.manager, role=GroupMembership.Role.MANAGER)
        self.group.members.add(self.manager)
        self.group.managers.add(self.manager)

        self.folder = Folder.objects.create(group=self.group, name="ChalDir", created_by=self.manager)
        self.category = MaterialCategory.objects.create(name="ChalCat", sort_order=1)

        _, self.mgr_pat = PersonalAccessToken.create_token(
            user=self.manager, name="chal-mgr-pat", scopes=["read", "write", "delete"]
        )
        _, self.foreign_pat = PersonalAccessToken.create_token(
            user=self.foreign, name="chal-foreign-pat", scopes=["read", "write", "delete"]
        )

    def tearDown(self):
        self._override.disable()
        self._tmpdir.cleanup()
        cache.clear()

    def _create_material(
        self,
        *,
        title: str = "Lock Target",
        filename: str = "sample.txt",
        content: bytes = b"initial content",
        lifecycle_status: str = Material.LifecycleStatus.DRAFT,
    ) -> tuple[Material, MaterialVersion]:
        mat = Material.objects.create(
            title=title,
            folder=self.folder,
            category=self.category,
            lifecycle_status=lifecycle_status,
            uploaded_by=self.manager,
        )
        mat.groups.add(self.group)
        ver = uploads_service.create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile(filename, content, content_type="application/octet-stream"),
            user=self.manager,
            version_number=1,
        )
        ver.status = MaterialVersion.Status.READY
        ver.save(update_fields=["status"])
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_chunked_upload_out_of_order_duplicate_overwrite_missing_bad_sha_cleanup_and_foreign_404(self):
        c0 = b"A" * 200
        c1_v1 = b"B" * 200
        c1_v2 = b"X" * 200
        c2 = b"C" * 100
        final_payload = c0 + c1_v2 + c2
        final_sha = hashlib.sha256(final_payload).hexdigest()

        api_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.mgr_pat}"}
        foreign_api_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.foreign_pat}"}

        # Init without expected_sha256 first (so we can test complete with wrong expected_sha256)
        r_init = self.client.post(
            reverse("agent_api:chunked_upload_init"),
            data=json.dumps(
                {
                    "filename": "stream_test.bin",
                    "total_size": len(final_payload),
                    "chunk_size": 200,
                    "group_id": self.group.pk,
                    "folder_id": self.folder.pk,
                }
            ),
            content_type="application/json",
            **api_headers,
        )
        self.assertEqual(r_init.status_code, 201, r_init.content)
        uid = r_init.json()["upload_id"]
        part_path = uploads_service.chunk_part_path(uid)
        self.assertTrue(part_path.is_file())

        # Out-of-order: chunk 2, then chunk 0, then chunk 1 (v1)
        r_p2 = self.client.put(
            reverse("agent_api:chunked_upload_part", args=[uid, 2]),
            data=c2,
            content_type="application/octet-stream",
            HTTP_X_CHUNK_SHA256=hashlib.sha256(c2).hexdigest(),
            **api_headers,
        )
        self.assertEqual(r_p2.status_code, 200)
        self.assertEqual(r_p2.json()["received_chunks"], [2])
        self.assertEqual(r_p2.json()["missing_chunks"], [0, 1])

        r_p0 = self.client.put(
            reverse("agent_api:chunked_upload_part", args=[uid, 0]),
            data=c0,
            content_type="application/octet-stream",
            HTTP_X_CHUNK_SHA256=hashlib.sha256(c0).hexdigest(),
            **api_headers,
        )
        self.assertEqual(r_p0.status_code, 200)
        self.assertEqual(r_p0.json()["received_chunks"], [0, 2])
        self.assertEqual(r_p0.json()["missing_chunks"], [1])

        # Missing chunk rejection on complete before chunk 1 arrives
        r_incomplete = self.client.post(
            reverse("agent_api:chunked_upload_complete", args=[uid]),
            data=json.dumps({}),
            content_type="application/json",
            **api_headers,
        )
        self.assertEqual(r_incomplete.status_code, 400)
        self.assertEqual(r_incomplete.json()["error"]["details"]["missing_chunks"], [1])

        # Foreign user gets 404 on status, chunk, complete, abort (both API and Web)
        self.assertEqual(
            self.client.get(reverse("agent_api:chunked_upload_status", args=[uid]), **foreign_api_headers).status_code,
            404,
        )
        self.assertEqual(
            self.client.put(
                reverse("agent_api:chunked_upload_part", args=[uid, 1]),
                data=c1_v1,
                content_type="application/octet-stream",
                **foreign_api_headers,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:chunked_upload_complete", args=[uid]),
                data=json.dumps({}),
                content_type="application/json",
                **foreign_api_headers,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse("agent_api:chunked_upload_abort", args=[uid]), **foreign_api_headers).status_code,
            404,
        )

        foreign_web = Client()
        foreign_web.force_login(self.foreign)
        self.assertEqual(foreign_web.get(reverse("chunked_upload_status", args=[uid])).status_code, 404)
        self.assertEqual(
            foreign_web.put(
                reverse("chunked_upload_part", args=[uid, 1]),
                data=c1_v1,
                content_type="application/octet-stream",
            ).status_code,
            404,
        )
        self.assertEqual(
            foreign_web.post(
                reverse("chunked_upload_complete", args=[uid]),
                data=json.dumps({}),
                content_type="application/json",
            ).status_code,
            404,
        )
        self.assertEqual(foreign_web.post(reverse("chunked_upload_abort", args=[uid])).status_code, 404)

        # Upload chunk 1 (v1), then reject corrupted chunk SHA-256 without overwriting v1,
        # then overwrite chunk 1 with corrected c1_v2
        r_p1_v1 = self.client.put(
            reverse("agent_api:chunked_upload_part", args=[uid, 1]),
            data=c1_v1,
            content_type="application/octet-stream",
            HTTP_X_CHUNK_SHA256=hashlib.sha256(c1_v1).hexdigest(),
            **api_headers,
        )
        self.assertEqual(r_p1_v1.status_code, 200)
        self.assertEqual(r_p1_v1.json()["received_chunks"], [0, 1, 2])

        r_p1_bad_hash = self.client.put(
            reverse("agent_api:chunked_upload_part", args=[uid, 1]),
            data=c1_v2,
            content_type="application/octet-stream",
            HTTP_X_CHUNK_SHA256="0" * 64,
            **api_headers,
        )
        self.assertEqual(r_p1_bad_hash.status_code, 400)

        r_p1_v2 = self.client.put(
            reverse("agent_api:chunked_upload_part", args=[uid, 1]),
            data=c1_v2,
            content_type="application/octet-stream",
            HTTP_X_CHUNK_SHA256=hashlib.sha256(c1_v2).hexdigest(),
            **api_headers,
        )
        self.assertEqual(r_p1_v2.status_code, 200)
        self.assertEqual(r_p1_v2.json()["received_chunks"], [0, 1, 2])
        self.assertEqual(r_p1_v2.json()["received_bytes"], len(final_payload))

        # Wrong expected_sha256 on complete -> rejected 400
        wrong_sha = "f" * 64
        r_wrong_sha = self.client.post(
            reverse("agent_api:chunked_upload_complete", args=[uid]),
            data=json.dumps({"expected_sha256": wrong_sha}),
            content_type="application/json",
            **api_headers,
        )
        self.assertEqual(r_wrong_sha.status_code, 400)
        self.assertEqual(r_wrong_sha.json()["error"]["details"]["actual_sha256"], final_sha)

        # Complete with right expected_sha256 -> succeeds & cleans up staging .part file on commit
        with self.captureOnCommitCallbacks(execute=True):
            r_ok = self.client.post(
                reverse("agent_api:chunked_upload_complete", args=[uid]),
                data=json.dumps({"expected_sha256": final_sha}),
                content_type="application/json",
                **api_headers,
            )
        self.assertEqual(r_ok.status_code, 200, r_ok.content)
        self.assertEqual(r_ok.json()["sha256"], final_sha)
        self.assertFalse(part_path.exists())

        # Second session: init with fixed expected_sha256, upload mismatched bytes, complete rejects 400,
        # abort cleans up .part file, and expired .part files in _chunk_uploads are purged by run_storage_gc
        r_init2 = self.client.post(
            reverse("agent_api:chunked_upload_init"),
            data=json.dumps(
                {
                    "filename": "mismatch_cleanup.bin",
                    "total_size": 100,
                    "chunk_size": 100,
                    "expected_sha256": "a" * 64,
                    "group_id": self.group.pk,
                    "folder_id": self.folder.pk,
                }
            ),
            content_type="application/json",
            **api_headers,
        )
        self.assertEqual(r_init2.status_code, 201)
        uid2 = r_init2.json()["upload_id"]
        part2 = uploads_service.chunk_part_path(uid2)
        self.client.put(
            reverse("agent_api:chunked_upload_part", args=[uid2, 0]),
            data=b"Z" * 100,
            content_type="application/octet-stream",
            **api_headers,
        )
        r_bad_done = self.client.post(
            reverse("agent_api:chunked_upload_complete", args=[uid2]),
            data=json.dumps({}),
            content_type="application/json",
            **api_headers,
        )
        self.assertEqual(r_bad_done.status_code, 400)
        # Abort removes staged .part on commit
        with self.captureOnCommitCallbacks(execute=True):
            r_abort2 = self.client.post(reverse("agent_api:chunked_upload_abort", args=[uid2]), **api_headers)
        self.assertEqual(r_abort2.status_code, 200)
        self.assertFalse(part2.exists())

        # Expired orphan .part in _chunk_uploads cleaned up by run_storage_gc
        orphan_part = uploads_service.chunk_part_path(uuid.uuid4())
        orphan_part.write_bytes(b"stale-part")
        old_ts = (timezone.now() - timezone.timedelta(hours=48)).timestamp()
        os.utime(orphan_part, (old_ts, old_ts))
        gc_stats = run_storage_gc(dry_run=False, grace_hours=24)
        self.assertGreaterEqual(gc_stats["orphan_pending_uploads_deleted"], 1)
        self.assertFalse(orphan_part.exists())

    def test_chunked_upload_replace_version_optimistic_lock_stale_iso_and_token(self):
        mat, _ = self._create_material(title="Chunk Replace Target", content=b"v1-bytes")
        api_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.mgr_pat}"}
        v2_bytes = b"v2-bytes-updated"
        v2_sha = hashlib.sha256(v2_bytes).hexdigest()

        for label, stale_val in (
            ("stale_iso", "1999-01-01T00:00:00Z"),
            ("stale_token", "1234567890"),
        ):
            r_init = self.client.post(
                reverse("agent_api:chunked_upload_init"),
                data=json.dumps(
                    {
                        "filename": f"replace_{label}.bin",
                        "total_size": len(v2_bytes),
                        "chunk_size": len(v2_bytes),
                        "expected_sha256": v2_sha,
                        "material_id": mat.pk,
                        "expected_updated_at": stale_val,
                    }
                ),
                content_type="application/json",
                **api_headers,
            )
            self.assertEqual(r_init.status_code, 201, r_init.content)
            uid = r_init.json()["upload_id"]
            self.client.put(
                reverse("agent_api:chunked_upload_part", args=[uid, 0]),
                data=v2_bytes,
                content_type="application/octet-stream",
                **api_headers,
            )
            r_complete = self.client.post(
                reverse("agent_api:chunked_upload_complete", args=[uid]),
                data=json.dumps({}),
                content_type="application/json",
                **api_headers,
            )
            self.assertEqual(r_complete.status_code, 409, f"{label}: {r_complete.content}")
            self.assertEqual(r_complete.json()["error"]["code"], "CONFLICT_OPTIMISTIC_LOCK")
            mat.refresh_from_db()
            self.assertEqual(mat.versions.count(), 1)
            self.client.post(reverse("agent_api:chunked_upload_abort", args=[uid]), **api_headers)

        # Valid current ISO-8601 succeeds
        mat.refresh_from_db()
        r_init_iso = self.client.post(
            reverse("agent_api:chunked_upload_init"),
            data=json.dumps(
                {
                    "filename": "replace_ok_iso.bin",
                    "total_size": len(v2_bytes),
                    "chunk_size": len(v2_bytes),
                    "expected_sha256": v2_sha,
                    "material_id": mat.pk,
                    "expected_updated_at": mat.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **api_headers,
        )
        self.assertEqual(r_init_iso.status_code, 201)
        uid_iso = r_init_iso.json()["upload_id"]
        self.client.put(
            reverse("agent_api:chunked_upload_part", args=[uid_iso, 0]),
            data=v2_bytes,
            content_type="application/octet-stream",
            **api_headers,
        )
        r_done_iso = self.client.post(
            reverse("agent_api:chunked_upload_complete", args=[uid_iso]),
            data=json.dumps({}),
            content_type="application/json",
            **api_headers,
        )
        self.assertEqual(r_done_iso.status_code, 200, r_done_iso.content)
        self.assertEqual(r_done_iso.json()["version_number"], 2)

        # Valid current version_token succeeds
        mat.refresh_from_db()
        v3_bytes = b"v3-bytes-token-ok"
        v3_sha = hashlib.sha256(v3_bytes).hexdigest()
        r_init_tok = self.client.post(
            reverse("agent_api:chunked_upload_init"),
            data=json.dumps(
                {
                    "filename": "replace_ok_tok.bin",
                    "total_size": len(v3_bytes),
                    "chunk_size": len(v3_bytes),
                    "expected_sha256": v3_sha,
                    "material_id": mat.pk,
                    "expected_updated_at": _version_token(mat.updated_at),
                }
            ),
            content_type="application/json",
            **api_headers,
        )
        self.assertEqual(r_init_tok.status_code, 201)
        uid_tok = r_init_tok.json()["upload_id"]
        self.client.put(
            reverse("agent_api:chunked_upload_part", args=[uid_tok, 0]),
            data=v3_bytes,
            content_type="application/octet-stream",
            **api_headers,
        )
        r_done_tok = self.client.post(
            reverse("agent_api:chunked_upload_complete", args=[uid_tok]),
            data=json.dumps({}),
            content_type="application/json",
            **api_headers,
        )
        self.assertEqual(r_done_tok.status_code, 200, r_done_tok.content)
        self.assertEqual(r_done_tok.json()["version_number"], 3)

    def test_optimistic_lock_409_across_adopt_convert_bulk_review_and_quick_edit(self):
        api_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.mgr_pat}"}
        self.client.force_login(self.manager)

        # 1. adopt-metadata (Web + API)
        mat_adopt, ver_adopt = self._create_material(title="raw_name", filename="raw_name.txt")
        ver_adopt.suggested_metadata = {"title": "Suggested Title", "description": "Suggested Desc"}
        ver_adopt.save(update_fields=["suggested_metadata"])
        for stale in ("1999-01-01T00:00:00Z", "111"):
            r_web_adopt = self.client.post(
                reverse("material_adopt_metadata", args=[mat_adopt.pk]),
                {"fields": ["title"], "expected_updated_at": stale},
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r_web_adopt.status_code, 409)
            r_api_adopt = self.client.post(
                reverse("agent_api:material_adopt_metadata", args=[mat_adopt.pk]),
                data=json.dumps({"fields": ["title"], "expected_updated_at": stale}),
                content_type="application/json",
                **api_headers,
            )
            self.assertEqual(r_api_adopt.status_code, 409)

        # 2. convert-to-zip (Web + API)
        mat_arch, _ = self._create_material(
            title="Tar Bundle",
            filename="bundle.tar.gz",
            content=_make_targz_bytes({"a.txt": b"hello"}),
        )
        for stale in ("1999-01-01T00:00:00Z", "111"):
            r_web_conv = self.client.post(
                reverse("material_convert_to_zip", args=[mat_arch.pk]),
                {"expected_updated_at": stale},
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r_web_conv.status_code, 409)
            r_api_conv = self.client.post(
                reverse("agent_api:material_convert_to_zip", args=[mat_arch.pk]),
                data=json.dumps({"expected_updated_at": stale}),
                content_type="application/json",
                **api_headers,
            )
            self.assertEqual(r_api_conv.status_code, 409)

        # 3. bulk-metadata (Web confirm + API)
        for stale in ("1999-01-01T00:00:00Z", "111"):
            r_web_bulk_meta = self.client.post(
                reverse("manage_bulk_metadata"),
                {
                    "action": "confirm",
                    "payload_json": json.dumps(
                        [{"material_id": mat_adopt.pk, "title": "New", "expected_updated_at": stale}]
                    ),
                },
            )
            self.assertEqual(r_web_bulk_meta.status_code, 409)
            r_api_bulk_meta = self.client.post(
                reverse("agent_api:materials_bulk_metadata"),
                data=json.dumps(
                    {
                        "dry_run": False,
                        "rows": [{"material_id": mat_adopt.pk, "title": "New", "expected_updated_at": stale}],
                    }
                ),
                content_type="application/json",
                **api_headers,
            )
            self.assertEqual(r_api_bulk_meta.status_code, 409)

        # 4. bulk/lifecycle (Web bulk_materials + API materials_bulk_lifecycle)
        for stale in ("1999-01-01T00:00:00Z", "111"):
            r_web_bulk_lc = self.client.post(
                reverse("bulk_materials"),
                {
                    "action": "lifecycle",
                    "target": Material.LifecycleStatus.APPROVED,
                    "confirmed": "yes",
                    "materials": [str(mat_adopt.pk)],
                    f"expected_updated_at_{mat_adopt.pk}": stale,
                },
            )
            self.assertEqual(r_web_bulk_lc.status_code, 409)
            r_api_bulk_lc = self.client.post(
                reverse("agent_api:materials_bulk_lifecycle"),
                data=json.dumps(
                    {
                        "lifecycle_status": Material.LifecycleStatus.APPROVED,
                        "items": [{"material_id": mat_adopt.pk, "expected_updated_at": stale}],
                    }
                ),
                content_type="application/json",
                **api_headers,
            )
            self.assertEqual(r_api_bulk_lc.status_code, 409)

        # 5. review (Web review_metadata + API material_review)
        for stale in ("1999-01-01T00:00:00Z", "111"):
            r_web_rev = self.client.post(
                reverse("material_detail", args=[mat_adopt.pk]),
                {"action": "review_metadata", "due_note": "stale", "expected_updated_at": stale},
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r_web_rev.status_code, 409)
            r_api_rev = self.client.post(
                reverse("agent_api:material_review", args=[mat_adopt.pk]),
                data=json.dumps({"due_note": "stale", "expected_updated_at": stale}),
                content_type="application/json",
                **api_headers,
            )
            self.assertEqual(r_api_rev.status_code, 409)

        # 6. quick_edit (Web material_detail action=quick_edit JSON & HTML)
        for stale in ("1999-01-01T00:00:00Z", "111"):
            r_qe_json = self.client.post(
                reverse("material_detail", args=[mat_adopt.pk]),
                {"action": "quick_edit", "title": "Should 409", "expected_updated_at": stale},
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r_qe_json.status_code, 409)
            r_qe_html = self.client.post(
                reverse("material_detail", args=[mat_adopt.pk]),
                {"action": "quick_edit", "title": "Should 409", "expected_updated_at": stale},
            )
            self.assertEqual(r_qe_html.status_code, 409)

        mat_adopt.refresh_from_db()
        self.assertEqual(mat_adopt.title, "raw_name")


class ChallengerOcrPreviewAndCitationDifferentialTests(TestCase):
    def setUp(self):
        cache.clear()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name, MEILI_ENABLED=False)
        self._override.enable()

        self.manager = User.objects.create_user(username="chal_c2_mgr", password="Password123!")
        UserAccountState.objects.create(user=self.manager, must_change_password=False)
        self.outsider = User.objects.create_user(username="chal_c2_out", password="Password123!")
        UserAccountState.objects.create(user=self.outsider, must_change_password=False)

        self.group_a = ArchiveGroup.objects.create(name="C2 Chal A", is_public=False, is_active=True)
        self.group_b = ArchiveGroup.objects.create(name="C2 Chal B", is_public=False, is_active=True)
        GroupMembership.objects.create(group=self.group_a, user=self.manager, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.group_b, user=self.outsider, role=GroupMembership.Role.MANAGER)
        self.group_a.members.add(self.manager)
        self.group_b.members.add(self.outsider)

        self.folder_a = Folder.objects.create(group=self.group_a, name="DirA", created_by=self.manager)
        _, self.mgr_pat = PersonalAccessToken.create_token(
            user=self.manager, name="chal-c2-mgr", scopes=["read", "write"]
        )
        _, self.out_pat = PersonalAccessToken.create_token(
            user=self.outsider, name="chal-c2-out", scopes=["read", "write"]
        )

    def tearDown(self):
        self._override.disable()
        self._tmpdir.cleanup()
        cache.clear()

    def _create_material(
        self,
        *,
        filename: str,
        content: bytes,
        title: str = "Probe Mat",
        status: str = MaterialVersion.Status.READY,
    ) -> tuple[Material, MaterialVersion]:
        mat = Material.objects.create(title=title, folder=self.folder_a, uploaded_by=self.manager)
        mat.groups.add(self.group_a)
        ver = uploads_service.create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile(filename, content, content_type="application/octet-stream"),
            user=self.manager,
            version_number=1,
        )
        ver.status = status
        ver.save(update_fields=["status"])
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_ocr_blank_page_one_alignment_chunks_passages_offsets_and_acl_404(self):
        # Blank page 1, long page 2 (>1600 chars so page 3 splits into its own chunk), page 3 marker
        page2_text = "PageTwoPadding " * 130  # > 1800 chars
        page3_text = "PageThreeUniqueToken_9941"
        ocr_pages = [(1, ""), (2, page2_text), (3, page3_text)]
        combined = ocr_service.combine_ocr_pages(ocr_pages)
        self.assertTrue(combined.startswith("\n\f\n"))

        mat, ver = self._create_material(
            filename="blank_p1.pdf",
            content=_make_blank_pdf_bytes(3),
            title="Blank Page 1 Scan",
            status=MaterialVersion.Status.PENDING,
        )
        fake_ocr = ocr_service.OCRResult(
            pages=ocr_pages,
            combined_text=combined,
            backend_used="rapidocr",
            ocr_applied=True,
            page_count=3,
            avg_chars_per_page=len(combined) / 3.0,
            status="ok",
        )
        with (
            override_settings(OCR_ENABLED=True),
            patch("library.services.tasks.run_ocr", return_value=fake_ocr),
            patch("library.services.tasks.index_version"),
        ):
            status = tasks_service.process_version(ver.pk)
        self.assertEqual(status, MaterialVersion.Status.READY)
        ver.refresh_from_db()

        chunks = list(MaterialTextChunk.objects.filter(version=ver).order_by("seq"))
        self.assertGreaterEqual(len(chunks), 2)
        # First chunk starts with "\n\f\n" -> belongs to page 2, NOT page 1!
        self.assertEqual(chunks[0].page_number, 2)
        p3_chunks = [c for c in chunks if "PageThreeUniqueToken_9941" in c.content]
        self.assertTrue(p3_chunks)
        self.assertEqual(p3_chunks[-1].page_number, 3)

        # /api/v1/search/passages/ exact page_number and char_start/char_end offsets
        r_pass = self.client.get(
            reverse("agent_api:search_passages") + "?q=PageThreeUniqueToken_9941",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_pat}",
        )
        self.assertEqual(r_pass.status_code, 200)
        items = r_pass.json()["items"]
        self.assertEqual(len(items), 1)
        hit = items[0]
        self.assertEqual(hit["material_id"], mat.pk)
        self.assertEqual(hit["page_number"], 3)
        self.assertEqual(
            ver.extracted_text[hit["char_start"] : hit["char_end"]],
            MaterialTextChunk.objects.get(version=ver, seq=hit["chunk_index"]).content,
        )
        self.assertIn("PageThreeUniqueToken_9941", ver.extracted_text[hit["char_start"] : hit["char_end"]])

        # ACL isolation: outsider gets 0 passages and 404 on material text endpoints
        r_out_pass = self.client.get(
            reverse("agent_api:search_passages") + f"?q=PageThreeUniqueToken_9941&material_id={mat.pk}",
            HTTP_AUTHORIZATION=f"Bearer {self.out_pat}",
        )
        self.assertEqual(r_out_pass.status_code, 200)
        self.assertEqual(r_out_pass.json()["items"], [])
        self.assertEqual(
            self.client.get(
                reverse("agent_api:material_text", args=[mat.pk]),
                HTTP_AUTHORIZATION=f"Bearer {self.out_pat}",
            ).status_code,
            404,
        )
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse("material_extracted_text", args=[mat.pk])).status_code, 404)

    def test_http_206_and_416_byte_exact_slicing_audio_and_video(self):
        self.client.force_login(self.manager)
        wav_bytes = _make_wav_bytes(320)
        mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + bytes(i % 199 for i in range(400))

        wav_mat, _ = self._create_material(filename="audio_probe.wav", content=wav_bytes, title="Audio Probe")
        mp4_mat, _ = self._create_material(filename="video_probe.mp4", content=mp4_bytes, title="Video Probe")

        for mat, payload in ((wav_mat, wav_bytes), (mp4_mat, mp4_bytes)):
            total = len(payload)
            url = reverse("preview_content", args=[mat.pk])

            # 1. Explicit range 0-63
            r1 = self.client.get(url, HTTP_RANGE="bytes=0-63")
            self.assertEqual(r1.status_code, 206)
            self.assertEqual(r1["Content-Range"], f"bytes 0-63/{total}")
            self.assertEqual(r1["Content-Length"], "64")
            self.assertEqual(b"".join(r1.streaming_content), payload[0:64])

            # 2. Middle range 17-99
            r2 = self.client.get(url, HTTP_RANGE="bytes=17-99")
            self.assertEqual(r2.status_code, 206)
            self.assertEqual(r2["Content-Range"], f"bytes 17-99/{total}")
            self.assertEqual(b"".join(r2.streaming_content), payload[17:100])

            # 3. Open-ended range
            r3 = self.client.get(url, HTTP_RANGE=f"bytes={total - 50}-")
            self.assertEqual(r3.status_code, 206)
            self.assertEqual(r3["Content-Range"], f"bytes {total - 50}-{total - 1}/{total}")
            self.assertEqual(b"".join(r3.streaming_content), payload[total - 50 :])

            # 4. Suffix range
            r4 = self.client.get(url, HTTP_RANGE="bytes=-40")
            self.assertEqual(r4.status_code, 206)
            self.assertEqual(r4["Content-Range"], f"bytes {total - 40}-{total - 1}/{total}")
            self.assertEqual(b"".join(r4.streaming_content), payload[-40:])

            # 5. Unsatisfiable ranges -> 416
            for bad_range in (f"bytes={total}-", "bytes=999999-", "bytes=50-10", "bytes=-0"):
                r416 = self.client.get(url, HTTP_RANGE=bad_range)
                self.assertEqual(r416.status_code, 416, bad_range)
                self.assertEqual(r416["Content-Range"], f"bytes */{total}")

    def test_unclosed_mermaid_fence_eof_and_xss_sanitization_markdown_and_ipynb(self):
        self.client.force_login(self.manager)

        # Unclosed ```mermaid fence at EOF + XSS vectors in Markdown (including </script> inside diagram)
        md_content = (
            b"# Security & EOF Mermaid\n\n"
            b'<script>alert("xss1")</script>\n'
            b'<img src="x" onerror="alert(2)">\n'
            b"[evil](javascript:alert(3))\n\n"
            b"```mermaid\n"
            b"graph TD;\n"
            b'  A["</script><script>alert(99)</script>"]-->B;'
        )
        md_mat, _ = self._create_material(filename="eof_mermaid.md", content=md_content, title="EOF Mermaid")
        blocks = preview_service.extract_markdown_mermaid_blocks(md_content.decode("utf-8"))
        self.assertEqual(blocks, ['graph TD;\n  A["</script><script>alert(99)</script>"]-->B;'])

        md_resp = self.client.get(reverse("material_detail", args=[md_mat.pk]))
        self.assertEqual(md_resp.status_code, 200)
        md_html = md_resp.content.decode("utf-8")
        self.assertIn('sandbox="allow-scripts"', md_html)
        self.assertNotIn("@@TI_MERMAID_", md_html)
        self.assertIsNone(re.search(r"<script\b[^>]*>alert\(", md_html, re.IGNORECASE))
        self.assertIsNone(re.search(r"\bonerror\s*=", md_html, re.IGNORECASE))
        self.assertNotIn("javascript:alert", md_html)

        frame_resp = self.client.get(reverse("material_preview_diagram_frame", args=[md_mat.pk]) + "?idx=0")
        self.assertEqual(frame_resp.status_code, 200)
        self.assertIn("default-src 'none'", frame_resp["Content-Security-Policy"])
        frame_html = frame_resp.content.decode("utf-8")
        self.assertNotIn("</script><script>alert(99)</script>", frame_html)

        # .ipynb XSS in markdown cell, code cell, stream output, error output, and text/html output
        nb_payload = json.dumps(
            {
                "metadata": {"kernelspec": {"language": "python"}},
                "cells": [
                    {
                        "cell_type": "markdown",
                        "source": [
                            '<script>alert("nb_md")</script><svg onload="alert(9)">ok</svg>\n'
                            "```mermaid\nflowchart LR;\n  X-->Y;"
                        ],
                    },
                    {
                        "cell_type": "code",
                        "execution_count": 1,
                        "source": ["x = '<script>alert(10)</script>'"],
                        "outputs": [
                            {
                                "output_type": "display_data",
                                "data": {
                                    "text/html": [
                                        '<div onclick="alert(11)"><script>alert(12)</script>'
                                        '<img src="https://evil.invalid/a.png" onerror="alert(13)">SafeCell</div>'
                                    ]
                                },
                            },
                            {"output_type": "stream", "text": ["<img src=x onerror=alert(14)>"]},
                            {
                                "output_type": "error",
                                "ename": "Err",
                                "evalue": "<script>alert(15)</script>",
                                "traceback": [],
                            },
                        ],
                    },
                ],
            }
        ).encode("utf-8")
        nb_mat, _ = self._create_material(filename="xss_probe.ipynb", content=nb_payload, title="XSS Probe NB")
        nb_resp = self.client.get(reverse("material_detail", args=[nb_mat.pk]))
        self.assertEqual(nb_resp.status_code, 200)
        nb_html = nb_resp.content.decode("utf-8")
        self.assertIn("SafeCell", nb_html)
        self.assertIn('sandbox="allow-scripts"', nb_html)
        self.assertIsNone(re.search(r"<script\b[^>]*>alert\(", nb_html, re.IGNORECASE))
        self.assertIsNone(re.search(r"<img\b[^>]*\bon(?:error|load|click)\s*=", nb_html, re.IGNORECASE))
        self.assertIsNone(re.search(r"<svg\b[^>]*\bonload\s*=", nb_html, re.IGNORECASE))
        self.assertIsNone(re.search(r"<div\b[^>]*\bonclick\s*=", nb_html, re.IGNORECASE))
        # Stream/error/code outputs must be HTML-escaped rather than raw executable markup
        self.assertIn("&lt;img src=x onerror=alert(14)&gt;", nb_html)
        self.assertIn("&lt;script&gt;alert(15)&lt;/script&gt;", nb_html)

    def test_citation_differential_all_formats_and_edge_cases(self):
        journal = Journal.objects.create(
            name="Journal of Robotics Research",
            abbreviation="J. Robot. Res.",
            issn="2095-9999",
        )

        # 1. @inproceedings with >3 English authors, hyphenated & particle names
        conf_mat = Material.objects.create(
            title="Dexterous Visuotactile Control",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.manager,
            description="Conference abstract.",
            tags="tactile, robotics",
        )
        PublicationMetadata.objects.create(
            material=conf_mat,
            entry_type="inproceedings",
            citation_key="picard2025dexterous",
            authors="Jean-Luc Picard and Guido van Rossum and Erik D. Goodman and Ada Lovelace",
            booktitle="Proceedings of ICRA 2025",
            publisher="IEEE",
            publication_year=2025,
            pages="12--24",
            doi="10.1109/ICRA.2025.999",
        )
        bib_conf = exports_service.bibliography(conf_mat)
        self.assertTrue(bib_conf.startswith("@inproceedings{picard2025dexterous,"))
        self.assertIn("booktitle = {Proceedings of ICRA 2025}", bib_conf)
        self.assertIn("publisher = {IEEE}", bib_conf)

        gbt_conf = exports_service.format_citation_gbt7714(conf_mat)
        self.assertIn("[C].", gbt_conf)
        self.assertIn(", et al.", gbt_conf)
        self.assertNotIn(", 等", gbt_conf)

        apa_conf = exports_service.format_citation_apa(conf_mat)
        self.assertIn("Picard, J.-L.", apa_conf)
        self.assertIn("van Rossum, G.", apa_conf)
        self.assertIn("Goodman, E. D.", apa_conf)
        self.assertIn("& Lovelace, A.", apa_conf)

        ris_conf = exports_service.format_citation_ris(conf_mat)
        self.assertIn("TY  - CONF", ris_conf)
        self.assertIn("T2  - Proceedings of ICRA 2025", ris_conf)
        self.assertIn("SP  - 12", ris_conf)
        self.assertIn("EP  - 24", ris_conf)
        self.assertTrue(ris_conf.endswith("ER  - \n"))

        csl_conf = exports_service.format_citation_csljson(conf_mat)
        self.assertEqual(csl_conf["type"], "paper-conference")
        self.assertEqual(csl_conf["container-title"], "Proceedings of ICRA 2025")

        ieee_conf = exports_service.format_citation_ieee(conf_mat, index=2)
        self.assertTrue(ieee_conf.startswith("[2] "))
        self.assertIn("in Proceedings of ICRA 2025", ieee_conf)

        # 2. @phdthesis with school & >3 CJK authors
        thesis_mat = Material.objects.create(
            title="灵巧手多模态触觉控制研究",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.manager,
        )
        PublicationMetadata.objects.create(
            material=thesis_mat,
            entry_type="phdthesis",
            citation_key="wang2025hand",
            authors="王强, 李敏, 张伟, 赵敏",
            publisher="清华大学",
            publication_year=2025,
        )
        bib_thesis = exports_service.bibliography(thesis_mat)
        self.assertTrue(bib_thesis.startswith("@phdthesis{wang2025hand,"))
        self.assertIn("school = {清华大学}", bib_thesis)
        gbt_thesis = exports_service.format_citation_gbt7714(thesis_mat)
        self.assertIn("[D].", gbt_thesis)
        self.assertIn(", 等.", gbt_thesis)
        apa_thesis = exports_service.format_citation_apa(thesis_mat)
        self.assertIn("王强, 李敏, 张伟, & 赵敏", apa_thesis)
        self.assertNotIn("王强,", apa_thesis.split(", ")[0])
        self.assertIn("TY  - THES", exports_service.format_citation_ris(thesis_mat))
        self.assertEqual(exports_service.format_citation_csljson(thesis_mat)["type"], "thesis")
        self.assertTrue(exports_service.format_citation_ieee(thesis_mat).strip())

        # 3. @article with ISSN, volume, issue
        art_mat = Material.objects.create(
            title="Soft Grippers in Practice",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.manager,
        )
        PublicationMetadata.objects.create(
            material=art_mat,
            entry_type="article",
            citation_key="smith2024soft",
            authors="Smith, Jane",
            journal=journal,
            journal_name=journal.name,
            publication_year=2024,
            publication_month=5,
            volume="10",
            issue="4",
            pages="100-112",
            doi="10.1000/jrr.2024.10",
        )
        self.assertIn("[J].", exports_service.format_citation_gbt7714(art_mat))
        self.assertIn("Smith, J. (2024).", exports_service.format_citation_apa(art_mat))
        self.assertIn("TY  - JOUR", exports_service.format_citation_ris(art_mat))
        self.assertEqual(exports_service.format_citation_csljson(art_mat)["type"], "article-journal")
        self.assertIn("May 2024", exports_service.format_citation_ieee(art_mat, index=1))


class ChallengerGraphNotificationsCircuitBreakerTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_meili_circuit()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name, MEILI_ENABLED=False)
        self._override.enable()

        self.user_a = User.objects.create_user(username="chal_c3_a", password="Password123!")
        UserAccountState.objects.create(user=self.user_a, must_change_password=False)
        self.user_b = User.objects.create_user(username="chal_c3_b", password="Password123!")
        UserAccountState.objects.create(user=self.user_b, must_change_password=False)

        self.group_a = ArchiveGroup.objects.create(name="C3 Chal A", is_public=False, is_active=True)
        self.group_b = ArchiveGroup.objects.create(name="C3 Chal B", is_public=False, is_active=True)
        GroupMembership.objects.create(group=self.group_a, user=self.user_a, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.group_b, user=self.user_b, role=GroupMembership.Role.MANAGER)
        self.group_a.members.add(self.user_a)
        self.group_b.members.add(self.user_b)

        self.folder_a = Folder.objects.create(group=self.group_a, name="GraphDirA", created_by=self.user_a)
        self.folder_b = Folder.objects.create(group=self.group_b, name="GraphDirB", created_by=self.user_b)

        _, self.pat_a = PersonalAccessToken.create_token(user=self.user_a, name="chal-a-pat", scopes=["read", "write"])

    def tearDown(self):
        reset_meili_circuit()
        self._override.disable()
        self._tmpdir.cleanup()
        cache.clear()

    def _make_mat(self, *, user, group, folder, title: str, content: bytes = b"body", filename: str = "doc.txt"):
        mat = Material.objects.create(title=title, folder=folder, uploaded_by=user)
        mat.groups.add(group)
        ver = uploads_service.create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile(filename, content, content_type="text/plain"),
            user=user,
            version_number=1,
        )
        ver.extracted_text = content.decode("utf-8", errors="replace")
        ver.status = MaterialVersion.Status.READY
        ver.save(update_fields=["extracted_text", "status"])
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_relation_graph_1hop_and_2hop_hides_private_neighbors_and_bridged_nodes_without_leaking_counts(self):
        m_root, _ = self._make_mat(user=self.user_a, group=self.group_a, folder=self.folder_a, title="Graph Root")
        m_pub1, _ = self._make_mat(user=self.user_a, group=self.group_a, folder=self.folder_a, title="Public Hop1")
        m_priv1, _ = self._make_mat(
            user=self.user_b, group=self.group_b, folder=self.folder_b, title="Secret Hop1 Node"
        )
        m_pub2, _ = self._make_mat(user=self.user_a, group=self.group_a, folder=self.folder_a, title="Public Hop2")
        m_priv2, _ = self._make_mat(
            user=self.user_b, group=self.group_b, folder=self.folder_b, title="Secret Hop2 Node"
        )
        m_pub_via_priv, _ = self._make_mat(
            user=self.user_a, group=self.group_a, folder=self.folder_a, title="Public Behind Private Hop1"
        )

        # Edges: root->pub1, root->priv1, pub1->pub2, pub1->priv2, priv1->pub_via_priv
        MaterialRelation.objects.create(
            from_material=m_root,
            to_material=m_pub1,
            relation_type=MaterialRelation.RelationType.CITES,
            created_by=self.user_a,
        )
        MaterialRelation.objects.create(
            from_material=m_root,
            to_material=m_priv1,
            relation_type=MaterialRelation.RelationType.EXTENDS,
            created_by=self.user_b,
        )
        MaterialRelation.objects.create(
            from_material=m_pub1,
            to_material=m_pub2,
            relation_type=MaterialRelation.RelationType.REBUTTAL,
            created_by=self.user_a,
        )
        MaterialRelation.objects.create(
            from_material=m_pub1,
            to_material=m_priv2,
            relation_type=MaterialRelation.RelationType.SUPERSEDES,
            created_by=self.user_b,
        )
        MaterialRelation.objects.create(
            from_material=m_priv1,
            to_material=m_pub_via_priv,
            relation_type=MaterialRelation.RelationType.RELATED,
            created_by=self.user_b,
        )

        # 1-hop API check
        g1 = self.client.get(
            reverse("agent_api:material_graph", args=[m_root.pk]) + "?hops=1",
            HTTP_AUTHORIZATION=f"Bearer {self.pat_a}",
        )
        self.assertEqual(g1.status_code, 200)
        g1_data = g1.json()
        self.assertEqual({n["id"] for n in g1_data["nodes"]}, {m_root.pk, m_pub1.pk})
        self.assertEqual(g1_data["node_count"], 2)
        self.assertEqual(g1_data["edge_count"], 1)

        # 2-hop API check: must include {root, pub1, pub2} and exclude priv1, priv2, AND pub_via_priv
        g2 = self.client.get(
            reverse("agent_api:material_graph", args=[m_root.pk]) + "?hops=2",
            HTTP_AUTHORIZATION=f"Bearer {self.pat_a}",
        )
        self.assertEqual(g2.status_code, 200)
        g2_data = g2.json()
        self.assertEqual({n["id"] for n in g2_data["nodes"]}, {m_root.pk, m_pub1.pk, m_pub2.pk})
        self.assertEqual(g2_data["node_count"], 3)
        self.assertEqual(g2_data["edge_count"], 2)
        for edge in g2_data["edges"]:
            self.assertNotIn(m_priv1.pk, (edge["from_id"], edge["to_id"]))
            self.assertNotIn(m_priv2.pk, (edge["from_id"], edge["to_id"]))
            self.assertNotIn(m_pub_via_priv.pk, (edge["from_id"], edge["to_id"]))

        # Web SVG detail check (isolate the relation-graph-container block, excluding candidate <select> options)
        self.client.force_login(self.user_a)
        detail_1 = self.client.get(reverse("material_detail", args=[m_root.pk]) + "?graph_hops=1")
        self.assertContains(detail_1, "relation-graph-svg")
        graph_1_html = (
            detail_1.content.decode("utf-8").split("data-relation-graph", 1)[1].split('class="relation-add-box"', 1)[0]
        )
        self.assertIn("Public Hop1", graph_1_html)
        self.assertIn("节点 2 · 关系 1", graph_1_html)
        self.assertNotIn("Secret Hop1 Node", graph_1_html)
        self.assertNotIn("Public Hop2", graph_1_html)

        detail_2 = self.client.get(reverse("material_detail", args=[m_root.pk]) + "?graph_hops=2")
        graph_2_html = (
            detail_2.content.decode("utf-8").split("data-relation-graph", 1)[1].split('class="relation-add-box"', 1)[0]
        )
        self.assertIn("Public Hop2", graph_2_html)
        self.assertIn("节点 3 · 关系 2", graph_2_html)
        self.assertNotIn("Secret Hop1 Node", graph_2_html)
        self.assertNotIn("Secret Hop2 Node", graph_2_html)
        self.assertNotIn("Public Behind Private Hop1", graph_2_html)

    def test_process_version_failure_triggers_notification_and_post_revocation_concealment(self):
        # Upload corrupt bytes claiming to be .pdf -> process_version fails & emits PROCESSING_FAILED notification
        mat = Material.objects.create(title="Corrupt PDF", folder=self.folder_a, uploaded_by=self.user_a)
        mat.groups.add(self.group_a)
        bad_ver = uploads_service.create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile("broken.pdf", b"NOT-A-VALID-PDF", content_type="application/pdf"),
            user=self.user_a,
            version_number=1,
        )
        mat.current_version = bad_ver
        mat.save(update_fields=["current_version"])

        with patch("library.services.tasks.index_version"):
            status = tasks_service.process_version(bad_ver.pk)
        self.assertEqual(status, MaterialVersion.Status.FAILED)

        notif = Notification.objects.filter(
            recipient=self.user_a,
            material=mat,
            kind=Notification.Kind.PROCESSING_FAILED,
        ).first()
        self.assertIsNotNone(notif)
        self.assertGreaterEqual(notif_service.unread_notification_count(self.user_a), 1)

        # Revoke group membership -> notification is concealed everywhere (count=0, list empty, mark-read 404)
        GroupMembership.objects.filter(user=self.user_a, group=self.group_a).delete()
        self.group_a.members.remove(self.user_a)
        self.group_a.managers.remove(self.user_a)

        self.assertEqual(notif_service.unread_notification_count(self.user_a), 0)
        api_list = self.client.get(
            reverse("agent_api:notifications_list"),
            HTTP_AUTHORIZATION=f"Bearer {self.pat_a}",
        )
        self.assertEqual(api_list.status_code, 200)
        self.assertEqual(api_list.json()["items"], [])

        api_mark = self.client.post(
            reverse("agent_api:notification_mark_read", args=[notif.pk]),
            HTTP_AUTHORIZATION=f"Bearer {self.pat_a}",
        )
        self.assertEqual(api_mark.status_code, 404)

        self.client.force_login(self.user_a)
        web_list = self.client.get(reverse("notifications"))
        self.assertEqual(web_list.status_code, 200)
        self.assertNotContains(web_list, "Corrupt PDF")
        self.assertEqual(self.client.post(reverse("notification_mark_read", args=[notif.pk])).status_code, 404)

    def test_meilisearch_circuit_breaker_opens_and_serves_sql_bilingual_synonym_fallback(self):
        SearchSynonym.objects.create(
            term="量子计算",
            synonyms=["quantum computing", "qc"],
            is_active=True,
            updated_by=self.user_a,
        )
        mat_pub, _ = self._make_mat(
            user=self.user_a,
            group=self.group_a,
            folder=self.folder_a,
            title="Quantum Computing Architectures",
            content=b"Overview of quantum computing gates.",
        )
        mat_priv, _ = self._make_mat(
            user=self.user_b,
            group=self.group_b,
            folder=self.folder_b,
            title="Secret Quantum Computing Report",
            content=b"Confidential quantum computing details.",
        )

        self.client.force_login(self.user_a)
        err_resp = requests.Response()
        err_resp.status_code = 503
        err_resp._content = b"service unavailable"
        err_resp.url = "http://127.0.0.1:7700/indexes/materials/search"
        reset_meili_circuit()

        with (
            override_settings(
                MEILI_ENABLED=True,
                MEILI_URL="http://127.0.0.1:7700",
                MEILI_CB_FAILURE_THRESHOLD=2,
                MEILI_CB_OPEN_SECONDS=60,
            ),
            patch("library.services.search.meili._MEILI_SESSION.post", return_value=err_resp) as m_post,
        ):
            # 1st search request triggers search_materials_page (fail #1) + search_materials fallback (fail #2 -> opens CB)
            r1 = self.client.get(reverse("home"), {"q": "量子计算"})
            self.assertEqual(r1.status_code, 200)
            self.assertContains(r1, "Quantum Computing Architectures")
            self.assertNotContains(r1, "Secret Quantum Computing Report")
            self.assertTrue(get_meili_circuit_state()["is_open"])

            m_post.reset_mock()
            # Subsequent Web + API searches must short-circuit without calling Meilisearch HTTP and still return SQL+synonym hits
            r2 = self.client.get(reverse("home"), {"q": "量子计算"})
            self.assertEqual(r2.status_code, 200)
            self.assertContains(r2, "Quantum Computing Architectures")
            self.assertNotContains(r2, "Secret Quantum Computing Report")

            r_api = self.client.get(
                reverse("agent_api:materials_list") + "?q=量子计算",
                HTTP_AUTHORIZATION=f"Bearer {self.pat_a}",
            )
            self.assertEqual(r_api.status_code, 200)
            api_ids = [item["id"] for item in r_api.json()["items"]]
            self.assertIn(mat_pub.pk, api_ids)
            self.assertNotIn(mat_priv.pk, api_ids)
            m_post.assert_not_called()
