from datetime import timedelta
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tarfile
import tempfile
import time
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
import yaml

from ..models import (
    ArchiveGroup,
    Folder,
    Material,
    MaterialVersion,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from ..services.storage_governance import _iter_files_under, estimate_orphan_storage, run_storage_gc


def _build_tar(
    target_path: Path,
    entries: list[tuple[str, bytes | str, str]],
    *,
    gzip_compress: bool = True,
) -> None:
    """Create a .tar or .tar.gz containing files, dirs, symlinks, hardlinks, or FIFOs."""
    mode = "w:gz" if gzip_compress else "w"
    with tarfile.open(target_path, mode) as tar:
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
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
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


class Phase2StorageGovernanceTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(
            username="p2_gov_staff",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)
        self.member = user_model.objects.create_user(
            username="p2_gov_member",
            password="test-password-!2026",
        )
        UserAccountState.objects.create(user=self.member, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="P2 Storage Lab")
        self.group.members.add(self.staff, self.member)
        self.group.managers.add(self.staff)
        self.folder = Folder.objects.create(group=self.group, name="Default", created_by=self.staff)

    def _seed_referenced_corpus(
        self, media_root: Path, count_per_kind: int, old_ts: float, *, prefix: str = "ref"
    ) -> list[str]:
        """Seed referenced objects/, originals/, previews/, and thumbnails/ entries."""
        rels: list[str] = []
        for idx in range(count_per_kind):
            # 1) StoredFile-backed object in objects/ + preview + thumbnail
            obj_bytes = f"{prefix}-obj-{idx}".encode()
            obj_sha = hashlib.sha256(obj_bytes).hexdigest()
            sf = StoredFile.objects.create(
                sha256=obj_sha,
                file=SimpleUploadedFile(obj_sha, obj_bytes),
                file_size=len(obj_bytes),
            )
            os.utime(media_root / sf.file.name, (old_ts, old_ts))

            mat = Material.objects.create(title=f"Obj Mat {idx}", uploaded_by=self.member, folder=self.folder)
            mat.groups.add(self.group)
            preview_rel = f"previews/{mat.pk}/1/preview.pdf"
            preview_path = media_root / preview_rel
            preview_path.parent.mkdir(parents=True, exist_ok=True)
            preview_path.write_bytes(b"%PDF-1.4\nref")
            os.utime(preview_path, (old_ts, old_ts))

            ver = MaterialVersion.objects.create(
                material=mat,
                version_number=1,
                original_file=sf.file.name,
                stored_file=sf,
                preview_file=preview_rel,
                original_name=f"obj_{idx}.pdf",
                extension=".pdf",
                file_size=len(obj_bytes),
                sha256=obj_sha,
                status=MaterialVersion.Status.READY,
                created_by=self.member,
            )
            mat.current_version = ver
            mat.save(update_fields=["current_version"])

            thumb_path = media_root / "thumbnails" / obj_sha[:2] / f"{obj_sha}_320x240.png"
            thumb_path.parent.mkdir(parents=True, exist_ok=True)
            thumb_path.write_bytes(b"\x89PNG\r\n\x1a\nref")
            os.utime(thumb_path, (old_ts, old_ts))
            rels.extend([sf.file.name, preview_rel])

            # 2) Historical originals/ material (stored_file=None) + preview + thumbnail
            orig_bytes = f"{prefix}-orig-{idx}".encode()
            orig_sha = hashlib.sha256(orig_bytes).hexdigest()
            orig_rel = f"originals/2025/01/file_{idx}_{orig_sha[:8]}.txt"
            orig_path = media_root / orig_rel
            orig_path.parent.mkdir(parents=True, exist_ok=True)
            orig_path.write_bytes(orig_bytes)
            os.utime(orig_path, (old_ts, old_ts))

            omat = Material.objects.create(title=f"Orig Mat {idx}", uploaded_by=self.member, folder=self.folder)
            omat.groups.add(self.group)
            oprev_rel = f"previews/{omat.pk}/1/preview.txt"
            oprev_path = media_root / oprev_rel
            oprev_path.parent.mkdir(parents=True, exist_ok=True)
            oprev_path.write_bytes(b"preview-txt")
            os.utime(oprev_path, (old_ts, old_ts))

            over = MaterialVersion.objects.create(
                material=omat,
                version_number=1,
                original_file=orig_rel,
                stored_file=None,
                preview_file=oprev_rel,
                original_name=f"orig_{idx}.txt",
                extension=".txt",
                file_size=len(orig_bytes),
                sha256=orig_sha,
                status=MaterialVersion.Status.READY,
                created_by=self.member,
            )
            omat.current_version = over
            omat.save(update_fields=["current_version"])

            othumb_path = media_root / "thumbnails" / orig_sha[:2] / f"{orig_sha}_320x240.png"
            othumb_path.parent.mkdir(parents=True, exist_ok=True)
            othumb_path.write_bytes(b"\x89PNG\r\n\x1a\norig")
            os.utime(othumb_path, (old_ts, old_ts))
            rels.extend([orig_rel, oprev_rel])
        return rels

    def test_run_storage_gc_is_o1_constant_queries_with_many_referenced_files(self):
        old_dt = timezone.now() - timedelta(hours=72)
        old_ts = old_dt.timestamp()

        with tempfile.TemporaryDirectory() as small_dir, override_settings(MEDIA_ROOT=Path(small_dir)):
            self._seed_referenced_corpus(Path(small_dir), count_per_kind=2, old_ts=old_ts, prefix="small")
            with CaptureQueriesContext(connection) as q_small_dry:
                small_dry = run_storage_gc(dry_run=True, grace_hours=24.0)
            with CaptureQueriesContext(connection) as q_small_live:
                small_live = run_storage_gc(dry_run=False, grace_hours=24.0)
            self.assertEqual(small_dry["referenced_kept"], 2)
            self.assertEqual(small_live["referenced_kept"], 2)

        Material.objects.update(current_version=None)
        MaterialVersion.objects.all().delete()
        Material.objects.all().delete()
        StoredFile.objects.all().delete()

        with tempfile.TemporaryDirectory() as large_dir, override_settings(MEDIA_ROOT=Path(large_dir)):
            large_root = Path(large_dir)
            self._seed_referenced_corpus(large_root, count_per_kind=15, old_ts=old_ts, prefix="large")

            with CaptureQueriesContext(connection) as q_large_dry:
                large_dry = run_storage_gc(dry_run=True, grace_hours=24.0)
            with CaptureQueriesContext(connection) as q_large_live:
                large_live = run_storage_gc(dry_run=False, grace_hours=24.0)

            self.assertEqual(large_dry["referenced_kept"], 15)
            self.assertEqual(large_dry["orphan_objects_deleted"], 0)
            self.assertEqual(large_dry["orphan_originals_deleted"], 0)
            self.assertEqual(large_dry["orphan_previews_deleted"], 0)
            self.assertEqual(large_dry["orphan_thumbnails_deleted"], 0)
            self.assertEqual(large_live["reclaimed_bytes"], 0)

            # O(1) constant queries regardless of disk file count (no per-file DB queries)
            self.assertLessEqual(len(q_large_dry), 12)
            self.assertLessEqual(len(q_large_live), 12)
            self.assertEqual(len(q_large_dry), len(q_small_dry))
            self.assertEqual(len(q_large_live), len(q_small_live))

    def test_originals_and_thumbnails_orphan_estimation_and_gc(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            media_root = Path(directory)
            old_dt = timezone.now() - timedelta(hours=48)
            old_ts = old_dt.timestamp()
            fresh_ts = (timezone.now() - timedelta(hours=1)).timestamp()

            # Referenced entries in originals/ and thumbnails/
            self._seed_referenced_corpus(media_root, count_per_kind=1, old_ts=old_ts)

            # Aged orphan in originals/
            aged_orig = media_root / "originals" / "2024" / "11" / "orphan_old.pdf"
            aged_orig.parent.mkdir(parents=True, exist_ok=True)
            aged_orig_bytes = b"orphan-original-payload-old"
            aged_orig.write_bytes(aged_orig_bytes)
            os.utime(aged_orig, (old_ts, old_ts))

            # Fresh orphan in originals/ (within 24h grace)
            fresh_orig = media_root / "originals" / "2026" / "12" / "orphan_fresh.pdf"
            fresh_orig.parent.mkdir(parents=True, exist_ok=True)
            fresh_orig_bytes = b"orphan-original-fresh"
            fresh_orig.write_bytes(fresh_orig_bytes)
            os.utime(fresh_orig, (fresh_ts, fresh_ts))

            # Aged orphans in thumbnails/ (unmatched sha + invalid name)
            dead_sha = "d" * 64
            aged_thumb = media_root / "thumbnails" / "dd" / f"{dead_sha}_320x240.png"
            aged_thumb.parent.mkdir(parents=True, exist_ok=True)
            aged_thumb_bytes = b"orphan-thumb-bytes"
            aged_thumb.write_bytes(aged_thumb_bytes)
            os.utime(aged_thumb, (old_ts, old_ts))

            bad_thumb = media_root / "thumbnails" / "misc" / "junk.png"
            bad_thumb.parent.mkdir(parents=True, exist_ok=True)
            bad_thumb_bytes = b"junk-thumb"
            bad_thumb.write_bytes(bad_thumb_bytes)
            os.utime(bad_thumb, (old_ts, old_ts))

            # Fresh orphan thumbnail (within 24h grace)
            fresh_sha = "e" * 64
            fresh_thumb = media_root / "thumbnails" / "ee" / f"{fresh_sha}_320x240.jpg"
            fresh_thumb.parent.mkdir(parents=True, exist_ok=True)
            fresh_thumb_bytes = b"fresh-thumb"
            fresh_thumb.write_bytes(fresh_thumb_bytes)
            os.utime(fresh_thumb, (fresh_ts, fresh_ts))

            # estimate_orphan_storage(grace_hours=None) counts all orphans
            est_all = estimate_orphan_storage(grace_hours=None)
            self.assertEqual(est_all["orphan_original_count"], 2)
            self.assertEqual(est_all["orphan_original_bytes"], len(aged_orig_bytes) + len(fresh_orig_bytes))
            self.assertEqual(est_all["orphan_thumbnail_count"], 3)
            self.assertEqual(
                est_all["orphan_thumbnail_bytes"],
                len(aged_thumb_bytes) + len(bad_thumb_bytes) + len(fresh_thumb_bytes),
            )
            self.assertEqual(est_all["orphan_file_count"], 5)
            self.assertEqual(
                est_all["orphan_reclaimable_bytes"],
                est_all["orphan_original_bytes"] + est_all["orphan_thumbnail_bytes"],
            )

            # estimate_orphan_storage(grace_hours=24.0) skips fresh files
            est_grace = estimate_orphan_storage(grace_hours=24.0)
            self.assertEqual(est_grace["orphan_original_count"], 1)
            self.assertEqual(est_grace["orphan_original_bytes"], len(aged_orig_bytes))
            self.assertEqual(est_grace["orphan_thumbnail_count"], 2)
            self.assertEqual(est_grace["orphan_thumbnail_bytes"], len(aged_thumb_bytes) + len(bad_thumb_bytes))
            self.assertEqual(est_grace["orphan_file_count"], 3)

            # CLI --dry-run --json
            out_dry = io.StringIO()
            call_command("gc_storage", "--dry-run", "--grace-hours", "24", "--json", stdout=out_dry)
            dry_stats = json.loads(out_dry.getvalue())
            self.assertEqual(dry_stats["orphan_originals_deleted"], 1)
            self.assertEqual(dry_stats["orphan_thumbnails_deleted"], 2)
            self.assertEqual(dry_stats["skipped_grace"], 2)
            expected_reclaim = len(aged_orig_bytes) + len(aged_thumb_bytes) + len(bad_thumb_bytes)
            self.assertEqual(dry_stats["reclaimed_bytes"], expected_reclaim)
            self.assertTrue(aged_orig.is_file())
            self.assertTrue(aged_thumb.is_file())
            self.assertTrue(bad_thumb.is_file())

            # CLI human-readable text output on live apply
            out_text = io.StringIO()
            call_command("gc_storage", "--grace-hours", "24", stdout=out_text)
            text = out_text.getvalue()
            self.assertIn("orphan_originals_deleted: 1", text)
            self.assertIn("orphan_thumbnails_deleted: 2", text)
            self.assertIn(f"reclaimed_bytes: {expected_reclaim}", text)

            self.assertFalse(aged_orig.exists())
            self.assertFalse(aged_thumb.exists())
            self.assertFalse(bad_thumb.exists())
            self.assertTrue(fresh_orig.is_file())
            self.assertTrue(fresh_thumb.is_file())
            self.assertEqual(len(list((media_root / "originals" / "2025").rglob("*"))), 2)

    def test_exists_subquery_and_iterator_parity_grace_batch_and_toctou_recheck(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            media_root = Path(directory)
            old_dt = timezone.now() - timedelta(hours=48)
            old_ts = old_dt.timestamp()

            # Referenced StoredFile shared across 2 MaterialVersions (must remain untouched, counted once)
            shared_bytes = b"shared-sf-bytes"
            shared_sha = hashlib.sha256(shared_bytes).hexdigest()
            shared_sf = StoredFile.objects.create(
                sha256=shared_sha,
                file=SimpleUploadedFile(shared_sha, shared_bytes),
                file_size=len(shared_bytes),
            )
            StoredFile.objects.filter(pk=shared_sf.pk).update(created_at=old_dt)
            os.utime(media_root / shared_sf.file.name, (old_ts, old_ts))
            for idx in range(2):
                m = Material.objects.create(title=f"Shared {idx}", uploaded_by=self.member, folder=self.folder)
                m.groups.add(self.group)
                v = MaterialVersion.objects.create(
                    material=m,
                    version_number=1,
                    original_file=shared_sf.file.name,
                    stored_file=shared_sf,
                    original_name=f"s{idx}.txt",
                    extension=".txt",
                    file_size=len(shared_bytes),
                    sha256=shared_sha,
                    status=MaterialVersion.Status.READY,
                    created_by=self.member,
                )
                m.current_version = v
                m.save(update_fields=["current_version"])

            # Aged orphan StoredFile (deleted) vs fresh orphan StoredFile (grace-preserved)
            old_orphan_bytes = b"old-orphan-sf"
            old_orphan_sha = hashlib.sha256(old_orphan_bytes).hexdigest()
            old_orphan_sf = StoredFile.objects.create(
                sha256=old_orphan_sha,
                file=SimpleUploadedFile(old_orphan_sha, old_orphan_bytes),
                file_size=len(old_orphan_bytes),
            )
            StoredFile.objects.filter(pk=old_orphan_sf.pk).update(created_at=old_dt)
            os.utime(media_root / old_orphan_sf.file.name, (old_ts, old_ts))

            fresh_orphan_bytes = b"fresh-orphan-sf"
            fresh_orphan_sha = hashlib.sha256(fresh_orphan_bytes).hexdigest()
            fresh_orphan_sf = StoredFile.objects.create(
                sha256=fresh_orphan_sha,
                file=SimpleUploadedFile(fresh_orphan_sha, fresh_orphan_bytes),
                file_size=len(fresh_orphan_bytes),
            )

            # Candidate orphan in originals/ that races into being referenced right before unlink()
            raced_rel = "originals/2024/05/toctou_raced.txt"
            raced_path = media_root / raced_rel
            raced_path.parent.mkdir(parents=True, exist_ok=True)
            raced_path.write_bytes(b"raced-original")
            os.utime(raced_path, (old_ts, old_ts))

            orig_mv_filter = MaterialVersion.objects.filter
            raced = False

            def racing_mv_filter(*args, **kwargs):
                nonlocal raced
                if not raced and kwargs.get("original_file") == raced_rel:
                    raced = True
                    mat = Material.objects.create(title="TOCTOU Orig", uploaded_by=self.member, folder=self.folder)
                    mat.groups.add(self.group)
                    ver = MaterialVersion.objects.create(
                        material=mat,
                        version_number=1,
                        original_file=raced_rel,
                        stored_file=None,
                        original_name="toctou_raced.txt",
                        extension=".txt",
                        file_size=14,
                        sha256=hashlib.sha256(b"raced-original").hexdigest(),
                        status=MaterialVersion.Status.READY,
                        created_by=self.member,
                    )
                    mat.current_version = ver
                    mat.save(update_fields=["current_version"])
                return orig_mv_filter(*args, **kwargs)

            with patch.object(MaterialVersion.objects, "filter", side_effect=racing_mv_filter):
                stats = run_storage_gc(dry_run=False, grace_hours=24.0)

            self.assertTrue(raced)
            self.assertEqual(stats["referenced_kept"], 1)
            self.assertEqual(stats["skipped_grace"], 1)
            self.assertEqual(stats["skipped_referenced"], 1)
            self.assertEqual(stats["orphan_stored_files_deleted"], 1)
            self.assertEqual(stats["orphan_objects_deleted"], 1)
            self.assertEqual(stats["orphan_originals_deleted"], 0)
            self.assertTrue(StoredFile.objects.filter(pk=shared_sf.pk).exists())
            self.assertTrue(StoredFile.objects.filter(pk=fresh_orphan_sf.pk).exists())
            self.assertFalse(StoredFile.objects.filter(pk=old_orphan_sf.pk).exists())
            self.assertTrue(raced_path.is_file())

            # Active unattached UploadBatchItem blocks deleting an aged orphan in originals/
            blocked_rel = "originals/2024/05/blocked_by_batch.txt"
            blocked_path = media_root / blocked_rel
            blocked_path.write_bytes(b"blocked-by-active-batch")
            os.utime(blocked_path, (old_ts, old_ts))
            batch = UploadBatch.objects.create(created_by=self.member, title="In-flight")
            UploadBatchItem.objects.create(
                batch=batch,
                material=None,
                original_name="blocked_by_batch.txt",
                status=MaterialVersion.Status.PROCESSING,
            )
            blocked_stats = run_storage_gc(dry_run=False, grace_hours=24.0)
            self.assertGreaterEqual(blocked_stats["skipped_active_batch"], 1)
            self.assertEqual(blocked_stats["orphan_originals_deleted"], 0)
            self.assertTrue(blocked_path.is_file())


class Phase2DisasterRecoveryScriptsTests(TestCase):
    @property
    def repo_root(self) -> Path:
        return Path(settings.BASE_DIR)

    def _run_script(self, script_name: str, args: list[str], *, env: dict[str, str] | None = None):
        cmd = ["bash", str(self.repo_root / "scripts" / script_name), *args]
        return subprocess.run(
            cmd,
            cwd=self.repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _seed_sqlite_and_media(self, data_root: Path) -> Path:
        obj_file = data_root / "files" / "objects" / "aa" / ("a" * 64)
        orig_file = data_root / "files" / "originals" / "2025" / "note.txt"
        prev_file = data_root / "files" / "previews" / "1" / "1" / "p.pdf"
        for p, content in [
            (obj_file, b"live-object-payload"),
            (orig_file, b"live-original-payload"),
            (prev_file, b"%PDF-1.4\npreview"),
        ]:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)

        db_path = data_root / "teaminfo.sqlite3"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
        conn.execute("INSERT INTO items (label) VALUES ('preserved-row')")
        conn.commit()
        conn.close()
        return db_path

    def test_backup_sqlite_format2_roundtrip_restore_check_and_restore_stage_dir(self):
        backup_sh = (self.repo_root / "scripts" / "backup.sh").read_text(encoding="utf-8")
        self.assertIn(".timeout 15000", backup_sh)
        self.assertTrue((self.repo_root / "scripts" / "_archive_verify.sh").is_file())

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            data_root = tmp / "live_data"
            db_path = self._seed_sqlite_and_media(data_root)
            backup_dir = tmp / "backups"

            res_bak = self._run_script(
                "backup.sh",
                [
                    "--mode",
                    "sqlite",
                    "--format",
                    "2",
                    "--data-root",
                    str(data_root),
                    "--sqlite-path",
                    str(db_path),
                    "--output-dir",
                    str(backup_dir),
                ],
            )
            self.assertEqual(res_bak.returncode, 0, res_bak.stderr)
            archives = list(backup_dir.glob("teaminfo-backup-sqlite-*.tar.gz"))
            self.assertEqual(len(archives), 1)
            archive = archives[0]

            # Inspect format=2 structure: single gzipped outer bundle containing uncompressed files.tar
            with tarfile.open(archive, "r:gz") as outer:
                names = outer.getnames()
                meta_member = next(n for n in names if n.endswith("/metadata.txt"))
                bundle_prefix = meta_member.rsplit("/", 1)[0]
                meta_text = outer.extractfile(meta_member).read().decode("utf-8")
                self.assertIn("format=2", meta_text)
                self.assertIn("exclude_previews=0", meta_text)
                self.assertIn(f"{bundle_prefix}/files.tar", names)
                self.assertNotIn(f"{bundle_prefix}/files.tar.gz", names)
                files_tar_bytes = outer.extractfile(f"{bundle_prefix}/files.tar").read()
                with tarfile.open(fileobj=io.BytesIO(files_tar_bytes), mode="r:") as inner:
                    inner_names = inner.getnames()
                    self.assertTrue(any(n.endswith("objects/" + "aa/" + ("a" * 64)) for n in inner_names))
                    self.assertTrue(any(n.endswith("previews/1/1/p.pdf") for n in inner_names))

            # restore-check.sh passes on format=2 archive
            res_chk = self._run_script("restore-check.sh", ["--archive", str(archive)])
            self.assertEqual(res_chk.returncode, 0, res_chk.stderr)
            self.assertIn("Restore check PASSED", res_chk.stdout)

            # Mutate live DB + files, then restore using --stage-dir
            conn = sqlite3.connect(db_path)
            conn.execute("DELETE FROM items")
            conn.execute("INSERT INTO items (label) VALUES ('corrupted-after-backup')")
            conn.commit()
            conn.close()
            (data_root / "files" / "objects" / "aa" / ("a" * 64)).unlink()

            stage_dir = tmp / "sibling_stage"
            stage_dir.mkdir()
            res_rst = self._run_script(
                "restore.sh",
                [
                    "--mode",
                    "sqlite",
                    "--archive",
                    str(archive),
                    "--data-root",
                    str(data_root),
                    "--sqlite-path",
                    str(db_path),
                    "--stage-dir",
                    str(stage_dir),
                    "--yes",
                ],
            )
            self.assertEqual(res_rst.returncode, 0, res_rst.stderr)
            self.assertTrue(stage_dir.is_dir())
            self.assertEqual(list(stage_dir.iterdir()), [])
            self.assertEqual(
                (data_root / "files" / "objects" / "aa" / ("a" * 64)).read_bytes(),
                b"live-object-payload",
            )
            self.assertEqual(
                (data_root / "files" / "previews" / "1" / "1" / "p.pdf").read_bytes(),
                b"%PDF-1.4\npreview",
            )
            conn = sqlite3.connect(db_path)
            rows = conn.execute("SELECT label FROM items").fetchall()
            conn.close()
            self.assertEqual(rows, [("preserved-row",)])

    def test_backup_exclude_previews_keep_count_and_invalid_args(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            data_root = tmp / "live_data"
            db_path = self._seed_sqlite_and_media(data_root)
            backup_dir = tmp / "backups"
            backup_dir.mkdir()

            # Invalid --keep-count rejected with exit code 2 even with --dry-run
            bad_kc = self._run_script(
                "backup.sh",
                [
                    "--mode",
                    "sqlite",
                    "--data-root",
                    str(data_root),
                    "--sqlite-path",
                    str(db_path),
                    "--output-dir",
                    str(backup_dir),
                    "--keep-count",
                    "abc",
                    "--dry-run",
                ],
            )
            self.assertEqual(bad_kc.returncode, 2)

            # Pre-seed older SQLite archives + sidecars and an unrelated postgres archive
            for stamp in ("20260101T000001Z", "20260101T000002Z", "20260101T000003Z"):
                p = backup_dir / f"teaminfo-backup-sqlite-{stamp}.tar.gz"
                p.write_bytes(b"old")
                Path(f"{p}.sha256").write_text("0" * 64 + f"  {p.name}\n", encoding="utf-8")
            pg_other = backup_dir / "teaminfo-backup-postgres-20260101T000000Z.tar.gz"
            pg_other.write_bytes(b"pg-keep")

            res_bak = self._run_script(
                "backup.sh",
                [
                    "--mode",
                    "sqlite",
                    "--data-root",
                    str(data_root),
                    "--sqlite-path",
                    str(db_path),
                    "--output-dir",
                    str(backup_dir),
                    "--exclude-previews",
                    "--keep-count",
                    "2",
                ],
            )
            self.assertEqual(res_bak.returncode, 0, res_bak.stderr)

            remaining_sqlite = sorted(p.name for p in backup_dir.glob("teaminfo-backup-sqlite-*.tar.gz"))
            self.assertEqual(len(remaining_sqlite), 2)
            self.assertIn("teaminfo-backup-sqlite-20260101T000003Z.tar.gz", remaining_sqlite)
            self.assertFalse((backup_dir / "teaminfo-backup-sqlite-20260101T000001Z.tar.gz").exists())
            self.assertFalse((backup_dir / "teaminfo-backup-sqlite-20260101T000001Z.tar.gz.sha256").exists())
            self.assertFalse((backup_dir / "teaminfo-backup-sqlite-20260101T000002Z.tar.gz").exists())
            self.assertFalse((backup_dir / "teaminfo-backup-sqlite-20260101T000002Z.tar.gz.sha256").exists())
            self.assertTrue((backup_dir / "teaminfo-backup-sqlite-20260101T000003Z.tar.gz.sha256").is_file())
            self.assertTrue(pg_other.is_file())

            newest_name = next(n for n in remaining_sqlite if "20260101T" not in n)
            newest_archive = backup_dir / newest_name
            with tarfile.open(newest_archive, "r:gz") as outer:
                names = outer.getnames()
                meta_member = next(n for n in names if n.endswith("/metadata.txt"))
                bundle_prefix = meta_member.rsplit("/", 1)[0]
                meta_text = outer.extractfile(meta_member).read().decode("utf-8")
                self.assertIn("format=3", meta_text)
                self.assertIn("exclude_previews=1", meta_text)
                self.assertTrue(any(n.startswith(f"{bundle_prefix}/files/objects/") for n in names))
                self.assertFalse(any("previews/" in n or "thumbnails/" in n or "tiff_pages/" in n for n in names))

            res_chk = self._run_script("restore-check.sh", ["--archive", str(newest_archive)])
            self.assertEqual(res_chk.returncode, 0, res_chk.stderr)

    def test_format1_compat_and_unsupported_format3_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_data = tmp / "src_data"
            db_path = self._seed_sqlite_and_media(src_data)
            db_bytes = db_path.read_bytes()

            inner_gz = tmp / "files.tar.gz"
            _build_tar(
                inner_gz,
                [("files", "", "dir"), ("files/legacy.txt", b"legacy-v1", "file")],
                gzip_compress=True,
            )
            inner_bytes = inner_gz.read_bytes()

            # Legacy format=1 passes restore-check.sh and restore.sh --yes
            meta_v1 = b"format=1\ncreated_at=2026-11-29T00:00:00Z\nmode=sqlite\ngit_sha=test\n"
            sums_v1 = (
                f"{hashlib.sha256(meta_v1).hexdigest()}  metadata.txt\n"
                f"{hashlib.sha256(db_bytes).hexdigest()}  db.sqlite3\n"
                f"{hashlib.sha256(inner_bytes).hexdigest()}  files.tar.gz\n"
            )
            bundle_v1 = tmp / "v1.tar.gz"
            _build_tar(
                bundle_v1,
                [
                    ("b/metadata.txt", meta_v1, "file"),
                    ("b/db.sqlite3", db_bytes, "file"),
                    ("b/files.tar.gz", inner_bytes, "file"),
                    ("b/SHA256SUMS", sums_v1, "file"),
                ],
                gzip_compress=True,
            )
            chk_v1 = self._run_script("restore-check.sh", ["--archive", str(bundle_v1)])
            self.assertEqual(chk_v1.returncode, 0, chk_v1.stderr)

            target_data = tmp / "target_data"
            target_db = target_data / "teaminfo.sqlite3"
            rst_v1 = self._run_script(
                "restore.sh",
                [
                    "--mode",
                    "sqlite",
                    "--archive",
                    str(bundle_v1),
                    "--data-root",
                    str(target_data),
                    "--sqlite-path",
                    str(target_db),
                    "--yes",
                ],
            )
            self.assertEqual(rst_v1.returncode, 0, rst_v1.stderr)
            self.assertEqual((target_data / "files" / "legacy.txt").read_bytes(), b"legacy-v1")

            # Unsupported format=99 rejected by both scripts
            meta_v99 = b"format=99\ncreated_at=2026-11-29T00:00:00Z\nmode=sqlite\ngit_sha=test\n"
            sums_v99 = (
                f"{hashlib.sha256(meta_v99).hexdigest()}  metadata.txt\n"
                f"{hashlib.sha256(db_bytes).hexdigest()}  db.sqlite3\n"
                f"{hashlib.sha256(inner_bytes).hexdigest()}  files.tar.gz\n"
            )
            bundle_v99 = tmp / "v99.tar.gz"
            _build_tar(
                bundle_v99,
                [
                    ("b/metadata.txt", meta_v99, "file"),
                    ("b/db.sqlite3", db_bytes, "file"),
                    ("b/files.tar.gz", inner_bytes, "file"),
                    ("b/SHA256SUMS", sums_v99, "file"),
                ],
                gzip_compress=True,
            )
            self.assertNotEqual(self._run_script("restore-check.sh", ["--archive", str(bundle_v99)]).returncode, 0)
            self.assertNotEqual(
                self._run_script("restore.sh", ["--dry-run", "--archive", str(bundle_v99)]).returncode,
                0,
            )

    def test_negative_tar_safety_and_incomplete_manifest_across_both_scripts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_data = tmp / "src_data"
            db_path = self._seed_sqlite_and_media(src_data)
            db_bytes = db_path.read_bytes()
            meta_bytes = b"format=2\ncreated_at=2026-12-07T00:00:00Z\nmode=sqlite\ngit_sha=test\n"

            def _make_format2_bundle(
                name: str, files_entries: list[tuple[str, bytes | str, str]], *, drop_sum: str = ""
            ):
                inner_tar = tmp / f"{name}_files.tar"
                _build_tar(inner_tar, files_entries, gzip_compress=False)
                inner_bytes = inner_tar.read_bytes()
                lines = []
                if drop_sum != "metadata.txt":
                    lines.append(f"{hashlib.sha256(meta_bytes).hexdigest()}  metadata.txt\n")
                if drop_sum != "db.sqlite3":
                    lines.append(f"{hashlib.sha256(db_bytes).hexdigest()}  db.sqlite3\n")
                if drop_sum != "files.tar":
                    lines.append(f"{hashlib.sha256(inner_bytes).hexdigest()}  files.tar\n")
                bundle_path = tmp / f"{name}.tar.gz"
                _build_tar(
                    bundle_path,
                    [
                        ("b/metadata.txt", meta_bytes, "file"),
                        ("b/db.sqlite3", db_bytes, "file"),
                        ("b/files.tar", inner_bytes, "file"),
                        ("b/SHA256SUMS", "".join(lines), "file"),
                    ],
                    gzip_compress=True,
                )
                return bundle_path

            cases = [
                ("symlink", [("files", "", "dir"), ("files/sym", "/etc/passwd", "symlink")], ""),
                (
                    "hardlink",
                    [("files", "", "dir"), ("files/orig", "ok", "file"), ("files/hl", "/etc/passwd", "hardlink")],
                    "",
                ),
                ("fifo", [("files", "", "dir"), ("files/pipe", "", "fifo")], ""),
                ("dotdot", [("files", "", "dir"), ("files/../escape.txt", "evil", "file")], ""),
                ("backslash", [("files", "", "dir"), ("files\\evil.txt", "evil", "file")], ""),
                ("missing_meta_sum", [("files", "", "dir"), ("files/ok.txt", "ok", "file")], "metadata.txt"),
                ("missing_files_sum", [("files", "", "dir"), ("files/ok.txt", "ok", "file")], "files.tar"),
            ]

            for label, entries, drop_sum in cases:
                bundle = _make_format2_bundle(label, entries, drop_sum=drop_sum)
                chk = self._run_script("restore-check.sh", ["--archive", str(bundle)])
                rst = self._run_script("restore.sh", ["--dry-run", "--archive", str(bundle)])
                self.assertNotEqual(chk.returncode, 0, f"restore-check should reject {label}")
                self.assertNotEqual(rst.returncode, 0, f"restore.sh --dry-run should reject {label}")

            # Outer tar traversal also rejected by restore.sh --dry-run
            outer_trav = tmp / "outer_trav.tar.gz"
            _build_tar(outer_trav, [("../outer_escape.txt", "evil", "file")], gzip_compress=True)
            self.assertNotEqual(
                self._run_script("restore.sh", ["--dry-run", "--archive", str(outer_trav)]).returncode,
                0,
            )
            self.assertFalse((tmp / "outer_escape.txt").exists())

    def test_restore_postgres_stub_terminates_conns_atomic_pg_restore_and_chown_before_up(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            env_file = tmp / ".env"
            env_file.write_text(
                "DATABASE_NAME=teaminfo_prod\nDATABASE_USER=teaminfo_u\nDATABASE_PASSWORD=secret-pg-pass\n",
                encoding="utf-8",
            )
            compose_file = tmp / "compose.yaml"
            compose_file.write_text("services:\n  db:\n    image: postgres:18-alpine\n", encoding="utf-8")

            target_data = tmp / "pg_data"
            target_media = target_data / "files"
            target_media.mkdir(parents=True)
            (target_media / "stale.txt").write_text("old", encoding="utf-8")

            inner_tar = tmp / "files.tar"
            _build_tar(
                inner_tar,
                [("files", "", "dir"), ("files/restored.txt", "pg-restored-body", "file")],
                gzip_compress=False,
            )
            inner_bytes = inner_tar.read_bytes()
            pg_meta = b"format=2\ncreated_at=2026-12-07T00:00:00Z\nmode=postgres\ngit_sha=test\n"
            pg_dump = b"PGDMP\x01\x0e\x00dummy-pg-dump"
            pg_sums = (
                f"{hashlib.sha256(pg_meta).hexdigest()}  metadata.txt\n"
                f"{hashlib.sha256(pg_dump).hexdigest()}  db.dump\n"
                f"{hashlib.sha256(inner_bytes).hexdigest()}  files.tar\n"
            )
            bundle = tmp / "pg-v2.tar.gz"
            _build_tar(
                bundle,
                [
                    ("b/metadata.txt", pg_meta, "file"),
                    ("b/db.dump", pg_dump, "file"),
                    ("b/files.tar", inner_bytes, "file"),
                    ("b/SHA256SUMS", pg_sums, "file"),
                ],
                gzip_compress=True,
            )

            stub_bin = tmp / "bin"
            stub_bin.mkdir()
            log_file = tmp / "docker.log"
            docker_stub = stub_bin / "docker"
            docker_stub.write_text(
                "#!/usr/bin/env bash\n"
                'printf "ENV_HOST_DATA_ROOT=%s ARGS=%s\\n" "${HOST_DATA_ROOT:-}" "$*" >> "' + str(log_file) + '"\n'
                'if [[ "$*" == *" psql "* ]]; then\n'
                '  cat >> "' + str(log_file) + '"\n'
                'elif [[ "$*" == *" pg_restore "* ]]; then\n'
                '  wc -c >> "' + str(log_file) + '"\n'
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            docker_stub.chmod(0o755)

            env = {**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"}
            res = self._run_script(
                "restore.sh",
                [
                    "--mode",
                    "postgres",
                    "--archive",
                    str(bundle),
                    "--env-file",
                    str(env_file),
                    "--data-root",
                    str(target_data),
                    "--compose-file",
                    str(compose_file),
                    "--yes",
                ],
                env=env,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual((target_media / "restored.txt").read_bytes(), b"pg-restored-body")

            log_text = log_file.read_text(encoding="utf-8")
            lines = [line for line in log_text.splitlines() if line.startswith("ENV_HOST_DATA_ROOT=")]

            stop_idx = next(i for i, line in enumerate(lines) if "stop web worker maintenance nginx" in line)
            pg_dump_idx = next(i for i, line in enumerate(lines) if " pg_dump " in line)
            psql_idx = next(i for i, line in enumerate(lines) if " psql " in line)
            restore_idx = next(i for i, line in enumerate(lines) if " pg_restore " in line)
            up_idx = next(i for i, line in enumerate(lines) if " up -d" in line)

            self.assertLess(stop_idx, pg_dump_idx)
            self.assertLess(pg_dump_idx, psql_idx)
            self.assertLess(psql_idx, restore_idx)
            self.assertLess(restore_idx, up_idx)

            psql_line = lines[psql_idx]
            self.assertNotIn(" -c ", psql_line)
            self.assertIn("-v dbname=teaminfo_prod", psql_line)
            self.assertIn("pg_terminate_backend", log_text)
            self.assertIn("WHERE datname = :'dbname'", log_text)

            restore_line = lines[restore_idx]
            for flag in (
                "--clean",
                "--if-exists",
                "--no-owner",
                "--no-privileges",
                "--single-transaction",
                "--exit-on-error",
            ):
                self.assertIn(flag, restore_line)

            if os.geteuid() != 0:
                chown_idx = next(i for i, line in enumerate(lines) if "chown -R 10001:10001 /app/data/files" in line)
                self.assertIn(f"ENV_HOST_DATA_ROOT={target_data.resolve()}", lines[chown_idx])
                self.assertGreater(chown_idx, restore_idx)
                self.assertLess(chown_idx, up_idx)


class Phase2ContainerBuildTests(TestCase):
    def test_dockerfile_multistage_and_compose_targets(self):
        repo_root = Path(settings.BASE_DIR)
        dockerfile_text = (repo_root / "Dockerfile").read_text(encoding="utf-8")
        compose_data = yaml.safe_load((repo_root / "compose.yaml").read_text(encoding="utf-8"))

        # Must split into base, web, worker stages keeping UID 10001 and COPY --chown
        self.assertRegex(dockerfile_text, r"FROM\s+python:3\.13-slim-bookworm(?:@sha256:[0-9a-f]{64})?\s+AS\s+base")
        self.assertRegex(dockerfile_text, r"FROM\s+base\s+AS\s+web")
        self.assertRegex(dockerfile_text, r"FROM\s+base\s+AS\s+worker")
        self.assertIn("--uid 10001", dockerfile_text)
        self.assertIn("COPY --chown=appuser:appuser . /app", dockerfile_text)
        self.assertNotIn("chown -R appuser:appuser /app", dockerfile_text)

        sections = re.split(r"(?=^FROM\s+)", dockerfile_text, flags=re.MULTILINE)
        base_sec = next(s for s in sections if "AS base" in s)
        web_sec = next(s for s in sections if "AS web" in s)
        worker_sec = next(s for s in sections if "AS worker" in s)

        # App code copy belongs in web/worker stages, not base before LibreOffice install
        self.assertNotIn("COPY --chown=appuser:appuser . /app", base_sec)
        self.assertNotIn("libreoffice", base_sec.lower())
        self.assertNotIn("libreoffice", web_sec.lower())
        self.assertNotIn("fonts-noto-cjk", web_sec)

        self.assertIn("fonts-noto-cjk", base_sec)
        self.assertIn("ARG APT_MIRROR", worker_sec)
        for pkg in ("libreoffice-writer", "libreoffice-impress", "libreoffice-calc"):
            self.assertIn(pkg, worker_sec)

        web_build = compose_data["services"]["web"]["build"]
        worker_build = compose_data["services"]["worker"]["build"]
        self.assertEqual(web_build.get("target"), "web")
        self.assertIn("APT_MIRROR", web_build.get("args", {}))
        self.assertIn("PIP_INDEX_URL", web_build.get("args", {}))

        self.assertEqual(worker_build.get("target"), "worker")
        self.assertIn("APT_MIRROR", worker_build.get("args", {}))
        self.assertIn("PIP_INDEX_URL", worker_build.get("args", {}))


class Phase2HardeningRegressionTests(TestCase):
    @property
    def repo_root(self) -> Path:
        return Path(settings.BASE_DIR)

    def _run_script(self, script_name: str, args: list[str], *, env: dict[str, str] | None = None):
        cmd = ["bash", str(self.repo_root / "scripts" / script_name), *args]
        return subprocess.run(
            cmd,
            cwd=self.repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_p2_1_sqlite_backup_restore_single_quote_path_and_static_guards(self):
        backup_sh = (self.repo_root / "scripts" / "backup.sh").read_text(encoding="utf-8")
        restore_sh = (self.repo_root / "scripts" / "restore.sh").read_text(encoding="utf-8")

        # Static checks for P2-1 hardening (preserving Contract #18)
        self.assertIn(".timeout 15000", backup_sh)
        self.assertIn("sqlite_quote_dot_arg", backup_sh)
        self.assertIn("TMP_ARCHIVE", backup_sh)
        self.assertIn("TMP_SHA256", backup_sh)
        self.assertNotIn("export PGPASSWORD", backup_sh)
        self.assertNotRegex(backup_sh, r'-e\s+PGPASSWORD="\$DATABASE_PASSWORD"')
        self.assertRegex(backup_sh, r'PGPASSWORD="\$DATABASE_PASSWORD"\s+docker\s+compose')

        self.assertIn(".timeout 15000", restore_sh)
        self.assertIn("sqlite_quote_dot_arg", restore_sh)
        self.assertIn("--no-same-owner", restore_sh)
        self.assertIn("--no-same-permissions", restore_sh)
        self.assertIn("PRE_RESTORE_MEDIA", restore_sh)
        self.assertNotIn("export PGPASSWORD", restore_sh)
        self.assertNotRegex(restore_sh, r'-e\s+PGPASSWORD="\$DATABASE_PASSWORD"')
        self.assertRegex(restore_sh, r'PGPASSWORD="\$DATABASE_PASSWORD"\s+docker\s+compose')

        # Single-quote path end-to-end SQLite backup + restore
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_dir = tmp / "lab's src"
            src_data = src_dir / "data"
            blob_path = src_data / "files" / "objects" / "ab" / "abcdef"
            blob_path.parent.mkdir(parents=True, exist_ok=True)
            blob_path.write_bytes(b"quote-blob-payload")

            src_db = src_dir / "teaminfo's.sqlite3"
            conn = sqlite3.connect(src_db)
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.execute("INSERT INTO items (label) VALUES ('quote-ok')")
            conn.commit()
            conn.close()

            out_dir = tmp / "out's dir"
            res_bk = self._run_script(
                "backup.sh",
                [
                    "--mode",
                    "sqlite",
                    "--sqlite-path",
                    str(src_db),
                    "--data-root",
                    str(src_data),
                    "--output-dir",
                    str(out_dir),
                ],
            )
            self.assertEqual(res_bk.returncode, 0, res_bk.stderr)
            archives = list(out_dir.glob("teaminfo-backup-sqlite-*.tar.gz"))
            self.assertEqual(len(archives), 1)
            self.assertEqual(list(out_dir.glob("*.tmp")), [])

            dst_dir = tmp / "lab's dst"
            dst_db = dst_dir / "restored's.sqlite3"
            dst_data = dst_dir / "data"
            res_rs = self._run_script(
                "restore.sh",
                [
                    "--mode",
                    "sqlite",
                    "--archive",
                    str(archives[0]),
                    "--sqlite-path",
                    str(dst_db),
                    "--data-root",
                    str(dst_data),
                    "--yes",
                ],
            )
            self.assertEqual(res_rs.returncode, 0, res_rs.stderr)
            r_conn = sqlite3.connect(dst_db)
            row = r_conn.execute("SELECT label FROM items WHERE id = 1").fetchone()
            r_conn.close()
            self.assertEqual(row, ("quote-ok",))
            self.assertEqual((dst_data / "files" / "objects" / "ab" / "abcdef").read_bytes(), b"quote-blob-payload")

            # Rollback test: restore.sh restores PRE_RESTORE_MEDIA if post-move chown fails
            env_file = tmp / ".env"
            env_file.write_text(
                "DATABASE_NAME=teaminfo_prod\nDATABASE_USER=teaminfo_u\nDATABASE_PASSWORD=secret-pg-pass\n",
                encoding="utf-8",
            )
            compose_file = tmp / "compose.yaml"
            compose_file.write_text("services:\n  db:\n    image: postgres:18-alpine\n", encoding="utf-8")

            pg_data = tmp / "pg_rollback_data"
            pg_media = pg_data / "files"
            pg_media.mkdir(parents=True)
            (pg_media / "stale.txt").write_text("preserved-old", encoding="utf-8")

            inner_tar = tmp / "pg_files.tar"
            _build_tar(
                inner_tar,
                [("files", "", "dir"), ("files/restored.txt", "new-body", "file")],
                gzip_compress=False,
            )
            inner_bytes = inner_tar.read_bytes()
            pg_meta = b"format=2\ncreated_at=2026-12-07T00:00:00Z\nmode=postgres\ngit_sha=test\n"
            pg_dump = b"PGDMP\x01\x0e\x00dummy"
            pg_sums = (
                f"{hashlib.sha256(pg_meta).hexdigest()}  metadata.txt\n"
                f"{hashlib.sha256(pg_dump).hexdigest()}  db.dump\n"
                f"{hashlib.sha256(inner_bytes).hexdigest()}  files.tar\n"
            )
            pg_bundle = tmp / "pg-rollback.tar.gz"
            _build_tar(
                pg_bundle,
                [
                    ("b/metadata.txt", pg_meta, "file"),
                    ("b/db.dump", pg_dump, "file"),
                    ("b/files.tar", inner_bytes, "file"),
                    ("b/SHA256SUMS", pg_sums, "file"),
                ],
                gzip_compress=True,
            )

            stub_bin = tmp / "bin"
            stub_bin.mkdir()
            docker_stub = stub_bin / "docker"
            docker_stub.write_text(
                '#!/usr/bin/env bash\nif [[ "$*" == *"chown"* ]]; then exit 1; fi\nexit 0\n',
                encoding="utf-8",
            )
            docker_stub.chmod(0o755)
            chown_stub = stub_bin / "chown"
            chown_stub.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            chown_stub.chmod(0o755)

            res_fail = self._run_script(
                "restore.sh",
                [
                    "--mode",
                    "postgres",
                    "--archive",
                    str(pg_bundle),
                    "--env-file",
                    str(env_file),
                    "--data-root",
                    str(pg_data),
                    "--compose-file",
                    str(compose_file),
                    "--yes",
                ],
                env={**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"},
            )
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertEqual((pg_media / "stale.txt").read_text(encoding="utf-8"), "preserved-old")
            self.assertFalse((pg_media / "restored.txt").exists())
            self.assertEqual(list(pg_data.glob("files.pre-restore-*")), [])

    def test_p2_2_storage_gc_streaming_walk_and_pre_unlink_mtime_recheck(self):
        walk_src = inspect.getsource(_iter_files_under)
        gc_src = inspect.getsource(run_storage_gc)
        self.assertIn("os.walk", walk_src)
        self.assertNotIn("rglob", walk_src)
        self.assertNotIn("list(_iter_files_under", gc_src)

        with tempfile.TemporaryDirectory() as tmpdir:
            media_root = Path(tmpdir) / "files"
            obj_file = media_root / "objects" / "cd" / ("c" * 64)
            prev_file = media_root / "previews" / "1" / "1" / "old.pdf"
            thumb_file = media_root / "thumbnails" / "aa" / f"{'a' * 64}_480x300.png"
            for p, content in [
                (obj_file, b"obj"),
                (prev_file, b"prev"),
                (thumb_file, b"thumb"),
            ]:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(content)
                old_ts = time.time() - 72 * 3600
                os.utime(p, (old_ts, old_ts))

            self.assertTrue(inspect.isgenerator(_iter_files_under(media_root)))

            real_filter = MaterialVersion.objects.filter
            touched = {"obj": False, "prev": False, "thumb": False}

            def _touch_before_unlink(*args, **kwargs):
                if "original_file" in kwargs and not touched["obj"]:
                    touched["obj"] = True
                    os.utime(obj_file, None)
                elif "preview_file" in kwargs and not touched["prev"]:
                    touched["prev"] = True
                    os.utime(prev_file, None)
                elif "sha256" in kwargs and not touched["thumb"]:
                    touched["thumb"] = True
                    os.utime(thumb_file, None)
                return real_filter(*args, **kwargs)

            with (
                override_settings(MEDIA_ROOT=media_root),
                patch.object(MaterialVersion.objects, "filter", side_effect=_touch_before_unlink),
            ):
                stats = run_storage_gc(dry_run=False, grace_hours=24.0)

            self.assertTrue(obj_file.is_file(), "Obj rewritten after scan must not be unlinked")
            self.assertTrue(prev_file.is_file(), "Preview rewritten after scan must not be unlinked")
            self.assertTrue(thumb_file.is_file(), "Thumbnail rewritten after scan must not be unlinked")
            self.assertEqual(stats["orphan_objects_deleted"], 0)
            self.assertEqual(stats["orphan_previews_deleted"], 0)
            self.assertEqual(stats["orphan_thumbnails_deleted"], 0)
            self.assertGreaterEqual(stats["skipped_grace"], 3)

    def test_p2_3_verify_topology_and_compose_log_rotation(self):
        topo_text = (self.repo_root / "scripts" / "verify_topology.sh").read_text(encoding="utf-8")
        self.assertRegex(topo_text, r"TRUSTED_PROXY_CIDRS=[^\n]*10\.250\.10\.0/24")
        self.assertIn("./tests/integration:/app/tests/integration:ro", topo_text)

        compose_data = yaml.safe_load((self.repo_root / "compose.yaml").read_text(encoding="utf-8"))
        for svc_name in ("db", "redis", "meilisearch", "web", "worker", "nginx"):
            svc = compose_data["services"][svc_name]
            self.assertIn("logging", svc, f"Service {svc_name} missing logging configuration")
            self.assertEqual(svc["logging"].get("driver"), "json-file")
            opts = svc["logging"].get("options", {})
            self.assertEqual(opts.get("max-size"), "20m")
            self.assertEqual(opts.get("max-file"), "5")
