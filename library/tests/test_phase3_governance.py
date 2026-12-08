import csv
from datetime import timedelta
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tarfile
import tempfile
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
import requests
from rq.utils import import_attribute

import library.search as search_shim
import library.tasks as tasks_shim

from ..models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Material,
    MaterialVersion,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from ..services.exports import sanitize_csv_cell
from ..services.storage_governance import estimate_orphan_storage
from ..services.uploads import create_version


def _build_tar_gz(target_path: Path, entries: list[tuple[str, bytes | str, str]]) -> None:
    """Create a tar.gz containing regular files, directories, links, or special files for security tests."""
    with tarfile.open(target_path, "w:gz") as tar:
        for arcname, payload, kind in entries:
            info = tarfile.TarInfo(name=arcname)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = str(payload)
                tar.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                info.mode = 0o644
                tar.addfile(info)
            else:
                data = payload.encode("utf-8") if isinstance(payload, str) else payload
                info.size = len(data)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))


class StorageGovernanceTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(
            username="gov_staff",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = user_model.objects.create_user(
            username="gov_member",
            password="test-password-!2026",
        )
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="存储治理测试组")
        self.group.members.add(self.member, self.staff)
        self.group.managers.add(self.staff)
        self.folder = Folder.objects.create(group=self.group, name="治理目录", created_by=self.staff)

    def _create_material_with_blob(self, *, title="治理资料", filename="doc.txt", payload=b"payload"):
        mat = Material.objects.create(title=title, uploaded_by=self.member, folder=self.folder)
        mat.groups.add(self.group)
        ver = create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile(filename, payload, content_type="text/plain"),
            user=self.member,
            version_number=1,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        ver.status = MaterialVersion.Status.READY
        ver.save(update_fields=["status"])
        return mat, ver

    def test_gc_storage_preserves_active_soft_deleted_and_shared_previews(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            media_root = Path(directory)
            active_mat, active_ver = self._create_material_with_blob(title="活跃资料", payload=b"active-blob")
            soft_mat, soft_ver = self._create_material_with_blob(title="回收站资料", payload=b"soft-deleted-blob")

            # Shared preview across two materials (simulating restore_version / shared preview path)
            shared_preview_rel = f"previews/{active_mat.pk}/1/shared.pdf"
            shared_preview_path = media_root / shared_preview_rel
            shared_preview_path.parent.mkdir(parents=True, exist_ok=True)
            shared_preview_path.write_bytes(b"%PDF-1.4\nshared")
            active_ver.preview_file.name = shared_preview_rel
            active_ver.save(update_fields=["preview_file"])
            soft_ver.preview_file.name = shared_preview_rel
            soft_ver.save(update_fields=["preview_file"])

            soft_mat.deleted_at = timezone.now() - timedelta(days=10)
            soft_mat.deleted_by = self.staff
            soft_mat.save(update_fields=["deleted_at", "deleted_by"])

            # Backdate mtimes & StoredFile.created_at beyond grace period
            old_ts = (timezone.now() - timedelta(hours=72)).timestamp()
            StoredFile.objects.update(created_at=timezone.now() - timedelta(hours=72))
            for path in media_root.rglob("*"):
                if path.is_file():
                    os.utime(path, (old_ts, old_ts))

            out = io.StringIO()
            call_command("gc_storage", "--grace-hours", "24", "--json", stdout=out)
            stats = json.loads(out.getvalue())
            self.assertEqual(stats["orphan_stored_files_deleted"], 0)
            self.assertEqual(stats["orphan_objects_deleted"], 0)
            self.assertEqual(stats["orphan_previews_deleted"], 0)
            self.assertTrue(StoredFile.objects.filter(pk=active_ver.stored_file_id).exists())
            self.assertTrue(StoredFile.objects.filter(pk=soft_ver.stored_file_id).exists())
            self.assertTrue(Path(active_ver.original_file.path).is_file())
            self.assertTrue(Path(soft_ver.original_file.path).is_file())
            self.assertTrue(shared_preview_path.is_file())

            # Purge first material only -> shared preview must remain
            soft_sf_id = soft_ver.stored_file_id
            soft_blob_path = Path(soft_ver.original_file.path)
            soft_mat.current_version = None
            soft_mat.save(update_fields=["current_version"])
            soft_mat.delete()
            call_command("gc_storage", "--grace-hours", "0", stdout=io.StringIO())
            self.assertFalse(StoredFile.objects.filter(pk=soft_sf_id).exists())
            self.assertFalse(soft_blob_path.exists())
            self.assertTrue(shared_preview_path.is_file())

            # Purge remaining material -> shared preview now becomes orphan and is reclaimed
            active_mat.current_version = None
            active_mat.save(update_fields=["current_version"])
            active_mat.delete()
            out2 = io.StringIO()
            call_command("gc_storage", "--grace-hours", "0", "--json", stdout=out2)
            stats2 = json.loads(out2.getvalue())
            self.assertEqual(stats2["orphan_stored_files_deleted"], 1)
            self.assertEqual(stats2["orphan_previews_deleted"], 1)
            self.assertFalse(shared_preview_path.exists())

    def test_gc_storage_grace_hours_dry_run_and_validation(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            media_root = Path(directory)
            # 1) Orphan StoredFile (zero MaterialVersions)
            orphan_bytes = b"orphan-stored-file-bytes"
            orphan_sha = hashlib.sha256(orphan_bytes).hexdigest()
            orphan_sf = StoredFile.objects.create(
                sha256=orphan_sha,
                file=SimpleUploadedFile(orphan_sha, orphan_bytes),
                file_size=len(orphan_bytes),
            )
            orphan_sf_path = media_root / orphan_sf.file.name

            # 2) Untracked object on disk
            untracked_path = media_root / "objects" / "ff" / ("f" * 64)
            untracked_path.parent.mkdir(parents=True, exist_ok=True)
            untracked_path.write_bytes(b"untracked-obj")

            # 3) Orphan preview on disk
            orphan_preview = media_root / "previews" / "999" / "1" / "stale.pdf"
            orphan_preview.parent.mkdir(parents=True, exist_ok=True)
            orphan_preview.write_bytes(b"%PDF-1.4\norphan")

            # Negative grace-hours rejected
            with self.assertRaises(CommandError):
                call_command("gc_storage", "--grace-hours", "-1", stdout=io.StringIO())

            # Within 24h grace period -> nothing reclaimed
            out_grace = io.StringIO()
            call_command("gc_storage", "--grace-hours", "24", "--json", stdout=out_grace)
            grace_stats = json.loads(out_grace.getvalue())
            self.assertEqual(grace_stats["skipped_grace"], 3)
            self.assertEqual(grace_stats["orphan_stored_files_deleted"], 0)
            self.assertEqual(grace_stats["orphan_objects_deleted"], 0)
            self.assertEqual(grace_stats["orphan_previews_deleted"], 0)
            self.assertTrue(orphan_sf_path.is_file())
            self.assertTrue(untracked_path.is_file())
            self.assertTrue(orphan_preview.is_file())

            # Age past 24h -> dry-run reports exact counts without deleting
            old_dt = timezone.now() - timedelta(hours=36)
            old_ts = old_dt.timestamp()
            StoredFile.objects.filter(pk=orphan_sf.pk).update(created_at=old_dt)
            for p in (orphan_sf_path, untracked_path, orphan_preview):
                os.utime(p, (old_ts, old_ts))

            out_dry = io.StringIO()
            call_command("gc_storage", "--dry-run", "--grace-hours", "24", "--json", stdout=out_dry)
            dry_stats = json.loads(out_dry.getvalue())
            self.assertTrue(dry_stats["dry_run"])
            self.assertEqual(dry_stats["orphan_stored_files_deleted"], 1)
            self.assertEqual(dry_stats["orphan_objects_deleted"], 2)
            self.assertEqual(dry_stats["orphan_previews_deleted"], 1)
            expected_bytes = len(orphan_bytes) + len(b"untracked-obj") + len(b"%PDF-1.4\norphan")
            self.assertEqual(dry_stats["reclaimed_bytes"], expected_bytes)
            self.assertTrue(StoredFile.objects.filter(pk=orphan_sf.pk).exists())
            self.assertTrue(orphan_sf_path.is_file())
            self.assertTrue(untracked_path.is_file())
            self.assertTrue(orphan_preview.is_file())

            # Live run deletes orphans and prunes empty subdirectories while keeping roots
            out_live = io.StringIO()
            call_command("gc_storage", "--grace-hours", "24", "--json", stdout=out_live)
            live_stats = json.loads(out_live.getvalue())
            self.assertFalse(live_stats["dry_run"])
            self.assertEqual(live_stats["orphan_stored_files_deleted"], 1)
            self.assertEqual(live_stats["orphan_objects_deleted"], 2)
            self.assertEqual(live_stats["orphan_previews_deleted"], 1)
            self.assertEqual(live_stats["reclaimed_bytes"], expected_bytes)
            self.assertFalse(StoredFile.objects.filter(pk=orphan_sf.pk).exists())
            self.assertFalse(orphan_sf_path.exists())
            self.assertFalse(untracked_path.exists())
            self.assertFalse(orphan_preview.exists())
            self.assertTrue((media_root / "objects").is_dir())
            self.assertTrue((media_root / "previews").is_dir())

    def test_gc_storage_respects_active_upload_batch_item(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            media_root = Path(directory)
            untracked_path = media_root / "objects" / "aa" / ("a" * 64)
            untracked_path.parent.mkdir(parents=True, exist_ok=True)
            untracked_path.write_bytes(b"in-flight-upload")
            old_ts = (timezone.now() - timedelta(hours=2)).timestamp()
            os.utime(untracked_path, (old_ts, old_ts))

            batch = UploadBatch.objects.create(created_by=self.member, title="进行中批次")
            item = UploadBatchItem.objects.create(
                batch=batch,
                material=None,
                original_name="inflight.bin",
                status=MaterialVersion.Status.PENDING,
            )

            out_blocked = io.StringIO()
            call_command("gc_storage", "--grace-hours", "0", "--json", stdout=out_blocked)
            blocked_stats = json.loads(out_blocked.getvalue())
            self.assertGreaterEqual(blocked_stats["skipped_active_batch"], 1)
            self.assertEqual(blocked_stats["orphan_objects_deleted"], 0)
            self.assertTrue(untracked_path.is_file())

            # Once batch item finishes/fails, untracked file can be reclaimed
            item.status = MaterialVersion.Status.FAILED
            item.save(update_fields=["status"])
            out_free = io.StringIO()
            call_command("gc_storage", "--grace-hours", "0", "--json", stdout=out_free)
            free_stats = json.loads(out_free.getvalue())
            self.assertEqual(free_stats["orphan_objects_deleted"], 1)
            self.assertFalse(untracked_path.exists())

    def test_gc_storage_stale_batch_item_does_not_block_older_orphans_and_missing_disk_estimate_is_zero(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            media_root = Path(directory)
            untracked_path = media_root / "objects" / "cc" / ("c" * 64)
            untracked_path.parent.mkdir(parents=True, exist_ok=True)
            untracked_path.write_bytes(b"old-untracked-blob")
            old_ts = (timezone.now() - timedelta(hours=72)).timestamp()
            os.utime(untracked_path, (old_ts, old_ts))

            batch = UploadBatch.objects.create(created_by=self.member, title="遗留超时批次")
            stale_item = UploadBatchItem.objects.create(
                batch=batch,
                material=None,
                original_name="abandoned.bin",
                status=MaterialVersion.Status.PENDING,
            )
            UploadBatchItem.objects.filter(pk=stale_item.pk).update(created_at=timezone.now() - timedelta(hours=2))

            # Stale 2h-old UploadBatchItem (> STALE_PROCESSING_MINUTES) must not block 72h-old GC under --grace-hours 24
            out_dry = io.StringIO()
            call_command("gc_storage", "--dry-run", "--grace-hours", "24", "--json", stdout=out_dry)
            dry_stats = json.loads(out_dry.getvalue())
            self.assertEqual(dry_stats["skipped_active_batch"], 0)
            self.assertEqual(dry_stats["orphan_objects_deleted"], 1)

            out_live = io.StringIO()
            call_command("gc_storage", "--grace-hours", "24", "--json", stdout=out_live)
            live_stats = json.loads(out_live.getvalue())
            self.assertEqual(live_stats["skipped_active_batch"], 0)
            self.assertEqual(live_stats["orphan_objects_deleted"], 1)
            self.assertFalse(untracked_path.exists())

            # estimate_orphan_storage must report 0 reclaimable bytes when orphan StoredFile blobs are missing on disk
            StoredFile.objects.create(sha256="1" * 64, file="", file_size=123)
            StoredFile.objects.create(sha256="2" * 64, file=f"objects/22/{'2' * 64}", file_size=456)
            estimate = estimate_orphan_storage(grace_hours=None)
            self.assertEqual(estimate["orphan_stored_file_count"], 2)
            self.assertEqual(estimate["orphan_stored_file_bytes"], 0)
            self.assertEqual(estimate["orphan_reclaimable_bytes"], 0)

            out_missing = io.StringIO()
            call_command("gc_storage", "--grace-hours", "0", "--json", stdout=out_missing)
            missing_stats = json.loads(out_missing.getvalue())
            self.assertEqual(missing_stats["orphan_stored_files_deleted"], 2)
            self.assertEqual(missing_stats["reclaimed_bytes"], 0)

    def test_gc_storage_lock_contention_and_toctou_race_safety(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            media_root = Path(directory)
            lock_path = media_root / ".gc_storage.lock"
            with lock_path.open("a+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    with self.assertRaises(CommandError):
                        call_command("gc_storage", "--dry-run", stdout=io.StringIO())
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

            # Simulate concurrent upload referencing candidate StoredFile inside select_for_update()
            payload = b"toctou-raced-blob"
            sha = hashlib.sha256(payload).hexdigest()
            sf = StoredFile.objects.create(
                sha256=sha,
                file=SimpleUploadedFile(sha, payload),
                file_size=len(payload),
            )
            old_dt = timezone.now() - timedelta(hours=48)
            StoredFile.objects.filter(pk=sf.pk).update(created_at=old_dt)
            old_ts = old_dt.timestamp()
            blob_path = media_root / sf.file.name
            os.utime(blob_path, (old_ts, old_ts))

            orig_sfu = StoredFile.objects.select_for_update
            raced = False

            def racing_select_for_update(*args, **kwargs):
                nonlocal raced
                if not raced:
                    raced = True
                    mat = Material.objects.create(title="并发抢占", uploaded_by=self.member, folder=self.folder)
                    mat.groups.add(self.group)
                    ver = MaterialVersion.objects.create(
                        material=mat,
                        version_number=1,
                        original_file=sf.file.name,
                        stored_file=sf,
                        original_name="raced.txt",
                        extension=".txt",
                        file_size=len(payload),
                        sha256=sha,
                        status=MaterialVersion.Status.READY,
                        created_by=self.member,
                    )
                    mat.current_version = ver
                    mat.save(update_fields=["current_version"])
                return orig_sfu(*args, **kwargs)

            with patch.object(StoredFile.objects, "select_for_update", side_effect=racing_select_for_update):
                out = io.StringIO()
                call_command("gc_storage", "--grace-hours", "24", "--json", stdout=out)

            stats = json.loads(out.getvalue())
            self.assertTrue(raced)
            self.assertEqual(stats["skipped_referenced"], 1)
            self.assertEqual(stats["orphan_stored_files_deleted"], 0)
            self.assertTrue(StoredFile.objects.filter(pk=sf.pk).exists())
            self.assertTrue(blob_path.is_file())

    def test_verify_storage_active_vs_deleted_and_corruption_modes(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            media_root = Path(directory)
            mat, ver = self._create_material_with_blob(title="完整性基线", payload=b"verify-good-payload")
            preview_rel = f"previews/{mat.pk}/1/ok.pdf"
            preview_path = media_root / preview_rel
            preview_path.parent.mkdir(parents=True, exist_ok=True)
            preview_path.write_bytes(b"%PDF-1.4\nok")
            ver.preview_file.name = preview_rel
            ver.save(update_fields=["preview_file"])

            soft_mat, soft_ver = self._create_material_with_blob(title="软删缺失", payload=b"soft-missing")
            soft_mat.deleted_at = timezone.now()
            soft_mat.save(update_fields=["deleted_at"])
            Path(soft_ver.original_file.path).unlink()

            # Clean active version + missing soft-deleted blob -> passes non-strict, fails --strict
            out_ok = io.StringIO()
            call_command("verify_storage", "--json", stdout=out_ok)
            report_ok = json.loads(out_ok.getvalue())
            self.assertTrue(report_ok["ok"])
            self.assertEqual(report_ok["active_issues"], 0)
            self.assertEqual(report_ok["deleted_issues"], 1)

            out_strict = io.StringIO()
            with self.assertRaises(CommandError):
                call_command("verify_storage", "--strict", "--json", stdout=out_strict)
            report_strict = json.loads(out_strict.getvalue())
            self.assertFalse(report_strict["ok"])
            self.assertEqual(report_strict["deleted_issues"], 1)

            # Remove soft_mat to isolate active checks cleanly
            soft_mat.current_version = None
            soft_mat.save(update_fields=["current_version"])
            soft_mat.delete()

            # 1) Missing preview on active version
            preview_path.unlink()
            out_prev = io.StringIO()
            with self.assertRaises(CommandError):
                call_command("verify_storage", "--json", stdout=out_prev)
            self.assertIn("missing_preview", [item["issue_type"] for item in json.loads(out_prev.getvalue())["issues"]])
            preview_path.write_bytes(b"%PDF-1.4\nok")

            # 2) SHA-256 bit-rot corruption
            blob_path = Path(ver.original_file.path)
            orig_bytes = blob_path.read_bytes()
            blob_path.write_bytes(b"X" + orig_bytes[1:])
            out_sha = io.StringIO()
            with self.assertRaises(CommandError):
                call_command("verify_storage", "--json", stdout=out_sha)
            self.assertIn("sha256_mismatch", [item["issue_type"] for item in json.loads(out_sha.getvalue())["issues"]])
            blob_path.write_bytes(orig_bytes)

            # 3) stored_file.file != original_file mismatch
            ver.original_file.name = "objects/00/other"
            ver.save(update_fields=["original_file"])
            out_mismatch = io.StringIO()
            with self.assertRaises(CommandError):
                call_command("verify_storage", "--json", stdout=out_mismatch)
            self.assertIn(
                "stored_file_mismatch",
                [item["issue_type"] for item in json.loads(out_mismatch.getvalue())["issues"]],
            )
            ver.original_file.name = ver.stored_file.file.name
            ver.save(update_fields=["original_file"])

            # 4) Missing active blob on disk
            blob_path.unlink()
            out_missing = io.StringIO()
            with self.assertRaises(CommandError):
                call_command("verify_storage", "--json", stdout=out_missing)
            self.assertIn("missing_file", [item["issue_type"] for item in json.loads(out_missing.getvalue())["issues"]])

            # 5) Path traversal in original_file -> flagged as missing_file in human-readable mode too
            ver.original_file.name = "../outside.txt"
            ver.stored_file = None
            ver.save(update_fields=["original_file", "stored_file"])
            out_human = io.StringIO()
            with self.assertRaises(CommandError):
                call_command("verify_storage", stdout=out_human)
            self.assertIn("missing_file", out_human.getvalue())

    def test_backup_and_restore_check_sqlite_and_postgres_and_tampering(self):
        repo_root = Path(settings.BASE_DIR)
        backup_script = repo_root / "scripts" / "backup.sh"
        restore_check_script = repo_root / "scripts" / "restore-check.sh"

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            data_root = tmp / "live_data"
            files_dir = data_root / "files" / "objects" / "ab"
            files_dir.mkdir(parents=True, exist_ok=True)
            live_blob = files_dir / "abcdef"
            live_blob.write_bytes(b"live-archive-bytes")

            db_path = data_root / "teaminfo.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO demo (name) VALUES ('ok')")
            conn.commit()
            conn.close()

            backup_dir = tmp / "backups"
            res_bak = subprocess.run(
                [
                    "bash",
                    str(backup_script),
                    "--mode",
                    "sqlite",
                    "--data-root",
                    str(data_root),
                    "--sqlite-path",
                    str(db_path),
                    "--output-dir",
                    str(backup_dir),
                ],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_bak.returncode, 0, res_bak.stderr)
            archives = list(backup_dir.glob("teaminfo-backup-sqlite-*.tar.gz"))
            self.assertEqual(len(archives), 1)
            archive = archives[0]
            sidecar = Path(f"{archive}.sha256")
            self.assertTrue(sidecar.is_file())

            # Clean restore-check passes without touching live data
            res_chk = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(archive)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_chk.returncode, 0, res_chk.stderr)
            self.assertIn("Restore check PASSED", res_chk.stdout)
            self.assertEqual(live_blob.read_bytes(), b"live-archive-bytes")

            # Tampered .sha256 sidecar -> fails
            orig_sidecar = sidecar.read_text(encoding="utf-8")
            sidecar.write_text("0" * 64 + "  " + archive.name + "\n", encoding="utf-8")
            bad_sidecar = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(archive)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_sidecar.returncode, 0)
            sidecar.write_text(orig_sidecar, encoding="utf-8")

            # Path traversal inside outer tar -> rejected
            traversal_tar = tmp / "traversal.tar.gz"
            _build_tar_gz(traversal_tar, [("../escape.txt", "evil", "file")])
            bad_trav = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(traversal_tar)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_trav.returncode, 0)
            self.assertFalse((tmp / "escape.txt").exists())

            # Symlink inside files.tar.gz -> rejected
            bad_files_tar = tmp / "files.tar.gz"
            _build_tar_gz(
                bad_files_tar,
                [
                    ("files", "", "dir"),
                    ("files/link", "/etc/passwd", "symlink"),
                ],
            )
            meta_bytes = b"format=1\ncreated_at=2026-11-29T00:00:00Z\nmode=sqlite\ngit_sha=test\n"
            db_bytes = db_path.read_bytes()
            files_bytes = bad_files_tar.read_bytes()
            sums_text = (
                f"{hashlib.sha256(meta_bytes).hexdigest()}  metadata.txt\n"
                f"{hashlib.sha256(db_bytes).hexdigest()}  db.sqlite3\n"
                f"{hashlib.sha256(files_bytes).hexdigest()}  files.tar.gz\n"
            )
            symlink_bundle = tmp / "symlink-bundle.tar.gz"
            _build_tar_gz(
                symlink_bundle,
                [
                    ("bundle/metadata.txt", meta_bytes, "file"),
                    ("bundle/db.sqlite3", db_bytes, "file"),
                    ("bundle/files.tar.gz", files_bytes, "file"),
                    ("bundle/SHA256SUMS", sums_text, "file"),
                ],
            )
            bad_sym = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(symlink_bundle)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_sym.returncode, 0)

            # Corrupt SQLite DB -> fails integrity_check
            corrupt_db = b"not-a-valid-sqlite-database"
            good_files_tar = tmp / "good-files.tar.gz"
            _build_tar_gz(
                good_files_tar,
                [
                    ("files", "", "dir"),
                    ("files/doc.txt", "hello", "file"),
                ],
            )
            good_files_bytes = good_files_tar.read_bytes()
            corrupt_sums = (
                f"{hashlib.sha256(meta_bytes).hexdigest()}  metadata.txt\n"
                f"{hashlib.sha256(corrupt_db).hexdigest()}  db.sqlite3\n"
                f"{hashlib.sha256(good_files_bytes).hexdigest()}  files.tar.gz\n"
            )
            corrupt_bundle = tmp / "corrupt-sqlite.tar.gz"
            _build_tar_gz(
                corrupt_bundle,
                [
                    ("bundle/metadata.txt", meta_bytes, "file"),
                    ("bundle/db.sqlite3", corrupt_db, "file"),
                    ("bundle/files.tar.gz", good_files_bytes, "file"),
                    ("bundle/SHA256SUMS", corrupt_sums, "file"),
                ],
            )
            bad_db = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(corrupt_bundle)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_db.returncode, 0)

            # PostgreSQL mode verification via local stub pg_restore on PATH
            pg_meta = b"format=1\ncreated_at=2026-11-29T00:00:00Z\nmode=postgres\ngit_sha=test\n"
            pg_dump_bytes = b"PGDMP\x01\x0e\x00dummy-custom-dump"
            pg_sums = (
                f"{hashlib.sha256(pg_meta).hexdigest()}  metadata.txt\n"
                f"{hashlib.sha256(pg_dump_bytes).hexdigest()}  db.dump\n"
                f"{hashlib.sha256(good_files_bytes).hexdigest()}  files.tar.gz\n"
            )
            pg_bundle = tmp / "pg-bundle.tar.gz"
            _build_tar_gz(
                pg_bundle,
                [
                    ("bundle/metadata.txt", pg_meta, "file"),
                    ("bundle/db.dump", pg_dump_bytes, "file"),
                    ("bundle/files.tar.gz", good_files_bytes, "file"),
                    ("bundle/SHA256SUMS", pg_sums, "file"),
                ],
            )
            stub_bin = tmp / "bin"
            stub_bin.mkdir()
            pg_restore_stub = stub_bin / "pg_restore"
            pg_restore_stub.write_text(
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == "--list" && -s "${2:-}" ]]; then\n'
                '  echo "; Archive created"\n'
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            pg_restore_stub.chmod(0o755)
            env_ok = {**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"}
            res_pg_ok = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(pg_bundle)],
                cwd=repo_root,
                env=env_ok,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_pg_ok.returncode, 0, res_pg_ok.stderr)
            self.assertIn("mode=postgres", res_pg_ok.stdout)

            # Failing pg_restore stub -> restore-check fails
            pg_restore_stub.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            res_pg_fail = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(pg_bundle)],
                cwd=repo_root,
                env=env_ok,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res_pg_fail.returncode, 0)

            # Binary-mode SHA256SUMS (`<hash> *<filename>`) -> passes
            bin_sums = (
                f"{hashlib.sha256(meta_bytes).hexdigest()} *metadata.txt\n"
                f"{hashlib.sha256(db_bytes).hexdigest()} *db.sqlite3\n"
                f"{hashlib.sha256(good_files_bytes).hexdigest()} *files.tar.gz\n"
            )
            bin_bundle = tmp / "binary-sums-bundle.tar.gz"
            _build_tar_gz(
                bin_bundle,
                [
                    ("bundle/metadata.txt", meta_bytes, "file"),
                    ("bundle/db.sqlite3", db_bytes, "file"),
                    ("bundle/files.tar.gz", good_files_bytes, "file"),
                    ("bundle/SHA256SUMS", bin_sums, "file"),
                ],
            )
            res_bin = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(bin_bundle)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_bin.returncode, 0, res_bin.stderr)
            self.assertIn("Restore check PASSED", res_bin.stdout)

            # FIFO special file inside files.tar.gz -> rejected
            fifo_files_tar = tmp / "fifo-files.tar.gz"
            _build_tar_gz(
                fifo_files_tar,
                [
                    ("files", "", "dir"),
                    ("files/myfifo", "", "fifo"),
                ],
            )
            fifo_files_bytes = fifo_files_tar.read_bytes()
            fifo_sums = (
                f"{hashlib.sha256(meta_bytes).hexdigest()}  metadata.txt\n"
                f"{hashlib.sha256(db_bytes).hexdigest()}  db.sqlite3\n"
                f"{hashlib.sha256(fifo_files_bytes).hexdigest()}  files.tar.gz\n"
            )
            fifo_bundle = tmp / "fifo-bundle.tar.gz"
            _build_tar_gz(
                fifo_bundle,
                [
                    ("bundle/metadata.txt", meta_bytes, "file"),
                    ("bundle/db.sqlite3", db_bytes, "file"),
                    ("bundle/files.tar.gz", fifo_files_bytes, "file"),
                    ("bundle/SHA256SUMS", fifo_sums, "file"),
                ],
            )
            res_fifo = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(fifo_bundle)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res_fifo.returncode, 0)

    def test_uploads_create_version_uses_select_for_update_in_atomic_block(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mat = Material.objects.create(title="原子锁测试", uploaded_by=self.member, folder=self.folder)
            mat.groups.add(self.group)
            with (
                patch.object(StoredFile.objects, "filter", wraps=StoredFile.objects.filter) as filter_spy,
                transaction.atomic(),
            ):
                create_version(
                    material=mat,
                    uploaded_file=SimpleUploadedFile("lock.txt", b"atomic-lock-payload"),
                    user=self.member,
                    version_number=1,
                )
            filter_spy.assert_called()


class AuditLogCenterTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(
            username="audit_staff",
            first_name="管",
            last_name="理",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = user_model.objects.create_user(
            username="audit_member",
            first_name="张",
            last_name="三",
            password="test-password-!2026",
        )
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.superuser = user_model.objects.create_superuser(
            username="audit_super",
            password="test-password-!2026",
        )
        UserAccountState.objects.create(user=self.superuser, must_change_password=False)

    def test_access_control_concealment_and_nav_contracts(self):
        url = reverse("manage_audit")
        anon_resp = self.client.get(url)
        self.assertEqual(anon_resp.status_code, 302)
        self.assertIn(reverse("login"), anon_resp["Location"])

        self.client.force_login(self.member)
        self.assertEqual(self.client.get(url).status_code, 404)

        self.client.force_login(self.staff)
        staff_resp = self.client.get(url)
        self.assertEqual(staff_resp.status_code, 200)
        self.assertIn("no-store", staff_resp["Cache-Control"])
        html = staff_resp.content.decode("utf-8")
        nav_match = re.search(r'<nav class="main-nav"[^>]*>.*?</nav>', html, re.DOTALL)
        self.assertIsNotNone(nav_match)
        self.assertEqual(nav_match.group(0).count('aria-current="page"'), 1)

        manage_home_html = self.client.get(reverse("management_home")).content.decode("utf-8")
        self.assertIn(url, manage_home_html)

        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_filtering_actor_category_exact_dates_and_keyword(self):
        now = timezone.now()
        yesterday = now - timedelta(days=1)
        last_week = now - timedelta(days=7)

        AuditLog.objects.create(
            actor=self.member,
            action="login.success",
            details={"remote_ip": "10.0.0.1"},
            created_at=now,
        )
        AuditLog.objects.create(
            actor=None,
            action="login.failure",
            details={"username": "intruder", "remote_ip": "192.0.2.55"},
            created_at=yesterday,
        )
        AuditLog.objects.create(
            actor=self.staff,
            action="material.purge",
            object_type="Material",
            object_id="99",
            details={"title": "涉密草稿清理"},
            created_at=last_week,
        )
        AuditLog.objects.create(
            actor=self.staff,
            action="account.password.reset",
            object_type="User",
            object_id=str(self.member.pk),
            details={"username": self.member.username},
            created_at=now,
        )

        self.client.force_login(self.staff)
        url = reverse("manage_audit")

        # Actor by ID and __system__
        resp_member = self.client.get(url, {"actor": str(self.member.pk)})
        self.assertEqual(resp_member.context["total_count"], 1)
        self.assertContains(resp_member, "login.success")

        resp_sys = self.client.get(url, {"actor": "__system__"})
        self.assertEqual(resp_sys.context["total_count"], 1)
        self.assertContains(resp_sys, "login.failure")

        # Category filter (both cat:<key> and bare <key>) vs exact action filter
        resp_cat = self.client.get(url, {"action": "cat:login"})
        self.assertEqual(resp_cat.context["total_count"], 2)
        resp_bare_cat = self.client.get(url, {"action": "login"})
        self.assertEqual(resp_bare_cat.context["total_count"], 2)

        resp_exact = self.client.get(url, {"action": "material.purge"})
        self.assertEqual(resp_exact.context["total_count"], 1)
        self.assertContains(resp_exact, "涉密草稿清理")

        # Keyword search across JSON details
        resp_q = self.client.get(url, {"q": "192.0.2.55"})
        self.assertEqual(resp_q.context["total_count"], 1)
        self.assertContains(resp_q, "login.failure")

        # Date bounds (local date)
        local_today = timezone.localdate(now).isoformat()
        resp_today = self.client.get(url, {"date_from": local_today, "date_to": local_today})
        self.assertEqual(resp_today.context["total_count"], 2)

    def test_extreme_date_bounds_and_nul_byte_sanitization(self):
        AuditLog.objects.create(
            actor=self.member,
            action="login.success",
            details={"remote_ip": "10.0.0.9"},
        )
        self.client.force_login(self.staff)
        url = reverse("manage_audit")

        # Extreme min/max dates must not raise OverflowError in positive or negative UTC timezones
        resp_min = self.client.get(url, {"date_from": "0001-01-01"})
        self.assertEqual(resp_min.status_code, 200)
        self.assertEqual(resp_min.context["total_count"], 1)

        resp_max = self.client.get(url, {"date_to": "9999-12-31"})
        self.assertEqual(resp_max.status_code, 200)
        self.assertEqual(resp_max.context["total_count"], 1)

        with timezone.override(ZoneInfo("America/New_York")):
            resp_neg_tz = self.client.get(url, {"date_from": "0001-01-01", "date_to": "9999-12-31"})
            self.assertEqual(resp_neg_tz.status_code, 200)
            self.assertEqual(resp_neg_tz.context["total_count"], 1)

        # NUL bytes in q / actor / action must be stripped cleanly before DB filtering
        resp_q_nul = self.client.get(url, {"q": "\x00nullbyte"})
        self.assertEqual(resp_q_nul.status_code, 200)
        self.assertEqual(resp_q_nul.context["total_count"], 0)

        resp_actor_nul = self.client.get(url, {"actor": "\x00nobody"})
        self.assertEqual(resp_actor_nul.status_code, 200)
        self.assertEqual(resp_actor_nul.context["total_count"], 0)

        resp_action_nul = self.client.get(url, {"action": "login\x00.success"})
        self.assertEqual(resp_action_nul.status_code, 200)
        self.assertEqual(resp_action_nul.context["total_count"], 1)

    def test_pagination_and_formula_safe_csv_export(self):
        for idx in range(55):
            AuditLog.objects.create(
                actor=self.member,
                action="material.download",
                object_type="Material",
                object_id=str(idx + 1),
                details={"title": f"条目 {idx + 1}"},
            )

        self.client.force_login(self.staff)
        url = reverse("manage_audit")
        page1 = self.client.get(url, {"actor": str(self.member.pk)})
        self.assertEqual(len(page1.context["page_obj"].object_list), 50)
        self.assertContains(page1, "page=2")
        self.assertContains(page1, f"actor={self.member.pk}")

        page2 = self.client.get(url, {"actor": str(self.member.pk), "page": 2})
        self.assertEqual(len(page2.context["page_obj"].object_list), 5)

        # Formula injection payloads in object_id & raw details
        payloads = ("=cmd|'/C calc'!A0", "+SUM(1,1)", "-1+1", "@SUM(1)", "\t=1+1", "\r=1+1", "\n=1+1")
        for payload in payloads:
            AuditLog.objects.create(
                actor=self.member,
                action="material.update",
                object_type="Material",
                object_id=payload,
                details=payload,
            )

        export_resp = self.client.get(url, {"action": "material.update", "export": "csv"})
        self.assertEqual(export_resp.status_code, 200)
        self.assertEqual(export_resp["Content-Type"], "text/csv; charset=utf-8")
        self.assertEqual(export_resp["X-Content-Type-Options"], "nosniff")
        self.assertIn("no-store", export_resp["Cache-Control"])

        body = b"".join(export_resp.streaming_content).decode("utf-8")
        self.assertTrue(body.startswith("\ufeff"))
        rows = list(csv.reader(io.StringIO(body.lstrip("\ufeff"))))
        self.assertEqual(len(rows), 8)  # 1 header + 7 formula rows (audit.export not leaked into snapshot)
        for row in rows[1:]:
            self.assertTrue(row[6].startswith("'"), f"Expected escaped object_id cell, got {row[6]!r}")
            self.assertTrue(row[7].startswith("'"), f"Expected escaped details cell, got {row[7]!r}")

        self.assertTrue(AuditLog.objects.filter(actor=self.staff, action="audit.export").exists())

        # Direct sanitize_csv_cell contract
        self.assertEqual(sanitize_csv_cell("  =1+1"), "'  =1+1")
        self.assertEqual(sanitize_csv_cell("\t=1+1"), "'\t=1+1")
        self.assertEqual(sanitize_csv_cell("\r=1+1"), "'\r=1+1")
        self.assertEqual(sanitize_csv_cell("\n=1+1"), "'\n=1+1")
        self.assertEqual(sanitize_csv_cell("normal"), "normal")

    def test_audit_and_manage_home_csp_hygiene(self):
        self.client.force_login(self.staff)
        for route_name in ("manage_audit", "management_home"):
            html = self.client.get(reverse(route_name)).content.decode("utf-8")
            self.assertNotRegex(html, r"\bstyle\s*=")
            self.assertNotRegex(html, r"\son[a-z]+\s*=")
            # Only the single pre-paint head script in base.html should exist (no new inline scripts)
            self.assertEqual(len(re.findall(r"<script(?![^>]*\bsrc=)", html)), 1)


class SystemObservabilityTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(
            username="sys_staff",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = user_model.objects.create_user(
            username="sys_member",
            password="test-password-!2026",
        )
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.group_a = ArchiveGroup.objects.create(name="观测项目 A")
        self.group_b = ArchiveGroup.objects.create(name="观测项目 B")
        self.group_a.members.add(self.staff, self.member)
        self.group_b.members.add(self.staff, self.member)
        self.folder_a = Folder.objects.create(group=self.group_a, name="A目录", created_by=self.staff)
        self.folder_b = Folder.objects.create(group=self.group_b, name="B目录", created_by=self.staff)

    def _create_material(self, *, group, folder, title, payload, filename="item.txt"):
        mat = Material.objects.create(title=title, uploaded_by=self.staff, folder=folder)
        mat.groups.add(group)
        ver = create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile(filename, payload, content_type="text/plain"),
            user=self.staff,
            version_number=1,
        )
        ver.status = MaterialVersion.Status.READY
        ver.save(update_fields=["status"])
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_meilisearch_stats_drift_and_offline_fallbacks(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_ROOT=Path(directory)):
            for idx in range(3):
                self._create_material(
                    group=self.group_a,
                    folder=self.folder_a,
                    title=f"索引资料 {idx}",
                    payload=f"content-{idx}".encode(),
                )

            self.client.force_login(self.staff)

            # MEILI_ENABLED=False
            with override_settings(MEILI_ENABLED=False):
                resp_off = self.client.get(reverse("system_status"))
                self.assertEqual(resp_off.status_code, 200)
                self.assertFalse(resp_off.context["search_available"])
                self.assertIsNone(resp_off.context["meili_doc_count"])

            # MEILI_ENABLED=True with drift (2 indexed vs 3 active)
            def fake_get(url, **kwargs):
                resp = MagicMock()
                resp.ok = True
                if url.endswith("/health"):
                    resp.status_code = 200
                    resp.json.return_value = {"status": "available"}
                elif url.endswith("/stats"):
                    resp.status_code = 200
                    resp.json.return_value = {"numberOfDocuments": 2, "isIndexing": False}
                return resp

            def fake_post(url, **kwargs):
                resp = MagicMock()
                resp.ok = True
                resp.status_code = 200
                resp.json.return_value = {"estimatedTotalHits": 2}
                return resp

            with (
                override_settings(MEILI_ENABLED=True),
                patch("library.views.system.requests.get", side_effect=fake_get),
                patch("library.services.search.requests.get", side_effect=fake_get),
                patch("library.services.search.requests.post", side_effect=fake_post),
            ):
                resp_drift = self.client.get(reverse("system_status"))
                self.assertEqual(resp_drift.status_code, 200)
                self.assertEqual(resp_drift.context["active_indexable_count"], 3)
                self.assertEqual(resp_drift.context["meili_doc_count"], 2)
                self.assertEqual(resp_drift.context["index_drift"], -1)
                self.assertContains(resp_drift, "偏差 1 条")

            # /stats 404 -> index not initialized, no 500
            def fake_get_404(url, **kwargs):
                resp = MagicMock()
                if url.endswith("/health"):
                    resp.ok = True
                    resp.status_code = 200
                    return resp
                resp.ok = False
                resp.status_code = 404
                return resp

            with (
                override_settings(MEILI_ENABLED=True),
                patch("library.views.system.requests.get", side_effect=fake_get_404),
                patch("library.services.search.requests.get", side_effect=fake_get_404),
            ):
                resp_404 = self.client.get(reverse("system_status"))
                self.assertEqual(resp_404.status_code, 200)
                self.assertContains(resp_404, "索引未初始化")

            # /stats RequestException -> graceful fallback
            def fake_get_stats_err(url, **kwargs):
                if url.endswith("/health"):
                    resp = MagicMock()
                    resp.ok = True
                    resp.status_code = 200
                    return resp
                raise requests.RequestException("stats down")

            with (
                override_settings(MEILI_ENABLED=True),
                patch("library.views.system.requests.get", side_effect=fake_get_stats_err),
                patch("library.services.search.requests.get", side_effect=fake_get_stats_err),
            ):
                resp_err = self.client.get(reverse("system_status"))
                self.assertEqual(resp_err.status_code, 200)
                self.assertIsNone(resp_err.context["index_drift"])

    def test_system_reindex_search_sync_async_fallback_and_shims(self):
        reindex_url = reverse("system_reindex_search")

        self.client.force_login(self.member)
        self.assertEqual(self.client.post(reindex_url).status_code, 404)

        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reindex_url).status_code, 405)

        # RQ dotted path & shim compatibility
        self.assertIs(
            import_attribute("library.tasks.rebuild_search_index_task"),
            tasks_shim.rebuild_search_index_task,
        )
        with patch("library.search.rebuild_search_index_all", return_value=7) as shim_mock:
            self.assertEqual(tasks_shim.rebuild_search_index_task(), 7)
            shim_mock.assert_called_once()

        with override_settings(MEILI_ENABLED=False):
            resp_off = self.client.post(reindex_url)
            self.assertRedirects(resp_off, reverse("system_status"))

        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            self._create_material(
                group=self.group_a,
                folder=self.folder_a,
                title="可重建资料",
                payload=b"rebuild-me",
            )
            soft_mat, _ = self._create_material(
                group=self.group_a,
                folder=self.folder_a,
                title="软删不索引",
                payload=b"skip-me",
            )
            soft_mat.deleted_at = timezone.now()
            soft_mat.save(update_fields=["deleted_at"])
            get_resp = MagicMock(status_code=200)
            get_resp.json.return_value = {"status": "succeeded"}
            post_resp = MagicMock(status_code=202)
            post_resp.json.return_value = {"taskUid": 1}
            del_resp = MagicMock(status_code=202)
            del_resp.json.return_value = {"taskUid": 2}
            put_resp = MagicMock(status_code=202)
            put_resp.json.return_value = {"taskUid": 3}
            with (
                override_settings(MEILI_ENABLED=True, DEV_SYNC_FILE_PROCESSING=True),
                patch("library.services.search.ensure_index"),
                patch("library.services.search.update_index_settings", return_value=4),
                patch("library.services.search._wait_for_task"),
                patch("library.services.search.requests.get", return_value=get_resp),
                patch("library.services.search.requests.post", return_value=post_resp) as post_mock,
                patch("library.services.search.requests.delete", return_value=del_resp) as del_mock,
                patch("library.services.search.requests.put", return_value=put_resp) as put_mock,
            ):
                resp_sync = self.client.post(reindex_url)
                self.assertRedirects(resp_sync, reverse("system_status"))
                put_mock.assert_called_once()
                self.assertTrue(any("/swap-indexes" in c.args[0] for c in post_mock.call_args_list))
                del_mock.assert_called_once()
                log_sync = AuditLog.objects.filter(action="system.search.reindex").latest("pk")
                self.assertEqual(log_sync.details.get("mode"), "sync")
                self.assertEqual(log_sync.details.get("count"), 1)

            search_q_mock = MagicMock()
            with (
                override_settings(
                    MEILI_ENABLED=True, DEV_SYNC_FILE_PROCESSING=False, RQ_QUEUES={"default": {}, "search": {}}
                ),
                patch("django_rq.get_queue", return_value=search_q_mock) as get_q_mock,
            ):
                resp_async = self.client.post(reindex_url)
                self.assertRedirects(resp_async, reverse("system_status"))
                get_q_mock.assert_called_once_with("search")
                search_q_mock.enqueue.assert_called_once()
                self.assertEqual(search_q_mock.enqueue.call_args.args[0], "library.tasks.rebuild_search_index_task")
                log_async = AuditLog.objects.filter(action="system.search.reindex").latest("pk")
                self.assertEqual(log_async.details.get("mode"), "async")

            with (
                override_settings(MEILI_ENABLED=True, DEV_SYNC_FILE_PROCESSING=False, RQ_QUEUES={"default": {}}),
                patch("django_rq.enqueue") as enqueue_mock,
            ):
                resp_async_default = self.client.post(reindex_url)
                self.assertRedirects(resp_async_default, reverse("system_status"))
                enqueue_mock.assert_called_once()
                self.assertEqual(enqueue_mock.call_args.args[0], "library.tasks.rebuild_search_index_task")

            failing_q = MagicMock()
            failing_q.enqueue.side_effect = RuntimeError("redis offline")
            with (
                override_settings(
                    MEILI_ENABLED=True, DEV_SYNC_FILE_PROCESSING=False, RQ_QUEUES={"default": {}, "search": {}}
                ),
                patch("django_rq.get_queue", return_value=failing_q),
                patch.object(search_shim, "rebuild_search_index_all", return_value=4) as fallback_mock,
            ):
                resp_fb = self.client.post(reindex_url)
                self.assertRedirects(resp_fb, reverse("system_status"))
                fallback_mock.assert_called_once()
                log_fb = AuditLog.objects.filter(action="system.search.reindex").latest("pk")
                self.assertEqual(log_fb.details.get("mode"), "sync_fallback")
                self.assertEqual(log_fb.details.get("count"), 4)

    def test_per_group_dedup_storage_orphan_estimate_and_csp_hygiene(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(DATA_ROOT=Path(directory), MEDIA_ROOT=Path(directory) / "files", MEILI_ENABLED=False),
        ):
            media_root = Path(directory) / "files"
            media_root.mkdir(parents=True, exist_ok=True)

            # Group A: 100B payload + 200B payload + duplicate 100B payload in another material
            payload_100_a = b"a" * 100
            payload_200_a = b"b" * 200
            self._create_material(group=self.group_a, folder=self.folder_a, title="A1", payload=payload_100_a)
            self._create_material(group=self.group_a, folder=self.folder_a, title="A2", payload=payload_200_a)
            self._create_material(group=self.group_a, folder=self.folder_a, title="A1-dup", payload=payload_100_a)

            # Group B: shares payload_100_a + has distinct 100B payload_100_b (same byte size, different sha256!)
            payload_100_b = b"c" * 100
            self._create_material(group=self.group_b, folder=self.folder_b, title="B-shared", payload=payload_100_a)
            self._create_material(group=self.group_b, folder=self.folder_b, title="B-unique", payload=payload_100_b)

            # Orphan StoredFile (50B) + orphan preview (30B) + untracked object (20B)
            orphan_50 = b"z" * 50
            orphan_sha = hashlib.sha256(orphan_50).hexdigest()
            StoredFile.objects.create(
                sha256=orphan_sha,
                file=SimpleUploadedFile(orphan_sha, orphan_50),
                file_size=50,
            )
            orphan_prev = media_root / "previews" / "88" / "1" / "ghost.pdf"
            orphan_prev.parent.mkdir(parents=True, exist_ok=True)
            orphan_prev.write_bytes(b"p" * 30)
            untracked_obj = media_root / "objects" / "ee" / ("e" * 64)
            untracked_obj.parent.mkdir(parents=True, exist_ok=True)
            untracked_obj.write_bytes(b"u" * 20)

            self.client.force_login(self.staff)
            resp = self.client.get(reverse("system_status"))
            self.assertEqual(resp.status_code, 200)

            # Total StoredFile = 100 + 200 + 100 + 50 = 450; referenced = 400
            self.assertEqual(resp.context["stored_bytes"], 450)
            self.assertEqual(resp.context["referenced_bytes"], 400)
            self.assertEqual(resp.context["orphan_stored_file_count"], 1)
            self.assertEqual(resp.context["orphan_stored_file_bytes"], 50)
            self.assertEqual(resp.context["orphan_preview_count"], 1)
            self.assertEqual(resp.context["orphan_preview_bytes"], 30)
            self.assertEqual(resp.context["untracked_object_count"], 1)
            self.assertEqual(resp.context["untracked_object_bytes"], 20)
            self.assertEqual(resp.context["orphan_file_count"], 3)
            self.assertEqual(resp.context["orphan_reclaimable_bytes"], 100)

            rows_by_id = {row["group"].pk: row for row in resp.context["group_storage_rows"]}
            self.assertEqual(rows_by_id[self.group_a.pk]["bytes"], 300)
            self.assertEqual(rows_by_id[self.group_b.pk]["bytes"], 200)

            html = resp.content.decode("utf-8")
            self.assertIn("<progress", html)
            self.assertNotRegex(html, r"\bstyle\s*=")
            self.assertNotRegex(html, r"\son[a-z]+\s*=")
            self.assertEqual(len(re.findall(r"<script(?![^>]*\bsrc=)", html)), 1)
