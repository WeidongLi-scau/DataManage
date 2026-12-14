"""Track A (R1.1 - R1.5) adversarial & regression security test suite."""

from __future__ import annotations

from datetime import timedelta
import hashlib
import io
import json
from pathlib import Path
import socket
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import zipfile

from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
import jwt
from pypdf import PdfWriter

from library.management.commands.run_maintenance import _cleanup_expired_chunk_dirs
from library.models import (
    ArchiveGroup,
    ChunkedUploadSession,
    ExternalIdentity,
    Folder,
    GroupMembership,
    Material,
    MaterialVersion,
    Notification,
    NotificationWebhook,
    PersonalAccessToken,
    UploadBatch,
    UserAccountState,
    UserTOTPDevice,
)
from library.permissions import (
    ROLE_VIEWER,
    can_annotate_material,
    can_create_folder_in_group,
    can_cross_group_move,
    can_edit_material,
    can_lock_object,
    can_manage_group_membership,
    can_manage_material,
    can_publish_to_group,
    can_write_folder,
    is_folder_tree_locked,
    is_unrestricted_staff,
    locked_folder_tree_id_set,
    user_group_role,
)
from library.services import archives as archives_svc
from library.services import content_security as sec_svc
from library.services import exports as exports_svc
from library.services import folders as folders_svc
from library.services import notifications as notif_svc
from library.services import oidc_ldap as oidc_svc
from library.services import storage_governance as gc_svc
from library.services import totp as totp_svc
from library.services import uploads as uploads_svc
from library.services.shares import create_external_share_link

User = get_user_model()


def _make_user(
    username: str,
    *,
    is_staff: bool = False,
    is_superuser: bool = False,
    is_active: bool = True,
    security_role: str = UserAccountState.SecurityRole.STANDARD,
    email: str = "",
) -> User:
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
        is_active=is_active,
        email=email,
    )
    UserAccountState.objects.create(
        user=user,
        security_role=security_role,
        must_change_password=False,
    )
    return user


def _make_pdf_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_tar_gz_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class A1ChunkedUploadSecurityTests(TransactionTestCase):
    """A1: Chunked upload COMPLETING state lock, streaming, CAS preservation, recovery, quotas, GC."""

    def setUp(self):
        cache.clear()
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=Path(self._tmp_dir.name))
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.user = _make_user("a1_uploader")
        self.other = _make_user("a1_other")
        self.group = ArchiveGroup.objects.create(name="A1 Group", is_active=True, is_public=False)
        self.priv_group = ArchiveGroup.objects.create(name="A1 Private Anchor", is_active=True, is_public=False)
        self.group.members.add(self.user, self.other)
        self.priv_group.members.add(self.user)
        GroupMembership.objects.create(user=self.user, group=self.group, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.user, group=self.priv_group, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.other, group=self.group, role=GroupMembership.Role.CONTRIBUTOR)
        self.folder = Folder.objects.create(group=self.group, name="A1 Folder", created_by=self.user)
        _, self.pat = PersonalAccessToken.create_token(user=self.user, name="A1 PAT", scopes=["read", "write"])

    def test_completing_state_blocks_concurrent_store_complete_and_abort_with_409(self):
        data = b"0123456789ABCDEF" * 4
        session = uploads_svc.init_chunked_upload(
            self.user,
            filename="concurrent.bin",
            total_size=len(data),
            folder=self.folder,
            chunk_size=16,
        )
        for idx in range(session.total_chunks):
            uploads_svc.store_chunk(self.user, session.upload_id, idx, data[idx * 16 : (idx + 1) * 16])

        entered_scan = threading.Event()
        release_scan = threading.Event()
        orig_scan = uploads_svc.scan_upload_content_security

        def _slow_scan(*args, **kwargs):
            entered_scan.set()
            assert release_scan.wait(timeout=5)
            return orig_scan(*args, **kwargs)

        results: dict[str, object] = {}

        def _run_complete():
            try:
                results["ok"] = uploads_svc.complete_chunked_upload(self.user, session.upload_id, is_api=True)
            except Exception as exc:
                results["err"] = exc

        with patch("library.services.uploads.scan_upload_content_security", side_effect=_slow_scan):
            t = threading.Thread(target=_run_complete)
            t.start()
            self.assertTrue(entered_scan.wait(timeout=5))
            try:
                session.refresh_from_db()
                self.assertEqual(session.status, ChunkedUploadSession.Status.COMPLETING)

                # While COMPLETING, store_chunk / complete / abort all return 409 conflict
                for call_fn in (
                    lambda: uploads_svc.store_chunk(self.user, session.upload_id, 0, data[:16]),
                    lambda: uploads_svc.complete_chunked_upload(self.user, session.upload_id),
                    lambda: uploads_svc.abort_chunked_upload(self.user, session.upload_id),
                ):
                    with self.assertRaises(uploads_svc.ChunkUploadConflictError) as ctx:
                        call_fn()
                    self.assertEqual(ctx.exception.status, 409)

                # HTTP API also surfaces 409 on COMPLETING
                headers = {"HTTP_AUTHORIZATION": f"Bearer {self.pat}"}
                r_part = self.client.put(
                    f"/api/v1/uploads/chunked/{session.upload_id}/chunk/0/",
                    data=data[:16],
                    content_type="application/octet-stream",
                    **headers,
                )
                self.assertEqual(r_part.status_code, 409)
            finally:
                release_scan.set()
                t.join(timeout=5)

        self.assertNotIn("err", results)
        self.assertEqual(results["ok"]["status"], ChunkedUploadSession.Status.COMPLETED)

    def test_out_of_order_streaming_and_bad_chunk_sha_preserves_prior_chunk(self):
        chunks = [b"AAAA1111", b"BBBB2222", b"CCCC33"]
        full = b"".join(chunks)
        sha_full = hashlib.sha256(full).hexdigest()
        session = uploads_svc.init_chunked_upload(
            self.user,
            filename="ooo.txt",
            total_size=len(full),
            folder=self.folder,
            chunk_size=8,
            expected_sha256=sha_full,
        )

        # Upload out of order: 2, then 0, then bad sha for 0 (must preserve chunk 0), then 1
        uploads_svc.store_chunk(
            self.user,
            session.upload_id,
            2,
            SimpleUploadedFile("c2", chunks[2]),
            chunk_sha256=hashlib.sha256(chunks[2]).hexdigest(),
        )
        uploads_svc.store_chunk(
            self.user,
            session.upload_id,
            0,
            io.BytesIO(chunks[0]),
            chunk_sha256=hashlib.sha256(chunks[0]).hexdigest(),
        )
        with self.assertRaises(uploads_svc.ChunkUploadValidationError):
            uploads_svc.store_chunk(
                self.user,
                session.upload_id,
                0,
                b"XXXXXXXX",
                chunk_sha256=hashlib.sha256(chunks[0]).hexdigest(),
            )
        # Chunk 0 bytes in .part must be intact and no leftover .chunk_*.tmp
        part_bytes = uploads_svc.chunk_part_path(session.upload_id).read_bytes()
        self.assertEqual(part_bytes[:8], chunks[0])
        self.assertEqual(list(uploads_svc.chunk_staging_dir().glob("*.chunk_*.tmp")), [])

        uploads_svc.store_chunk(
            self.user,
            session.upload_id,
            1,
            chunks[1],
            chunk_sha256=hashlib.sha256(chunks[1]).hexdigest(),
        )
        res = uploads_svc.complete_chunked_upload(self.user, session.upload_id)
        self.assertEqual(res["sha256"], sha_full)
        self.assertEqual(res["version"].original_file.read(), full)

    def test_preexisting_cas_blob_preserved_on_rollback_and_new_blob_cleaned(self):
        existing_bytes = b"pre-existing-cas-payload-123456"
        existing_sha = hashlib.sha256(existing_bytes).hexdigest()
        cas_rel = f"objects/{existing_sha[:2]}/{existing_sha}"
        cas_path = Path(self._tmp_dir.name) / cas_rel
        cas_path.parent.mkdir(parents=True, exist_ok=True)
        cas_path.write_bytes(existing_bytes)

        s1 = uploads_svc.init_chunked_upload(
            self.user,
            filename="dup_cas.txt",
            total_size=len(existing_bytes),
            folder=self.folder,
            chunk_size=64,
        )
        uploads_svc.store_chunk(self.user, s1.upload_id, 0, existing_bytes)

        # Force Phase 3 rollback after CAS placement check
        with patch(
            "library.services.uploads.create_material_with_initial_version", side_effect=RuntimeError("db boom")
        ):
            with self.assertRaises(RuntimeError):
                uploads_svc.complete_chunked_upload(self.user, s1.upload_id, allow_duplicate=True)

        # Pre-existing CAS blob MUST still exist and be untouched; session reverted to ACTIVE
        self.assertTrue(cas_path.is_file())
        self.assertEqual(cas_path.read_bytes(), existing_bytes)
        s1.refresh_from_db()
        self.assertEqual(s1.status, ChunkedUploadSession.Status.ACTIVE)
        self.assertTrue(uploads_svc.chunk_part_path(s1.upload_id).is_file())

        # Now test brand-new CAS blob rollback: newly created blob MUST be cleaned up
        brand_new = b"brand-new-cas-payload-abcdef"
        new_sha = hashlib.sha256(brand_new).hexdigest()
        new_cas_path = Path(self._tmp_dir.name) / f"objects/{new_sha[:2]}/{new_sha}"
        s2 = uploads_svc.init_chunked_upload(
            self.user,
            filename="new_cas.txt",
            total_size=len(brand_new),
            folder=self.folder,
            chunk_size=64,
        )
        uploads_svc.store_chunk(self.user, s2.upload_id, 0, brand_new)
        with patch(
            "library.services.uploads.create_material_with_initial_version", side_effect=RuntimeError("db boom")
        ):
            with self.assertRaises(RuntimeError):
                uploads_svc.complete_chunked_upload(self.user, s2.upload_id)
        self.assertFalse(new_cas_path.exists())
        s2.refresh_from_db()
        self.assertEqual(s2.status, ChunkedUploadSession.Status.ACTIVE)

    def test_retry_after_sha_mismatch_confirm_public_and_folder_lock(self):
        # 1. expected_sha256 mismatch -> reverts COMPLETING -> ACTIVE & .completing -> .part -> retry succeeds
        payload = b"retry-payload-body"
        good_sha = hashlib.sha256(payload).hexdigest()
        s_sha = uploads_svc.init_chunked_upload(
            self.user,
            filename="retry_sha.txt",
            total_size=len(payload),
            folder=self.folder,
            chunk_size=64,
        )
        uploads_svc.store_chunk(self.user, s_sha.upload_id, 0, payload)
        with self.assertRaises(uploads_svc.ChunkUploadValidationError):
            uploads_svc.complete_chunked_upload(self.user, s_sha.upload_id, expected_sha256="0" * 64)
        s_sha.refresh_from_db()
        self.assertEqual(s_sha.status, ChunkedUploadSession.Status.ACTIVE)
        self.assertTrue(uploads_svc.chunk_part_path(s_sha.upload_id).is_file())
        self.assertFalse(uploads_svc.chunk_completing_path(s_sha.upload_id).exists())
        ok_res = uploads_svc.complete_chunked_upload(self.user, s_sha.upload_id, expected_sha256=good_sha)
        self.assertEqual(ok_res["status"], ChunkedUploadSession.Status.COMPLETED)

        # 2. confirm_public flipped between init and complete -> reverts -> retry with confirm_public=True succeeds
        pub_payload = b"public-toggle-payload"
        s_pub = uploads_svc.init_chunked_upload(
            self.user,
            filename="pub_toggle.txt",
            total_size=len(pub_payload),
            group=self.group,
            chunk_size=64,
        )
        uploads_svc.store_chunk(self.user, s_pub.upload_id, 0, pub_payload)
        self.group.is_public = True
        self.group.save(update_fields=["is_public"])
        with self.assertRaises(uploads_svc.ChunkUploadValidationError):
            uploads_svc.complete_chunked_upload(self.user, s_pub.upload_id)
        s_pub.refresh_from_db()
        self.assertEqual(s_pub.status, ChunkedUploadSession.Status.ACTIVE)
        ok_pub = uploads_svc.complete_chunked_upload(self.user, s_pub.upload_id, confirm_public=True)
        self.assertEqual(ok_pub["status"], ChunkedUploadSession.Status.COMPLETED)

        # 3. Folder locked between init and complete -> reverts -> unlock allows completion
        self.group.is_public = False
        self.group.save(update_fields=["is_public"])
        lock_payload = b"lock-between-init-complete"
        s_lock = uploads_svc.init_chunked_upload(
            self.user,
            filename="lock_race.txt",
            total_size=len(lock_payload),
            folder=self.folder,
            chunk_size=64,
        )
        uploads_svc.store_chunk(self.user, s_lock.upload_id, 0, lock_payload)
        self.folder.is_locked = True
        self.folder.save(update_fields=["is_locked"])
        with self.assertRaises(uploads_svc.ChunkUploadPermissionError):
            uploads_svc.complete_chunked_upload(self.user, s_lock.upload_id)
        s_lock.refresh_from_db()
        self.assertEqual(s_lock.status, ChunkedUploadSession.Status.ACTIVE)
        self.folder.is_locked = False
        self.folder.save(update_fields=["is_locked"])
        ok_lock = uploads_svc.complete_chunked_upload(self.user, s_lock.upload_id)
        self.assertEqual(ok_lock["status"], ChunkedUploadSession.Status.COMPLETED)

    def test_content_security_blocked_aborts_and_cleans_completing(self):
        macro_zip = _make_zip_bytes(
            {
                "[Content_Types].xml": b"<Types></Types>",
                "xl/vbaProject.bin": b"VBA-MACRO-PAYLOAD",
            }
        )
        s = uploads_svc.init_chunked_upload(
            self.user,
            filename="macro.xlsm",
            total_size=len(macro_zip),
            folder=self.folder,
            chunk_size=len(macro_zip) + 10,
        )
        uploads_svc.store_chunk(self.user, s.upload_id, 0, macro_zip)
        with override_settings(UPLOAD_BLOCK_MACROS=True):
            with self.assertRaises(uploads_svc.ChunkUploadValidationError) as ctx:
                uploads_svc.complete_chunked_upload(self.user, s.upload_id)
        self.assertEqual(ctx.exception.details.get("reason"), "content_security_blocked")
        s.refresh_from_db()
        self.assertEqual(s.status, ChunkedUploadSession.Status.ABORTED)
        self.assertFalse(uploads_svc.chunk_completing_path(s.upload_id).exists())
        self.assertFalse(uploads_svc.chunk_part_path(s.upload_id).exists())

    def test_init_quotas_and_disk_headroom_and_gc_completing_protection(self):
        # 1. MAX_ACTIVE_CHUNKED_UPLOADS_PER_USER
        with override_settings(MAX_ACTIVE_CHUNKED_UPLOADS_PER_USER=2):
            uploads_svc.init_chunked_upload(self.user, filename="q1.txt", total_size=10, folder=self.folder)
            uploads_svc.init_chunked_upload(self.user, filename="q2.txt", total_size=10, folder=self.folder)
            with self.assertRaises(uploads_svc.ChunkUploadQuotaError) as ctx:
                uploads_svc.init_chunked_upload(self.user, filename="q3.txt", total_size=10, folder=self.folder)
            self.assertEqual(ctx.exception.status, 429)

            # API returns 429 QUOTA_EXCEEDED
            r_429 = self.client.post(
                "/api/v1/uploads/chunked/init/",
                data=json.dumps({"filename": "q4.txt", "total_size": 10, "folder_id": self.folder.pk}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {self.pat}",
            )
            self.assertEqual(r_429.status_code, 429)
            self.assertEqual(r_429.json()["error"]["code"], "QUOTA_EXCEEDED")

        # 2. Per-user & global staged byte caps
        with override_settings(
            MAX_ACTIVE_CHUNKED_UPLOADS_PER_USER=20,
            MAX_CHUNKED_STAGED_BYTES_PER_USER=100,
            MAX_CHUNKED_STAGED_BYTES_TOTAL=150,
        ):
            with self.assertRaises(uploads_svc.ChunkUploadQuotaError):
                uploads_svc.init_chunked_upload(self.user, filename="big.txt", total_size=90, folder=self.folder)
            uploads_svc.init_chunked_upload(self.other, filename="o1.txt", total_size=100, folder=self.folder)
            with self.assertRaises(uploads_svc.ChunkUploadQuotaError):
                uploads_svc.init_chunked_upload(self.user, filename="g1.txt", total_size=40, folder=self.folder)

        # 3. MEDIA_MIN_FREE_BYTES headroom
        fake_du = SimpleNamespace(total=10_000_000, used=9_999_000, free=1000)
        with (
            override_settings(MEDIA_MIN_FREE_BYTES=950),
            patch("library.services.uploads.shutil.disk_usage", return_value=fake_du),
        ):
            with self.assertRaises(uploads_svc.ChunkUploadError) as ctx:
                uploads_svc.init_chunked_upload(self.user, filename="disk.txt", total_size=100, folder=self.folder)
            self.assertEqual(ctx.exception.status, 507)

        # 4. GC keeps non-expired COMPLETING staging file; run_maintenance cleans expired COMPLETING
        comp_active = ChunkedUploadSession.objects.create(
            user=self.user,
            group=self.group,
            folder=self.folder,
            filename="keep.bin",
            total_size=5,
            chunk_size=10,
            total_chunks=1,
            status=ChunkedUploadSession.Status.COMPLETING,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        comp_path = uploads_svc.chunk_completing_path(comp_active.upload_id)
        comp_path.parent.mkdir(parents=True, exist_ok=True)
        comp_path.write_bytes(b"12345")
        old_ts = time.time() - 72 * 3600
        import os

        os.utime(comp_path, (old_ts, old_ts))

        est = gc_svc.estimate_orphan_storage(grace_hours=0)
        self.assertEqual(est["orphan_pending_upload_count"], 0)
        gc_svc.run_storage_gc(dry_run=False, grace_hours=0)
        self.assertTrue(comp_path.is_file())

        # Expired COMPLETING -> run_maintenance marks EXPIRED & deletes .completing
        comp_active.expires_at = timezone.now() - timedelta(minutes=5)
        comp_active.save(update_fields=["expires_at"])
        call_command("run_maintenance", "--grace-hours=0")
        comp_active.refresh_from_db()
        self.assertEqual(comp_active.status, ChunkedUploadSession.Status.EXPIRED)
        self.assertFalse(comp_path.exists())

        # Also check _cleanup_expired_chunk_dirs removes .completing directly
        dummy_uid = "11111111-1111-1111-1111-111111111111"
        p_dummy = uploads_svc.chunk_completing_path(dummy_uid)
        p_dummy.write_bytes(b"x")
        self.assertGreaterEqual(_cleanup_expired_chunk_dirs(Path(self._tmp_dir.name), [dummy_uid]), 1)
        self.assertFalse(p_dummy.exists())

    def test_phase1_commit_failure_keeps_part_intact_for_retry(self):
        payload = b"phase1-failure-keeps-part-payload"
        s = uploads_svc.init_chunked_upload(
            self.user,
            filename="phase1_fail.txt",
            total_size=len(payload),
            folder=self.folder,
            chunk_size=64,
        )
        uploads_svc.store_chunk(self.user, s.upload_id, 0, payload)

        orig_save = ChunkedUploadSession.save
        failed_once = {"done": False}

        def _fail_phase1_save(instance, *args, **kwargs):
            if (
                not failed_once["done"]
                and instance.pk == s.pk
                and instance.status == ChunkedUploadSession.Status.COMPLETING
            ):
                failed_once["done"] = True
                raise RuntimeError("simulated Phase 1 DB commit failure")
            return orig_save(instance, *args, **kwargs)

        with patch.object(ChunkedUploadSession, "save", autospec=True, side_effect=_fail_phase1_save):
            with self.assertRaises(RuntimeError):
                uploads_svc.complete_chunked_upload(self.user, s.upload_id)

        s.refresh_from_db()
        self.assertEqual(s.status, ChunkedUploadSession.Status.ACTIVE)
        self.assertTrue(uploads_svc.chunk_part_path(s.upload_id).is_file())
        self.assertFalse(uploads_svc.chunk_completing_path(s.upload_id).exists())

        ok_res = uploads_svc.complete_chunked_upload(self.user, s.upload_id)
        self.assertEqual(ok_res["status"], ChunkedUploadSession.Status.COMPLETED)
        self.assertEqual(ok_res["version"].original_file.read(), payload)

    def test_api_multi_file_upload_second_file_locked_folder_rolls_back_batch(self):
        locked_sub = Folder.objects.create(
            group=self.group,
            parent=self.folder,
            name="LockedSub",
            is_locked=True,
            created_by=self.user,
        )
        self.assertTrue(locked_sub.is_locked)
        resp = self.client.post(
            "/api/v1/materials/upload/",
            {
                "folder_id": str(self.folder.pk),
                "relative_paths": json.dumps(["first_ok.txt", "LockedSub/second_blocked.txt"]),
                "files": [
                    SimpleUploadedFile("first_ok.txt", b"first body", content_type="text/plain"),
                    SimpleUploadedFile("second_blocked.txt", b"second body", content_type="text/plain"),
                ],
            },
            HTTP_AUTHORIZATION=f"Bearer {self.pat}",
        )
        self.assertIn(resp.status_code, {400, 403})
        self.assertEqual(UploadBatch.objects.count(), 0)
        self.assertEqual(Material.objects.count(), 0)
        self.assertEqual(MaterialVersion.objects.count(), 0)

    def test_concurrent_cas_rollback_does_not_delete_blob_needed_by_peer(self):
        from django.core.files.storage import default_storage

        from library.models import StoredFile

        payload = b"concurrent-cas-rollback-race-payload-" * 64
        sha = hashlib.sha256(payload).hexdigest()
        failing_folder = Folder.objects.create(group=self.group, name="A1 Race Fail Dir", created_by=self.user)

        s_a = uploads_svc.init_chunked_upload(
            self.user,
            filename="race_a.bin",
            total_size=len(payload),
            folder=failing_folder,
            chunk_size=len(payload),
        )
        s_b = uploads_svc.init_chunked_upload(
            self.other,
            filename="race_b.bin",
            total_size=len(payload),
            folder=self.folder,
            chunk_size=len(payload),
        )
        uploads_svc.store_chunk(self.user, s_a.upload_id, 0, payload)
        uploads_svc.store_chunk(self.other, s_b.upload_id, 0, payload)

        # Lock failing_folder after init so Session A fails in Phase 3 after placing the CAS blob
        failing_folder.is_locked = True
        failing_folder.save(update_fields=["is_locked", "updated_at"])

        placed_a = threading.Event()
        proceed_a = threading.Event()
        placed_b = threading.Event()
        proceed_b = threading.Event()
        orig_place = uploads_svc._place_cas_blob

        def _hooked_place(src_path, sha256_val):
            if str(s_a.upload_id) in str(src_path):
                res = orig_place(src_path, sha256_val)
                placed_a.set()
                proceed_a.wait(timeout=5)
                return res
            res = orig_place(src_path, sha256_val)
            placed_b.set()
            proceed_b.wait(timeout=5)
            return res

        errors_a: list[Exception] = []
        results_b: list[dict] = []
        errors_b: list[Exception] = []

        def _run_a():
            from django.db import connections

            try:
                uploads_svc.complete_chunked_upload(self.user, s_a.upload_id)
            except Exception as exc:
                errors_a.append(exc)
            finally:
                connections.close_all()

        def _run_b():
            from django.db import connections

            try:
                results_b.append(uploads_svc.complete_chunked_upload(self.other, s_b.upload_id, allow_duplicate=True))
            except Exception as exc:
                errors_b.append(exc)
            finally:
                connections.close_all()

        with patch.object(uploads_svc, "_place_cas_blob", side_effect=_hooked_place):
            ta = threading.Thread(target=_run_a)
            tb = threading.Thread(target=_run_b)
            ta.start()
            self.assertTrue(placed_a.wait(timeout=5))
            tb.start()
            self.assertTrue(placed_b.wait(timeout=5))
            proceed_a.set()
            ta.join(timeout=10)
            proceed_b.set()
            tb.join(timeout=10)

        self.assertEqual(len(errors_a), 1)
        self.assertIsInstance(errors_a[0], uploads_svc.ChunkUploadPermissionError)
        self.assertEqual(errors_b, [])
        self.assertEqual(len(results_b), 1)

        sf = StoredFile.objects.get(sha256=sha)
        self.assertTrue(
            default_storage.exists(sf.file.name),
            f"CAS blob {sf.file.name} was deleted by Session A's rollback while Session B committed it!",
        )
        with default_storage.open(sf.file.name, "rb") as fh:
            self.assertEqual(fh.read(), payload)


class A2SoDAndFolderLockTests(TestCase):
    """A2: SoD enforcement with is_staff=True + stale GroupMembership, 3-level folder locks, public-write guard."""

    def setUp(self):
        cache.clear()
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=Path(self._tmp_dir.name))
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.admin = _make_user("a2_admin", is_staff=True, is_superuser=True)
        self.manager = _make_user("a2_mgr")
        self.contrib = _make_user("a2_contrib")
        self.outsider = _make_user("a2_outsider")
        self.ops = _make_user("a2_ops", is_staff=True, security_role=UserAccountState.SecurityRole.OPS_ADMIN)
        self.auditor = _make_user("a2_auditor", is_staff=True, security_role=UserAccountState.SecurityRole.AUDITOR)

        self.priv_grp = ArchiveGroup.objects.create(name="A2 Private", is_active=True, is_public=False)
        self.pub_grp = ArchiveGroup.objects.create(
            name="A2 Public", is_active=True, is_public=True, allow_public_write=True
        )
        self.secret_grp = ArchiveGroup.objects.create(
            name="A2 Secret",
            is_active=True,
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
        )

        # Grant manager & contributor roles, PLUS stale MANAGER rows on ops & auditor to verify write denials
        for g in (self.priv_grp, self.pub_grp):
            GroupMembership.objects.create(user=self.manager, group=g, role=GroupMembership.Role.MANAGER)
            GroupMembership.objects.create(user=self.contrib, group=g, role=GroupMembership.Role.CONTRIBUTOR)
            GroupMembership.objects.create(user=self.ops, group=g, role=GroupMembership.Role.MANAGER)
            GroupMembership.objects.create(user=self.auditor, group=g, role=GroupMembership.Role.MANAGER)
            g.managers.add(self.manager, self.ops, self.auditor)
            g.members.add(self.contrib)
        GroupMembership.objects.create(user=self.admin, group=self.secret_grp, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.contrib, group=self.secret_grp, role=GroupMembership.Role.CONTRIBUTOR)
        self.secret_grp.managers.add(self.admin)
        self.secret_grp.members.add(self.contrib)

        # 3-level hierarchy: root (locked) -> child (unlocked) -> grandchild (unlocked)
        self.root_locked = Folder.objects.create(
            group=self.priv_grp, name="L1 Locked", is_locked=True, created_by=self.manager
        )
        self.child_unlocked = Folder.objects.create(
            group=self.priv_grp, parent=self.root_locked, name="L2 Unlocked", is_locked=False, created_by=self.contrib
        )
        self.grandchild_unlocked = Folder.objects.create(
            group=self.priv_grp,
            parent=self.child_unlocked,
            name="L3 Unlocked",
            is_locked=False,
            created_by=self.contrib,
        )
        self.pub_root = Folder.objects.create(group=self.pub_grp, name="PubRoot", created_by=self.manager)
        self.open_folder = Folder.objects.create(group=self.priv_grp, name="OpenFolder", created_by=self.contrib)

        self.pub_mat = Material.objects.create(title="A2 Pub Mat", uploaded_by=self.contrib, folder=self.pub_root)
        self.pub_mat.groups.add(self.pub_grp)
        MaterialVersion.objects.create(
            material=self.pub_mat,
            version_number=1,
            original_file=SimpleUploadedFile("a2.txt", b"hello", content_type="text/plain"),
            original_name="a2.txt",
            extension=".txt",
            file_size=5,
            status=MaterialVersion.Status.READY,
            created_by=self.contrib,
        )
        self.pub_mat.current_version = self.pub_mat.versions.first()
        self.pub_mat.save(update_fields=["current_version"])

        self.priv_mat = Material.objects.create(title="A2 Priv Mat", uploaded_by=self.contrib, folder=self.open_folder)
        self.priv_mat.groups.add(self.priv_grp)

        _, self.ops_pat = PersonalAccessToken.create_token(
            user=self.ops, name="ops", scopes=["read", "write", "delete"]
        )
        _, self.aud_pat = PersonalAccessToken.create_token(
            user=self.auditor, name="aud", scopes=["read", "write", "delete"]
        )
        _, self.contrib_pat = PersonalAccessToken.create_token(
            user=self.contrib, name="contrib", scopes=["read", "write"]
        )
        _, self.outsider_pat = PersonalAccessToken.create_token(
            user=self.outsider, name="outsider", scopes=["read", "write"]
        )

    def test_sod_permission_helpers_and_web_api_write_matrix(self):
        for actor in (self.ops, self.auditor):
            self.assertFalse(is_unrestricted_staff(actor))
            # Even with stale MANAGER GroupMembership, role is capped at VIEWER on non-secret, None on SECRET
            self.assertEqual(user_group_role(actor, self.priv_grp), ROLE_VIEWER)
            self.assertIsNone(user_group_role(actor, self.secret_grp))
            self.assertFalse(can_publish_to_group(actor, self.pub_grp))
            self.assertFalse(can_write_folder(actor, self.pub_root))
            self.assertFalse(can_create_folder_in_group(actor, self.pub_grp))
            self.assertFalse(can_manage_material(actor, self.pub_mat))
            self.assertFalse(can_edit_material(actor, self.pub_mat))
            self.assertFalse(can_annotate_material(actor, self.pub_mat))
            self.assertFalse(can_lock_object(actor, self.pub_mat))
            self.assertFalse(can_lock_object(actor, self.pub_root))
            self.assertFalse(can_manage_group_membership(actor, self.pub_grp))
            self.assertFalse(can_cross_group_move(actor, self.priv_grp, self.pub_grp))

        for actor, pat, label in (
            (self.ops, self.ops_pat, "ops_admin"),
            (self.auditor, self.aud_pat, "auditor"),
        ):
            client = Client()
            client.force_login(actor)
            headers = {"HTTP_AUTHORIZATION": f"Bearer {pat}"}

            # Web business & governance write endpoints -> 404
            for url, payload in (
                (reverse("root_folder_create", args=[self.pub_grp.pk]), {"name": "BlockedDir"}),
                (reverse("group_membership_manage", args=[self.pub_grp.pk]), {"user_id": self.outsider.pk}),
                (reverse("material_lock_toggle", args=[self.pub_mat.pk]), {}),
                (reverse("manage_webhooks"), {"action": "create", "name": "H", "url": "https://example.com/h"}),
                (reverse("manage_synonyms"), {"term": "ai", "synonyms": "ml"}),
                (reverse("manage_categories"), {"name": "NewCat"}),
                (reverse("manage_journals"), {"name": "NewJ"}),
            ):
                resp = client.post(url, payload)
                self.assertEqual(resp.status_code, 404, f"[{label}] Web POST {url} returned {resp.status_code}")

            r_web_up = client.post(
                reverse("upload"),
                {
                    "title": "BlockedUpload",
                    "groups": [self.pub_grp.pk],
                    "confirm_public": "1",
                    "files": SimpleUploadedFile("blk.txt", b"blk", content_type="text/plain"),
                },
            )
            self.assertIn(r_web_up.status_code, {200, 403, 404})
            self.assertFalse(Material.objects.filter(title="BlockedUpload").exists())

            r_web_chunk_init = client.post(
                reverse("chunked_upload_init"),
                data=json.dumps(
                    {
                        "filename": "blk.txt",
                        "total_size": 5,
                        "folder_id": self.pub_root.pk,
                        "confirm_public": True,
                    }
                ),
                content_type="application/json",
            )
            self.assertIn(r_web_chunk_init.status_code, {403, 404})

            orig_lc = self.pub_mat.lifecycle_status
            r_lc = client.post(
                reverse("material_lifecycle_transition", args=[self.pub_mat.pk]),
                {"lifecycle_status": "approved"},
            )
            self.assertIn(r_lc.status_code, {302, 403, 404}, f"[{label}] lifecycle returned {r_lc.status_code}")
            self.pub_mat.refresh_from_db()
            self.assertEqual(self.pub_mat.lifecycle_status, orig_lc)

            r_ann = client.post(reverse("material_annotation_create", args=[self.pub_mat.pk]), {"body": "Blocked note"})
            self.assertIn(r_ann.status_code, {403, 404}, f"[{label}] Web POST annotation returned {r_ann.status_code}")
            r_priv_ann = client.post(
                reverse("material_annotation_create", args=[self.priv_mat.pk]), {"body": "Blocked priv note"}
            )
            self.assertIn(
                r_priv_ann.status_code,
                {403, 404},
                f"[{label}] Web POST priv annotation returned {r_priv_ann.status_code}",
            )

            self.assertEqual(client.get(reverse("manage_synonyms")).status_code, 404)
            self.assertEqual(client.get(reverse("manage_categories")).status_code, 404)
            self.assertEqual(client.get(reverse("manage_journals")).status_code, 404)

            # reset_member_password blocked on SECRET member & staff for both ops_admin and auditor
            for target_u in (self.contrib, self.admin):
                r_rst = client.post(reverse("reset_member_password", args=[target_u.pk]))
                self.assertEqual(r_rst.status_code, 404, f"[{label}] reset_member_password({target_u.username})")

            # /api/v1/ write endpoints -> 403/404
            api_probes = (
                ("post", f"/api/v1/projects/{self.pub_grp.pk}/folders/", {"name": "BlockedApiDir"}),
                ("patch", f"/api/v1/folders/{self.pub_root.pk}/", {"name": "Renamed"}),
                (
                    "post",
                    f"/api/v1/projects/{self.pub_grp.pk}/memberships/",
                    {"user_id": self.outsider.pk, "role": "editor"},
                ),
                ("post", f"/api/v1/materials/{self.pub_mat.pk}/annotations/", {"body": "Blocked"}),
                ("post", f"/api/v1/materials/{self.pub_mat.pk}/lock/", {"is_locked": True}),
                ("post", f"/api/v1/materials/{self.pub_mat.pk}/lifecycle/", {"lifecycle_status": "approved"}),
                ("post", "/api/v1/tags/merge/", {"source_tag": "a", "target_name": "b"}),
                (
                    "post",
                    "/api/v1/materials/bulk-metadata/",
                    {"dry_run": False, "rows": [{"material_id": self.pub_mat.pk, "title": "Hijack"}]},
                ),
                (
                    "post",
                    "/api/v1/materials/batch-organize/",
                    {"items": [{"material_id": self.pub_mat.pk}], "operations": {"add_tags": ["pwn"]}},
                ),
                (
                    "post",
                    "/api/v1/uploads/chunked/init/",
                    {"filename": "x.txt", "total_size": 5, "folder_id": self.pub_root.pk, "confirm_public": True},
                ),
            )
            for method_name, path, body in api_probes:
                fn = getattr(self.client, method_name)
                r_api = fn(path, data=json.dumps(body), content_type="application/json", **headers)
                if path == "/api/v1/materials/bulk-metadata/":
                    self.assertIn(r_api.status_code, {200, 403, 404})
                    self.pub_mat.refresh_from_db()
                    self.assertEqual(self.pub_mat.title, "A2 Pub Mat")
                else:
                    self.assertIn(r_api.status_code, {403, 404}, f"[{label}] API {path} returned {r_api.status_code}")

            r_api_up = self.client.post(
                "/api/v1/materials/upload/",
                {
                    "group_ids": str(self.pub_grp.pk),
                    "confirm_public": "true",
                    "files": SimpleUploadedFile("api_blk.txt", b"blk", content_type="text/plain"),
                },
                **headers,
            )
            self.assertIn(r_api_up.status_code, {403, 404})

        # Auditor also blocked from /system/ POST, manage_users, manage_groups
        aud_client = Client()
        aud_client.force_login(self.auditor)
        self.assertEqual(aud_client.get(reverse("system_status")).status_code, 200)
        self.assertEqual(aud_client.post(reverse("recover_stale_tasks")).status_code, 404)
        self.assertEqual(aud_client.post(reverse("system_reindex_search")).status_code, 404)
        self.assertEqual(aud_client.get(reverse("manage_users")).status_code, 404)
        self.assertEqual(aud_client.get(reverse("manage_groups")).status_code, 404)

    def test_3level_recursive_folder_lock_across_all_paths(self):
        self.assertTrue(is_folder_tree_locked(self.root_locked))
        self.assertTrue(is_folder_tree_locked(self.child_unlocked))
        self.assertTrue(is_folder_tree_locked(self.grandchild_unlocked))
        self.assertFalse(is_folder_tree_locked(self.open_folder))

        tree_ids = locked_folder_tree_id_set(
            [self.root_locked, self.child_unlocked, self.grandchild_unlocked, self.open_folder]
        )
        self.assertEqual(tree_ids, {self.root_locked.pk, self.child_unlocked.pk, self.grandchild_unlocked.pk})

        # Contributor blocked on 3rd-level grandchild
        self.assertFalse(can_write_folder(self.contrib, self.grandchild_unlocked))
        self.assertFalse(can_create_folder_in_group(self.contrib, self.priv_grp, parent=self.grandchild_unlocked))
        # Manager & unrestricted staff still allowed
        self.assertTrue(can_write_folder(self.manager, self.grandchild_unlocked))
        self.assertTrue(can_write_folder(self.admin, self.grandchild_unlocked))

        with self.assertRaises(ValidationError):
            folders_svc.create_folder(self.priv_grp, self.grandchild_unlocked, "SubUnderLocked", self.contrib)
        with self.assertRaises(ValidationError):
            folders_svc.get_or_create_folder(self.priv_grp, self.grandchild_unlocked, "SubUnderLocked", self.contrib)

        # Standard Web upload into 3rd-level locked grandchild -> blocked (404)
        c = Client()
        c.force_login(self.contrib)
        r_web_up = c.post(
            reverse("upload"),
            {
                "title": "UnderLocked",
                "groups": [self.priv_grp.pk],
                "folder": self.grandchild_unlocked.pk,
                "files": SimpleUploadedFile("x.txt", b"hello", content_type="text/plain"),
            },
        )
        self.assertEqual(r_web_up.status_code, 404)
        self.assertFalse(Material.objects.filter(title="UnderLocked").exists())

        # API upload into 3rd-level locked grandchild -> 403
        r_api_up = self.client.post(
            "/api/v1/materials/upload/",
            {
                "group_ids": str(self.priv_grp.pk),
                "folder_id": str(self.grandchild_unlocked.pk),
                "files": SimpleUploadedFile("x.txt", b"hello", content_type="text/plain"),
            },
            HTTP_AUTHORIZATION=f"Bearer {self.contrib_pat}",
        )
        self.assertEqual(r_api_up.status_code, 403)

        # Chunked upload init into 3rd-level locked grandchild -> 403
        with self.assertRaises(uploads_svc.ChunkUploadPermissionError):
            uploads_svc.init_chunked_upload(
                self.contrib,
                filename="locked.txt",
                total_size=5,
                folder=self.grandchild_unlocked,
            )

        # Move material into 3rd-level locked grandchild -> blocked
        r_move = c.post(
            reverse("move_materials"),
            {"materials": [self.priv_mat.pk], "folder": self.grandchild_unlocked.pk, "confirmed": "yes"},
        )
        self.assertIn(r_move.status_code, {200, 302, 403})
        self.priv_mat.refresh_from_db()
        self.assertEqual(self.priv_mat.folder_id, self.open_folder.pk)

        # Move unlocked folder under 3rd-level locked grandchild -> blocked
        r_fmove = c.post(
            reverse("folder_move", args=[self.priv_grp.pk, self.open_folder.pk]),
            {"parent": self.grandchild_unlocked.pk},
        )
        self.assertIn(r_fmove.status_code, {200, 302, 403, 404})
        self.open_folder.refresh_from_db()
        self.assertIsNone(self.open_folder.parent_id)

        # Archive extraction into 3rd-level locked grandchild -> PermissionDenied
        zip_mat = Material.objects.create(title="ArchiveMat", uploaded_by=self.contrib, folder=self.open_folder)
        zip_mat.groups.add(self.priv_grp)
        z_bytes = _make_zip_bytes({"sub/doc.txt": b"inside"})
        z_ver = MaterialVersion.objects.create(
            material=zip_mat,
            version_number=1,
            original_file=SimpleUploadedFile("pack.zip", z_bytes, content_type="application/zip"),
            original_name="pack.zip",
            extension=".zip",
            file_size=len(z_bytes),
            status=MaterialVersion.Status.READY,
            created_by=self.contrib,
        )
        zip_mat.current_version = z_ver
        zip_mat.save(update_fields=["current_version"])
        with self.assertRaises((PermissionDenied, ValidationError)):
            archives_svc.extract_archive_to_folder(
                self.contrib,
                z_ver.original_file,
                filename=z_ver.original_name,
                extension=z_ver.extension,
                group=self.priv_grp,
                target_folder=self.grandchild_unlocked,
            )

        # Restore deleted material / deleted folder under 3rd-level locked parent -> blocked for contributor
        del_mat = Material.objects.create(
            title="DelUnderLocked",
            uploaded_by=self.contrib,
            folder=self.grandchild_unlocked,
            deleted_at=timezone.now(),
            deleted_by=self.contrib,
        )
        del_mat.groups.add(self.priv_grp)
        r_rest = c.post(reverse("restore_material", args=[del_mat.pk]))
        self.assertIn(r_rest.status_code, {302, 403, 404})
        del_mat.refresh_from_db()
        self.assertIsNotNone(del_mat.deleted_at)

        del_sub = Folder.objects.create(
            group=self.priv_grp,
            parent=self.grandchild_unlocked,
            name="DelSub",
            created_by=self.contrib,
            deleted_at=timezone.now(),
        )
        r_frest = c.post(reverse("folder_restore", args=[del_sub.pk]))
        self.assertEqual(r_frest.status_code, 404)
        del_sub.refresh_from_db()
        self.assertIsNotNone(del_sub.deleted_at)

    def test_public_write_non_member_blocked_from_subfolder_creation_but_flat_root_succeeds(self):
        # 1. get_or_create_folder blocks subfolder creation for public-write non-member
        with self.assertRaises(ValidationError):
            folders_svc.get_or_create_folder(self.pub_grp, None, "RogueSubfolder", self.outsider)

        # 2. relative_paths with directory segments blocked on API & chunked upload
        r_rel = self.client.post(
            "/api/v1/materials/upload/",
            {
                "group_ids": str(self.pub_grp.pk),
                "confirm_public": "true",
                "relative_paths": json.dumps(["rogue_dir/file.txt"]),
                "files": SimpleUploadedFile("file.txt", b"hello", content_type="text/plain"),
            },
            HTTP_AUTHORIZATION=f"Bearer {self.outsider_pat}",
        )
        self.assertIn(r_rel.status_code, {400, 403})
        self.assertFalse(Folder.objects.filter(group=self.pub_grp, name="rogue_dir").exists())

        # Chunked upload with relative_path subfolder -> ValidationError on complete
        s_rel = uploads_svc.init_chunked_upload(
            self.outsider,
            filename="sub.txt",
            total_size=5,
            group=self.pub_grp,
            chunk_size=10,
            confirm_public=True,
            metadata={"relative_path": "rogue_chunk_dir/sub.txt"},
        )
        uploads_svc.store_chunk(self.outsider, s_rel.upload_id, 0, b"hello")
        with self.assertRaises(uploads_svc.ChunkUploadValidationError):
            uploads_svc.complete_chunked_upload(self.outsider, s_rel.upload_id, confirm_public=True)
        self.assertFalse(Folder.objects.filter(group=self.pub_grp, name="rogue_chunk_dir").exists())

        # 3. Archive extraction with subfolder blocked for non-member
        pub_zip = Material.objects.create(title="PubZip", uploaded_by=self.outsider, folder=self.pub_root)
        pub_zip.groups.add(self.pub_grp)
        pz_bytes = _make_zip_bytes({"nested_dir/inside.txt": b"data"})
        pz_ver = MaterialVersion.objects.create(
            material=pub_zip,
            version_number=1,
            original_file=SimpleUploadedFile("pz.zip", pz_bytes, content_type="application/zip"),
            original_name="pz.zip",
            extension=".zip",
            file_size=len(pz_bytes),
            status=MaterialVersion.Status.READY,
            created_by=self.outsider,
        )
        pub_zip.current_version = pz_ver
        pub_zip.save(update_fields=["current_version"])
        with self.assertRaises((PermissionDenied, ValidationError)):
            archives_svc.extract_archive_to_folder(
                self.outsider,
                pz_ver.original_file,
                filename=pz_ver.original_name,
                extension=pz_ver.extension,
                group=self.pub_grp,
                target_folder=self.pub_root,
            )
        self.assertFalse(Folder.objects.filter(group=self.pub_grp, name="nested_dir").exists())

        # 4. Flat root upload (no directory segments) creates/uses "待整理资料" and succeeds!
        r_flat = self.client.post(
            "/api/v1/materials/upload/",
            {
                "group_ids": str(self.pub_grp.pk),
                "confirm_public": "true",
                "files": SimpleUploadedFile("flat_ok.txt", b"flat content", content_type="text/plain"),
            },
            HTTP_AUTHORIZATION=f"Bearer {self.outsider_pat}",
        )
        self.assertEqual(r_flat.status_code, 201, r_flat.content)
        self.assertTrue(Folder.objects.filter(group=self.pub_grp, name="待整理资料", parent__isnull=True).exists())


class A3WebhookSecurityTests(TestCase):
    """A3: Multi-group SECRET/private ACL isolation, manage_webhooks 404 before SSRF, DNS pinning, encrypted secret, RQ retry."""

    def setUp(self):
        cache.clear()
        self.admin = _make_user("a3_admin", is_staff=True, is_superuser=True, email="a3_admin@example.com")
        self.mgr = _make_user("a3_mgr", email="a3_mgr@example.com")
        self.public_grp = ArchiveGroup.objects.create(name="A3 Public", is_active=True, is_public=True)
        self.private_grp = ArchiveGroup.objects.create(name="A3 Private", is_active=True, is_public=False)
        self.secret_grp = ArchiveGroup.objects.create(
            name="A3 Secret", is_active=True, is_public=False, sensitivity=ArchiveGroup.Sensitivity.SECRET
        )
        self.other_grp = ArchiveGroup.objects.create(name="A3 Other", is_active=True, is_public=False)
        for g in (self.public_grp, self.private_grp, self.secret_grp, self.other_grp):
            GroupMembership.objects.create(user=self.admin, group=g, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.mgr, group=self.public_grp, role=GroupMembership.Role.MANAGER)

        self.global_hook = NotificationWebhook.objects.create(
            name="Global Hook",
            url="https://hooks.example.com/global",
            secret="global_plain_sec",
            group=None,
            created_by=self.admin,
            is_active=True,
        )
        self.secret_hook = NotificationWebhook.objects.create(
            name="Secret Hook",
            url="https://hooks.example.com/secret",
            secret="secret_plain_sec",
            group=self.secret_grp,
            created_by=self.admin,
            is_active=True,
        )
        self.other_hook = NotificationWebhook.objects.create(
            name="Other Hook",
            url="https://hooks.example.com/other",
            group=self.other_grp,
            created_by=self.admin,
            is_active=True,
        )

    def test_multi_group_secret_and_private_isolation_from_global_and_cross_group_webhooks(self):
        # 1. Material linked to [public_grp, private_grp] -> global webhook MUST NOT match
        priv_mat = Material.objects.create(title="Priv Mixed", uploaded_by=self.admin)
        priv_mat.groups.add(self.public_grp, self.private_grp)
        n_priv = Notification.objects.create(
            recipient=self.admin,
            actor=self.admin,
            group=self.public_grp,
            material=priv_mat,
            kind=Notification.Kind.MENTION,
            title="Priv Note",
        )
        matched_priv = notif_svc._matching_webhooks_for_notification(n_priv)
        self.assertNotIn(self.global_hook, matched_priv)

        # 2. Material linked to [secret_grp, other_grp] -> ONLY secret_hook matches (never global or other_hook)
        sec_mat = Material.objects.create(title="Sec Mixed", uploaded_by=self.admin)
        sec_mat.groups.add(self.secret_grp, self.other_grp)
        n_sec = Notification.objects.create(
            recipient=self.admin,
            actor=self.admin,
            group=self.secret_grp,
            material=sec_mat,
            kind=Notification.Kind.MENTION,
            title="Sec Note",
        )
        matched_sec = notif_svc._matching_webhooks_for_notification(n_sec)
        self.assertEqual([h.pk for h in matched_sec], [self.secret_hook.pk])

        # 3. Pure public notification -> matches global webhook
        pub_mat = Material.objects.create(title="Pure Public", uploaded_by=self.admin)
        pub_mat.groups.add(self.public_grp)
        n_pub = Notification.objects.create(
            recipient=self.admin,
            actor=self.admin,
            group=self.public_grp,
            material=pub_mat,
            kind=Notification.Kind.MENTION,
            title="Pub Note",
        )
        matched_pub = notif_svc._matching_webhooks_for_notification(n_pub)
        self.assertIn(self.global_hook, matched_pub)

        # 4. created_by=None stays valid; disabled created_by invalidates
        orphan_hook = NotificationWebhook.objects.create(
            name="Orphan Hook",
            url="https://hooks.example.com/orphan",
            group=self.public_grp,
            created_by=None,
            is_active=True,
        )
        self.assertIn(orphan_hook, notif_svc._matching_webhooks_for_notification(n_pub))

    def test_manage_webhooks_authorizes_group_before_ssrf_check_and_encrypts_secret(self):
        c = Client()
        c.force_login(self.mgr)
        with patch("library.views.notifications.validate_webhook_url") as mock_val:
            r_404 = c.post(
                reverse("manage_webhooks"),
                {
                    "action": "create",
                    "name": "SSRF Probe",
                    "provider": NotificationWebhook.Provider.GENERIC_JSON,
                    "url": "https://127.0.0.1/probe",
                    "group_id": str(self.private_grp.pk),
                },
            )
        self.assertEqual(r_404.status_code, 404)
        mock_val.assert_not_called()

        # Secret encrypted in DB, blank edit preserves encrypted secret, UI never echoes plaintext
        self.global_hook.refresh_from_db()
        self.assertTrue(self.global_hook.secret.startswith("enc:v1:"))
        self.assertEqual(self.global_hook.get_secret(), "global_plain_sec")
        orig_cipher = self.global_hook.secret

        admin_c = Client()
        admin_c.force_login(self.admin)
        with override_settings(NOTIFICATION_WEBHOOK_STRICT_DNS=False):
            r_edit = admin_c.post(
                reverse("manage_webhooks"),
                {
                    "action": "edit",
                    "webhook_id": str(self.global_hook.pk),
                    "name": "Global Hook Updated",
                    "provider": NotificationWebhook.Provider.GENERIC_JSON,
                    "url": "https://hooks.example.com/global",
                    "secret": "",
                    "group_id": "",
                    "is_active": "on",
                },
            )
        self.assertEqual(r_edit.status_code, 302)
        self.global_hook.refresh_from_db()
        self.assertEqual(self.global_hook.secret, orig_cipher)
        self.assertEqual(self.global_hook.get_secret(), "global_plain_sec")
        r_page = admin_c.get(reverse("manage_webhooks"))
        self.assertNotIn("global_plain_sec", r_page.content.decode("utf-8"))

    def test_ssrf_cgnat_strict_dns_allowlist_single_lookup_and_pinned_transport(self):
        # CGNAT 100.64.0.0/10 blocked
        with self.assertRaises(notif_svc.WebhookSSRFError):
            notif_svc.validate_webhook_url("https://100.64.0.1/hook", allow_private=False)

        # STRICT_DNS=True default fails closed on gaierror
        with patch("library.services.notifications.socket.getaddrinfo", side_effect=socket.gaierror("nx")):
            with self.assertRaises(notif_svc.WebhookSSRFError):
                notif_svc.validate_webhook_url("https://unknown.example.com/hook", allow_private=False)

        # NOTIFICATION_WEBHOOK_ALLOWED_HOSTS allowlist
        with (
            override_settings(NOTIFICATION_WEBHOOK_ALLOWED_HOSTS=("hooks.corp.example", ".trusted.edu")),
            patch(
                "library.services.notifications.socket.getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
            ),
        ):
            with self.assertRaises(notif_svc.WebhookSSRFError):
                notif_svc.validate_webhook_url("https://evil.example.com/hook", allow_private=False)
            self.assertEqual(
                notif_svc.validate_webhook_url("https://sub.trusted.edu/hook", allow_private=False),
                "https://sub.trusted.edu/hook",
            )

        # Single DNS lookup + pinned transport (Host preserved, SNI/assert_hostname set, trust_env=False, redirect rejected)
        n = Notification.objects.create(
            recipient=self.admin,
            actor=self.admin,
            group=self.public_grp,
            kind=Notification.Kind.MENTION,
            title="Pin Test",
        )
        captured: dict[str, object] = {}

        def _fake_session_post(sess, url, **kwargs):
            captured["trust_env"] = sess.trust_env
            captured["allow_redirects"] = kwargs.get("allow_redirects")
            captured["headers"] = dict(kwargs.get("headers") or {})
            adapter = sess.get_adapter(url)
            captured["adapter_ip"] = getattr(adapter, "_pinned_ip", None)
            captured["adapter_host"] = getattr(adapter, "_original_hostname", None)
            req = SimpleNamespace(url=url)
            host_params, pool_kwargs = adapter.build_connection_pool_key_attributes(req, verify=True)
            captured["pool_host"] = host_params.get("host")
            captured["server_hostname"] = pool_kwargs.get("server_hostname")
            captured["assert_hostname"] = pool_kwargs.get("assert_hostname")
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            return resp

        with (
            patch(
                "library.services.notifications.socket.getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
            ) as mock_dns,
            patch(
                "library.services.notifications.requests.Session.post", autospec=True, side_effect=_fake_session_post
            ),
        ):
            ok = notif_svc.send_webhook_payload(self.global_hook, n)

        self.assertTrue(ok)
        self.assertEqual(mock_dns.call_count, 1)
        self.assertFalse(captured["trust_env"])
        self.assertFalse(captured["allow_redirects"])
        self.assertEqual(captured["headers"]["Host"], "hooks.example.com")
        self.assertEqual(captured["adapter_ip"], "93.184.216.34")
        self.assertEqual(captured["pool_host"], "93.184.216.34")
        self.assertEqual(captured["server_hostname"], "hooks.example.com")
        self.assertEqual(captured["assert_hostname"], "hooks.example.com")

        # Redirect 302 rejected as WebhookSSRFError
        redir_resp = MagicMock()
        redir_resp.status_code = 302
        with (
            patch(
                "library.services.notifications.socket.getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
            ),
            patch("library.services.notifications.requests.Session.post", return_value=redir_resp),
        ):
            with self.assertRaises(notif_svc.WebhookSSRFError):
                notif_svc.send_webhook_payload(self.global_hook, n)

    def test_split_rq_tasks_retry_policy_and_email_error_scrubbing(self):
        pub_mat = Material.objects.create(title="RQ Mat", uploaded_by=self.admin)
        pub_mat.groups.add(self.public_grp)
        n = Notification.objects.create(
            recipient=self.admin,
            actor=self.admin,
            group=self.public_grp,
            material=pub_mat,
            kind=Notification.Kind.MENTION,
            title="RQ Dispatch",
        )
        mock_notif_q = MagicMock()
        with (
            override_settings(
                NOTIFICATION_WEBHOOK_ENABLED=True,
                NOTIFICATION_EMAIL_ENABLED=True,
                DEV_SYNC_FILE_PROCESSING=False,
            ),
            patch("django_rq.get_queue", return_value=mock_notif_q) as mock_get_q,
        ):
            notif_svc.enqueue_notification_dispatch(n.pk)

        mock_get_q.assert_called_with("notifications")
        self.assertEqual(mock_notif_q.enqueue.call_count, 2)
        fn_names = [call.args[0] for call in mock_notif_q.enqueue.call_args_list]
        self.assertIn("library.services.notifications.dispatch_webhook_delivery_task", fn_names)
        self.assertIn("library.services.notifications.dispatch_email_notification_task", fn_names)
        for call in mock_notif_q.enqueue.call_args_list:
            retry_obj = call.kwargs["retry"]
            self.assertEqual(retry_obj.max, 3)
            self.assertEqual(retry_obj.intervals, [10, 60, 300])

        # 503 / 429 -> WebhookRetryableError; 400 -> no retry
        import requests as req_lib

        for retry_status in (503, 429):
            r_err = MagicMock()
            r_err.status_code = retry_status
            http_exc = req_lib.HTTPError(f"{retry_status} err", response=r_err)
            with (
                override_settings(NOTIFICATION_WEBHOOK_ENABLED=True, NOTIFICATION_WEBHOOK_STRICT_DNS=False),
                patch("library.services.notifications.send_webhook_payload", side_effect=http_exc),
            ):
                with self.assertRaises(notif_svc.WebhookRetryableError):
                    notif_svc.dispatch_webhook_delivery_task(n.pk, self.global_hook.pk)

        r_400 = MagicMock()
        r_400.status_code = 400
        http_400 = req_lib.HTTPError("400 bad request", response=r_400)
        with (
            override_settings(NOTIFICATION_WEBHOOK_ENABLED=True, NOTIFICATION_WEBHOOK_STRICT_DNS=False),
            patch("library.services.notifications.send_webhook_payload", side_effect=http_400),
        ):
            res_400 = notif_svc.dispatch_webhook_delivery_task(n.pk, self.global_hook.pk)
        self.assertFalse(res_400["dispatched"])
        self.assertFalse(res_400["retryable"])

        # Email error scrubs EMAIL_HOST_PASSWORD & URL credentials and re-raises
        with (
            override_settings(NOTIFICATION_EMAIL_ENABLED=True, EMAIL_HOST_PASSWORD="SuperSecretSmtpPass!"),
            patch(
                "library.services.notifications.send_mail",
                side_effect=RuntimeError("smtp://user:SuperSecretSmtpPass!@mail.local failed"),
            ),
            self.assertLogs("library.services.notifications", level="WARNING") as cm,
        ):
            with self.assertRaises(RuntimeError):
                notif_svc.dispatch_email_notification_task(n.pk)
        log_output = "\n".join(cm.output)
        self.assertNotIn("SuperSecretSmtpPass!", log_output)
        self.assertIn("***", log_output)


class A4AuthAndFileSecurityTests(TestCase):
    """A4: OIDC PKCE/JWKS/ExternalIdentity/regex, LDAP StartTLS/search-bind/BER, TOTP rotation/2FA, XLSX/TAR/ClamAV."""

    def setUp(self):
        cache.clear()
        self.user = _make_user("a4_user", email="a4_user@example.edu")
        self.staff = _make_user("a4_staff", is_staff=True, email="a4_staff@example.edu")
        self.group = ArchiveGroup.objects.create(name="A4 Group", is_active=True)
        GroupMembership.objects.create(user=self.user, group=self.group, role=GroupMembership.Role.EDITOR)

    def test_oidc_pkce_jwks_claims_isolation_and_concurrent_integrity_error(self):
        priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pub_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv_key.public_key()))
        pub_jwk.update({"kid": "a4-kid-1", "use": "sig", "alg": "RS256"})
        jwks_payload = {"keys": [pub_jwk]}

        now_ts = int(time.time())
        id_claims = {
            "iss": "https://idp.a4.edu",
            "aud": "cid-a4",
            "sub": "sub-a4-1",
            "nonce": "nonce-a4",
            "email": "a4_user@example.edu",
            "email_verified": True,
            "exp": now_ts + 300,
            "nbf": now_ts - 10,
        }
        id_tok = jwt.encode(id_claims, priv_key, algorithm="RS256", headers={"kid": "a4-kid-1"})

        class _Resp:
            def __init__(self, body: bytes):
                self._body = body

            def read(self, _n=None):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _url_dispatch(req_obj, timeout=10):
            url = getattr(req_obj, "full_url", str(req_obj))
            if url.endswith("/jwks"):
                return _Resp(json.dumps(jwks_payload).encode())
            if url.endswith("/userinfo"):
                # Attempt to overwrite core claims (iss, aud, email_verified, preferred_username)
                return _Resp(
                    json.dumps(
                        {
                            "sub": "sub-a4-1",
                            "iss": "https://evil.attacker",
                            "aud": "evil-aud",
                            "email_verified": False,
                            "name": "Alice Researcher",
                        }
                    ).encode()
                )
            raise AssertionError(url)

        with (
            override_settings(
                AUTH_OIDC_ENABLED=True,
                OIDC_ISSUER="https://idp.a4.edu",
                OIDC_CLIENT_ID="cid-a4",
                OIDC_AUTHORIZE_URL="https://idp.a4.edu/auth",
                OIDC_TOKEN_URL="https://idp.a4.edu/token",
                OIDC_USERINFO_URL="https://idp.a4.edu/userinfo",
                OIDC_JWKS_URI="https://idp.a4.edu/jwks",
            ),
            patch("library.services.oidc_ldap.urlopen", side_effect=_url_dispatch),
        ):
            # Missing id_token rejected (cannot skip nonce)
            with self.assertRaises(oidc_svc.OIDCAuthError):
                oidc_svc.fetch_oidc_claims({"access_token": "at"}, expected_nonce="nonce-a4")

            # Valid RS256 id_token + userinfo cannot overwrite core claims
            merged = oidc_svc.fetch_oidc_claims(
                {"id_token": id_tok, "access_token": "at"},
                expected_nonce="nonce-a4",
            )
            self.assertEqual(merged["iss"], "https://idp.a4.edu")
            self.assertEqual(merged["aud"], "cid-a4")
            self.assertTrue(merged["email_verified"])
            self.assertEqual(merged["name"], "Alice Researcher")

            # Wrong issuer / audience / expired / nbf future rejected
            for bad_override in (
                {"iss": "https://wrong.idp"},
                {"aud": "wrong-client"},
                {"exp": now_ts - 60},
                {"nbf": now_ts + 300},
            ):
                bad_tok = jwt.encode(
                    {**id_claims, **bad_override}, priv_key, algorithm="RS256", headers={"kid": "a4-kid-1"}
                )
                with self.assertRaises(oidc_svc.OIDCAuthError):
                    oidc_svc.fetch_oidc_claims({"id_token": bad_tok}, expected_nonce="nonce-a4")

        # _sanitize_username_candidate preserves + . - _ @ and replaces disallowed chars
        self.assertEqual(oidc_svc._sanitize_username_candidate("alice+lab_1@test.edu"), "alice+lab_1@test.edu")
        self.assertEqual(oidc_svc._sanitize_username_candidate("alice/bob:1-2"), "alice_bob_1-2")

        # Concurrent IntegrityError when creating ExternalIdentity returns existing active user
        ExternalIdentity.objects.create(
            provider="oidc",
            issuer="https://idp.a4.edu",
            subject="race-sub",
            user=self.user,
        )
        with (
            override_settings(OIDC_AUTO_LINK_VERIFIED_EMAIL=True, OIDC_AUTO_CREATE_USER=False),
            patch.object(
                ExternalIdentity.objects,
                "filter",
                side_effect=[
                    ExternalIdentity.objects.none(),
                    ExternalIdentity.objects.filter(provider="oidc", issuer="https://idp.a4.edu", subject="race-sub"),
                ],
            ),
            patch.object(ExternalIdentity.objects, "create", side_effect=IntegrityError("dup")),
        ):
            resolved = oidc_svc.resolve_oidc_user(
                {
                    "iss": "https://idp.a4.edu",
                    "sub": "race-sub",
                    "email": "a4_user@example.edu",
                    "email_verified": True,
                }
            )
        self.assertEqual(resolved, self.user)

    def test_ldap_starttls_ca_search_then_bind_and_partial_ber_recv(self):
        # Empty password rejected without network I/O
        with (
            override_settings(AUTH_LDAP_ENABLED=True, LDAP_SERVER_URL="ldap://ldap.example.edu"),
            patch("library.services.oidc_ldap.socket.create_connection") as mock_conn,
        ):
            self.assertIsNone(oidc_svc.authenticate_ldap("a4_user", ""))
        mock_conn.assert_not_called()

        # _recv_ldap_message reassembles 1-byte/2-byte partial TLV TCP chunks
        full_pkt = b"\x30\x0c\x02\x01\x01\x61\x07\x0a\x01\x00\x04\x00\x04\x00"
        partial_sock = MagicMock()
        partial_sock.recv.side_effect = [full_pkt[i : i + 2] for i in range(0, len(full_pkt), 2)]
        self.assertEqual(oidc_svc._recv_ldap_message(partial_sock), full_pkt)

        # ldap3 search-then-bind: 0 or >1 match rejected, 1 match binds with StartTLS + CA
        def _run_ldap3_search(entries_dns: list[str], *, use_starttls: bool = True):
            svc_conn = MagicMock()
            svc_conn.bind.return_value = True
            svc_conn.start_tls.return_value = True
            svc_conn.entries = [SimpleNamespace(entry_dn=dn) for dn in entries_dns]
            user_conn = MagicMock()
            user_conn.bind.return_value = True
            user_conn.start_tls.return_value = True
            fake_ldap3 = SimpleNamespace(
                Server=MagicMock(),
                Tls=MagicMock(),
                Connection=MagicMock(side_effect=[svc_conn, user_conn]),
                SIMPLE="SIMPLE",
                SUBTREE="SUBTREE",
            )
            with (
                override_settings(
                    AUTH_LDAP_ENABLED=True,
                    LDAP_SERVER_URL="ldap://ldap.example.edu:389",
                    LDAP_STARTTLS=use_starttls,
                    LDAP_CA_CERT_FILE="/etc/ssl/certs/ca.pem",
                    LDAP_BIND_DN="cn=svc,dc=example,dc=edu",
                    LDAP_BIND_PASSWORD="svc-secret",
                    LDAP_USER_SEARCH_BASE="ou=users,dc=example,dc=edu",
                    LDAP_USER_SEARCH_FILTER="(uid={username})",
                ),
                patch.dict("sys.modules", {"ldap3": fake_ldap3}),
            ):
                res = oidc_svc.authenticate_ldap("a4_user", "user-pass")
            return res, fake_ldap3, svc_conn, user_conn

        res_zero, _, _, _ = _run_ldap3_search([])
        self.assertIsNone(res_zero)
        res_two, _, _, _ = _run_ldap3_search(["uid=u1,dc=e", "uid=u2,dc=e"])
        self.assertIsNone(res_two)
        res_one, fake_ldap3, svc_conn, user_conn = _run_ldap3_search(["uid=a4_user,ou=users,dc=example,dc=edu"])
        self.assertEqual(res_one, self.user)
        fake_ldap3.Tls.assert_called()
        svc_conn.start_tls.assert_called_once()
        user_conn.start_tls.assert_called_once()

    def test_totp_key_rotation_and_login_2fa_skips_recovery_on_6_digits(self):
        secret = totp_svc.generate_totp_secret()
        with override_settings(TOTP_ENCRYPTION_KEY=""):
            legacy_cipher = totp_svc.encrypt_totp_secret(secret)

        dev = UserTOTPDevice.objects.create(user=self.user, secret_encrypted=legacy_cipher, is_confirmed=True)
        with override_settings(
            TOTP_ENCRYPTION_KEY="new-primary-key-2026",
            TOTP_ENCRYPTION_FALLBACK_KEYS=("old-key",),
            TOTP_ALLOW_SECRET_KEY_FALLBACK=True,
        ):
            self.assertEqual(totp_svc.decrypt_totp_secret(legacy_cipher), secret)
            self.assertFalse(totp_svc.is_totp_secret_encrypted_with_primary(legacy_cipher))

            call_command("rotate_totp_keys", "--dry-run")
            dev.refresh_from_db()
            self.assertEqual(dev.secret_encrypted, legacy_cipher)

            call_command("rotate_totp_keys")
            dev.refresh_from_db()
            self.assertNotEqual(dev.secret_encrypted, legacy_cipher)
            self.assertTrue(totp_svc.is_totp_secret_encrypted_with_primary(dev.secret_encrypted))
            self.assertEqual(totp_svc.decrypt_totp_secret(dev.secret_encrypted), secret)

        # login_2fa: wrong 6-digit TOTP skips PBKDF2 consume_recovery_code
        c = Client()
        sess = c.session
        sess["_pending_2fa_user_id"] = self.user.pk
        sess["_pending_2fa_expires"] = time.time() + 300
        sess.save()
        with patch("library.views.auth.consume_recovery_code") as mock_rec:
            r_6 = c.post(reverse("login_2fa"), {"code": "000000"})
        self.assertEqual(r_6.status_code, 200)
        mock_rec.assert_not_called()

    def test_xlsx_bomb_xxe_preflight_atomic_batch_and_lifecycle_notify(self):
        # 1. XXE rejected before openpyxl.load_workbook
        xxe_xlsx = _make_zip_bytes(
            {
                "[Content_Types].xml": b"<Types></Types>",
                "xl/workbook.xml": b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><workbook/>',
            }
        )
        with patch("library.services.exports.load_workbook") as mock_load:
            with self.assertRaises(ValueError):
                exports_svc.parse_bulk_metadata_upload(SimpleUploadedFile("xxe.xlsx", xxe_xlsx))
        mock_load.assert_not_called()

        # 2. High compression ratio XLSX bomb rejected before openpyxl.load_workbook
        bomb_xlsx = _make_zip_bytes(
            {
                "[Content_Types].xml": b"<Types></Types>",
                "xl/sheet1.xml": b"A" * (2 * 1024 * 1024),
            }
        )
        with (
            override_settings(UPLOAD_XLSX_MAX_ZIP_RATIO=10),
            patch("library.services.exports.load_workbook") as mock_load,
        ):
            with self.assertRaises(ValueError):
                exports_svc.parse_bulk_metadata_upload(SimpleUploadedFile("bomb.xlsx", bomb_xlsx))
        mock_load.assert_not_called()

        # 3. atomic_batch=True rollback + notify_lifecycle_changed on non-atomic apply
        m1 = Material.objects.create(
            title="Bulk1", uploaded_by=self.user, lifecycle_status=Material.LifecycleStatus.DRAFT
        )
        m2 = Material.objects.create(
            title="Bulk2", uploaded_by=self.user, lifecycle_status=Material.LifecycleStatus.DRAFT
        )
        m1.groups.add(self.group)
        m2.groups.add(self.group)

        res_rb = exports_svc.preview_and_apply_bulk_metadata(
            self.staff,
            [
                {"material_id": str(m1.pk), "lifecycle_status": "in_review"},
                {"material_id": str(m2.pk), "lifecycle_status": "invalid_status_val"},
            ],
            dry_run=False,
            atomic_batch=True,
        )
        self.assertTrue(res_rb["rolled_back"])
        self.assertEqual(res_rb["updated_count"], 0)
        m1.refresh_from_db()
        self.assertEqual(m1.lifecycle_status, Material.LifecycleStatus.DRAFT)

        with patch("library.services.notifications.notify_lifecycle_changed") as mock_notif:
            res_ok = exports_svc.preview_and_apply_bulk_metadata(
                self.staff,
                [{"material_id": str(m1.pk), "lifecycle_status": "in_review"}],
                dry_run=False,
                atomic_batch=True,
            )
        self.assertFalse(res_ok["rolled_back"])
        self.assertEqual(res_ok["updated_count"], 1)
        mock_notif.assert_called_once()

    def test_tar_bomb_early_stop_and_clamav_fail_closed_and_ooxml_vectors(self):
        # 1. TAR bomb early-stop inside `for member in tf:` loop
        tar_bytes = _make_tar_gz_bytes(
            {
                "a.txt": b"ok",
                "bomb.bin": b"B" * (256 * 1024),
                "never_seen.txt": b"should not reach",
            }
        )
        ff = SimpleUploadedFile("bomb.tar.gz", tar_bytes)
        with patch("library.services.archives.archive_limits", return_value=(100, 512 * 1024, 128 * 1024, 50)):
            report = archives_svc._inspect_tar_archive(ff, "tar.gz", max_entries=100)
        paths = [e["path"] for e in report["entries"]]
        self.assertIn("bomb.bin", paths)
        self.assertNotIn("never_seen.txt", paths)
        self.assertTrue(all(not e["is_safe"] for e in report["entries"]))

        # 2. CLAMAV_FAIL_CLOSED=True -> blocked; CLAMAV_FAIL_CLOSED=False -> error + warning (never clean)
        with (
            override_settings(CLAMAV_HOST="clamav.internal", CLAMAV_FAIL_CLOSED=True),
            patch("library.services.content_security._scan_clamav_instream", return_value=("error", "")),
        ):
            res_closed = sec_svc.scan_file_content_security(b"hello", filename="a.txt")
        self.assertEqual(res_closed["risk_level"], "blocked")
        self.assertEqual(res_closed["clamav_status"], "error")

        with (
            override_settings(CLAMAV_HOST="clamav.internal", CLAMAV_FAIL_CLOSED=False),
            patch("library.services.content_security._scan_clamav_instream", return_value=("error", "")),
        ):
            res_open = sec_svc.scan_file_content_security(b"hello", filename="a.txt")
        self.assertEqual(res_open["risk_level"], "warning")
        self.assertEqual(res_open["clamav_status"], "error")

        # 3. scan_truncated & skipped_size_limit when size > _MAX_SCAN_BYTES
        with patch.object(sec_svc, "_MAX_SCAN_BYTES", 8):
            res_trunc = sec_svc.scan_file_content_security(b"0123456789ABCDEF", filename="big.txt")
        self.assertTrue(res_trunc["scan_truncated"])
        self.assertTrue(res_trunc["skipped_size_limit"])

        # 4. OOXML xl/macrosheets/ and embeddings/ detection
        for vec in ("xl/macrosheets/sheet1.xml", "xl/embeddings/oleObject1.bin"):
            z_vec = _make_zip_bytes({"[Content_Types].xml": b"<Types/>", vec: b"payload"})
            res_vec = sec_svc.scan_file_content_security(z_vec, filename="doc.xlsx")
            self.assertTrue(res_vec["has_macro"], f"Failed to detect macro vector {vec}")
            self.assertEqual(res_vec["risk_level"], "warning")


class A5ExternalShareSecurityTests(TestCase):
    """A5: External share full-hash passcode session marker, bounded 600s max_views=1 grants, and 404 concealment."""

    def setUp(self):
        cache.clear()
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=Path(self._tmp_dir.name))
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.owner = _make_user("a5_owner")
        self.group = ArchiveGroup.objects.create(name="A5 Share Group", is_active=True, allow_external_share=True)
        GroupMembership.objects.create(user=self.owner, group=self.group, role=GroupMembership.Role.MANAGER)
        self.mat = Material.objects.create(title="A5 Shared PDF", uploaded_by=self.owner)
        self.mat.groups.add(self.group)
        pdf_bytes = _make_pdf_bytes()
        ver = MaterialVersion.objects.create(
            material=self.mat,
            version_number=1,
            original_file=SimpleUploadedFile("shared.pdf", pdf_bytes, content_type="application/pdf"),
            original_name="shared.pdf",
            extension=".pdf",
            file_size=len(pdf_bytes),
            status=MaterialVersion.Status.READY,
            created_by=self.owner,
        )
        self.mat.current_version = ver
        self.mat.save(update_fields=["current_version"])

    def test_passcode_change_invalidates_unlocked_session_and_grant(self):
        link, raw_tok = create_external_share_link(
            material=self.mat,
            created_by=self.owner,
            passcode="PassA123",
            max_views=5,
            allow_download=True,
        )
        anon = Client()
        r_unlock = anon.post(reverse("share_public", args=[raw_tok]), {"passcode": "PassA123"})
        self.assertEqual(r_unlock.status_code, 302)
        self.assertEqual(anon.get(reverse("share_public", args=[raw_tok])).status_code, 200)

        # Change passcode (PBKDF2 prefix "pbkdf2_sha256$10" stays identical, full hash changes)
        from django.contrib.auth.hashers import make_password

        link.passcode_hash = make_password("PassB456")
        link.save(update_fields=["passcode_hash"])

        # Unlocked session and grant are invalidated -> must prompt passcode again (cannot download/preview)
        r_after = anon.get(reverse("share_public", args=[raw_tok]))
        self.assertEqual(r_after.status_code, 200)
        self.assertContains(r_after, 'name="passcode"')
        r_dl_after = anon.get(reverse("share_public", args=[raw_tok]), {"download": "1"})
        self.assertEqual(r_dl_after.status_code, 200)
        self.assertContains(r_dl_after, 'name="passcode"')

    def test_max_views_1_landing_multi_preview_single_download_and_600s_ttl(self):
        link, raw_tok = create_external_share_link(
            material=self.mat,
            created_by=self.owner,
            max_views=1,
            allow_download=True,
        )
        url = reverse("share_public", args=[raw_tok])

        # Flow A: landing -> multiple ?preview=1 -> 1 ?download=1 -> second ?download=1 returns 404
        c1 = Client()
        r_land = c1.get(url)
        self.assertEqual(r_land.status_code, 200)
        link.refresh_from_db()
        self.assertEqual(link.view_count, 1)

        for _ in range(3):
            r_prev = c1.get(url, {"preview": "1"})
            self.assertEqual(r_prev.status_code, 200)
        r_dl_1 = c1.get(url, {"download": "1"})
        self.assertEqual(r_dl_1.status_code, 200)
        r_dl_2 = c1.get(url, {"download": "1"})
        self.assertEqual(r_dl_2.status_code, 404)

        # Flow B: direct ?download=1 -> second ?download=1 returns 404
        link2, raw_tok2 = create_external_share_link(
            material=self.mat,
            created_by=self.owner,
            max_views=1,
            allow_download=True,
        )
        url2 = reverse("share_public", args=[raw_tok2])
        c2 = Client()
        self.assertEqual(c2.get(url2, {"download": "1"}).status_code, 200)
        link2.refresh_from_db()
        self.assertEqual(link2.view_count, 1)
        self.assertEqual(c2.get(url2, {"download": "1"}).status_code, 404)

        # Flow C: 600s TTL expiry -> after 601s, preview returns 404
        link3, raw_tok3 = create_external_share_link(
            material=self.mat,
            created_by=self.owner,
            max_views=1,
            allow_download=True,
        )
        url3 = reverse("share_public", args=[raw_tok3])
        c3 = Client()
        t0 = 1_700_000_000.0
        with patch("library.views.shares.time.time", return_value=t0):
            self.assertEqual(c3.get(url3).status_code, 200)
            self.assertEqual(c3.get(url3, {"preview": "1"}).status_code, 200)
        with patch("library.views.shares.time.time", return_value=t0 + 601.0):
            self.assertEqual(c3.get(url3, {"preview": "1"}).status_code, 404)
            self.assertEqual(c3.get(url3, {"download": "1"}).status_code, 404)
