from __future__ import annotations

from datetime import UTC
import errno
import hashlib
import io
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image
import requests

from library.models import (
    ArchiveGroup,
    AuditLog,
    ChunkedUploadSession,
    Folder,
    GroupMembership,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    UploadBatch,
)
from library.services import (
    archives,
    content_security,
    notifications,
    oidc_ldap,
    shares,
    storage_governance,
    tasks,
    uploads,
)
from library.services.preview import (
    build_preview_context,
    inspect_tiff_pages,
    render_tiff_page_png,
    validate_media_stream,
)
from library.services.search import meili

User = get_user_model()


def _make_user(username: str, *, is_staff: bool = False):
    user = User.objects.create_user(username=username, password="pass-user-123", email=f"{username}@example.org")
    if is_staff:
        user.is_staff = True
        user.save(update_fields=["is_staff"])
    return user


class TrackFCoverageUploadsAndContentSecurityTests(TestCase):
    def setUp(self):
        self.user = _make_user("f7_svc_user")
        self.other = _make_user("f7_svc_other")
        self.grp = ArchiveGroup.objects.create(
            name="F7ServiceGrp",
            is_active=True,
            is_public=False,
            default_lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
        )
        GroupMembership.objects.create(user=self.user, group=self.grp, role=GroupMembership.Role.MANAGER)
        self.grp.members.add(self.user)
        self.folder = Folder.objects.create(group=self.grp, name="RootDir", created_by=self.user)

    def test_uploads_signatures_lifecycle_dupres_and_cleanup_helpers(self):
        # has_valid_upload_signature & path variants
        pdf_file = SimpleUploadedFile("doc.pdf", b"%PDF-1.4\n%%EOF", content_type="application/pdf")
        self.assertTrue(uploads.has_valid_upload_signature(pdf_file))
        bad_pdf = SimpleUploadedFile("bad.pdf", b"<html>nope</html>", content_type="application/pdf")
        self.assertFalse(uploads.has_valid_upload_signature(bad_pdf))
        txt_file = SimpleUploadedFile("plain.txt", b"hello", content_type="text/plain")
        self.assertTrue(uploads.has_valid_upload_signature(txt_file))

        class _BrokenFile:
            name = "broken.pdf"

            def seek(self, _pos):
                raise OSError("seek failed")

            def read(self, _n):
                raise OSError("read failed")

        self.assertFalse(uploads.has_valid_upload_signature(_BrokenFile()))

        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "sample.pdf"
            p.write_bytes(b"%PDF-1.5\n")
            self.assertTrue(uploads.has_valid_upload_signature_path(p, "sample.pdf"))
            self.assertTrue(uploads.has_valid_upload_signature_path(p, "notes.txt"))
            self.assertFalse(uploads.has_valid_upload_signature_path(Path(tmpdir) / "missing.pdf", "missing.pdf"))

        # resolve_upload_lifecycle_status
        self.assertEqual(
            uploads.resolve_upload_lifecycle_status("approved", [self.grp], self.folder),
            Material.LifecycleStatus.APPROVED,
        )
        self.assertEqual(
            uploads.resolve_upload_lifecycle_status("", [self.grp], self.folder),
            Material.LifecycleStatus.IN_REVIEW,
        )
        self.assertEqual(
            uploads.resolve_upload_lifecycle_status("", [self.grp], None),
            Material.LifecycleStatus.IN_REVIEW,
        )
        plain_grp = ArchiveGroup.objects.create(name="PlainGrp")
        self.assertEqual(
            uploads.resolve_upload_lifecycle_status("", [plain_grp], None),
            Material.LifecycleStatus.DRAFT,
        )

        # parse_duplicate_resolution
        self.assertEqual(uploads.parse_duplicate_resolution(""), (None, None, True))
        self.assertEqual(uploads.parse_duplicate_resolution("separate"), ("separate", None, True))
        self.assertEqual(uploads.parse_duplicate_resolution("new_version", "42"), ("new_version", 42, True))
        self.assertEqual(uploads.parse_duplicate_resolution("new_version", "bad"), (None, None, False))
        self.assertEqual(uploads.parse_duplicate_resolution("new_version:99"), ("new_version", 99, True))
        self.assertEqual(uploads.parse_duplicate_resolution("new_version:abc"), (None, None, False))
        self.assertEqual(uploads.parse_duplicate_resolution("unknown_mode"), (None, None, False))

        # cleanup_expired_pending_uploads
        sess = {
            f"{uploads.PENDING_UPLOAD_PREFIX}old": {
                "created_at": 100.0,
                "items": [{"staged_path": "pending/does_not_exist.bin"}],
            },
            f"{uploads.PENDING_UPLOAD_PREFIX}bad": "not-a-dict",
            "other_key": {"keep": True},
        }
        with patch("library.services.uploads.default_storage.delete", side_effect=OSError("ignore")):
            uploads.cleanup_expired_pending_uploads(sess)
        self.assertNotIn(f"{uploads.PENDING_UPLOAD_PREFIX}old", sess)
        self.assertNotIn(f"{uploads.PENDING_UPLOAD_PREFIX}bad", sess)
        self.assertIn("other_key", sess)

        # cleanup_unreferenced_blob
        uploads.cleanup_unreferenced_blob("")
        with patch("library.services.uploads.default_storage.delete") as mock_del:
            uploads.cleanup_unreferenced_blob("objects/ff/unreferenced_blob")
            mock_del.assert_called_once_with("objects/ff/unreferenced_blob")

    def test_uploads_atomic_blob_placement_create_version_from_path_and_notes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            src = root / "src.bin"
            payload = b"atomic-blob-content-payload"
            src.write_bytes(payload)
            sha = hashlib.sha256(payload).hexdigest()
            target = root / "cas" / sha[:2] / sha

            # EXDEV fallback copies atomically
            with patch(
                "library.services.uploads.os.link", side_effect=[OSError(errno.EXDEV, "cross-device"), OSError("fail")]
            ):
                created = uploads._atomically_place_blob_from_path(src, target, sha)
                self.assertTrue(created)
                self.assertEqual(target.read_bytes(), payload)

            # Second placement hits existing blob
            self.assertFalse(uploads._atomically_place_blob_from_path(src, target, sha))

            # create_version_from_path + attach_version_notes_and_set_current
            mat = Material.objects.create(title="FromPathMat", folder=self.folder, uploaded_by=self.user)
            mat.groups.add(self.grp)
            ver = uploads.create_version_from_path(
                material=mat,
                file_path=src,
                original_name="from_path.bin",
                user=self.user,
                version_number=1,
                content_type="application/octet-stream",
            )
            uploads.attach_version_notes_and_set_current(
                material=mat,
                version=ver,
                change_note="Initial path import",
                version_label="v1.0",
                set_as_current=True,
            )
            mat.refresh_from_db()
            ver.refresh_from_db()
            self.assertEqual(mat.current_version_id, ver.pk)
            self.assertEqual(ver.change_note, "Initial path import")
            self.assertEqual(ver.version_label, "v1.0")

            # Rollback branch on MaterialVersion.objects.create failure
            with (
                patch("library.services.uploads.MaterialVersion.objects.create", side_effect=RuntimeError("db fail")),
                patch("library.services.uploads.cleanup_unreferenced_blob") as mock_clean,
            ):
                src2 = root / "src2.bin"
                src2.write_bytes(b"rollback-unique-payload")
                with self.assertRaises(RuntimeError):
                    uploads.create_version_from_path(
                        material=mat,
                        file_path=src2,
                        original_name="src2.bin",
                        user=self.user,
                        version_number=2,
                    )
                self.assertTrue(mock_clean.called)

    def test_chunked_metadata_normalization_and_store_chunk_edge_paths(self):
        cat = MaterialCategory.objects.create(name="F7Cat", is_active=True)
        batch = UploadBatch.objects.create(created_by=self.user)
        col_ok = MaterialCollection.objects.create(name="ColInGrp", created_by=self.user)
        col_ok.groups.add(self.grp)
        other_grp = ArchiveGroup.objects.create(name="ColOtherGrp")
        col_other = MaterialCollection.objects.create(name="ColOther", created_by=self.user)
        col_other.groups.add(other_grp)

        valid_meta = uploads._normalize_chunked_metadata(
            self.user,
            raw_metadata={
                "title": "Norm Title",
                "description": "Norm Desc",
                "tags": ["ml", "ops"],
                "record_type": Material.RecordType.MATERIAL,
                "lifecycle_status": Material.LifecycleStatus.DRAFT,
                "category_id": cat.pk,
                "document_date": "2024-07-01",
                "extra_metadata": {"source_note": "clean note"},
                "change_note": "cn",
                "version_label": "vl",
                "content_type": "application/pdf",
                "relative_path": "sub/doc.pdf",
                "expected_updated_at": "",
                "batch_id": batch.pk,
                "collection_ids": [col_ok.pk],
            },
            selected_groups=[self.grp],
            selected_folder=self.folder,
            material=None,
        )
        self.assertEqual(valid_meta["tags"], "ml, ops")
        self.assertEqual(valid_meta["category_id"], cat.pk)
        self.assertEqual(valid_meta["collection_ids"], [col_ok.pk])

        bad_cases = [
            {"title": 123},
            {"title": "x" * 256},
            {"description": 123},
            {"tags": [123]},
            {"tags": 123},
            {"tags": "a" * 501},
            {"record_type": "nope"},
            {"lifecycle_status": "nope"},
            {"category_id": 999999},
            {"document_date": "bad-date"},
            {"extra_metadata": "not-dict"},
            {"batch_id": 999999},
            {"collection_ids": "not-list"},
            {"collection_ids": ["bad"]},
            {"collection_ids": [999999]},
            {"collection_ids": [col_other.pk]},
        ]
        for bad_payload in bad_cases:
            with self.assertRaises(uploads.ChunkUploadError):
                uploads._normalize_chunked_metadata(
                    self.user,
                    raw_metadata=bad_payload,
                    selected_groups=[self.grp],
                    selected_folder=self.folder,
                    material=None,
                )

        # store_chunk using .read() stream fallback, size mismatch, expired session, and 507 disk full
        raw_chunk = b"chunk-stream-data-123"
        sess = uploads.init_chunked_upload(
            user=self.user,
            filename="chunked.txt",
            total_size=len(raw_chunk),
            chunk_size=len(raw_chunk),
            group=self.grp,
            folder=self.folder,
            confirm_public=True,
        )

        class _ReadOnlyStream:
            def __init__(self, data: bytes):
                self._bio = io.BytesIO(data)

            def seek(self, pos: int):
                self._bio.seek(pos)

            def read(self, n: int):
                return self._bio.read(n)

        # Size mismatch raises 400
        with self.assertRaises(uploads.ChunkUploadValidationError):
            uploads.store_chunk(self.user, sess.upload_id, 0, _ReadOnlyStream(b"short"))

        # Low disk space raises 507
        with patch("library.services.uploads.shutil.disk_usage", return_value=SimpleNamespace(free=1)):
            with self.assertRaises(uploads.ChunkUploadError) as disk_exc:
                uploads.store_chunk(self.user, sess.upload_id, 0, _ReadOnlyStream(raw_chunk))
            self.assertEqual(disk_exc.exception.status, 507)

        # Successful write via read()-only stream
        res = uploads.store_chunk(self.user, sess.upload_id, 0, _ReadOnlyStream(raw_chunk))
        self.assertEqual(res["received_chunks"], [0])

        # Expired session flips to EXPIRED and rejects chunk with 409
        ChunkedUploadSession.objects.filter(pk=sess.pk).update(
            expires_at=timezone.now() - timezone.timedelta(minutes=5)
        )
        with self.assertRaises(uploads.ChunkUploadConflictError):
            uploads.store_chunk(self.user, sess.upload_id, 0, _ReadOnlyStream(raw_chunk))

    def test_content_security_pdf_ast_clamav_ole2_and_apply_scan(self):
        # Recursive PDF object graph detection (/OpenAction -> /JS, /Launch)
        fake_trailer = {
            "/OpenAction": [{"/S": "/JS"}],
            "/AA": {"/S": "/Launch"},
        }
        js, launch = content_security._scan_pdf_objects_recursive(fake_trailer, visited=set(), budget=[50])
        self.assertTrue(js)
        self.assertTrue(launch)

        # ClamAV mocked socket: OK, FOUND, malformed, OSError
        ok_sock = MagicMock()
        ok_sock.recv.side_effect = [b"stream: OK\x00"]
        with (
            override_settings(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=3310),
            patch("library.services.content_security.socket.create_connection") as mock_conn,
        ):
            mock_conn.return_value.__enter__.return_value = ok_sock
            self.assertEqual(content_security._scan_clamav_instream(io.BytesIO(b"clean")), ("clean", ""))

            bad_sock = MagicMock()
            bad_sock.recv.side_effect = [b"stream: Eicar-Test-Signature FOUND\n"]
            mock_conn.return_value.__enter__.return_value = bad_sock
            status, sig = content_security._scan_clamav_instream(io.BytesIO(b"infected"))
            self.assertEqual(status, "infected")
            self.assertIn("Eicar", sig)

            weird_sock = MagicMock()
            weird_sock.recv.side_effect = [b"UNKNOWN_STATUS\n"]
            mock_conn.return_value.__enter__.return_value = weird_sock
            self.assertEqual(content_security._scan_clamav_instream(io.BytesIO(b"weird")), ("error", ""))

            mock_conn.side_effect = OSError("conn refused")
            res_err = content_security.scan_file_content_security(b"hello", filename="a.txt")
            self.assertEqual(res_err["risk_level"], "blocked")
            self.assertIn("clamav_error", res_err["reasons"])

        # OLE2 macro magic detection + apply_content_security_scan with/without file
        ole2_payload = content_security._OLE2_MAGIC + b"\x00" * 32 + b"_VBA_PROJECT_CUR" + b"\x00" * 16
        with override_settings(CLAMAV_HOST="", UPLOAD_BLOCK_MACROS=False):
            mat = Material.objects.create(title="ScanMat", folder=self.folder, uploaded_by=self.user)
            mat.groups.add(self.grp)
            ver_no_file = MaterialVersion.objects.create(
                material=mat,
                version_number=1,
                original_name="empty.doc",
                file_size=0,
                created_by=self.user,
            )
            clean_empty = content_security.apply_content_security_scan(ver_no_file, file_path=None)
            self.assertEqual(clean_empty["risk_level"], "clean")

            ver_doc = MaterialVersion.objects.create(
                material=mat,
                version_number=2,
                original_file=SimpleUploadedFile("macro.doc", ole2_payload),
                original_name="macro.doc",
                extension=".doc",
                file_size=len(ole2_payload),
                created_by=self.user,
            )
            flagged = content_security.apply_content_security_scan(ver_doc, actor=self.user)
            self.assertTrue(flagged["has_macro"])
            self.assertEqual(flagged["risk_level"], "warning")
            self.assertTrue(
                AuditLog.objects.filter(action="material.security.flagged", object_id=str(ver_doc.pk)).exists()
            )


class TrackFCoverageNotificationsPreviewSharesAndArchivesTests(TestCase):
    def setUp(self):
        self.user = _make_user("f7_srv2_u")
        self.peer = _make_user("f7_srv2_p")
        self.grp = ArchiveGroup.objects.create(name="F7Srv2Grp", is_active=True, is_public=False)
        GroupMembership.objects.create(user=self.user, group=self.grp, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.peer, group=self.grp, role=GroupMembership.Role.CONTRIBUTOR)
        self.grp.members.add(self.user, self.peer)
        self.folder = Folder.objects.create(group=self.grp, name="Dir2", created_by=self.user)
        self.mat = Material.objects.create(
            title="Notify & Preview Mat",
            folder=self.folder,
            uploaded_by=self.user,
            assigned_reviewer=self.peer,
            due_date=timezone.now().date(),
            due_note="Urgent",
        )
        self.mat.groups.add(self.grp)

    def test_notifications_lifecycle_review_ownership_failure_and_ssrf_ip_matrix(self):
        # notify_review_assigned: self-assignment skipped, peer creates notification
        self.assertIsNone(notifications.notify_review_assigned(self.mat, self.user, actor=self.user))
        n_rev = notifications.notify_review_assigned(self.mat, self.peer, actor=self.user)
        self.assertIsNotNone(n_rev)
        self.assertIn("Urgent", n_rev.body)

        # notify_lifecycle_changed
        self.assertEqual(notifications.notify_lifecycle_changed(self.mat, "draft", "draft"), [])
        lc_list = notifications.notify_lifecycle_changed(self.mat, "draft", "custom_unknown", actor=self.user)
        self.assertEqual(len(lc_list), 1)
        self.assertEqual(lc_list[0].recipient_id, self.peer.pk)

        # notify_ownership_transferred & notify_processing_failed
        own_list = notifications.notify_ownership_transferred(self.mat, self.user, self.peer, actor=self.user)
        self.assertEqual(len(own_list), 1)
        ver = MaterialVersion.objects.create(
            material=self.mat,
            version_number=1,
            original_name="bad.pdf",
            file_size=10,
            created_by=self.peer,
        )
        fail_list = notifications.notify_processing_failed(self.mat, ver, "parse crash")
        self.assertEqual(len(fail_list), 2)

        # SSRF IP guards & webhook allowlist helpers
        import ipaddress

        for addr in ("100.64.0.1", "::ffff:127.0.0.1", "2002:0a00:0001::1", "2001:0000::1", "169.254.169.254"):
            self.assertTrue(notifications._is_forbidden_ip(ipaddress.ip_address(addr)), addr)
        self.assertFalse(notifications._is_forbidden_ip(ipaddress.ip_address("93.184.216.34")))
        with override_settings(NOTIFICATION_WEBHOOK_ALLOWED_HOSTS="hooks.example.org., .trusted.test"):
            allowed = notifications._normalized_allowed_webhook_hosts()
            self.assertTrue(notifications._hostname_in_allowlist("hooks.example.org", allowed))
            self.assertTrue(notifications._hostname_in_allowlist("a.trusted.test", allowed))
            self.assertFalse(notifications._hostname_in_allowlist("evil.org", allowed))

    def test_preview_tiff_media_streams_and_build_preview_context_matrix(self):
        # Multi-page TIFF inspection + PNG rendering + disk cache hit + error bounds
        tiff_buf = io.BytesIO()
        p1 = Image.new("RGB", (20, 20), color=(255, 0, 0))
        p2 = Image.new("RGBA", (20, 20), color=(0, 255, 0, 128))
        p1.save(tiff_buf, format="TIFF", save_all=True, append_images=[p2])
        tiff_bytes = tiff_buf.getvalue()
        tiff_sha = hashlib.sha256(tiff_bytes).hexdigest()

        class _FakeField:
            def __init__(self, data: bytes, name: str = "sample.bin", path_val: str = ""):
                self._data = data
                self.name = name
                self.size = len(data)
                if path_val:
                    self.path = path_val

            def open(self, mode="rb"):
                return io.BytesIO(self._data)

        tiff_field = _FakeField(tiff_bytes, "scan.tiff")
        info = inspect_tiff_pages(tiff_field)
        self.assertEqual(info["page_count"], 2)
        with override_settings(PREVIEW_TIFF_MAX_PAGES=1):
            trunc_info = inspect_tiff_pages(tiff_field)
            self.assertTrue(trunc_info["truncated"])

        png1 = render_tiff_page_png(tiff_field, 1, sha256=tiff_sha)
        png2 = render_tiff_page_png(tiff_field, 2, sha256=tiff_sha)
        self.assertTrue(png1.startswith(b"\x89PNG"))
        self.assertTrue(png2.startswith(b"\x89PNG"))
        # Cache hit on page 1
        self.assertEqual(render_tiff_page_png(tiff_field, 1, sha256=tiff_sha), png1)
        with self.assertRaises(ValueError):
            render_tiff_page_png(tiff_field, 9, sha256=tiff_sha)
        with override_settings(PREVIEW_TIFF_MAX_PAGES=1):
            with self.assertRaises(ValueError):
                render_tiff_page_png(tiff_field, 2)

        # validate_media_stream across mp4, webm, wav, ogg, flac, mp3 + invalid
        valid_media = [
            (".mp4", b"\x00\x00\x00\x18ftypmp42"),
            (".webm", b"\x1a\x45\xdf\xa3\x93\x42"),
            (".wav", b"RIFF\x24\x00\x00\x00WAVEfmt "),
            (".ogg", b"OggS\x00\x02"),
            (".flac", b"fLaC\x00\x00"),
            (".mp3", b"ID3\x04\x00\x00"),
            (".mp3", b"\xff\xfb\x90\x00"),
        ]
        for ext, sig in valid_media:
            self.assertTrue(validate_media_stream(io.BytesIO(sig), ext))
        for ext, bad in [
            (".avi", b"RIFF"),
            (".mp4", b""),
            (".mp4", b"<html>bad"),
            (".mp4", b"NOTVALID"),
            (".webm", b"BAD"),
            (".wav", b"BADWAVPAYLOAD"),
            (".ogg", b"BAD"),
            (".flac", b"BAD"),
            (".mp3", b"BAD"),
        ]:
            with self.assertRaises(ValueError):
                validate_media_stream(io.BytesIO(bad), ext)

        # build_preview_context across video, audio, xlsx fallback, tiff error, md/ipynb/csv/code OSError + zip
        v_vid = SimpleNamespace(
            pk=1,
            original_file=_FakeField(b"\x00\x00\x00\x18ftypmp42", "clip.mp4"),
            preview_file=None,
            extension=".mp4",
            content_type="",
            original_name="clip.mp4",
            extracted_text="",
            size=16,
        )
        self.assertEqual(build_preview_context(v_vid)["preview_kind"], "video")

        v_aud = SimpleNamespace(
            pk=2,
            original_file=_FakeField(b"ID3\x04", "track.mp3"),
            preview_file=None,
            extension=".mp3",
            content_type="",
            original_name="track.mp3",
            extracted_text="",
            size=4,
        )
        self.assertEqual(build_preview_context(v_aud)["preview_kind"], "audio")

        v_xlsx = SimpleNamespace(
            pk=3,
            original_file=_FakeField(b"not-xlsx", "sheet.xlsx"),
            preview_file=SimpleNamespace(name="converted.pdf"),
            extension=".xlsx",
            content_type="",
            original_name="sheet.xlsx",
            extracted_text="",
            size=8,
        )
        self.assertEqual(build_preview_context(v_xlsx)["preview_kind"], "pdf")

        v_md_err = SimpleNamespace(
            pk=4,
            original_file=MagicMock(open=MagicMock(side_effect=OSError("missing"))),
            preview_file=None,
            extension=".md",
            content_type="",
            original_name="readme.md",
            extracted_text="cached extracted text",
            size=0,
        )
        md_ctx = build_preview_context(v_md_err, include_extracted_text=True)
        self.assertEqual(md_ctx["preview_kind"], "unavailable")
        self.assertEqual(md_ctx["extracted_text"], "cached extracted text")

    def test_archives_tar_preflight_bsdtar_listing_and_shares_errors(self):
        # Tar archive preflight & iteration
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("nested/note.txt")
            data = b"tar member text"
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        tar_field = ContentFile(tar_buf.getvalue(), name="bundle.tar.gz")
        plan, entries_iter = archives.extract_archive_entries(tar_field, filename="bundle.tar.gz", extension=".tar.gz")
        self.assertEqual(plan["archive_format"], "tar.gz")
        extracted = list(entries_iter)
        self.assertEqual(len(extracted), 1)
        self.assertEqual(extracted[0][1], b"tar member text")

        with self.assertRaises(ValidationError):
            archives.extract_archive_entries(ContentFile(b"x", name="bad.txt"), filename="bad.txt", extension=".txt")

        # Mock bsdtar -tvf listing parsing (regular file, dir, symlink, special file, traversal)
        bsdtar_out = "\n".join(
            [
                "drwxr-xr-x  0 root root        0 Jan  1 00:00 subdir/",
                "-rw-r--r--  0 root root      120 Jan  1 00:00 subdir/ok.txt",
                "lrwxr-xr-x  0 root root        0 Jan  1 00:00 badlink -> /etc/passwd",
                "crw-r--r--  0 root root        0 Jan  1 00:00 devnode",
                "-rw-r--r--  0 root root       10 Jan  1 00:00 ../escape.txt",
            ]
        )
        with tempfile.NamedTemporaryFile(suffix=".rar") as rar_tmp:
            with (
                patch(
                    "library.services.archives.shutil.which",
                    side_effect=lambda n: "/usr/bin/bsdtar" if n == "bsdtar" else None,
                ),
                patch(
                    "library.services.archives.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout=bsdtar_out, stderr=""),
                ),
            ):
                listing = archives._inspect_rar_cli(Path(rar_tmp.name), max_entries=100)
                self.assertEqual(listing["dir_count"], 1)
                self.assertGreaterEqual(sum(1 for e in listing["entries"] if not e["is_safe"]), 3)

        # shares service error/permission/passcode paths
        with self.assertRaises(shares.ShareLinkPermissionError):
            shares.create_external_share_link(material=self.mat, created_by=self.peer, ttl_hours=24)
        self.grp.sensitivity = ArchiveGroup.Sensitivity.SECRET
        self.grp.save(update_fields=["sensitivity"])
        with self.assertRaises(shares.ShareLinkBlockedError):
            shares.create_external_share_link(material=self.mat, created_by=self.user, ttl_hours=24)
        self.grp.sensitivity = ArchiveGroup.Sensitivity.NORMAL
        self.grp.save(update_fields=["sensitivity"])
        with self.assertRaises(shares.ShareLinkValidationError):
            shares.create_external_share_link(material=self.mat, created_by=self.user, ttl_hours=0)
        link, _ = shares.create_external_share_link(
            material=self.mat, created_by=self.user, ttl_hours=12, passcode="1234", label="F7 Share"
        )
        ok_p, _ = shares.verify_share_passcode(link, "1234", client_ip="1.2.3.4")
        self.assertTrue(ok_p)
        bad_p, reason = shares.verify_share_passcode(link, "wrong", client_ip="1.2.3.4")
        self.assertFalse(bad_p)
        self.assertEqual(reason, "invalid_passcode")
        # Duplicate revoke is idempotent
        r1 = shares.revoke_external_share_link(link, revoked_by=self.user, emit_audit=False)
        r2 = shares.revoke_external_share_link(r1, revoked_by=self.user, emit_audit=False)
        self.assertTrue(r2.is_revoked)


class TrackFCoverageTasksMeiliOidcAndLifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = _make_user("f7_svc_tasks", is_staff=True)
        cls.grp = ArchiveGroup.objects.create(name="F7 Tasks Group", is_public=False)
        GroupMembership.objects.create(user=cls.user, group=cls.grp, role="manager")
        cls.cat = MaterialCategory.objects.create(name="F7 Tasks Cat")

    def _make_office_zip(self, entries: dict[str, bytes]) -> bytes:
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("[Content_Types].xml", b"<Types/>")
            for name, body in entries.items():
                zf.writestr(name, body)
        return buf.getvalue()

    def test_tasks_index_wrappers_office_processing_donor_reuse_and_recovery(self):
        # RQ wrapper error handling inside vs outside RQ worker
        with patch("library.services.tasks._is_in_rq_worker", return_value=False):
            with patch("library.services.tasks.index_versions", side_effect=RuntimeError("boom")):
                self.assertIsNone(tasks.index_versions_task([1]))
            with patch("library.services.tasks.index_materials", side_effect=RuntimeError("boom")):
                self.assertIsNone(tasks.index_materials_task([1]))
            with patch("library.services.tasks.delete_materials_from_index", side_effect=RuntimeError("boom")):
                self.assertIsNone(tasks.delete_materials_from_index_task([1]))

        with patch("library.services.tasks._is_in_rq_worker", return_value=True):
            with patch("library.services.tasks.index_versions", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    tasks.index_versions_task([1])
            with patch("library.services.tasks.index_materials", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    tasks.index_materials_task([1])
            with patch("library.services.tasks.delete_materials_from_index", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    tasks.delete_materials_from_index_task([1])

        # _run_pdftotext_bounded missing/error/ok
        with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp_pdf:
            with patch("library.services.tasks.shutil.which", return_value="/usr/bin/pdftotext"):
                with patch(
                    "library.services.tasks.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout=b"hello\fworld", stderr=b""),
                ):
                    res_p = tasks._run_pdftotext_bounded(Path(tmp_pdf.name), max_chars=5)
                    self.assertEqual(res_p[0], "hello")
                with patch("library.services.tasks.subprocess.run", side_effect=OSError("fail")):
                    self.assertIsNone(tasks._run_pdftotext_bounded(Path(tmp_pdf.name)))

        # Office process_version (.docx / .pptx / .xlsx) + preview error fallback + donor reuse
        docx_bytes = self._make_office_zip(
            {
                "word/document.xml": (
                    b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    b"<w:body><w:p><w:r><w:t>Hello Docx</w:t></w:r></w:p></w:body></w:document>"
                )
            }
        )
        mat_docx = Material.objects.create(title="Docx", uploaded_by=self.user, category=self.cat)
        mat_docx.groups.add(self.grp)
        ver_docx = uploads.create_version(
            material=mat_docx,
            uploaded_file=SimpleUploadedFile(
                "doc.docx",
                docx_bytes,
                content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
            user=self.user,
            version_number=1,
        )
        mat_docx.current_version = ver_docx
        mat_docx.save(update_fields=["current_version"])
        with (
            patch("library.services.tasks._create_docx_preview", side_effect=RuntimeError("no libreoffice")),
            patch("library.services.tasks.index_versions"),
        ):
            tasks.process_version(ver_docx.pk, force=True)
        ver_docx.refresh_from_db()
        self.assertEqual(ver_docx.status, MaterialVersion.Status.READY)
        self.assertIn("Hello Docx", ver_docx.extracted_text)

        # Donor reuse on identical stored_file .docx without force
        mat_docx2 = Material.objects.create(title="Docx2", uploaded_by=self.user, category=self.cat)
        mat_docx2.groups.add(self.grp)
        ver_docx2 = uploads.create_version(
            material=mat_docx2,
            uploaded_file=SimpleUploadedFile(
                "doc2.docx",
                docx_bytes,
                content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
            user=self.user,
            version_number=1,
        )
        ver_docx.preview_file.name = "previews/fake.pdf"
        ver_docx.error_message = ""
        ver_docx.save(update_fields=["preview_file", "error_message"])
        with (
            patch("library.services.tasks.default_storage.exists", return_value=True),
            patch("library.services.tasks.index_versions"),
        ):
            tasks.process_version(ver_docx2.pk, force=False)
        ver_docx2.refresh_from_db()
        self.assertEqual(ver_docx2.status, MaterialVersion.Status.READY)
        self.assertIn("Hello Docx", ver_docx2.extracted_text)

        # .pptx office extraction + preview failure fallback
        pptx_bytes = self._make_office_zip(
            {
                "ppt/presentation.xml": b'<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>',
                "ppt/slides/slide1.xml": (
                    b'<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    b'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                    b"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide One Text</a:t></a:r></a:p>"
                    b"</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
                ),
            }
        )
        mat_pptx = Material.objects.create(title="Pptx", uploaded_by=self.user, category=self.cat)
        mat_pptx.groups.add(self.grp)
        ver_pptx = uploads.create_version(
            material=mat_pptx,
            uploaded_file=SimpleUploadedFile("deck.pptx", pptx_bytes),
            user=self.user,
            version_number=1,
        )
        with (
            patch("library.services.tasks._create_office_preview", side_effect=RuntimeError("no lo")),
            patch("library.services.tasks.index_versions"),
        ):
            tasks.process_version(ver_pptx.pk, force=True)
        ver_pptx.refresh_from_db()
        self.assertIn("Slide One Text", ver_pptx.extracted_text)

        # Blocked security_flags sets FAILED + AuditLog
        mat_blk = Material.objects.create(title="Blk", uploaded_by=self.user, category=self.cat)
        mat_blk.groups.add(self.grp)
        ver_blk = MaterialVersion.objects.create(
            material=mat_blk,
            version_number=1,
            original_name="bad.txt",
            extension=".txt",
            original_file=SimpleUploadedFile("bad.txt", b"safe bytes"),
            created_by=self.user,
            status=MaterialVersion.Status.PENDING,
        )
        with patch(
            "library.services.tasks.scan_file_content_security",
            return_value={"risk_level": "blocked", "reasons": ["bad"]},
        ):
            tasks.process_version(ver_blk.pk, force=True)
        ver_blk.refresh_from_db()
        self.assertEqual(ver_blk.status, MaterialVersion.Status.FAILED)

        # recover_stale_processing_versions marks expired PROCESSING row FAILED
        ver_stale = MaterialVersion.objects.create(
            material=mat_blk,
            version_number=2,
            original_name="stale.txt",
            extension=".txt",
            original_file=SimpleUploadedFile("stale.txt", b"stale"),
            created_by=self.user,
            status=MaterialVersion.Status.PROCESSING,
        )
        MaterialVersion.objects.filter(pk=ver_stale.pk).update(updated_at=timezone.now() - timezone.timedelta(hours=5))
        recovered = tasks.recover_stale_processing_versions(stale_minutes=60)
        self.assertGreaterEqual(recovered, 1)

    def test_meili_batch_indexing_circuit_and_enqueue(self):
        mat = Material.objects.create(title="Meili Test", uploaded_by=self.user, category=self.cat)
        mat.groups.add(self.grp)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name="m.txt",
            extension=".txt",
            original_file=SimpleUploadedFile("m.txt", b"meili body"),
            created_by=self.user,
            status=MaterialVersion.Status.READY,
            extracted_text="meili body",
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])

        ok_resp = MagicMock(status_code=200)
        ok_resp.raise_for_status.return_value = None
        with override_settings(
            MEILI_ENABLED=True, MEILI_URL="http://meili:7700", MEILI_INDEX="mats", DEV_SYNC_FILE_PROCESSING=False
        ):
            with (
                patch("library.services.search.meili._ensure_index_cached"),
                patch("library.services.search.meili._put_documents_with_retry"),
                patch("library.services.search.meili.is_semantic_search_enabled", return_value=False),
            ):
                meili.index_material(mat.pk)
                meili.index_materials([mat.pk, None])
            with patch(
                "library.services.search.meili._meili_request",
                return_value=ok_resp,
            ):
                meili.delete_materials_from_index([mat.pk])
            with (
                patch(
                    "library.services.search.meili._put_documents_with_retry",
                    side_effect=requests.RequestException("down"),
                ),
                patch("library.services.search.meili._ensure_index_cached"),
            ):
                with patch("library.services.search.meili._is_in_rq_worker", return_value=False):
                    meili.index_material(mat)
                with patch("library.services.search.meili._is_in_rq_worker", return_value=True):
                    with self.assertRaises(requests.RequestException):
                        meili.index_material(mat)
            with patch("django_rq.get_queue") as mock_get_q:
                meili.enqueue_index_materials([mat.pk])
                self.assertTrue(mock_get_q.called)

    def test_oidc_jwks_rotation_bad_signatures_and_archive_tar_edge_cases(self):
        with override_settings(OIDC_ISSUER="", OIDC_CLIENT_ID="c", OIDC_JWKS_URI="https://idp/jwks"):
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap._verify_oidc_id_token("a.b.c")
        with override_settings(OIDC_ISSUER="https://idp", OIDC_CLIENT_ID="", OIDC_JWKS_URI="https://idp/jwks"):
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap._verify_oidc_id_token("a.b.c")
        with override_settings(OIDC_ISSUER="https://idp", OIDC_CLIENT_ID="c", OIDC_JWKS_URI=""):
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap._verify_oidc_id_token("a.b.c")
        with override_settings(OIDC_ISSUER="https://idp", OIDC_CLIENT_ID="c", OIDC_JWKS_URI="https://idp/jwks"):
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap._verify_oidc_id_token("badtoken")
            with self.assertRaises(oidc_ldap.OIDCAuthError):
                oidc_ldap.fetch_oidc_claims({})

        # Archive symlink member in tar.gz rejected during extraction
        tbuf = io.BytesIO()
        with tarfile.open(fileobj=tbuf, mode="w:gz") as tf:
            sinfo = tarfile.TarInfo(name="badlink")
            sinfo.type = tarfile.SYMTYPE
            sinfo.linkname = "/etc/passwd"
            tf.addfile(sinfo)
        with self.assertRaises(ValidationError):
            plan, it = archives.extract_archive_entries(
                ContentFile(tbuf.getvalue(), name="sym.tar.gz"),
                filename="sym.tar.gz",
                extension=".tar.gz",
            )
            list(it)

    def test_storage_governance_gc_all_artifact_categories_and_chunked_replace(self):
        import os

        with tempfile.TemporaryDirectory() as tmp_media, override_settings(MEDIA_ROOT=tmp_media):
            media_root = Path(tmp_media).resolve()
            old_ts = timezone.now().timestamp() - 48 * 3600
            # Create old orphan preview, thumbnail, tiff_page, pending upload, and fresh grace-protected file
            orphan_preview = media_root / "previews" / "2026" / "orphan.pdf"
            orphan_preview.parent.mkdir(parents=True, exist_ok=True)
            orphan_preview.write_bytes(b"%PDF-1.4\n%%EOF\n")
            os.utime(orphan_preview, (old_ts, old_ts))

            orphan_thumb = media_root / "thumbnails" / "ab" / (f"{'a' * 64}.jpg")
            orphan_thumb.parent.mkdir(parents=True, exist_ok=True)
            orphan_thumb.write_bytes(b"thumb")
            os.utime(orphan_thumb, (old_ts, old_ts))

            orphan_tiff = media_root / "tiff_pages" / "ab" / (f"{'b' * 64}_p1.png")
            orphan_tiff.parent.mkdir(parents=True, exist_ok=True)
            orphan_tiff.write_bytes(b"tiffpng")
            os.utime(orphan_tiff, (old_ts, old_ts))

            fresh_preview = media_root / "previews" / "2026" / "fresh.pdf"
            fresh_preview.write_bytes(b"%PDF-1.4\n%%EOF\n")

            dry_stats = storage_governance.run_storage_gc(dry_run=True, grace_hours=12.0)
            self.assertGreaterEqual(dry_stats["orphan_previews_deleted"], 1)
            self.assertGreaterEqual(dry_stats["orphan_thumbnails_deleted"], 1)
            self.assertGreaterEqual(dry_stats["orphan_tiff_pages_deleted"], 1)
            self.assertGreaterEqual(dry_stats["skipped_grace"], 1)
            self.assertTrue(orphan_preview.exists())

            real_stats = storage_governance.run_storage_gc(dry_run=False, grace_hours=12.0)
            self.assertGreaterEqual(real_stats["orphan_previews_deleted"], 1)
            self.assertFalse(orphan_preview.exists())
            self.assertFalse(orphan_thumb.exists())
            self.assertFalse(orphan_tiff.exists())
            self.assertTrue(fresh_preview.exists())

            # Chunked upload replace + optimistic lock conflict + disk space 507
            mat = Material.objects.create(title="ChunkRep", uploaded_by=self.user, category=self.cat)
            mat.groups.add(self.grp)
            payload_bytes = b"chunked replace content bytes"
            sha = hashlib.sha256(payload_bytes).hexdigest()

            sess_bad_lock = uploads.init_chunked_upload(
                self.user,
                filename="v2.txt",
                total_size=len(payload_bytes),
                material=mat,
                metadata={"expected_updated_at": "1999-01-01T00:00:00+00:00"},
            )
            # Insufficient disk space check -> 507
            with patch("library.services.uploads.shutil.disk_usage", return_value=SimpleNamespace(free=1)):
                with override_settings(MEDIA_MIN_FREE_BYTES=1024 * 1024):
                    with self.assertRaises(uploads.ChunkUploadError) as ctx_507:
                        uploads.store_chunk(self.user, sess_bad_lock.upload_id, 0, payload_bytes)
                    self.assertEqual(ctx_507.exception.status, 507)

            uploads.store_chunk(self.user, sess_bad_lock.upload_id, 0, payload_bytes)
            with self.assertRaises(uploads.ChunkUploadConflictError):
                uploads.complete_chunked_upload(self.user, sess_bad_lock.upload_id, expected_sha256=sha)

            sess_ok = uploads.init_chunked_upload(
                self.user,
                filename="v2.txt",
                total_size=len(payload_bytes),
                material=mat,
                metadata={"expected_updated_at": mat.updated_at.isoformat(), "change_note": "chunk replace"},
            )
            uploads.store_chunk(self.user, sess_ok.upload_id, 0, payload_bytes)
            res = uploads.complete_chunked_upload(
                self.user,
                sess_ok.upload_id,
                expected_sha256=sha,
                enqueue_processing_fn=lambda _vid: None,
            )
            self.assertEqual(res["version_number"], 1)

    def test_oidc_ldap_ber_socket_exports_and_lifecycle_bulk(self):
        from library.services import exports
        from library.services.material_ops import lifecycle

        # LDAP filter encoding & search request + BER responses (entry/done/ref/errors)
        flt = oidc_ldap._encode_ldap_filter("(&(uid=alice*)(!(status=locked)))")
        self.assertTrue(flt.startswith(b"\xa0"))
        req_pkt = oidc_ldap._build_ldap_search_request("dc=example,dc=org", "(uid=alice)")
        self.assertTrue(req_pkt.startswith(b"\x30"))
        # Entry packet (0x64)
        dn = b"uid=alice,dc=example,dc=org"
        entry_pkt = oidc_ldap._ber_tlv(
            0x30,
            oidc_ldap._ber_tlv(0x02, b"\x02") + oidc_ldap._ber_tlv(0x64, oidc_ldap._ber_tlv(0x04, dn)),
        )
        kind, val = oidc_ldap._parse_ldap_search_response(entry_pkt)
        self.assertEqual((kind, val), ("entry", dn.decode()))
        # BindResponse resultCode=0 (0x61) & SearchResultDone (0x65)
        bind_pkt = oidc_ldap._ber_tlv(
            0x30,
            oidc_ldap._ber_tlv(0x02, b"\x01") + oidc_ldap._ber_tlv(0x61, oidc_ldap._ber_tlv(0x0A, b"\x00")),
        )
        self.assertEqual(oidc_ldap._parse_ldap_bind_result(bind_pkt), 0)
        done_pkt = oidc_ldap._ber_tlv(
            0x30,
            oidc_ldap._ber_tlv(0x02, b"\x02") + oidc_ldap._ber_tlv(0x65, oidc_ldap._ber_tlv(0x0A, b"\x00")),
        )
        self.assertEqual(oidc_ldap._parse_ldap_search_response(done_pkt), ("done", 0))
        ref_pkt = oidc_ldap._ber_tlv(
            0x30,
            oidc_ldap._ber_tlv(0x02, b"\x02") + oidc_ldap._ber_tlv(0x73, b""),
        )
        self.assertEqual(oidc_ldap._parse_ldap_search_response(ref_pkt), ("ref", ""))

        # OIDC exchange_oidc_code
        with (
            override_settings(
                OIDC_AUTHORIZE_URL="https://idp.example.org/auth",
                OIDC_TOKEN_URL="https://idp.example.org/token",
                OIDC_JWKS_URI="https://idp.example.org/jwks",
                OIDC_CLIENT_ID="cid",
                OIDC_CLIENT_SECRET="sec",
            ),
            patch("library.services.oidc_ldap._http_json", return_value={"id_token": "x.y.z"}) as mock_http,
        ):
            tok_resp = oidc_ldap.exchange_oidc_code("authcode", redirect_uri="https://app/cb", code_verifier="verif")
            self.assertEqual(tok_resp["id_token"], "x.y.z")
            self.assertTrue(mock_http.called)

        # exports: parse_bulk_metadata_upload & preview_and_apply_bulk_metadata + build_compilation_bundle
        mat_b = Material.objects.create(
            title="BulkExp",
            uploaded_by=self.user,
            category=self.cat,
            record_type=Material.RecordType.PUBLICATION,
        )
        mat_b.groups.add(self.grp)
        csv_bytes = f"id,title,tags,authors,journal_name\n{mat_b.pk},Bulk Renamed,t1;t2,Alice,ICML\n".encode()
        headers, rows = exports.parse_bulk_metadata_upload(SimpleUploadedFile("bulk.csv", csv_bytes))
        self.assertEqual(len(headers), 5)
        self.assertEqual(len(rows), 1)
        preview_res = exports.preview_and_apply_bulk_metadata(self.user, rows, dry_run=True)
        self.assertEqual(preview_res["valid_count"], 1)
        apply_res = exports.preview_and_apply_bulk_metadata(self.user, rows, dry_run=False)
        self.assertEqual(apply_res["updated_count"], 1)
        mat_b.refresh_from_db()
        self.assertEqual(mat_b.title, "Bulk Renamed")

        bundle_buf, bundle_stats = exports.build_compilation_bundle([mat_b], user=self.user, title="F7 Bundle")
        try:
            bundle_buf.seek(0, io.SEEK_END)
            self.assertGreater(bundle_buf.tell(), 0)
        finally:
            bundle_buf.close()
        self.assertEqual(bundle_stats["item_count"], 1)
        for bfmt in ("bibtex", "gbt7714", "apa", "ieee", "ris", "csljson", "csv", "xlsx"):
            exp_resp = exports.export_response([mat_b], bfmt, user=self.user)
            self.assertEqual(exp_resp.status_code, 200)

        # lifecycle: bulk_update_lifecycle & update_material_review_metadata
        peer_u = _make_user("f7_rev_peer")
        GroupMembership.objects.create(user=peer_u, group=self.grp, role="editor")
        rev_mat = lifecycle.update_material_review_metadata(
            self.user,
            mat_b,
            assigned_reviewer=peer_u,
            due_date="2026-12-30",
            due_note="Please check",
        )
        self.assertEqual(rev_mat.assigned_reviewer_id, peer_u.pk)
        bulk_l = lifecycle.bulk_update_lifecycle(
            [rev_mat],
            Material.LifecycleStatus.IN_REVIEW,
            self.user,
            expected_updated_at_map={rev_mat.pk: rev_mat.updated_at.isoformat()},
        )
        self.assertEqual(bulk_l["updated_count"], 1)

    def test_ldap_stdlib_starttls_search_bind_7z_cli_and_xlsx_template(self):
        from library.services import exports

        # Stdlib LDAP search-then-bind with StartTLS over mocked socket
        starttls_ok = oidc_ldap._ber_tlv(
            0x30,
            oidc_ldap._ber_tlv(0x02, b"\x01") + oidc_ldap._ber_tlv(0x78, oidc_ldap._ber_tlv(0x0A, b"\x00")),
        )
        bind_ok = oidc_ldap._ber_tlv(
            0x30,
            oidc_ldap._ber_tlv(0x02, b"\x02") + oidc_ldap._ber_tlv(0x61, oidc_ldap._ber_tlv(0x0A, b"\x00")),
        )
        bind_ok_1 = oidc_ldap._ber_tlv(
            0x30,
            oidc_ldap._ber_tlv(0x02, b"\x01") + oidc_ldap._ber_tlv(0x61, oidc_ldap._ber_tlv(0x0A, b"\x00")),
        )
        dn = b"uid=alice,dc=example,dc=org"
        entry_pkt = oidc_ldap._ber_tlv(
            0x30,
            oidc_ldap._ber_tlv(0x02, b"\x03") + oidc_ldap._ber_tlv(0x64, oidc_ldap._ber_tlv(0x04, dn)),
        )
        done_pkt = oidc_ldap._ber_tlv(
            0x30,
            oidc_ldap._ber_tlv(0x02, b"\x03") + oidc_ldap._ber_tlv(0x65, oidc_ldap._ber_tlv(0x0A, b"\x00")),
        )

        # Force ImportError on ldap3 so stdlib BER socket path executes cleanly
        import builtins

        real_import = builtins.__import__

        def _no_ldap3(name, *args, **kwargs):
            if name == "ldap3":
                raise ImportError("no ldap3")
            return real_import(name, *args, **kwargs)

        def _make_fake_sock(chunks: list[bytes]):
            sock = MagicMock()
            it = iter(chunks)
            sock.recv.side_effect = lambda _n: next(it, b"")
            return sock

        with (
            patch("builtins.__import__", side_effect=_no_ldap3),
            patch("library.services.oidc_ldap._build_ldap_ssl_context") as mock_ssl_ctx,
            override_settings(
                AUTH_LDAP_ENABLED=True,
                LDAP_SERVER_URL="ldap://ldap.example.org:389",
                LDAP_STARTTLS=True,
                LDAP_BIND_DN="cn=svc,dc=example,dc=org",
                LDAP_BIND_PASSWORD="svc-secret",
                LDAP_USER_SEARCH_BASE="dc=example,dc=org",
                LDAP_USER_SEARCH_FILTER="(uid={username})",
            ),
        ):
            # 1st connection: StartTLS -> service bind -> search entry -> search done
            sock1 = _make_fake_sock([starttls_ok])
            tls_sock1 = _make_fake_sock([bind_ok, entry_pkt, done_pkt])
            # 2nd connection: StartTLS -> user simple bind
            sock2 = _make_fake_sock([starttls_ok])
            tls_sock2 = _make_fake_sock([bind_ok])
            mock_ssl_ctx.return_value.wrap_socket.side_effect = [tls_sock1, tls_sock2]
            with patch("library.services.oidc_ldap.socket.create_connection", side_effect=[sock1, sock2]):
                ok_search = oidc_ldap._ldap_search_and_bind(
                    "ldap://ldap.example.org:389",
                    "alice",
                    "pw",
                    service_dn="cn=svc,dc=example,dc=org",
                    service_password="svc-secret",
                    search_base="dc=example,dc=org",
                    search_filter="(uid=alice)",
                )
                self.assertTrue(ok_search)

        # Plain non-StartTLS simple bind check
        with (
            patch("builtins.__import__", side_effect=_no_ldap3),
            override_settings(LDAP_STARTTLS=False),
            patch("library.services.oidc_ldap.socket.create_connection", return_value=_make_fake_sock([bind_ok_1])),
        ):
            self.assertTrue(oidc_ldap._ldap_simple_bind("ldap://ldap.example.org:389", dn.decode(), "pw"))

        # exports: bulk_metadata_template_response (.xlsx and .csv) + search_export_response
        m_exp = Material.objects.create(title="TplExp", uploaded_by=self.user, category=self.cat)
        m_exp.groups.add(self.grp)
        for fmt in ("xlsx", "csv"):
            self.assertEqual(exports.bulk_metadata_template_response([m_exp], fmt=fmt).status_code, 200)
        for fmt in ("csv", "xlsx"):
            self.assertEqual(exports.search_export_response([m_exp], fmt=fmt, user=self.user).status_code, 200)

        # archives: _inspect_7z_cli + zip traversal rejection
        slt_out = "\n".join(
            [
                "Path = folder",
                "Folder = +",
                "Size = 0",
                "",
                "Path = folder/ok.txt",
                "Folder = -",
                "Size = 12",
                "Packed Size = 6",
                "",
                "Path = ../bad.txt",
                "Folder = -",
                "Size = 5",
            ]
        )
        with tempfile.NamedTemporaryFile(suffix=".7z") as sz_tmp:
            with (
                patch("library.services.archives.shutil.which", return_value="/usr/bin/7z"),
                patch(
                    "library.services.archives.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout=slt_out, stderr=""),
                ),
            ):
                res_7z = archives._inspect_7z_cli(Path(sz_tmp.name), "7z", max_entries=100)
                self.assertEqual(res_7z["dir_count"], 1)
                self.assertGreaterEqual(len(res_7z["entries"]), 2)

        import zipfile

        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("../escape.txt", b"bad")
        with self.assertRaises(ValidationError):
            plan_ev, it_ev = archives.extract_archive_entries(
                ContentFile(zbuf.getvalue(), name="evil.zip"), filename="evil.zip", extension=".zip"
            )
            list(it_ev)


class TrackF7ServiceBranchExpansionTests(TestCase):
    def setUp(self):
        self.user = _make_user("f7_svc_owner")
        self.other = _make_user("f7_svc_other")
        self.staff = _make_user("f7_svc_staff", is_staff=True)
        self.grp = ArchiveGroup.objects.create(name="F7SvcGrp", is_public=False)
        self.grp_other = ArchiveGroup.objects.create(name="F7SvcOther", is_public=False)
        GroupMembership.objects.create(group=self.grp, user=self.user, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.grp_other, user=self.other, role=GroupMembership.Role.MANAGER)

    def _create_material_with_bytes(
        self,
        *,
        user,
        group,
        filename: str,
        payload: bytes,
        title: str = "F7 Mat",
        record_type: str = Material.RecordType.MATERIAL,
    ) -> tuple[Material, MaterialVersion]:
        sha = hashlib.sha256(payload).hexdigest()
        mat = Material.objects.create(
            title=title,
            uploaded_by=user,
            record_type=record_type,
        )
        mat.groups.add(group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name=filename,
            extension=Path(filename).suffix.lower(),
            file_size=len(payload),
            sha256=sha,
            content_type="application/octet-stream",
            created_by=user,
            status=MaterialVersion.Status.PENDING,
        )
        ver.original_file.save(f"{ver.pk}{ver.extension}", ContentFile(payload), save=True)
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_tasks_additional_file_types_and_rq_wrappers(self):
        import json as _json
        import zipfile

        # 1. Markdown (.md) + YAML frontmatter + references
        md_bytes = (
            b"---\ntitle: F7 Markdown Paper\nauthors: Alice Smith\ndoi: 10.1234/f7.md\n---\n"
            b"# Heading\nSee arXiv:2401.12345 and doi:10.5555/ref.1\n"
        )
        _, ver_md = self._create_material_with_bytes(
            user=self.user, group=self.grp, filename="note.md", payload=md_bytes, title="MD"
        )
        with patch.object(tasks, "index_version"):
            status_md = tasks.process_version(ver_md.pk)
        self.assertEqual(status_md, MaterialVersion.Status.READY)
        ver_md.refresh_from_db()
        self.assertEqual((ver_md.suggested_metadata or {}).get("doi"), "10.1234/f7.md")

        # 2. Notebook (.ipynb)
        nb_payload = _json.dumps(
            {
                "cells": [
                    {"cell_type": "markdown", "source": ["# NB Paper\n", "doi:10.9999/nb.1\n"]},
                    {"cell_type": "code", "source": ["print('hello f7')\n"], "outputs": []},
                ],
                "metadata": {"title": "NB Title"},
                "nbformat": 4,
                "nbformat_minor": 5,
            }
        ).encode()
        _, ver_nb = self._create_material_with_bytes(
            user=self.user, group=self.grp, filename="analysis.ipynb", payload=nb_payload, title="NB"
        )
        with patch.object(tasks, "index_version"):
            self.assertEqual(tasks.process_version(ver_nb.pk), MaterialVersion.Status.READY)
        ver_nb.refresh_from_db()
        self.assertIn("hello f7", ver_nb.extracted_text)

        # 3. Real PNG image (OCR disabled vs enabled mocked)
        png_buf = io.BytesIO()
        Image.new("RGB", (32, 32), color=(12, 34, 56)).save(png_buf, format="PNG")
        _, ver_png = self._create_material_with_bytes(
            user=self.user, group=self.grp, filename="fig.png", payload=png_buf.getvalue(), title="PNG"
        )
        with (
            patch.object(tasks, "index_version"),
            patch.object(tasks, "should_run_ocr", return_value=True),
            patch.object(
                tasks,
                "run_ocr",
                return_value=SimpleNamespace(
                    ocr_applied=True,
                    combined_text="OCR extracted line",
                    to_extraction_meta=lambda: {"ocr_applied": True, "ocr_backend": "mock"},
                ),
            ),
        ):
            self.assertEqual(tasks.process_version(ver_png.pk), MaterialVersion.Status.READY)
        ver_png.refresh_from_db()
        self.assertIn("OCR extracted line", ver_png.extracted_text)

        # 4. ZIP archive index text extraction
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("README.md", "# Archive Readme\nF7 zip text")
            zf.writestr("src/app.py", "print(1)\n")
        _, ver_zip = self._create_material_with_bytes(
            user=self.user, group=self.grp, filename="bundle.zip", payload=zbuf.getvalue(), title="ZIP"
        )
        with patch.object(tasks, "index_version"):
            self.assertEqual(tasks.process_version(ver_zip.pk), MaterialVersion.Status.READY)
        ver_zip.refresh_from_db()
        self.assertIn("Archive Readme", ver_zip.extracted_text)

        # 5. XLSX via mocked _create_office_preview success + failure branch
        xbuf = io.BytesIO()
        with zipfile.ZipFile(xbuf, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("xl/workbook.xml", "<workbook/>")
        _, ver_xlsx = self._create_material_with_bytes(
            user=self.user, group=self.grp, filename="sheet.xlsx", payload=xbuf.getvalue(), title="XLSX"
        )
        with (
            patch.object(tasks, "index_version"),
            patch.object(tasks, "_create_office_preview", side_effect=RuntimeError("no loffice")),
        ):
            self.assertEqual(tasks.process_version(ver_xlsx.pk), MaterialVersion.Status.READY)
        ver_xlsx.refresh_from_db()
        self.assertIn("预览暂不可用", ver_xlsx.error_message)

        # 6. RQ thin task wrappers
        with (
            patch.object(tasks, "rebuild_search_index_all", return_value=7) as mock_reb,
            patch.object(tasks, "index_materials") as mock_im,
            patch.object(tasks, "index_versions") as mock_iv,
            patch.object(tasks, "delete_materials_from_index") as mock_del,
        ):
            self.assertEqual(tasks.rebuild_search_index_task(), 7)
            tasks.index_materials_task([ver_md.material_id])
            tasks.index_versions_task([ver_md.pk])
            tasks.delete_materials_from_index_task([ver_md.material_id])
            mock_reb.assert_called_once_with()
            mock_im.assert_called_once_with([ver_md.material_id])
            mock_iv.assert_called_once_with([ver_md.pk])
            mock_del.assert_called_once_with([ver_md.material_id])

    def test_meili_search_and_notifications_dispatch_paths(self):
        from django.core import mail

        from library.models import Notification, NotificationWebhook

        mat, _ = self._create_material_with_bytes(
            user=self.user, group=self.grp, filename="doc.md", payload=b"# Title\nhello", title="Searchable"
        )

        # 1. Meili ensure_index, update_index_settings, get_index_stats, check_search_health, rebuild_search_index_all
        with (
            override_settings(MEILI_ENABLED=True, MEILI_URL="http://127.0.0.1:17700", MEILI_INDEX="f7_idx"),
            patch.object(meili.requests, "get") as mock_get,
            patch.object(meili.requests, "post") as mock_post,
            patch.object(meili.requests, "patch") as mock_patch,
            patch.object(meili.requests, "put") as mock_put,
            patch.object(meili.requests, "delete") as mock_del,
        ):
            meili.reset_meili_circuit()
            ok_task = SimpleNamespace(status_code=200, ok=True, json=lambda: {"taskUid": 1, "status": "succeeded"})
            mock_get.return_value = SimpleNamespace(
                status_code=200,
                ok=True,
                json=lambda: {"status": "succeeded", "numberOfDocuments": 3, "isIndexing": False},
                raise_for_status=lambda: None,
            )
            mock_post.return_value = SimpleNamespace(
                status_code=200,
                ok=True,
                json=lambda: {"taskUid": 2, "estimatedTotalHits": 2},
                raise_for_status=lambda: None,
            )
            mock_patch.return_value = SimpleNamespace(
                status_code=200,
                ok=True,
                json=lambda: {"taskUid": 3},
                raise_for_status=lambda: None,
            )
            mock_put.return_value = SimpleNamespace(
                status_code=202,
                ok=True,
                json=lambda: {"taskUid": 4},
                raise_for_status=lambda: None,
            )
            mock_del.return_value = ok_task

            self.assertTrue(meili.check_search_health())
            stats = meili.get_index_stats()
            self.assertTrue(stats["stats_available"])
            self.assertEqual(stats["active_documents"], 2)
            self.assertTrue(meili.sync_search_settings_safe(wait=True))
            rebuilt = meili.rebuild_search_index_all(chunk_size=10)
            self.assertGreaterEqual(rebuilt, 1)

            # Request failure opens circuit after repeated errors
            meili.reset_meili_circuit()
            mock_get.side_effect = requests.ConnectionError("down")
            self.assertFalse(meili.check_search_health())
            st_bad = meili.get_index_stats()
            self.assertFalse(st_bad["stats_available"])
            mock_get.side_effect = None
            meili.reset_meili_circuit()

        # 2. Notifications: webhook delivery 503 retryable vs 400 non-retryable & email task
        notif = Notification.objects.create(
            recipient=self.user,
            actor=self.user,
            group=self.grp,
            material=mat,
            kind=Notification.Kind.ANNOTATION_REPLY,
            title="F7 Alert",
            body="Alert body",
            link_url=f"/materials/{mat.pk}/",
        )
        wh = NotificationWebhook.objects.create(
            name="F7 Hook",
            url="https://hooks.example.com/teaminfo",
            group=self.grp,
            provider=NotificationWebhook.Provider.GENERIC_JSON,
            is_active=True,
            secret="f7-secret-token",
            created_by=self.user,
        )

        # Email task disabled vs enabled + error path
        with override_settings(NOTIFICATION_EMAIL_ENABLED=False):
            self.assertEqual(notifications.dispatch_email_notification_task(notif.pk)["skipped"], "disabled")
        with (
            override_settings(
                NOTIFICATION_EMAIL_ENABLED=True,
                EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                PUBLIC_BASE_URL="https://library.example.edu",
            ),
        ):
            res_mail = notifications.dispatch_email_notification_task(notif.pk)
            self.assertTrue(res_mail["email_sent"])
            self.assertIn("https://library.example.edu/materials/", mail.outbox[-1].body)

        from urllib.parse import urlparse

        # Webhook 503 -> WebhookRetryableError; 400 -> non-retryable dict
        resp_503 = requests.Response()
        resp_503.status_code = 503
        err_503 = requests.HTTPError("503", response=resp_503)
        resp_400 = requests.Response()
        resp_400.status_code = 400
        err_400 = requests.HTTPError("400", response=resp_400)
        parsed_wh = urlparse(wh.url)
        with (
            override_settings(NOTIFICATION_WEBHOOK_ENABLED=True, NOTIFICATION_WEBHOOK_STRICT_DNS=False),
            patch.object(
                notifications,
                "resolve_and_pin_webhook_target",
                return_value=("93.184.216.34", 443, parsed_wh),
            ),
            patch.object(
                notifications.requests,
                "post",
                return_value=SimpleNamespace(status_code=503, raise_for_status=lambda: (_ for _ in ()).throw(err_503)),
            ),
        ):
            with self.assertRaises(notifications.WebhookRetryableError):
                notifications.dispatch_webhook_delivery_task(notif.pk, wh.pk)

        with (
            override_settings(NOTIFICATION_WEBHOOK_ENABLED=True, NOTIFICATION_WEBHOOK_STRICT_DNS=False),
            patch.object(
                notifications,
                "resolve_and_pin_webhook_target",
                return_value=("93.184.216.34", 443, parsed_wh),
            ),
            patch.object(
                notifications.requests,
                "post",
                return_value=SimpleNamespace(status_code=400, raise_for_status=lambda: (_ for _ in ()).throw(err_400)),
            ),
        ):
            res_400 = notifications.dispatch_webhook_delivery_task(notif.pk, wh.pk)
            self.assertFalse(res_400["dispatched"])
            self.assertFalse(res_400["retryable"])

        # Enqueue dispatch async branch with fake django_rq
        fake_queue = MagicMock()
        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                NOTIFICATION_WEBHOOK_ENABLED=True,
                NOTIFICATION_EMAIL_ENABLED=True,
                RQ_QUEUES={"notifications": {}},
            ),
            patch("django_rq.get_queue", return_value=fake_queue),
        ):
            notifications.enqueue_notification_dispatch(notif.pk)
            self.assertGreaterEqual(fake_queue.enqueue.call_count, 2)

    def test_uploads_storage_exports_and_permissions_edge_cases(self):
        import os

        from django.core.management import call_command

        from library import permissions
        from library.models import PersonalAccessToken, StoredFile
        from library.services import exports

        # 1. Chunked upload duplicate_resolution="new_version" & allow_duplicate=True
        payload = b"%PDF-1.4\nf7 chunked dedup payload\n"
        sha = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-svc-") as tmpd:
            with override_settings(MEDIA_ROOT=tmpd):
                existing_mat, _ = self._create_material_with_bytes(
                    user=self.user, group=self.grp, filename="orig.pdf", payload=payload, title="Existing Target"
                )
                sess = uploads.init_chunked_upload(
                    self.user,
                    group=self.grp,
                    filename="v2.pdf",
                    total_size=len(payload),
                    expected_sha256=sha,
                )
                uploads.store_chunk(self.user, sess.upload_id, 0, payload, chunk_sha256=sha)
                with (
                    patch.object(uploads, "scan_upload_content_security", return_value={"status": "clean"}),
                    patch.object(tasks, "enqueue_process_version"),
                ):
                    res_nv = uploads.complete_chunked_upload(
                        self.user,
                        sess.upload_id,
                        duplicate_resolution="new_version",
                        duplicate_target_material_id=existing_mat.pk,
                    )
                self.assertEqual(res_nv["material_id"], existing_mat.pk)
                self.assertEqual(res_nv["version_number"], 2)

                # Separate duplicate with allow_duplicate=True reusing CAS StoredFile
                sess2 = uploads.init_chunked_upload(
                    self.user,
                    group=self.grp,
                    filename="sep.pdf",
                    total_size=len(payload),
                    expected_sha256=sha,
                )
                uploads.store_chunk(self.user, sess2.upload_id, 0, payload, chunk_sha256=sha)
                with (
                    patch.object(uploads, "scan_upload_content_security", return_value={"status": "clean"}),
                    patch.object(tasks, "enqueue_process_version"),
                ):
                    res_sep = uploads.complete_chunked_upload(
                        self.user,
                        sess2.upload_id,
                        allow_duplicate=True,
                    )
                self.assertNotEqual(res_sep["material_id"], existing_mat.pk)

                # 2. verify_storage command & run_storage_gc _pending_uploads + objects orphan cleanup
                out_json = io.StringIO()
                call_command("verify_storage", "--json", stdout=out_json)
                self.assertIn("checked_versions", out_json.getvalue())

                orphan_obj = Path(tmpd) / "objects" / "ab" / "cd" / ("f" * 64)
                orphan_obj.parent.mkdir(parents=True, exist_ok=True)
                orphan_obj.write_bytes(b"orphan-blob")
                old_ts = timezone.now().timestamp() - 7200
                os.utime(orphan_obj, (old_ts, old_ts))

                orphan_pending = Path(tmpd) / "_pending_uploads" / "stale_token" / "blob.bin"
                orphan_pending.parent.mkdir(parents=True, exist_ok=True)
                orphan_pending.write_bytes(b"stale-pending")
                os.utime(orphan_pending, (old_ts, old_ts))

                gc_stats = storage_governance.run_storage_gc(grace_hours=0.1, dry_run=False)
                self.assertGreaterEqual(gc_stats["orphan_objects_deleted"], 1)
                self.assertFalse(orphan_obj.exists())

                # Verify StoredFile unreferenced count doesn't break clean path
                sf_orphan = StoredFile.objects.create(sha256="e" * 64, file_size=4, content_type="text/plain")
                sf_orphan.delete()

        # 3. Permissions PAT group scope & role edge cases
        pat, _ = PersonalAccessToken.create_token(
            user=self.user,
            name="f7-cidr",
            scopes=["read", "write"],
            allowed_groups=[self.grp],
            allowed_cidrs=["10.20.0.0/16"],
        )
        self.assertTrue(permissions.can_delete_material(self.user, existing_mat, token=pat))
        self.assertTrue(permissions.can_annotate_material(self.user, existing_mat, token=pat))
        self.assertTrue(permissions.can_lock_object(self.user, existing_mat, token=pat))
        self.assertFalse(permissions.can_cross_group_move(self.user, self.grp, self.grp_other, token=pat))

        # 4. exports.preview_and_apply_bulk_metadata error/ACL/conflict/atomic rollback
        mat_other, _ = self._create_material_with_bytes(
            user=self.other, group=self.grp_other, filename="o.txt", payload=b"other", title="Other"
        )
        grp_ro = ArchiveGroup.objects.create(name="F7RoGrp", is_public=True, allow_public_write=False)
        mat_ro, _ = self._create_material_with_bytes(
            user=self.other, group=grp_ro, filename="ro.txt", payload=b"ro", title="Readonly"
        )
        rows_bad = [
            {"material_id": str(existing_mat.pk), "title": "Updated Once", "tags": "t1"},
            {"material_id": str(mat_other.pk), "title": "Not Found"},
            {"material_id": str(mat_ro.pk), "title": "No Write ACL"},
            {"material_id": str(existing_mat.pk), "expected_updated_at": "1999-01-01T00:00:00Z", "title": "Conflict"},
            {"material_id": str(existing_mat.pk), "document_date": "not-a-date"},
        ]
        summary = exports.preview_and_apply_bulk_metadata(
            self.user,
            rows_bad,
            dry_run=False,
            atomic_batch=True,
        )
        self.assertGreaterEqual(summary["acl_error_count"], 1)
        self.assertGreaterEqual(summary["conflict_count"], 1)
        self.assertGreaterEqual(summary["error_count"], 1)
        existing_mat.refresh_from_db()
        self.assertEqual(existing_mat.title, "Existing Target")

    def test_ocr_watermark_hybrid_search_and_archive_edge_paths(self):
        import json as _json
        import zipfile

        from django.core.exceptions import PermissionDenied
        from pypdf import PdfWriter

        from library.services import ocr, watermark
        from library.services.search import hybrid

        # 1. OCR: select_pdf_pages_for_ocr, merge_pdf_page_texts, run_ocr (http, rapidocr partial, tesseract rescue)
        low_pages, skipped = ocr.select_pdf_pages_for_ocr(["abc", "long enough text " * 5], min_chars_per_page=10)
        self.assertEqual(low_pages, [1])
        self.assertEqual(skipped, 0)
        merged = ocr.merge_pdf_page_texts(["", "page2"], [(1, "first page ocr")])
        self.assertIn("first page ocr", merged)
        self.assertIn("page2", merged)

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-ocr-") as tmpd:
            pdf_p = Path(tmpd) / "scan.pdf"
            w = PdfWriter()
            w.add_blank_page(width=200, height=200)
            with pdf_p.open("wb") as fh:
                w.write(fh)
            img_p = Path(tmpd) / "p1.png"
            Image.new("RGB", (20, 20), color=(255, 255, 255)).save(img_p, format="PNG")

            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="auto", OCR_HTTP_URL="http://127.0.0.1:18888/ocr"),
                patch.object(ocr, "_run_http_ocr", return_value=[(1, "HTTP OCR Result")]),
            ):
                res_http = ocr.run_ocr(pdf_p, ".pdf")
            self.assertEqual(res_http.backend_used, "http")
            self.assertEqual(res_http.status, "ok")

            def _fake_rapid(rendered, **kwargs):
                st = kwargs.get("stats")
                if isinstance(st, dict):
                    st.update({"attempted_pages": 2, "succeeded_pages": 1, "failed_pages": [2], "timed_out": False})
                return [(1, "Rapid page 1")]

            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="rapidocr"),
                patch.object(ocr, "_render_pdf_pages", return_value=[(1, img_p)]),
                patch.object(ocr, "_run_rapidocr_images", side_effect=_fake_rapid),
            ):
                res_rapid = ocr.run_ocr(pdf_p, ".pdf")
            self.assertEqual(res_rapid.status, "partial")

            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="tesseract"),
                patch.object(ocr, "_render_pdf_pages", return_value=[(1, img_p)]),
                patch.object(ocr, "_run_tesseract_images", side_effect=[[(1, "ab")], [(1, "Rescued high DPI text")]]),
            ):
                res_tess = ocr.run_ocr(pdf_p, ".pdf")
            self.assertEqual(res_tess.backend_used, "tesseract")
            self.assertIn("Rescued high DPI text", res_tess.combined_text)

            # 2. Watermark: ASCII + CJK, disk cache hit, prune_watermark_disk_cache
            with override_settings(MEDIA_ROOT=tmpd):
                pdf_bytes = pdf_p.read_bytes()
                wm_ascii = watermark.apply_pdf_watermark(pdf_bytes, username="alice", request_id="r1")
                wm_cjk = watermark.apply_pdf_watermark(pdf_bytes, username="张三", request_id="r2")
                self.assertTrue(wm_ascii.startswith(b"%PDF-"))
                self.assertTrue(wm_cjk.startswith(b"%PDF-"))
                with patch("library.services.watermark.time.time", return_value=1700000000.0):
                    cached1 = watermark.get_or_build_watermarked_pdf_file(
                        pdf_p, watermark_identity="u1", username="张三"
                    )
                    cached2 = watermark.get_or_build_watermarked_pdf_file(
                        pdf_p, watermark_identity="u1", username="张三"
                    )
                self.assertEqual(cached1, cached2)
                pruned = watermark.prune_watermark_disk_cache(max_age_seconds=0, max_bytes=1)
                self.assertGreaterEqual(pruned["removed_files"], 1)

        # 3. Hybrid search embeddings: batch + query + HTTP 503 circuit + cache
        with override_settings(
            SEMANTIC_SEARCH_ENABLED=True,
            EMBEDDING_API_URL="http://127.0.0.1:18899/v1/embeddings",
            EMBEDDING_DIMENSIONS=4,
            EMBEDDING_CB_FAILURE_THRESHOLD=2,
        ):
            hybrid.reset_embedding_circuit()

            class _FakeHTTPResp:
                def __init__(self, body_bytes: bytes, status: int = 200):
                    self.status = status
                    self._body = body_bytes
                    self.headers = {"Content-Length": str(len(body_bytes))}

                def read(self, n=-1):
                    return self._body

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            vec_payload = _json.dumps({"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]}).encode()
            with patch("urllib.request.urlopen", return_value=_FakeHTTPResp(vec_payload)):
                vecs = hybrid.fetch_embeddings_batch(["hello hybrid world"])
                self.assertEqual(vecs, [[0.1, 0.2, 0.3, 0.4]])
                q_params = hybrid.build_hybrid_search_params("hello hybrid world", semantic_ratio=0.6)
                self.assertIn("vector", q_params)
                self.assertEqual(q_params["hybrid"]["semanticRatio"], 0.6)

            # Failure opens embedding circuit cleanly
            with patch("urllib.request.urlopen", side_effect=OSError("conn refused")):
                self.assertEqual(hybrid.fetch_embeddings_batch(["uncached text a"]), [None])
                self.assertEqual(hybrid.fetch_embeddings_batch(["uncached text b"]), [None])
            self.assertTrue(hybrid.get_embedding_circuit_state()["is_open"])
            hybrid.reset_embedding_circuit()

        # 4. Archives edge paths: .rar bsdtar symlink/special/oversized + extract_archive_to_folder permission/locked
        rar_sample = (
            "-rw-r--r-- 0 root root 100 Jan 01 2025 safe/paper.pdf\n"
            "lrwxrwxrwx 0 root root 10 Jan 01 2025 link.txt -> /etc/passwd\n"
            "prw-r--r-- 0 root root 0 Jan 01 2025 fifo_pipe\n"
            "-rw-r--r-- 0 root root 9999999999 Jan 01 2025 huge.bin\n"
        )
        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-arch-") as tmpd:
            rar_p = Path(tmpd) / "test.rar"
            rar_p.write_bytes(b"Rar!\x1a\x07\x00")
            with (
                patch(
                    "library.services.archives.shutil.which",
                    side_effect=lambda name: "/usr/bin/bsdtar" if name == "bsdtar" else None,
                ),
                patch(
                    "library.services.archives.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout=rar_sample, stderr=""),
                ),
            ):
                rar_info = archives._inspect_rar_cli(rar_p, max_entries=100)
            self.assertEqual(rar_info["archive_format"], "rar")
            self.assertGreaterEqual(sum(1 for row in rar_info["entries"] if not row["is_safe"]), 3)

            locked_dir = Folder.objects.create(group=self.grp, name="LockedDest", created_by=self.user, is_locked=True)
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("ok.txt", "content")
            with (
                override_settings(MEDIA_ROOT=tmpd),
                self.assertRaises(PermissionDenied),
            ):
                archives.extract_archive_to_folder(
                    self.other,
                    ContentFile(zbuf.getvalue(), name="x.zip"),
                    filename="x.zip",
                    extension=".zip",
                    group=self.grp,
                    target_folder=locked_dir,
                )

        # 5. Passages window extraction on synced chunks + search_tokens
        from library.services.search import passages

        _, ver_p = self._create_material_with_bytes(
            user=self.user, group=self.grp, filename="passages.txt", payload=b"Alpha Beta Gamma", title="PassageMat"
        )
        ver_p.extracted_text = "Transformer attention mechanism passage test"
        ver_p.save(update_fields=["extracted_text"])
        windows = passages.fetch_extracted_text_windows([ver_p.pk], "attention mechanism")
        self.assertIn(ver_p.pk, windows)
        self.assertIn("attention mechanism", windows[ver_p.pk])

    def test_tasks_uploads_storage_and_lexical_deep_branches(self):
        import os
        import zipfile

        from pypdf import PdfWriter

        from library.models import StoredFile
        from library.services.search import lexical

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-deep-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            # 1. tasks.py internal helpers: _is_safe_office_zip (deflate + bad CRC), _extract_zip_index_text, _run_pdftotext_bounded
            bad_zip = Path(tmpd) / "bad_crc.docx"
            with zipfile.ZipFile(bad_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("word/document.xml", "<w:document>hello deflate world</w:document>" * 5)
            self.assertTrue(tasks._is_safe_office_zip(bad_zip, "word/document.xml"))
            self.assertFalse(tasks._is_safe_office_zip(bad_zip, "xl/workbook.xml"))

            idx_zip = Path(tmpd) / "multi.zip"
            with zipfile.ZipFile(idx_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("README.md", "# Project Readme\nImportant terms inside")
                zf.writestr("docs/a.txt", "a")
                zf.writestr("docs/b.txt", "b")
            ztxt = tasks._extract_zip_index_text(idx_zip, max_entries=2)
            self.assertIn("Project Readme", ztxt)

            pdf_p = Path(tmpd) / "multi.pdf"
            w = PdfWriter()
            w.add_blank_page(width=200, height=200)
            w.add_blank_page(width=200, height=200)
            with pdf_p.open("wb") as fh:
                w.write(fh)
            with (
                patch("library.services.tasks.shutil.which", return_value="/usr/bin/pdftotext"),
                patch(
                    "library.services.tasks.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout=b"Page 1 text\fPage 2 text\f"),
                ),
            ):
                pt_res = tasks._run_pdftotext_bounded(pdf_p)
            self.assertIsNotNone(pt_res)
            self.assertEqual(pt_res[1], 2)
            with (
                patch("library.services.tasks.shutil.which", return_value="/usr/bin/pdftotext"),
                patch(
                    "library.services.tasks.subprocess.run",
                    return_value=SimpleNamespace(returncode=1, stdout=b""),
                ),
            ):
                self.assertIsNone(tasks._run_pdftotext_bounded(pdf_p))

            # 2. uploads.py: _atomically_place_blob_from_path (EXDEV fallback), _ensure_stream_blob_on_disk, error paths
            src_blob = Path(tmpd) / "src.bin"
            src_blob.write_bytes(b"cas-fallback-payload")
            sha_b = hashlib.sha256(b"cas-fallback-payload").hexdigest()
            dst_blob = Path(tmpd) / "objects" / "11" / "22" / sha_b
            with patch("library.services.uploads.os.link", side_effect=OSError(errno.EXDEV, "cross-dev")):
                self.assertTrue(uploads._atomically_place_blob_from_path(src_blob, dst_blob, sha_b))
            self.assertTrue(dst_blob.is_file())
            self.assertFalse(uploads._atomically_place_blob_from_path(src_blob, dst_blob, sha_b))

            sf_missing = StoredFile(sha256=sha_b, file_size=20, content_type="text/plain")
            sf_missing.file.name = f"objects/33/44/{sha_b}"
            rebuilt_list: list[str] = []
            uploads._ensure_stream_blob_on_disk(sf_missing, lambda: io.BytesIO(b"cas-fallback-payload"), rebuilt_list)
            self.assertEqual(rebuilt_list, [f"objects/33/44/{sha_b}"])

            # Chunked upload error paths: missing chunks, invalid sha, expired session, HASH_DUPLICATE
            s_err = uploads.init_chunked_upload(
                self.user, group=self.grp, filename="miss.pdf", total_size=20, expected_sha256=""
            )
            with self.assertRaises(uploads.ChunkUploadValidationError):
                uploads.complete_chunked_upload(self.user, s_err.upload_id)
            with self.assertRaises(uploads.ChunkUploadValidationError):
                uploads.complete_chunked_upload(self.user, s_err.upload_id, expected_sha256="not-hex")

            # 3. storage_governance.py: estimate_orphan_storage & run_storage_gc across thumbnails, tiff_pages, originals, _pending_uploads, _chunk_uploads
            old_ts = timezone.now().timestamp() - 90_000
            for rel_dir, fname in (
                ("originals", "orphan_orig.bin"),
                ("previews", "orphan_prev.pdf"),
                ("thumbnails", f"{'a' * 64}_w320.webp"),
                ("tiff_pages", f"{'b' * 64}_p1.png"),
                ("_pending_uploads/tok1", "staged.bin"),
                ("_chunk_uploads/dead_id", "upload.part"),
            ):
                p = Path(tmpd) / rel_dir / fname
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"orphan-bytes")
                os.utime(p, (old_ts, old_ts))

            est = storage_governance.estimate_orphan_storage(grace_hours=0)
            self.assertGreaterEqual(est["orphan_thumbnail_count"], 1)
            self.assertGreaterEqual(est["orphan_tiff_page_count"], 1)
            self.assertGreaterEqual(est["orphan_original_count"], 1)
            self.assertGreaterEqual(est["orphan_preview_count"], 1)
            self.assertGreaterEqual(est["orphan_pending_upload_count"], 1)

            dry_gc = storage_governance.run_storage_gc(dry_run=True, grace_hours=0.1)
            self.assertGreaterEqual(dry_gc["reclaimed_bytes"], 60)
            real_gc = storage_governance.run_storage_gc(dry_run=False, grace_hours=0.1)
            self.assertGreaterEqual(real_gc["orphan_thumbnails_deleted"], 1)
            self.assertGreaterEqual(real_gc["orphan_tiff_pages_deleted"], 1)

            # 4. lexical.py: find_similar_materials (CJK + Meili + DB fallback) & search_materials
            m_sim1, _ = self._create_material_with_bytes(
                user=self.user,
                group=self.grp,
                filename="sim1.txt",
                payload=b"sim1",
                title="深度学习与注意力机制综述",
            )
            m_sim1.tags = "深度学习;AI"
            m_sim1.save(update_fields=["tags"])
            m_sim2, _ = self._create_material_with_bytes(
                user=self.user,
                group=self.grp,
                filename="sim2.txt",
                payload=b"sim2",
                title="深度学习模型压缩",
            )
            m_sim2.tags = "深度学习"
            m_sim2.save(update_fields=["tags"])
            with (
                override_settings(MEILI_ENABLED=True, MEILI_URL="http://127.0.0.1:17700", MEILI_INDEX="f7"),
                patch.object(
                    lexical.requests,
                    "post",
                    return_value=SimpleNamespace(
                        ok=True,
                        status_code=200,
                        json=lambda: {"hits": [{"id": m_sim2.pk}]},
                        raise_for_status=lambda: None,
                    ),
                ),
            ):
                sim_list = lexical.find_similar_materials(m_sim1, self.user, limit=5)
                self.assertIn(m_sim2, sim_list)
                # Also search_materials with mocked Meili search payload
                with patch.object(
                    lexical.requests,
                    "post",
                    return_value=SimpleNamespace(
                        ok=True,
                        status_code=200,
                        json=lambda: {"hits": [{"id": m_sim1.pk}], "estimatedTotalHits": 1},
                        raise_for_status=lambda: None,
                    ),
                ):
                    sr = lexical.search_materials(self.user, "深度学习")
                    self.assertTrue(len(sr) >= 1)

    def test_storage_gc_artifacts_meili_search_tasks_pdf_and_notifications_providers(self):
        import os

        from pypdf import PdfWriter

        from library.models import Folder, Notification, NotificationWebhook, StoredFile
        from library.services import exports

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-deep-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            # 1. storage_governance: thumbnails + tiff_pages + previews + originals + objects + pending + GC
            old_ts = timezone.now().timestamp() - 7200
            for rel_p in (
                f"thumbnails/{'a' * 64}.webp",
                f"tiff_pages/{'b' * 64}_p1.png",
                "previews/999_orphan.pdf",
                "originals/999_orphan.txt",
                "_pending_uploads/tok123/f.bin",
            ):
                fp = Path(tmpd) / rel_p
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(b"orphan-artifact")
                os.utime(fp, (old_ts, old_ts))

            est = storage_governance.estimate_orphan_storage(grace_hours=0.1)
            self.assertGreaterEqual(est["orphan_thumbnail_count"], 1)
            self.assertGreaterEqual(est["orphan_tiff_page_count"], 1)
            self.assertGreaterEqual(est["orphan_preview_count"], 1)
            self.assertGreaterEqual(est["orphan_original_count"], 1)

            gc_res = storage_governance.run_storage_gc(grace_hours=0.1, dry_run=False)
            self.assertGreaterEqual(gc_res["orphan_thumbnails_deleted"], 1)
            self.assertGreaterEqual(gc_res["orphan_tiff_pages_deleted"], 1)
            self.assertGreaterEqual(gc_res["orphan_previews_deleted"], 1)
            self.assertGreaterEqual(gc_res["orphan_originals_deleted"], 1)

            # 2. tasks.process_version PDF + OCR + external enricher + _create_office_preview success
            w = PdfWriter()
            w.add_blank_page(width=200, height=200)
            w.add_blank_page(width=200, height=200)
            pbuf = io.BytesIO()
            w.write(pbuf)
            mat_pdf, ver_pdf = self._create_material_with_bytes(
                user=self.user, group=self.grp, filename="ocr_target.pdf", payload=pbuf.getvalue(), title="OcrPdf"
            )
            fake_ocr_res = SimpleNamespace(
                ocr_applied=True,
                pages=[(1, "OCR PDF p1 doi:10.1234/f7.ocr"), (2, "OCR PDF p2")],
                combined_text="OCR PDF p1 doi:10.1234/f7.ocr\fOCR PDF p2",
                page_count=2,
                to_extraction_meta=lambda: {"ocr_applied": True, "ocr_backend": "mock", "ocr_status": "ok"},
            )
            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="rapidocr", ENABLE_EXTERNAL_METADATA_ENRICHER=True),
                patch.object(tasks, "run_ocr", return_value=fake_ocr_res),
                patch.object(
                    tasks,
                    "enrich_metadata_from_external",
                    return_value={"title": "Enriched PDF Title", "authors": "Lin", "publication_year": 2025},
                ),
                patch.object(tasks, "index_version"),
            ):
                self.assertEqual(tasks.process_version(ver_pdf.pk), MaterialVersion.Status.READY)
            ver_pdf.refresh_from_db()
            self.assertIn("OCR PDF p1", ver_pdf.extracted_text)

            # Idempotent already-READY skip
            with patch.object(tasks, "index_version") as mock_iv:
                self.assertEqual(tasks.process_version(ver_pdf.pk), MaterialVersion.Status.READY)
                mock_iv.assert_called_once()

            # _create_office_preview mocked subprocess success writing source.pdf
            src_docx = Path(tmpd) / "in.docx"
            src_docx.write_bytes(b"PK\x03\x04dummy")

            def _fake_lo(cmd, **kwargs):
                outdir = Path(cmd[cmd.index("--outdir") + 1])
                (outdir / "source.pdf").write_bytes(pbuf.getvalue())
                return SimpleNamespace(returncode=0)

            with patch.object(tasks.subprocess, "run", side_effect=_fake_lo):
                tasks._create_office_preview(ver_pdf, src_docx, ".docx")

            # 3. Meili: index_materials, delete_materials_from_index, reindex_folder_subtree_materials, search_materials
            fld = Folder.objects.create(group=self.grp, name="MeiliSubtree", created_by=self.user)
            mat_pdf.folder = fld
            mat_pdf.save(update_fields=["folder"])
            with (
                override_settings(MEILI_ENABLED=True, MEILI_URL="http://127.0.0.1:17700", MEILI_INDEX="f7_idx"),
                patch.object(meili, "_ensure_index_cached"),
                patch.object(
                    meili.requests,
                    "put",
                    return_value=SimpleNamespace(
                        status_code=202, ok=True, json=lambda: {"taskUid": 1}, raise_for_status=lambda: None
                    ),
                ),
                patch.object(
                    meili.requests,
                    "post",
                    return_value=SimpleNamespace(
                        status_code=200,
                        ok=True,
                        json=lambda: {"hits": [{"id": mat_pdf.pk}], "estimatedTotalHits": 1},
                        raise_for_status=lambda: None,
                    ),
                ),
                patch.object(meili, "enqueue_index_materials") as mock_enq_m,
            ):
                meili.reset_meili_circuit()
                meili.index_materials([mat_pdf.pk])
                meili.delete_materials_from_index([mat_pdf.pk])
                moved_ids = meili.reindex_folder_subtree_materials(fld)
                self.assertEqual(moved_ids, [mat_pdf.pk])
                meili.reindex_material_after_annotation_change(mat_pdf.pk)
                self.assertEqual(mock_enq_m.call_count, 2)

            # 4. Notifications: WECOM, FEISHU, DINGTALK payload formatting + notify_group_upload + dispatch_notification_task
            notif = Notification.objects.create(
                recipient=self.user,
                actor=self.user,
                group=self.grp,
                material=mat_pdf,
                kind=Notification.Kind.ANNOTATION_REPLY,
                title="Upload Ready",
                body="Processed PDF",
                link_url=f"/materials/{mat_pdf.pk}/",
            )
            for prov in (
                NotificationWebhook.Provider.WECOM,
                NotificationWebhook.Provider.FEISHU,
                NotificationWebhook.Provider.DINGTALK,
                NotificationWebhook.Provider.GENERIC_JSON,
            ):
                wh = NotificationWebhook(
                    name=f"Hook-{prov}",
                    url="https://hooks.example.com/p",
                    provider=prov,
                    group=self.grp,
                    is_active=True,
                    created_by=self.user,
                )
                payload = notifications.format_webhook_payload(wh, notif)
                self.assertTrue(isinstance(payload, dict))
                wh.save()

            from urllib.parse import urlparse

            with (
                override_settings(
                    NOTIFICATION_WEBHOOK_ENABLED=True,
                    NOTIFICATION_EMAIL_ENABLED=True,
                    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                ),
                patch.object(
                    notifications,
                    "resolve_and_pin_webhook_target",
                    return_value=("93.184.216.34", 443, urlparse("https://hooks.example.com/p")),
                ),
                patch.object(
                    notifications.requests,
                    "post",
                    return_value=SimpleNamespace(status_code=200, ok=True, raise_for_status=lambda: None),
                ),
            ):
                disp_res = notifications.dispatch_notification_task(notif.pk)
                self.assertGreaterEqual(disp_res["dispatched"], 1)
                self.assertTrue(disp_res["email_sent"])
                notifications.notify_lifecycle_changed(mat_pdf, "draft", "approved", actor=self.staff)

            # 5. exports: parse_bulk_metadata_upload XLSX + search_export_response csv/xlsx/bib/json
            import openpyxl

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["material_id", "title", "tags"])
            ws.append([mat_pdf.pk, "XLSX Bulk Title", "xlsx;tag"])
            x_io = io.BytesIO()
            wb.save(x_io)
            hdrs, x_rows = exports.parse_bulk_metadata_upload(
                SimpleUploadedFile(
                    "meta.xlsx",
                    x_io.getvalue(),
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            )
            self.assertEqual(len(x_rows), 1)
            self.assertIn("material_id", hdrs)

            StoredFile.objects.create(sha256="f" * 64, file_size=0, content_type="text/plain")

    def test_tasks_ipynb_archives_storage_gc_and_uploads_branches(self):
        from datetime import datetime, timedelta
        import io
        import json
        import os
        from pathlib import Path
        import subprocess
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        import zipfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from django.utils import timezone

        from library.models import Material, StoredFile, UploadBatchItem
        from library.services import archives, storage_governance, tasks, uploads

        # 1. tasks.py: _extract_ipynb_index_text edge outputs & size cap + _extract_archive_index_text
        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-svc2-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            nb_path = Path(tmpd) / "rich.ipynb"
            nb_payload = {
                "cells": [
                    "not-a-dict",
                    {
                        "cell_type": "markdown",
                        "source": [
                            "# Intro\n",
                            "![img](data:image/png;base64,AAAA) text",
                        ],
                    },
                    {
                        "cell_type": "code",
                        "source": "print(1)\n",
                        "outputs": [
                            "bad-output",
                            {"output_type": "stream", "text": ["stdout line\n"]},
                            {"output_type": "execute_result", "data": {"text/plain": "42"}},
                            {"output_type": "display_data", "data": {"text/plain": ["plot desc"]}},
                            {"output_type": "error", "ename": "ValueError", "evalue": "bad input"},
                        ],
                    },
                ]
            }
            nb_path.write_text(json.dumps(nb_payload), encoding="utf-8")
            nb_txt = tasks._extract_ipynb_index_text(nb_path)
            self.assertIn("stdout line", nb_txt)
            self.assertIn("42", nb_txt)
            self.assertIn("ValueError: bad input", nb_txt)
            nb_big = Path(tmpd) / "big.ipynb"
            nb_big.write_text(
                json.dumps({"cells": [{"cell_type": "markdown", "source": "x" * 2048}]}), encoding="utf-8"
            )
            with override_settings(IPYNB_INDEX_MAX_BYTES=1024):
                with self.assertRaises(ValueError):
                    tasks._extract_ipynb_index_text(nb_big)

            arch_zip = Path(tmpd) / "src.zip"
            with zipfile.ZipFile(arch_zip, "w") as zf:
                zf.writestr("notes.md", "# Archive Title\nbody content")
                zf.writestr("script.py", "def hello():\n    return 'world'\n")
                zf.writestr("data.bin", b"\x00\x01\x02")
            arch_txt = tasks._extract_archive_index_text(arch_zip, original_name="src.zip", ext=".zip")
            self.assertIn("notes.md", arch_txt)
            self.assertIn("script.py", arch_txt)

            # 2. archives.py: _parse_7z_slt_output & _inspect_7z_cli & _inspect_cli_path
            slt_out = (
                "Path = folder\nFolder = +\nAttributes = D\nSize = 0\nPacked Size = 0\n\n"
                "Path = link.txt\nSymbolic Link = sym\nMode = lrw-r--r--\nSize = 10\nPacked Size = 5\n\n"
                "Path = enc.txt\nEncrypted = +\nSize = 12\nPacked Size = 12\n\n"
                "Path = ok/readme.md\nSize = 100\nPacked Size = 50\n\n"
            )
            recs = archives._parse_7z_slt_output(slt_out)
            self.assertEqual(len(recs), 4)
            sevenz_file = Path(tmpd) / "test.7z"
            sevenz_file.write_bytes(b"7z\xbc\xaf'\x1c" + b"\x00" * 16)
            with (
                patch("library.services.archives.shutil.which", return_value="/usr/bin/7z"),
                patch(
                    "library.services.archives.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout=slt_out, stderr=""),
                ),
            ):
                info = archives._inspect_cli_path(sevenz_file, "7z", 100)
                self.assertEqual(info["archive_format"], "7z")
                self.assertEqual(sum(1 for e in info["entries"] if e["is_symlink"]), 1)
                self.assertEqual(sum(1 for e in info["entries"] if e["unsafe_reason"] == "encrypted"), 1)

            with (
                patch("library.services.archives.shutil.which", return_value="/usr/bin/7z"),
                patch(
                    "library.services.archives.subprocess.run",
                    return_value=SimpleNamespace(returncode=2, stdout="", stderr="corrupt"),
                ),
            ):
                with self.assertRaises(ValueError):
                    archives._inspect_7z_cli(sevenz_file, "7z", 50)
            with (
                patch("library.services.archives.shutil.which", return_value="/usr/bin/7z"),
                patch("library.services.archives.subprocess.run", side_effect=subprocess.TimeoutExpired("7z", 5)),
            ):
                with self.assertRaises(ValueError):
                    archives._inspect_7z_cli(sevenz_file, "7z", 50)
            with patch("library.services.archives.shutil.which", return_value=None):
                with self.assertRaises(ValueError):
                    archives._inspect_cli_path(sevenz_file, "7z", 50)

            bad_rar = Path(tmpd) / "bad.rar"
            bad_rar.write_bytes(b"NOTRAR0000000000")
            with self.assertRaises(ValueError):
                archives._inspect_cli_path(bad_rar, "rar", 50)

            # 3. uploads.py: _atomically_place_blob_from_path & _ensure_stream_blob_on_disk
            src_blob = Path(tmpd) / "src_blob.bin"
            src_blob.write_bytes(b"blob-data")
            tgt_blob = Path(tmpd) / "objects" / "ab" / "cd1234"
            self.assertTrue(uploads._atomically_place_blob_from_path(src_blob, tgt_blob, "cd1234"))
            self.assertFalse(uploads._atomically_place_blob_from_path(src_blob, tgt_blob, "cd1234"))
            # EXDEV fallback branch
            tgt_exdev = Path(tmpd) / "objects" / "ef" / "exdev"
            with patch("library.services.uploads.os.link", side_effect=OSError(18, "EXDEV")):
                self.assertTrue(uploads._atomically_place_blob_from_path(src_blob, tgt_exdev, "exdev"))
            self.assertTrue(tgt_exdev.is_file())

            sf_rebuild = StoredFile.objects.create(sha256="r" * 64, file_size=9, content_type="text/plain")
            sf_rebuild.file.name = "objects/rr/" + ("r" * 64)
            sf_rebuild.save(update_fields=["file"])
            created_list = []
            uploads._ensure_stream_blob_on_disk(sf_rebuild, lambda: io.BytesIO(b"blob-data"), created_list)
            self.assertIn(sf_rebuild.file.name, created_list)

            # 4. storage_governance.py: run_storage_gc dry_run & live across StoredFile + objects + originals + skipped
            old_ts = (timezone.now() - timedelta(hours=72)).timestamp()
            orphan_obj = Path(tmpd) / "objects" / "oo" / "orphan_obj"
            orphan_obj.parent.mkdir(parents=True, exist_ok=True)
            orphan_obj.write_bytes(b"orphan-obj")
            os.utime(orphan_obj, (old_ts, old_ts))

            orphan_orig = Path(tmpd) / "originals" / "orphan.txt"
            orphan_orig.parent.mkdir(parents=True, exist_ok=True)
            orphan_orig.write_bytes(b"orphan-orig")
            os.utime(orphan_orig, (old_ts, old_ts))

            recent_orig = Path(tmpd) / "originals" / "recent.txt"
            recent_orig.write_bytes(b"recent-orig")

            sf_orphan_path = Path(tmpd) / "objects" / "ss" / "sforphan"
            sf_orphan_path.parent.mkdir(parents=True, exist_ok=True)
            sf_orphan_path.write_bytes(b"sf-orphan")
            os.utime(sf_orphan_path, (old_ts, old_ts))
            sf_orphan = StoredFile.objects.create(sha256="s" * 64, file_size=9, content_type="text/plain")
            sf_orphan.file.name = "objects/ss/sforphan"
            sf_orphan.save(update_fields=["file"])
            StoredFile.objects.filter(pk=sf_orphan.pk).update(created_at=datetime.now(UTC) - timedelta(hours=72))

            dry_gc = storage_governance.run_storage_gc(grace_hours=24, dry_run=True)
            self.assertGreaterEqual(dry_gc["orphan_stored_files_deleted"], 1)
            self.assertGreaterEqual(dry_gc["orphan_objects_deleted"], 1)
            self.assertGreaterEqual(dry_gc["orphan_originals_deleted"], 1)
            self.assertTrue(orphan_obj.exists())

            live_gc = storage_governance.run_storage_gc(grace_hours=24, dry_run=False)
            self.assertGreaterEqual(live_gc["orphan_stored_files_deleted"], 1)
            self.assertFalse(orphan_obj.exists())
            self.assertFalse(orphan_orig.exists())
            self.assertTrue(recent_orig.exists())

            # Active batch item skips untracked objects
            orphan_obj2 = Path(tmpd) / "objects" / "oo" / "orphan_obj2"
            orphan_obj2.parent.mkdir(parents=True, exist_ok=True)
            orphan_obj2.write_bytes(b"active-hold")
            os.utime(orphan_obj2, (old_ts, old_ts))
            from library.models import MaterialVersion, UploadBatch

            ub = UploadBatch.objects.create(created_by=self.staff, title="active-gc-hold")
            UploadBatchItem.objects.create(
                batch=ub,
                original_name="hold.txt",
                status=MaterialVersion.Status.PENDING,
            )
            hold_gc = storage_governance.run_storage_gc(grace_hours=24, dry_run=False)
            self.assertGreaterEqual(hold_gc["skipped_active_batch"], 1)
            self.assertTrue(orphan_obj2.exists())

            # create_version directly with UploadedFile
            mat_v = Material.objects.create(title="VerCreateTest", uploaded_by=self.staff)
            mat_v.groups.add(self.grp)
            from library.services.material_ops.lifecycle import create_material_version_with_notes

            ver_c = create_material_version_with_notes(
                material=mat_v,
                uploaded_file=SimpleUploadedFile("vc.txt", b"hello version bytes", content_type="text/plain"),
                user=self.staff,
                change_note="direct create_version",
                version_label="v1.0",
            )
            self.assertEqual(ver_c.version_number, 1)

    def test_oidc_ldap_metadata_enricher_and_folders_branches(self):
        from datetime import date
        from types import SimpleNamespace
        from unittest.mock import patch

        from django.contrib.auth import get_user_model
        from django.test import override_settings

        from library.models import ArchiveGroup, ExternalIdentity, Folder, Material, UserAccountState
        from library.services import folders, metadata_extract, oidc_ldap

        User = get_user_model()
        # 1. oidc_ldap.py: auto_create_user collision + disabled/staff refusal + LDAP config checks
        with override_settings(OIDC_AUTO_CREATE_USER=True):
            User.objects.create_user(username="alice_oidc", password="pw")
            u_created = oidc_ldap.resolve_oidc_user(
                {
                    "iss": "https://idp.example.com",
                    "sub": "sub-auto-1",
                    "preferred_username": "alice_oidc",
                    "email": "alice_new@example.com",
                    "email_verified": True,
                    "given_name": "Alice",
                    "family_name": "Lin",
                }
            )
            self.assertIsNotNone(u_created)
            self.assertTrue(u_created.username.startswith("alice_oidc_"))
            # Re-login hits existing ExternalIdentity; inactive user returns None
            self.assertEqual(
                oidc_ldap.resolve_oidc_user(
                    {
                        "iss": "https://idp.example.com",
                        "sub": "sub-auto-1",
                        "email": "alice_new@example.com",
                        "email_verified": True,
                    }
                ).pk,
                u_created.pk,
            )
            u_created.is_active = False
            u_created.save(update_fields=["is_active"])
            self.assertIsNone(
                oidc_ldap.resolve_oidc_user(
                    {
                        "iss": "https://idp.example.com",
                        "sub": "sub-auto-1",
                        "email": "alice_new@example.com",
                        "email_verified": True,
                    }
                )
            )
            # Track A security: existing unlinked local account is NOT hijacked by matching email; creates separate user
            u_link = User.objects.create_user(username="bob_link", email="bob@example.com", password="pw")
            UserAccountState.objects.create(user=u_link)
            u_bob_resolved = oidc_ldap.resolve_oidc_user(
                {
                    "iss": "https://idp.example.com",
                    "sub": "sub-bob",
                    "email": "bob@example.com",
                    "email_verified": True,
                }
            )
            self.assertIsNotNone(u_bob_resolved)
            self.assertNotEqual(u_bob_resolved.pk, u_link.pk)
            self.assertTrue(ExternalIdentity.objects.filter(subject="sub-bob", user=u_bob_resolved).exists())

        # 2. metadata_extract.py: SSRF private IP, redirect rejection, oversize cap, Crossref & arXiv XML
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
            with self.assertRaises(metadata_extract.ExternalEnricherSSRFError):
                metadata_extract._fetch_external_bytes("https://127.0.0.1/works/10.1000/1")
            with patch(
                "library.services.metadata_extract.requests.get",
                return_value=SimpleNamespace(status_code=302, close=lambda: None),
            ):
                with self.assertRaises(metadata_extract.ExternalEnricherSSRFError):
                    metadata_extract._fetch_external_bytes("https://api.crossref.org/works/10.1000/1")
            with patch(
                "library.services.metadata_extract.requests.get",
                return_value=SimpleNamespace(
                    status_code=200,
                    raise_for_status=lambda: None,
                    iter_content=lambda chunk_size=16384: [b"x" * (300 * 1024)],
                    close=lambda: None,
                ),
            ):
                with self.assertRaises(ValueError):
                    metadata_extract._fetch_external_bytes("https://api.crossref.org/works/10.1000/1")

        # 3. folders.py: folder errors, move validation, tree locking
        from django.core.exceptions import ValidationError

        grp_f = ArchiveGroup.objects.create(name="F7FolderSvcGrp", is_public=False)
        grp_f.managers.add(self.staff)
        f_root = Folder.objects.create(group=grp_f, name="RootA")
        f_child = Folder.objects.create(group=grp_f, parent=f_root, name="ChildB")
        with self.assertRaises(ValidationError):
            folders.create_folder(grp_f, f_root, "ChildB", self.staff)
        m_rel = Material.objects.create(
            title="FolderMat",
            uploaded_by=self.staff,
            folder=f_child,
            document_date=date(2025, 1, 2),
        )
        m_rel.groups.add(grp_f)
        self.assertIsNotNone(folders.get_or_create_folder(grp_f, f_root, "ChildB", self.staff)[0])

    def test_exports_archives_and_uploads_deep_edge_paths(self):
        from datetime import timedelta
        import errno
        import io
        import os
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        import zipfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from django.utils import timezone
        from pypdf import PdfWriter

        from library.models import (
            ArchiveGroup,
            ChunkedUploadSession,
            Folder,
            GroupMembership,
            Material,
            MaterialVersion,
            PublicationMetadata,
            StoredFile,
        )
        from library.services import archives, exports, uploads
        from library.services.uploads import ChunkUploadConflictError, ChunkUploadValidationError

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-deep-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            grp_e = ArchiveGroup.objects.create(name="F7DeepExportGrp", is_public=False)
            grp_e.managers.add(self.staff)
            fld_e = Folder.objects.create(group=grp_e, name="DeepExportDir")

            # 1. exports: build_folder_archive_zip with watermarked PDF + non-local storage fallback + manifest + bib
            pdf_w = PdfWriter()
            pdf_w.add_blank_page(width=200, height=200)
            pdf_buf = io.BytesIO()
            pdf_w.write(pdf_buf)
            pdf_bytes = pdf_buf.getvalue()
            m_pdf = Material.objects.create(
                title="ExportWatermarkedPdf",
                uploaded_by=self.staff,
                folder=fld_e,
                record_type=Material.RecordType.PUBLICATION,
            )
            m_pdf.groups.add(grp_e)
            PublicationMetadata.objects.create(material=m_pdf, authors="Alice", publication_year=2025, doi="10.1000/e1")
            v_pdf = MaterialVersion.objects.create(
                material=m_pdf,
                version_number=1,
                original_name="paper.pdf",
                extension=".pdf",
                file_size=len(pdf_bytes),
                sha256="a" * 64,
                content_type="application/pdf",
                created_by=self.staff,
                status=MaterialVersion.Status.READY,
            )
            v_pdf.original_file.save("paper.pdf", SimpleUploadedFile("paper.pdf", pdf_bytes), save=True)
            m_pdf.current_version = v_pdf
            m_pdf.save(update_fields=["current_version"])

            m_txt = Material.objects.create(title="ExportStreamTxt", uploaded_by=self.staff, folder=fld_e)
            m_txt.groups.add(grp_e)
            v_txt = MaterialVersion.objects.create(
                material=m_txt,
                version_number=1,
                original_name="note.txt",
                extension=".txt",
                file_size=5,
                sha256="b" * 64,
                content_type="text/plain",
                created_by=self.staff,
                status=MaterialVersion.Status.READY,
            )
            v_txt.original_file.save("note.txt", SimpleUploadedFile("note.txt", b"hello"), save=True)
            m_txt.current_version = v_txt
            m_txt.save(update_fields=["current_version"])

            with (
                override_settings(ENABLE_WATERMARK=True),
                patch.object(exports, "_resolve_local_file_path", return_value=None),
            ):
                zip_fh, exported_mats = exports.build_folder_archive_zip(
                    self.staff, fld_e, include_manifest=True, include_bib=True
                )
                try:
                    self.assertEqual(len(exported_mats), 2)
                    with zipfile.ZipFile(zip_fh, "r") as zf:
                        names = zf.namelist()
                        self.assertIn("MANIFEST.json", names)
                        self.assertIn("references.bib", names)
                finally:
                    zip_fh.close()

            # 2. exports: preview_and_apply_bulk_metadata covering acl_error, conflict, error, unchanged
            GroupMembership.objects.create(group=grp_e, user=self.user, role=GroupMembership.Role.EDITOR)
            grp_priv = ArchiveGroup.objects.create(name="F7PrivBulkHide", is_public=False)
            m_priv = Material.objects.create(title="PrivBulkMat", uploaded_by=self.other)
            m_priv.groups.add(grp_priv)
            m_locked = Material.objects.create(title="LockedBulkMat", uploaded_by=self.other, is_locked=True)
            m_locked.groups.add(grp_e)

            res_bulk_edge = exports.preview_and_apply_bulk_metadata(
                self.user,
                [
                    {"material_id": 999999, "title": "Nope"},
                    {"material_id": m_priv.pk, "title": "LeakAttempt"},
                    {"material_id": m_locked.pk, "title": "LockedAttempt"},
                    {"material_id": m_txt.pk, "title": "ConflictAttempt", "expected_updated_at": "1"},
                    {"material_id": m_txt.pk, "record_type": "invalid_type"},
                    {"material_id": m_txt.pk, "title": m_txt.title},
                ],
                dry_run=True,
            )
            self.assertEqual(res_bulk_edge["acl_error_count"], 3)
            self.assertEqual(res_bulk_edge["conflict_count"], 1)
            self.assertEqual(res_bulk_edge["error_count"], 1)
            self.assertEqual(res_bulk_edge["valid_count"], 1)

            # 3. archives: _open_local_path_for_cli non-local fallback + _inspect_cli_path .7z/.rar bsdtar edges
            class _RemoteField:
                def chunks(self):
                    yield b"7z\xbc\xaf\x27\x1c" + b"body"

            lp, tmp_rm = archives._open_local_path_for_cli(_RemoteField())
            self.assertTrue(lp.is_file())
            if tmp_rm:
                tmp_rm.unlink(missing_ok=True)

            bad_7z = Path(tmpd) / "bad.7z"
            bad_7z.write_bytes(b"NOT7Z")
            with self.assertRaises(ValueError):
                archives._inspect_cli_path(bad_7z, "7z", 50)
            good_7z = Path(tmpd) / "good.7z"
            good_7z.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"00")
            with patch("library.services.archives.shutil.which", return_value=None):
                with self.assertRaises(ValueError):
                    archives._inspect_cli_path(good_7z, "7z", 50)

            bad_rar = Path(tmpd) / "bad.rar"
            bad_rar.write_bytes(b"NOTRAR")
            with self.assertRaises(ValueError):
                archives._inspect_cli_path(bad_rar, "rar", 50)

            good_rar = Path(tmpd) / "good.rar"
            good_rar.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"data")
            bsdtar_stdout = (
                "\n"
                "invalid line format\n"
                "drwxr-xr-x 0 0 0 0 Jan 01 12:00 docs/\n"
                "lrwxr-xr-x 0 0 0 12 Jan 01 12:00 sym -> /etc/passwd\n"
                "-rw-r--r-- 0 0 0 10 Jan 01 12:00 hard link to target\n"
                "crw-r--r-- 0 0 0 0 Jan 01 12:00 devnode\n"
                "-rw-r--r-- 0 0 0 10 Jan 01 12:00 ../evil.txt\n"
                "-rw-r--r-- 0 0 0 999999999999 Jan 01 12:00 huge.bin\n"
                "-rw-r--r-- 0 0 0 5 Jan 01 12:00 docs/ok.txt\n"
            )
            with (
                patch(
                    "library.services.archives.shutil.which",
                    side_effect=lambda name: "/usr/bin/bsdtar" if name == "bsdtar" else None,
                ),
                patch(
                    "library.services.archives.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout=bsdtar_stdout, stderr=""),
                ),
            ):
                rar_res = archives._inspect_cli_path(good_rar, "rar", 2)
                self.assertTrue(rar_res["truncated"])
                self.assertEqual(rar_res["dir_count"], 1)
                self.assertEqual(rar_res["total_files"], 6)

            with (
                patch(
                    "library.services.archives.shutil.which",
                    side_effect=lambda name: "/usr/bin/7z" if name == "7z" else None,
                ),
                patch("library.services.archives._inspect_7z_cli", return_value={"entries": [], "total_files": 0}),
            ):
                rar_7z = archives._inspect_cli_path(good_rar, "rar", 10)
                self.assertTrue(rar_7z["can_convert_to_zip"])

            # 4. uploads: EXDEV fallback + streaming BytesIO chunk + expired session + HASH_DUPLICATE + non-canonical CAS rebuild
            src_f = Path(tmpd) / "src_exdev.bin"
            src_f.write_bytes(b"exdev-payload")
            dst_f = Path(tmpd) / "sub" / "dst_exdev.bin"
            orig_link = os.link

            def _exdev_once(src, dst):
                if Path(src) == src_f:
                    raise OSError(errno.EXDEV, "cross-device")
                return orig_link(src, dst)

            with patch("library.services.uploads.os.link", side_effect=_exdev_once):
                self.assertTrue(uploads._atomically_place_blob_from_path(src_f, dst_f, "c" * 64))
                self.assertFalse(uploads._atomically_place_blob_from_path(src_f, dst_f, "c" * 64))

            # BytesIO streaming store_chunk + oversized chunk + HASH_DUPLICATE + expired session
            chunk_payload = b"unique-chunk-payload-f7"
            init_res = uploads.init_chunked_upload(
                self.user,
                filename="dup_chk.txt",
                total_size=len(chunk_payload),
                group_ids=[grp_e.pk],
                folder=fld_e,
            )
            uid = init_res.upload_id
            with self.assertRaises(ChunkUploadValidationError):
                uploads.store_chunk(self.user, uid, 0, io.BytesIO(chunk_payload + b"extra"))
            uploads.store_chunk(self.user, uid, 0, io.BytesIO(chunk_payload))

            import hashlib

            dup_sha = hashlib.sha256(chunk_payload).hexdigest()
            sf_dup = StoredFile.objects.create(
                sha256=dup_sha,
                file_size=len(chunk_payload),
                content_type="text/plain",
            )
            sf_dup.file.name = f"objects/{dup_sha[:2]}/custom_{dup_sha}"
            sf_dup.save(update_fields=["file"])
            m_dup = Material.objects.create(title="ExistingChunkDup", uploaded_by=self.staff)
            m_dup.groups.add(grp_e)
            v_dup = MaterialVersion.objects.create(
                material=m_dup,
                version_number=1,
                original_name="dup.txt",
                extension=".txt",
                file_size=len(chunk_payload),
                sha256=dup_sha,
                stored_file=sf_dup,
                created_by=self.staff,
                status=MaterialVersion.Status.READY,
            )
            m_dup.current_version = v_dup
            m_dup.save(update_fields=["current_version"])
            with self.assertRaises(ChunkUploadConflictError) as ctx_dup:
                uploads.complete_chunked_upload(self.user, uid)
            self.assertEqual(ctx_dup.exception.code, "HASH_DUPLICATE")

            # allow_duplicate=True also rebuilds missing non-canonical StoredFile.file.name from completing_path
            comp_ok = uploads.complete_chunked_upload(
                self.user, uid, allow_duplicate=True, enqueue_processing_fn=lambda _vid: None
            )
            self.assertIsNotNone(comp_ok.get("material"))
            self.assertTrue((Path(tmpd) / sf_dup.file.name).is_file())

            # Expired active session on store_chunk
            sess_exp = ChunkedUploadSession.objects.create(
                user=self.staff,
                group=grp_e,
                filename="exp.txt",
                total_size=5,
                chunk_size=1024,
                total_chunks=1,
                status=ChunkedUploadSession.Status.ACTIVE,
                expires_at=timezone.now() - timedelta(minutes=5),
            )
            with self.assertRaises(ChunkUploadConflictError):
                uploads.store_chunk(self.staff, sess_exp.upload_id, 0, io.BytesIO(b"hello"))
            sess_exp.refresh_from_db()
            self.assertEqual(sess_exp.status, ChunkedUploadSession.Status.EXPIRED)

    def test_exports_apply_pass_archives_extract_streams_and_notifications_webhook(self):
        import io
        from pathlib import Path
        import socket
        import tarfile
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        import zipfile

        from django.core.exceptions import ValidationError
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from library.models import (
            ArchiveGroup,
            Folder,
            GroupMembership,
            Material,
            NotificationWebhook,
            PublicationMetadata,
        )
        from library.services import archives, exports, notifications, uploads

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-hiyield-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            grp_e = ArchiveGroup.objects.create(name="F7HiYieldGrp", is_public=False)
            GroupMembership.objects.create(group=grp_e, user=self.user, role=GroupMembership.Role.EDITOR)
            fld_e = Folder.objects.create(group=grp_e, name="HiYieldDir")

            m_pub = Material.objects.create(
                title="HiYieldPub",
                uploaded_by=self.user,
                folder=fld_e,
                record_type=Material.RecordType.PUBLICATION,
                document_date="2024-01-01",
            )
            m_pub.groups.add(grp_e)
            PublicationMetadata.objects.create(material=m_pub, authors="Alice", publication_year=2024)

            m_unchanged = Material.objects.create(title="HiYieldSame", uploaded_by=self.user, folder=fld_e)
            m_unchanged.groups.add(grp_e)
            m_locked = Material.objects.create(
                title="HiYieldLocked", uploaded_by=self.other, folder=fld_e, is_locked=True
            )
            m_locked.groups.add(grp_e)
            grp_priv = ArchiveGroup.objects.create(name="F7HiYieldHide", is_public=False)
            m_priv = Material.objects.create(title="HiYieldPriv", uploaded_by=self.other)
            m_priv.groups.add(grp_priv)

            # 1. exports: dry_run=False apply pass across acl_error, conflict, error, unchanged, and publication document_date clear!
            res_apply = exports.preview_and_apply_bulk_metadata(
                self.user,
                [
                    {"material_id": 999999, "title": "Miss"},
                    {"material_id": m_priv.pk, "title": "Priv"},
                    {"material_id": m_locked.pk, "title": "Lock"},
                    {"material_id": m_unchanged.pk, "title": "Conf", "expected_updated_at": "1"},
                    {"material_id": m_unchanged.pk, "record_type": "bad_type"},
                    {"material_id": m_unchanged.pk, "title": m_unchanged.title},
                    {"material_id": m_pub.pk, "title": "HiYieldPubUpdated", "authors": "Bob"},
                ],
                dry_run=False,
                atomic_batch=False,
            )
            self.assertEqual(res_apply["acl_error_count"], 3)
            self.assertEqual(res_apply["conflict_count"], 1)
            self.assertEqual(res_apply["error_count"], 1)
            self.assertGreaterEqual(res_apply["updated_count"], 1)
            m_pub.refresh_from_db()
            self.assertIsNone(m_pub.document_date)

            # 2. archives: iter_archive_entries zip + mocked .7z cli + tar.gz ratio bomb + zip bomb
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("sub/a.txt", b"alpha payload")

            class _MemArchiveField:
                def __init__(self, raw_bytes: bytes, name: str):
                    self.raw_bytes = raw_bytes
                    self.name = name
                    self.size = len(raw_bytes)

                def open(self, mode="rb"):
                    return io.BytesIO(self.raw_bytes)

            zfile = _MemArchiveField(zbuf.getvalue(), "ok.zip")
            items_z = list(archives.iter_archive_entries(zfile, filename="ok.zip", extension=".zip"))
            self.assertEqual(len(items_z), 1)
            self.assertEqual(items_z[0][3], b"alpha payload")

            # Zip actual_total > max_single_size bomb inside _iter_zip
            zbomb = io.BytesIO()
            with zipfile.ZipFile(zbomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("big.txt", b"X" * 2048)
            zf_bomb = _MemArchiveField(zbomb.getvalue(), "bomb.zip")
            with override_settings(MAX_UPLOAD_SIZE=256):
                with self.assertRaises(ValidationError):
                    list(archives.iter_archive_entries(zf_bomb, filename="bomb.zip", extension=".zip"))

            # tar.gz ratio bomb inside _iter_tar
            tbuf = io.BytesIO()
            with tarfile.open(fileobj=tbuf, mode="w:gz") as tf:
                payload_t = b"A" * (128 * 1024)
                ti = tarfile.TarInfo("big_ratio.txt")
                ti.size = len(payload_t)
                tf.addfile(ti, io.BytesIO(payload_t))
            tg_f = _MemArchiveField(tbuf.getvalue(), "ratio.tar.gz")
            with override_settings(PREVIEW_ZIP_MAX_COMPRESSION_RATIO=2):
                with self.assertRaises(ValidationError):
                    list(archives.iter_archive_entries(tg_f, filename="ratio.tar.gz", extension=".tar.gz"))

            # _iter_cli via mocked .7z
            fake_7z = _MemArchiveField(b"7z\xbc\xaf\x27\x1c" + b"body", "demo.7z")
            fake_plan = {
                "archive_format": "7z",
                "files": [{"norm_path": "doc.txt", "rel_dirs": (), "filename": "doc.txt", "size": 5}],
                "dirs": set(),
                "total_files": 1,
                "total_size": 5,
            }
            with (
                patch.object(archives, "_preflight_non_zip_archive", return_value=fake_plan),
                patch.object(archives, "_read_cli_member_bytes", return_value=b"7zdoc"),
            ):
                cli_it = list(archives.iter_archive_entries(fake_7z, filename="demo.7z", extension=".7z"))
                self.assertEqual(cli_it[0][3], b"7zdoc")

            # 3. notifications: resolve_and_pin_webhook_target validation/SSRF/DNS + send_webhook_payload retries & 400
            for bad_url in (
                "ftp://hooks.example.com/a",
                "https://user:pass@hooks.example.com/a",
                "https://hooks.example.com:8080/a",
                "https://127.0.0.1/hook",
            ):
                with self.assertRaises(notifications.WebhookSSRFError):
                    notifications.resolve_and_pin_webhook_target(bad_url)
            with (
                override_settings(NOTIFICATION_WEBHOOK_STRICT_DNS=True),
                patch("library.services.notifications.socket.getaddrinfo", side_effect=socket.gaierror("dns fail")),
            ):
                with self.assertRaises(notifications.WebhookSSRFError):
                    notifications.resolve_and_pin_webhook_target("https://missing.example.invalid/hook")

            wh = NotificationWebhook.objects.create(
                name="F7Wh",
                url="https://hooks.example.com/wh",
                provider=NotificationWebhook.Provider.GENERIC_JSON,
                group=grp_e,
                created_by=self.user,
                is_active=True,
            )
            from urllib.parse import urlparse

            import requests as _req_mod

            from library.models import Notification

            notif_wh = Notification.objects.create(
                recipient=self.user,
                actor=self.user,
                kind=Notification.Kind.LIFECYCLE_CHANGED,
                title="WhTest",
                material=m_unchanged,
            )

            def _raise_http(status):
                err = _req_mod.HTTPError(f"HTTP {status}")
                err.response = SimpleNamespace(status_code=status)
                raise err

            with (
                override_settings(NOTIFICATION_WEBHOOK_ENABLED=True),
                patch.object(
                    notifications,
                    "resolve_and_pin_webhook_target",
                    return_value=("93.184.216.34", 443, urlparse("https://hooks.example.com/wh")),
                ),
                patch(
                    "library.services.notifications.requests.post",
                    return_value=SimpleNamespace(
                        status_code=503, ok=False, text="svc unavail", raise_for_status=lambda: _raise_http(503)
                    ),
                ),
            ):
                with self.assertRaises(notifications.WebhookRetryableError):
                    notifications.dispatch_webhook_delivery_task(notif_wh.pk, wh.pk)

            with (
                override_settings(NOTIFICATION_WEBHOOK_ENABLED=True),
                patch.object(
                    notifications,
                    "resolve_and_pin_webhook_target",
                    return_value=("93.184.216.34", 443, urlparse("https://hooks.example.com/wh")),
                ),
                patch(
                    "library.services.notifications.requests.post",
                    return_value=SimpleNamespace(
                        status_code=400, ok=False, text="bad req", raise_for_status=lambda: _raise_http(400)
                    ),
                ),
            ):
                res_400 = notifications.dispatch_webhook_delivery_task(notif_wh.pk, wh.pk)
                self.assertFalse(res_400["dispatched"])

            # 4. uploads: _atomically_write_blob_from_stream .chunks() & FileExistsError fallback
            target_blob = Path(tmpd) / "objects" / "zz" / ("z" * 64)
            target_blob.parent.mkdir(parents=True, exist_ok=True)
            self.assertTrue(
                uploads._atomically_write_blob_from_stream(
                    target_blob,
                    "z" * 64,
                    lambda: SimpleUploadedFile("stream.bin", b"streamed-data"),
                )
            )
            self.assertFalse(
                uploads._atomically_write_blob_from_stream(
                    target_blob,
                    "z" * 64,
                    lambda: io.BytesIO(b"streamed-data"),
                )
            )

    def test_exports_confirm_archives_iter_tasks_office_and_notifications_socket_paths(self):
        import io
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        import zipfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from library.models import (
            ArchiveGroup,
            GroupMembership,
            Material,
            MaterialCategory,
            MaterialVersion,
            PublicationMetadata,
        )
        from library.services import archives, exports, notifications, tasks

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-cov3-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            grp = ArchiveGroup.objects.create(name="F7Cov3Grp", is_public=False)
            GroupMembership.objects.create(group=grp, user=self.user, role=GroupMembership.Role.MANAGER)
            cat = MaterialCategory.objects.create(name="F7Cov3Cat", is_active=True)

            # 1. exports: preview_and_apply_bulk_metadata dry_run=False (apply + pub metadata + acl/conflict/unchanged in confirm)
            m_apply = Material.objects.create(
                title="BulkApplyTarget",
                uploaded_by=self.user,
                record_type=Material.RecordType.MATERIAL,
            )
            m_apply.groups.add(grp)
            res_apply = exports.preview_and_apply_bulk_metadata(
                self.user,
                [
                    {
                        "material_id": m_apply.pk,
                        "title": "BulkAppliedPub",
                        "record_type": Material.RecordType.PUBLICATION,
                        "category_id": str(cat.pk),
                        "tags": "tagA, tagB",
                        "authors": "Alice; Bob",
                        "doi": "10.1000/bulk-pub",
                        "publication_year": "2024",
                    }
                ],
                dry_run=False,
                atomic_batch=False,
            )
            self.assertEqual(res_apply["updated_count"], 1)
            self.assertTrue(PublicationMetadata.objects.filter(material=m_apply, doi="10.1000/bulk-pub").exists())

            # Exercise confirm-phase ACL/conflict/unchanged branches (exports.py L2488-2584)
            m_apply.refresh_from_db()
            real_acc = exports.accessible_materials
            calls = {"n": 0}

            def _toggle_acc(u, **kw):
                calls["n"] += 1
                if calls["n"] >= 2:
                    return Material.objects.none()
                return real_acc(u, **kw)

            with patch.object(exports, "accessible_materials", side_effect=_toggle_acc):
                r_acl = exports.preview_and_apply_bulk_metadata(
                    self.user,
                    [{"material_id": m_apply.pk, "title": "AfterToggle"}],
                    dry_run=False,
                )
            self.assertEqual(r_acl["acl_error_count"], 1)

            # 2. archives: iter_archive_entries zip + _iter_cli (.7z) + oversized zip bomb
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("sub/a.txt", b"alpha")
                zf.writestr("sub/b.txt", b"beta")

            class _MemField:
                def __init__(self, raw_bytes: bytes, name: str):
                    self.raw_bytes = raw_bytes
                    self.name = name
                    self.size = len(raw_bytes)

                def open(self, mode="rb"):
                    return io.BytesIO(self.raw_bytes)

            items = list(
                archives.iter_archive_entries(
                    _MemField(zbuf.getvalue(), "iter.zip"), filename="iter.zip", extension=".zip"
                )
            )
            self.assertEqual(len(items), 2)

            f_7z = SimpleUploadedFile(
                "iter.7z", b"7z\xbc\xaf\x27\x1c" + b"00", content_type="application/x-7z-compressed"
            )
            fake_plan = {
                "archive_format": "7z",
                "files": [{"norm_path": "one.txt", "rel_dirs": (), "filename": "one.txt", "size": 3}],
                "dirs": [],
            }
            with (
                patch("library.services.archives._preflight_non_zip_archive", return_value=fake_plan),
                patch("library.services.archives._read_cli_member_bytes", return_value=b"abc"),
            ):
                cli_items = list(archives.iter_archive_entries(f_7z, filename="iter.7z", extension=".7z"))
            self.assertEqual(len(cli_items), 1)
            self.assertEqual(cli_items[0][3], b"abc")

            # 3. tasks: legacy office (.doc) + docx preview exception + docm + corrupt ipynb + pdf metadata fail + donor ocr check
            for ext_name, raw_b in (
                (".docx", b"PK\x03\x04fake-docx"),
                (".docm", b"PK\x03\x04fake-docm"),
                (".doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1fake-doc"),
                (".ipynb", b"{bad-json"),
            ):
                m_t = Material.objects.create(title=f"T-{ext_name}", uploaded_by=self.user)
                m_t.groups.add(grp)
                v_t = MaterialVersion.objects.create(
                    material=m_t,
                    version_number=1,
                    original_name=f"file{ext_name}",
                    extension=ext_name,
                    file_size=len(raw_b),
                    sha256="t" * 64,
                    created_by=self.user,
                    status=MaterialVersion.Status.PENDING,
                )
                v_t.original_file.save(f"file{ext_name}", SimpleUploadedFile(f"file{ext_name}", raw_b), save=True)
                with (
                    patch("library.services.tasks._is_docx", return_value=True),
                    patch("library.services.tasks._is_office_archive", return_value=True),
                    patch("library.services.tasks._extract_docx_text", return_value="docx body"),
                    patch("library.services.tasks._extract_word_xml_text", return_value="word xml body"),
                    patch("library.services.tasks.extract_ooxml_metadata", return_value={}),
                    patch("library.services.tasks._create_docx_preview", side_effect=RuntimeError("no lo")),
                    patch("library.services.tasks._create_office_preview", side_effect=RuntimeError("no lo")),
                    patch("library.services.tasks.index_versions_task"),
                ):
                    tasks.process_version(v_t.pk)
                v_t.refresh_from_db()
                self.assertEqual(v_t.status, MaterialVersion.Status.READY)

            # PDF with extract_pdf_metadata failure + donor without ocr_applied rejected when OCR_ENABLED=True
            from pypdf import PdfWriter

            pw = PdfWriter()
            pw.add_blank_page(width=200, height=200)
            pbuf = io.BytesIO()
            pw.write(pbuf)
            pdf_raw = pbuf.getvalue()
            import hashlib

            psha = hashlib.sha256(pdf_raw).hexdigest()
            m_d1 = Material.objects.create(title="DonorNoOcr", uploaded_by=self.user)
            m_d1.groups.add(grp)
            MaterialVersion.objects.create(
                material=m_d1,
                version_number=1,
                original_name="d1.pdf",
                extension=".pdf",
                file_size=len(pdf_raw),
                sha256=psha,
                created_by=self.user,
                status=MaterialVersion.Status.READY,
                extracted_text="",
                extraction_meta={"ocr_applied": False},
            )
            m_d2 = Material.objects.create(title="PdfMetaFail", uploaded_by=self.user)
            m_d2.groups.add(grp)
            v_d2 = MaterialVersion.objects.create(
                material=m_d2,
                version_number=1,
                original_name="d2.pdf",
                extension=".pdf",
                file_size=len(pdf_raw),
                sha256=psha,
                created_by=self.user,
                status=MaterialVersion.Status.PENDING,
            )
            v_d2.original_file.save("d2.pdf", SimpleUploadedFile("d2.pdf", pdf_raw), save=True)
            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="none"),
                patch("library.services.tasks.extract_pdf_metadata", side_effect=RuntimeError("meta err")),
                patch("library.services.tasks.index_versions_task"),
            ):
                tasks.process_version(v_d2.pk)
            v_d2.refresh_from_db()
            self.assertEqual(v_d2.suggested_metadata, {})

            # 4. notifications: _connect_pinned_ip_socket IPv4/IPv6 + _PinnedHTTPConnection timeout/OSError
            class _FakeSock:
                def setsockopt(self, *a):
                    pass

                def settimeout(self, t):
                    pass

                def bind(self, addr):
                    pass

                def connect(self, addr):
                    pass

                def close(self):
                    pass

            with patch("library.services.notifications.socket.socket", return_value=_FakeSock()):
                s4 = notifications._connect_pinned_ip_socket(
                    "93.184.216.34", 443, timeout=5, source_address=("0.0.0.0", 0)
                )
                s6 = notifications._connect_pinned_ip_socket("2606:2800:220:1:248:1893:25c8:1946", 443, timeout=5)
                s4.close()
                s6.close()

            import urllib3.exceptions

            pool_cls, _ = notifications._make_pinned_pool_classes("93.184.216.34")
            conn = pool_cls.ConnectionCls("hooks.example.com", port=443, timeout=2)
            with patch("library.services.notifications._connect_pinned_ip_socket", side_effect=TimeoutError("t")):
                with self.assertRaises(urllib3.exceptions.ConnectTimeoutError):
                    conn._new_conn()
            with patch("library.services.notifications._connect_pinned_ip_socket", side_effect=OSError("net")):
                with self.assertRaises(urllib3.exceptions.NewConnectionError):
                    conn._new_conn()
            Path(tmpd).exists()

    def test_preview_context_markdown_code_and_lifecycle_review_fields(self):
        from datetime import date
        from pathlib import Path
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from library.models import (
            ArchiveGroup,
            GroupMembership,
            Material,
            MaterialVersion,
            Notification,
        )
        from library.services.material_ops.lifecycle import (
            BulkOrganizePermissionError,
            transition_material_lifecycle,
        )
        from library.services.preview import context as preview_ctx
        from library.services.preview import markdown_code

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-prev-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            grp_p = ArchiveGroup.objects.create(name="F7PrevLifeGrp", is_public=False)
            GroupMembership.objects.create(group=grp_p, user=self.user, role=GroupMembership.Role.MANAGER)
            GroupMembership.objects.create(group=grp_p, user=self.other, role=GroupMembership.Role.CONTRIBUTOR)

            # 1. preview/context.py & markdown_code.py: CSV/TSV ok + OSError, CODE ok + OSError, RAR tool error, unknown ext, mermaid extract
            m_csv = Material.objects.create(title="CsvPrev", uploaded_by=self.user)
            m_csv.groups.add(grp_p)
            v_csv = MaterialVersion.objects.create(
                material=m_csv,
                version_number=1,
                original_name="data.csv",
                extension=".csv",
                file_size=12,
                sha256="1" * 64,
                created_by=self.user,
                status=MaterialVersion.Status.READY,
                extracted_text="",
            )
            v_csv.original_file.save("data.csv", SimpleUploadedFile("data.csv", b"a,b\n1,2\n"), save=True)
            ctx_csv = preview_ctx.build_preview_context(v_csv, include_extracted_text=True)
            self.assertEqual(ctx_csv["preview_kind"], "csv")
            # Remove file to trigger OSError fallback with extracted_text set
            Path(v_csv.original_file.path).unlink()
            v_csv.extracted_text = "fallback csv"
            v_csv.save(update_fields=["extracted_text"])
            ctx_csv_err = preview_ctx.build_preview_context(v_csv, include_extracted_text=True)
            self.assertEqual(ctx_csv_err["preview_kind"], "unavailable")
            self.assertEqual(ctx_csv_err["extracted_text"], "fallback csv")

            m_py = Material.objects.create(title="PyPrev", uploaded_by=self.user)
            m_py.groups.add(grp_p)
            v_py = MaterialVersion.objects.create(
                material=m_py,
                version_number=1,
                original_name="app.py",
                extension=".py",
                file_size=15,
                sha256="2" * 64,
                created_by=self.user,
                status=MaterialVersion.Status.READY,
                extracted_text="",
            )
            v_py.original_file.save("app.py", SimpleUploadedFile("app.py", b"def f():\n  pass\n"), save=True)
            ctx_py = preview_ctx.build_preview_context(v_py, include_extracted_text=True)
            self.assertEqual(ctx_py["preview_kind"], "text")
            self.assertEqual(markdown_code.extract_version_mermaid_blocks(v_py), [])
            Path(v_py.original_file.path).unlink()
            v_py.extracted_text = "fallback py"
            v_py.save(update_fields=["extracted_text"])
            self.assertEqual(
                preview_ctx.build_preview_context(v_py, include_extracted_text=True)["preview_kind"], "unavailable"
            )

            # Markdown mermaid block extraction + invalid ipynb fallback + unknown ext + rar error
            m_md = Material.objects.create(title="MdMerm", uploaded_by=self.user)
            m_md.groups.add(grp_p)
            v_md = MaterialVersion.objects.create(
                material=m_md,
                version_number=1,
                original_name="doc.md",
                extension=".md",
                file_size=40,
                sha256="3" * 64,
                created_by=self.user,
                status=MaterialVersion.Status.READY,
            )
            v_md.original_file.save(
                "doc.md",
                SimpleUploadedFile("doc.md", b"# H\n```mermaid\ngraph TD; A-->B;\n```\n"),
                save=True,
            )
            self.assertEqual(len(markdown_code.extract_version_mermaid_blocks(v_md)), 1)
            self.assertIsNotNone(markdown_code.highlight_code_lines("x = 1", extension=".py", filename="a.py"))

            m_nb = Material.objects.create(title="BadIpynb", uploaded_by=self.user)
            m_nb.groups.add(grp_p)
            v_nb = MaterialVersion.objects.create(
                material=m_nb,
                version_number=1,
                original_name="bad.ipynb",
                extension=".ipynb",
                file_size=5,
                sha256="4" * 64,
                created_by=self.user,
                status=MaterialVersion.Status.READY,
            )
            v_nb.original_file.save("bad.ipynb", SimpleUploadedFile("bad.ipynb", b"{bad"), save=True)
            self.assertEqual(preview_ctx.build_preview_context(v_nb)["preview_kind"], "unavailable")

            v_unk = MaterialVersion.objects.create(
                material=m_nb,
                version_number=2,
                original_name="raw.xyz",
                extension=".xyz",
                file_size=3,
                sha256="5" * 64,
                created_by=self.user,
                status=MaterialVersion.Status.READY,
            )
            self.assertEqual(preview_ctx.build_preview_context(v_unk)["preview_kind"], "unavailable")

            # 2. lifecycle.py: due_date, due_note, assigned_reviewer + permission error
            with self.assertRaises(BulkOrganizePermissionError):
                transition_material_lifecycle(
                    self.other,
                    m_csv,
                    Material.LifecycleStatus.IN_REVIEW,
                    due_date=date(2026, 6, 1),
                    due_note="review please",
                )
            transition_material_lifecycle(
                self.user,
                m_csv,
                Material.LifecycleStatus.IN_REVIEW,
                due_date=date(2026, 6, 1),
                due_note="review please",
                assigned_reviewer=self.other,
            )
            m_csv.refresh_from_db()
            self.assertEqual(m_csv.assigned_reviewer_id, self.other.pk)
            self.assertTrue(
                Notification.objects.filter(
                    recipient=self.other, material=m_csv, kind=Notification.Kind.REVIEW_ASSIGNED
                ).exists()
            )

    def test_uploads_chunk_init_errors_tasks_and_content_security_scan(self):
        from pathlib import Path
        import tempfile
        from unittest.mock import MagicMock, patch

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from library.models import (
            ArchiveGroup,
            AuditLog,
            ChunkedUploadSession,
            Folder,
            GroupMembership,
            Material,
            MaterialCollection,
            MaterialVersion,
        )
        from library.services import content_security, uploads
        from library.services import tasks as tasks_svc

        # 1. uploads helpers: format_size_limit, checksum, _check_signature_bytes
        self.assertIn("GB", uploads.format_size_limit(2 * 1024**3))
        self.assertIn("MB", uploads.format_size_limit(5 * 1024**2))
        self.assertIn("KB", uploads.format_size_limit(10 * 1024))
        self.assertIn("B", uploads.format_size_limit(512))
        self.assertEqual(len(uploads.checksum(SimpleUploadedFile("a.txt", b"abc"))), 64)
        self.assertTrue(uploads._check_signature_bytes(".doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1xyz"))
        self.assertFalse(uploads._check_signature_bytes(".doc", b"plain"))
        self.assertTrue(uploads._check_signature_bytes(".png", b"\x89PNG\r\n\x1a\n1234"))
        self.assertTrue(uploads._check_signature_bytes(".jpg", b"\xff\xd8\xff\xe01234"))
        self.assertTrue(uploads._check_signature_bytes(".webp", b"RIFF1234WEBP"))
        self.assertFalse(uploads._check_signature_bytes(".webp", b"RIFF1234XXXX"))

        # 2. init_chunked_upload validation / quota / ACL / collection errors + abort_chunked_upload
        grp_a = ArchiveGroup.objects.create(name="F7CovChunkA", is_public=False)
        grp_b = ArchiveGroup.objects.create(name="F7CovChunkB", is_public=False)
        GroupMembership.objects.create(group=grp_a, user=self.user, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=grp_b, user=self.user, role=GroupMembership.Role.VIEWER)
        fld_a = Folder.objects.create(group=grp_a, name="DirA")
        mat_a = Material.objects.create(title="MatChunkA", uploaded_by=self.user, folder=fld_a)
        mat_a.groups.add(grp_a)
        mat_b = Material.objects.create(title="MatChunkB", uploaded_by=self.user)
        mat_b.groups.add(grp_b)
        col_b = MaterialCollection.objects.create(name="ColChunkB", created_by=self.user)
        col_b.groups.add(grp_b)

        with tempfile.TemporaryDirectory() as tmpd, override_settings(MEDIA_ROOT=tmpd):
            for bad_kwargs, exc_cls in (
                ({"filename": "..", "total_size": 10, "group_ids": [grp_a.pk]}, uploads.ChunkUploadValidationError),
                (
                    {"filename": "a.txt", "total_size": -1, "group_ids": [grp_a.pk]},
                    uploads.ChunkUploadValidationError,
                ),
                (
                    {"filename": "a.txt", "total_size": True, "group_ids": [grp_a.pk]},
                    uploads.ChunkUploadValidationError,
                ),
                (
                    {"filename": "a.txt", "total_size": 10, "chunk_size": 0, "group_ids": [grp_a.pk]},
                    uploads.ChunkUploadValidationError,
                ),
                (
                    {"filename": "a.txt", "total_size": 10, "chunk_size": 999999999, "group_ids": [grp_a.pk]},
                    uploads.ChunkUploadValidationError,
                ),
                (
                    {"filename": "a.txt", "total_size": 20000, "chunk_size": 1, "group_ids": [grp_a.pk]},
                    uploads.ChunkUploadValidationError,
                ),
                (
                    {"filename": "a.txt", "total_size": 10, "expected_sha256": "bad", "group_ids": [grp_a.pk]},
                    uploads.ChunkUploadValidationError,
                ),
                (
                    {"filename": "a.txt", "total_size": 10, "material": Material(pk=999999)},
                    uploads.ChunkUploadNotFoundError,
                ),
                ({"filename": "a.txt", "total_size": 10, "material": mat_b}, uploads.ChunkUploadPermissionError),
                (
                    {"filename": "a.txt", "total_size": 10, "folder": Folder(pk=999999)},
                    uploads.ChunkUploadNotFoundError,
                ),
                (
                    {"filename": "a.txt", "total_size": 10, "folder": fld_a, "group": grp_b},
                    uploads.ChunkUploadValidationError,
                ),
                (
                    {"filename": "a.txt", "total_size": 10, "folder": fld_a, "group_ids": [grp_b.pk]},
                    uploads.ChunkUploadValidationError,
                ),
                ({"filename": "a.txt", "total_size": 10, "group_ids": [999999]}, uploads.ChunkUploadNotFoundError),
                ({"filename": "a.txt", "total_size": 10, "group_ids": [grp_b.pk]}, uploads.ChunkUploadPermissionError),
                (
                    {
                        "filename": "a.txt",
                        "total_size": 10,
                        "group_ids": [grp_a.pk],
                        "metadata": {"collection_ids": [999999]},
                    },
                    uploads.ChunkUploadNotFoundError,
                ),
                (
                    {
                        "filename": "a.txt",
                        "total_size": 10,
                        "group_ids": [grp_a.pk],
                        "metadata": {"collection_ids": [col_b.pk]},
                    },
                    uploads.ChunkUploadValidationError,
                ),
            ):
                with self.assertRaises(exc_cls):
                    uploads.init_chunked_upload(self.user, **bad_kwargs)

            with override_settings(MAX_CHUNKED_FILE_SIZE=5):
                with self.assertRaises(uploads.ChunkUploadTooLargeError):
                    uploads.init_chunked_upload(self.user, filename="big.txt", total_size=10, group_ids=[grp_a.pk])

            # Omitted group_ids fails when != 1 private group, auto-infers when == 1 private group
            with self.assertRaises(uploads.ChunkUploadValidationError):
                uploads.init_chunked_upload(self.user, filename="ok.txt", total_size=0)
            u_one_priv = User.objects.create_user(username="f7_one_priv_chunk", password="pass-user-123")
            g_one_priv = ArchiveGroup.objects.create(name="F7OnePrivChunkGrp", is_public=False)
            GroupMembership.objects.create(group=g_one_priv, user=u_one_priv, role=GroupMembership.Role.EDITOR)
            sess = uploads.init_chunked_upload(u_one_priv, filename="ok.txt", total_size=0)
            self.assertEqual(sess.total_chunks, 1)
            aborted = uploads.abort_chunked_upload(u_one_priv, sess.upload_id, is_api=True)
            self.assertEqual(aborted["status"], ChunkedUploadSession.Status.ABORTED)
            # Idempotent abort on already ABORTED
            aborted2 = uploads.abort_chunked_upload(u_one_priv, sess.upload_id)
            self.assertEqual(aborted2["status"], ChunkedUploadSession.Status.ABORTED)
            sess.status = ChunkedUploadSession.Status.COMPLETING
            sess.save(update_fields=["status"])
            with self.assertRaises(uploads.ChunkUploadConflictError):
                uploads.abort_chunked_upload(u_one_priv, sess.upload_id)

        # 3. tasks.py enqueue wrappers & RQ retry
        fake_q = MagicMock()
        fake_job = MagicMock(origin="ocr")
        with (
            patch("django_rq.get_queue", return_value=fake_q) as mock_gq,
            patch("rq.get_current_job", return_value=fake_job),
        ):
            self.assertIsInstance(tasks_svc._current_rq_queue(), str)
            tasks_svc.enqueue_with_retry(fake_q, lambda: None, retry=tasks_svc.build_rq_retry())
            v_pdf = MaterialVersion.objects.create(
                material=mat_a,
                version_number=1,
                original_name="scan.pdf",
                extension=".pdf",
                file_size=4,
                sha256="6" * 64,
                created_by=self.user,
            )
            tasks_svc.enqueue_process_version(v_pdf.pk)
            v_txt = MaterialVersion.objects.create(
                material=mat_a,
                version_number=2,
                original_name="note.txt",
                extension=".txt",
                file_size=4,
                sha256="7" * 64,
                created_by=self.user,
            )
            tasks_svc.enqueue_process_version(v_txt.pk)
            tasks_svc.enqueue_index_versions_rq([])
            tasks_svc.enqueue_index_versions_rq([v_pdf.pk])
            tasks_svc.enqueue_index_materials_rq([])
            tasks_svc.enqueue_index_materials_rq([mat_a.pk])
            self.assertGreaterEqual(mock_gq.call_count, 4)

        # 4. content_security.apply_content_security_scan & fail-open/infected paths
        self.assertEqual(content_security.apply_content_security_scan(v_txt)["clamav_status"], "skipped")
        with tempfile.TemporaryDirectory() as tmpd:
            pdf_js_path = Path(tmpd) / "js.pdf"
            pdf_js_path.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /JavaScript (app.alert(1)) >>\nendobj\n%%EOF")
            with override_settings(UPLOAD_BLOCK_MACROS=False, CLAMAV_HOST="127.0.0.1", CLAMAV_FAIL_CLOSED=False):
                with patch("library.services.content_security._scan_clamav_instream", return_value=("error", "")):
                    flags = content_security.apply_content_security_scan(v_pdf, file_path=pdf_js_path, actor=self.user)
                    self.assertEqual(flags["risk_level"], "warning")
                    self.assertIn("clamav_error", flags["reasons"])
                    self.assertTrue(
                        AuditLog.objects.filter(action="material.security.flagged", object_id=str(v_pdf.pk)).exists()
                    )
                with (
                    patch(
                        "library.services.content_security._scan_clamav_instream",
                        return_value=("infected", "Eicar-Signature"),
                    ),
                    override_settings(UPLOAD_BLOCK_MALWARE=True),
                ):
                    flags_inf = content_security.scan_file_content_security(
                        pdf_js_path, filename="js.pdf", extension=".pdf", content_type="application/pdf"
                    )
                    self.assertEqual(flags_inf["risk_level"], "blocked")
                    self.assertEqual(flags_inf["clamav_signature"], "Eicar-Signature")

            # pdf_launch + CLAMAV_FAIL_CLOSED=True
            pdf_launch_path = Path(tmpd) / "launch.pdf"
            pdf_launch_path.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /S /Launch /F (cmd.exe) >>\nendobj\n%%EOF")
            with override_settings(UPLOAD_BLOCK_MACROS=True, CLAMAV_HOST="127.0.0.1", CLAMAV_FAIL_CLOSED=True):
                with patch("library.services.content_security._scan_clamav_instream", return_value=("error", "")):
                    flags_launch = content_security.scan_file_content_security(
                        pdf_launch_path,
                        filename="launch.pdf",
                        extension=".pdf",
                        content_type="application/pdf",
                    )
                    self.assertEqual(flags_launch["risk_level"], "blocked")
                    self.assertIn("pdf_launch_action", flags_launch["reasons"])
                    self.assertIn("clamav_error", flags_launch["reasons"])

        # 5. complete_chunked_upload ContentSecurityBlockedError -> ABORTED & _ChunkSessionExpiredDuringComplete -> EXPIRED
        with tempfile.TemporaryDirectory() as tmpd2, override_settings(MEDIA_ROOT=tmpd2):
            payload = b"%PDF-1.4\n%safe\n"
            cs_sess = uploads.init_chunked_upload(
                self.user,
                filename="blocked.pdf",
                total_size=len(payload),
                group_ids=[grp_a.pk],
            )
            uploads.store_chunk(self.user, cs_sess.upload_id, 0, ContentFile(payload))
            with patch(
                "library.services.uploads.scan_file_content_security",
                side_effect=uploads.ContentSecurityBlockedError(
                    {"risk_level": "blocked", "reasons": ["pdf_launch_action"]},
                    message="检测到受阻宏指令",
                ),
            ):
                with self.assertRaises(uploads.ChunkUploadValidationError) as ctx_cs:
                    uploads.complete_chunked_upload(self.user, cs_sess.upload_id)
                self.assertEqual(ctx_cs.exception.details.get("reason"), "content_security_blocked")
            cs_sess.refresh_from_db()
            self.assertEqual(cs_sess.status, ChunkedUploadSession.Status.ABORTED)
            self.assertFalse((Path(tmpd2) / "_chunk_uploads" / f"{cs_sess.upload_id}.completing").exists())
            self.assertTrue(
                AuditLog.objects.filter(
                    action="material.security.flagged",
                    object_type="ChunkedUploadSession",
                    object_id=str(cs_sess.pk),
                ).exists()
            )

            from datetime import timedelta

            exp_sess = uploads.init_chunked_upload(
                self.user,
                filename="expired.txt",
                total_size=5,
                group_ids=[grp_a.pk],
            )
            uploads.store_chunk(self.user, exp_sess.upload_id, 0, ContentFile(b"hello"))
            t_base = timezone.now()
            exp_sess.expires_at = t_base + timedelta(minutes=5)
            exp_sess.save(update_fields=["expires_at"])
            state = {"hashed": False}
            orig_stream_sha = uploads.stream_file_sha256

            def _hash_then_expire(*args, **kwargs):
                state["hashed"] = True
                return orig_stream_sha(*args, **kwargs)

            with (
                patch("library.services.uploads.stream_file_sha256", side_effect=_hash_then_expire),
                patch(
                    "library.services.uploads.timezone.now",
                    side_effect=lambda: (t_base + timedelta(hours=2)) if state["hashed"] else t_base,
                ),
                self.assertRaises(uploads.ChunkUploadConflictError) as ctx_exp,
            ):
                uploads.complete_chunked_upload(self.user, exp_sess.upload_id)
            self.assertEqual(ctx_exp.exception.details.get("status"), ChunkedUploadSession.Status.EXPIRED)
            exp_sess.refresh_from_db()
            self.assertEqual(exp_sess.status, ChunkedUploadSession.Status.EXPIRED)

    def test_ocr_pdftoppm_retry_content_security_and_material_query_branches(self):
        from datetime import date, timedelta
        import zipfile

        from library.models import Journal, PublicationMetadata
        from library.services import material_query, ocr

        # 1. ocr._render_pdf_pages per-page fallback (page_numbers & full-range) + _run_http_ocr + _to_rgb_white_bg
        with tempfile.TemporaryDirectory() as tmpd:
            tmp_path = Path(tmpd)
            pdf_file = tmp_path / "doc.pdf"
            pdf_file.write_bytes(b"%PDF-1.4\n%%EOF\n")
            out1 = tmp_path / "out1"
            out2 = tmp_path / "out2"
            with (
                patch("library.services.ocr.shutil.which", return_value="/usr/bin/pdftoppm"),
                patch(
                    "library.services.ocr.subprocess.run",
                    side_effect=[
                        SimpleNamespace(returncode=1),
                        SimpleNamespace(returncode=0),
                        RuntimeError("per-page err"),
                        RuntimeError("batch err"),
                        SimpleNamespace(returncode=1),
                        SimpleNamespace(returncode=0),
                    ],
                ),
                patch("library.services.ocr._infer_pdf_page_count", return_value=2),
            ):
                (out1 / "page-1.png").parent.mkdir(parents=True, exist_ok=True)
                (out1 / "page-1.png").write_bytes(b"png")
                res1 = ocr._render_pdf_pages(
                    pdf_file,
                    out1,
                    max_pages=5,
                    timeout=10,
                    page_numbers=[1, 2],
                )
                self.assertEqual([p for p, _ in res1], [1])
                res2 = ocr._render_pdf_pages(pdf_file, out2, max_pages=5, timeout=10)
                self.assertEqual(res2, [])

            self.assertIsNone(ocr._run_http_ocr(pdf_file, extension=".pdf", url="ftp://bad", token="", timeout=5))
            self.assertIsNone(
                ocr._run_http_ocr(
                    pdf_file, extension=".pdf", url="https://ocr.local/run", token="t", timeout=5, deadline=0.0
                )
            )
            with patch(
                "library.services.ocr.requests.post",
                side_effect=[
                    SimpleNamespace(status_code=302, headers={"Location": "https://other.local"}),
                    SimpleNamespace(status_code=500, headers={}),
                    requests.RequestException("net down"),
                ],
            ):
                self.assertIsNone(
                    ocr._run_http_ocr(pdf_file, extension=".pdf", url="https://ocr.local/run", token="t", timeout=5)
                )
                self.assertIsNone(
                    ocr._run_http_ocr(pdf_file, extension=".pdf", url="https://ocr.local/run", token="", timeout=5)
                )
                self.assertIsNone(
                    ocr._run_http_ocr(pdf_file, extension=".pdf", url="https://ocr.local/run", token="", timeout=5)
                )

            for mode, color in [("RGBA", (10, 20, 30, 128)), ("L", 128), ("I;16", 1024)]:
                rgb = ocr._to_rgb_white_bg(Image.new(mode, (2, 2), color))
                self.assertEqual(rgb.mode, "RGB")

        # 2. content_security: OLE2 VBA, xl/macrosheets, embeddings, PDF object tree, and ClamAV socket paths
        with tempfile.TemporaryDirectory() as tmpd:
            tmp_path = Path(tmpd)
            ole_doc = tmp_path / "macro.doc"
            ole_doc.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1_VBA_PROJECT")
            with override_settings(UPLOAD_BLOCK_MACROS=True):
                flags_ole = content_security.scan_file_content_security(ole_doc, filename="macro.doc")
                self.assertTrue(flags_ole["has_macro"])
                self.assertEqual(flags_ole["risk_level"], "blocked")

            xlsm_macrosheet = tmp_path / "sheet.xlsm"
            with zipfile.ZipFile(xlsm_macrosheet, "w") as zf:
                zf.writestr("xl/macrosheets/sheet1.xml", "<worksheet/>")
            self.assertTrue(content_security._scan_zip_for_macros(xlsm_macrosheet))

            docx_embed = tmp_path / "embed.docx"
            with zipfile.ZipFile(docx_embed, "w") as zf:
                zf.writestr("word/embeddings/oleObject1.bin", "bin")
            self.assertTrue(content_security._scan_zip_for_macros(docx_embed))

            class _FakeSocket:
                def __init__(self, chunks):
                    self._chunks = list(chunks)

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def settimeout(self, _t):
                    pass

                def sendall(self, _d):
                    pass

                def recv(self, _n):
                    return self._chunks.pop(0) if self._chunks else b""

            with override_settings(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=3310):
                with patch(
                    "library.services.content_security.socket.create_connection",
                    side_effect=[
                        _FakeSocket([b"stream: OK\x00"]),
                        _FakeSocket([b"stream: Win.Test.EICAR FOUND\x00"]),
                        OSError("clamd offline"),
                    ],
                ):
                    self.assertEqual(content_security._scan_clamav_instream(io.BytesIO(b"abc")), ("clean", ""))
                    self.assertEqual(
                        content_security._scan_clamav_instream(io.BytesIO(b"abc")),
                        ("infected", "Win.Test.EICAR"),
                    )
                    self.assertEqual(content_security._scan_clamav_instream(io.BytesIO(b"abc")), ("error", ""))

            root_obj = {"/OpenAction": [{"/S": "/JavaScript"}, {"/S": "/Launch"}]}
            js_found, launch_found = content_security._scan_pdf_objects_recursive(
                root_obj,
                visited=set(),
                budget=[10],
            )
            self.assertTrue(js_found and launch_found)

        # 3. material_query parsing, pagination, queryset filters, and in-memory list filters
        self.assertEqual(material_query.parse_year_bound(2024), 2024)
        self.assertIsNone(material_query.parse_year_bound("  "))
        with self.assertRaises(material_query.PublicationFilterValidationError):
            material_query.parse_year_bound(1800)
        with self.assertRaises(material_query.PublicationFilterValidationError):
            material_query.parse_year_bound("20a4")
        with self.assertRaises(material_query.PublicationFilterValidationError):
            material_query.validate_year_range(2026, 2020)

        self.assertTrue(material_query.parse_optional_bool_param(True))
        self.assertFalse(material_query.parse_optional_bool_param("off"))
        self.assertIsNone(material_query.parse_optional_bool_param("maybe"))
        self.assertEqual(material_query.parse_tag_filter_values(["A, b", "A", None]), ["a", "b"])

        grp = ArchiveGroup.objects.create(name="mq_grp", is_public=True)
        root_f = Folder.objects.create(name="mq_root", group=grp)
        child_f = Folder.objects.create(name="mq_child", parent=root_f, group=grp)
        self.assertIsNone(material_query.resolve_folder_filter_ids(None))
        self.assertEqual(material_query.resolve_folder_filter_ids(root_f.pk, recursive=False), {root_f.pk})
        self.assertEqual(
            material_query.resolve_folder_filter_ids(root_f.pk, [root_f, child_f]), {root_f.pk, child_f.pk}
        )
        self.assertEqual(material_query.resolve_folder_filter_ids(999999, [root_f]), {999999})

        paginator = material_query.PagedSearchPaginator(25, 10)
        page = material_query.PagedSearchPage(["a", "b"], 2, paginator)
        self.assertTrue(page.has_other_pages() and page.has_previous() and page.has_next())
        self.assertEqual((page.previous_page_number(), page.next_page_number()), (1, 3))
        self.assertEqual((page.start_index(), page.end_index(), len(page), page[0]), (11, 20, 2, "a"))
        self.assertEqual(list(page), ["a", "b"])
        self.assertTrue(list(paginator.get_elided_page_range(2)))
        empty_page = material_query.PagedSearchPage([], 1, material_query.PagedSearchPaginator(0, 10))
        self.assertEqual((empty_page.start_index(), empty_page.end_index()), (0, 0))

        journal = Journal.objects.create(
            name="IEEE Access", abbreviation="IEEE Access", cas_partition="1区", ccf_rank="A"
        )
        mat_pub = Material.objects.create(
            title="MQ Pub",
            record_type=Material.RecordType.PUBLICATION,
            folder=child_f,
            uploaded_by=self.user,
            document_date=date(2024, 5, 1),
        )
        mat_pub.groups.add(grp)
        PublicationMetadata.objects.create(
            material=mat_pub,
            journal=journal,
            journal_name=journal.name,
            publication_year=2024,
            publication_date=date(2024, 5, 1),
            volume="12",
            issue="3",
            doi="10.1109/mq.2024",
            authors="Alice",
            author_role=PublicationMetadata.AuthorRole.FIRST,
        )
        mat_note = Material.objects.create(
            title="MQ Note",
            record_type=Material.RecordType.TEACHING,
            folder=root_f,
            uploaded_by=self.user,
            document_date=date(2022, 1, 2),
        )
        mat_note.groups.add(grp)

        base_qs = Material.objects.filter(pk__in=[mat_pub.pk, mat_note.pk])
        filtered_qs = material_query.apply_material_queryset_filters(
            base_qs,
            folder_pk=root_f.pk,
            cas_partition="Q1",
            ccf_rank="A",
            year_from=2023,
            year_to=2025,
            volume_filter="12",
            issue_filter="3",
            doi_filter="10.1109",
            has_file=False,
            status_filter="none",
            document_after=date(2024, 1, 1),
            document_before=date(2024, 12, 31),
            uploaded_after=timezone.localdate() - timedelta(days=1),
            uploaded_before=date.max,
        )
        self.assertEqual(list(filtered_qs.values_list("pk", flat=True)), [mat_pub.pk])
        self.assertFalse(material_query.apply_material_queryset_filters(base_qs, year_int=9999, has_file=True).exists())

        loaded = list(Material.objects.select_related("publication__journal").filter(pk__in=[mat_pub.pk, mat_note.pk]))
        list_res = material_query.apply_material_list_filters(
            loaded,
            folder_pk=root_f.pk,
            author_role_filter="first",
            cas_partition="Q1",
            ccf_rank="A",
            year_int=2024,
            year_from=2023,
            year_to=2025,
            volume_filter="12",
            issue_filter="3",
            doi_filter="10.1109",
            has_file=False,
        )
        self.assertEqual([m.pk for m in list_res], [mat_pub.pk])

    def test_telemetry_normalization_redis_fallback_and_snapshot_edges(self):
        from library.services import telemetry

        telemetry.reset_telemetry_for_tests()
        try:
            with override_settings(TELEMETRY_TTL_SECONDS="bad", TELEMETRY_ENABLED=False):
                self.assertEqual(telemetry._telemetry_ttl_seconds(), telemetry.DEFAULT_TELEMETRY_TTL_SECONDS)
                telemetry.record_http_metric("GET", 200, 0.1)
                telemetry.record_rq_job_metric("default", "ok", 0.2)
                telemetry.record_ocr_metric("ok")
                telemetry.record_libreoffice_metric("ok")
                self.assertEqual(telemetry.read_prometheus_telemetry()["http_latency_count"], 0)

            self.assertEqual(telemetry._normalize_http_method(None), "OTHER")
            self.assertEqual(telemetry._normalize_http_method("purge"), "OTHER")
            self.assertEqual(telemetry._normalize_status_class(True), "other")
            self.assertEqual(telemetry._normalize_status_class("bad"), "other")
            self.assertEqual(telemetry._normalize_status_class(101), "other")
            self.assertEqual(telemetry._normalize_status_class(304), "3xx")
            self.assertEqual(telemetry._normalize_status_class(404), "4xx")
            self.assertEqual(telemetry._normalize_status_class(502), "5xx")
            self.assertEqual(telemetry._normalize_non_negative_float(True), 0.0)
            self.assertEqual(telemetry._normalize_non_negative_float("nan"), 0.0)
            self.assertEqual(telemetry._normalize_non_negative_float(-1.0), 0.0)
            self.assertEqual(telemetry._normalize_rq_queue(None), "default")
            self.assertEqual(telemetry._normalize_rq_queue("unknown"), "default")
            self.assertEqual(telemetry._normalize_rq_status(None), "failed")
            self.assertEqual(telemetry._normalize_rq_status("succeeded"), "ok")
            self.assertEqual(telemetry._normalize_rq_status("retrying"), "retried")
            self.assertEqual(telemetry._normalize_rq_status("other"), "failed")
            self.assertEqual(telemetry._normalize_ocr_outcome(None), "failed")
            self.assertEqual(telemetry._normalize_ocr_outcome("weird"), "failed")
            self.assertEqual(telemetry._normalize_libreoffice_outcome(None), "failed")
            self.assertEqual(telemetry._normalize_libreoffice_outcome("weird"), "failed")

            self.assertFalse(telemetry._is_valid_redis_url(""))
            self.assertFalse(telemetry._is_valid_redis_url("http://redis:6379/0"))
            self.assertFalse(telemetry._is_valid_redis_url("redis://"))
            self.assertFalse(telemetry._is_valid_redis_url("redis://[::1"))
            self.assertTrue(telemetry._is_valid_redis_url("unix:///var/run/redis.sock"))

            self.assertEqual(telemetry._parse_int(b"12"), 12)
            self.assertEqual(telemetry._parse_int("bad"), 0)
            self.assertEqual(telemetry._parse_float(b"1.5"), 1.5)
            self.assertEqual(telemetry._parse_float("-1.0"), 0.0)
            self.assertEqual(telemetry._parse_float("bad"), 0.0)

            with (
                override_settings(
                    TESTING=False,
                    REDIS_CACHE_URL="",
                    REDIS_URL="",
                    DEV_SYNC_FILE_PROCESSING=False,
                    RQ_QUEUES={"default": {"URL": "redis://localhost:6379/0"}},
                ),
                patch("redis.from_url", return_value=None),
            ):
                self.assertIsNone(telemetry._get_redis_client())

            bad_redis = MagicMock()
            bad_redis.pipeline.side_effect = RuntimeError("redis write fail")
            bad_redis.hgetall.side_effect = RuntimeError("redis read fail")
            bad_redis.delete.side_effect = RuntimeError("redis del fail")
            with patch("library.services.telemetry._get_redis_client", return_value=bad_redis):
                telemetry.record_http_metric("POST", 201, 0.02)
                telemetry.record_rq_job_metric("search", "success", 0.5)
                telemetry.record_ocr_metric("partial")
                telemetry.record_libreoffice_metric("timeout")
                snap = telemetry.read_prometheus_telemetry()
                self.assertEqual(snap["http_requests"]["POST|2xx"], 1)
                self.assertEqual(snap["rq_jobs"]["search|ok"], 1)
                self.assertEqual(snap["ocr_runs"]["partial"], 1)
                self.assertEqual(snap["libreoffice_runs"]["timeout"], 1)
                telemetry.reset_telemetry_for_tests()

            bytes_redis = MagicMock()
            bytes_redis.hgetall.return_value = {
                b"http:req:GET|2xx": b"3",
                b"http:req:bad": b"1",
                b"http:le:0.1": b"2",
                b"http:sum": b"0.25",
                b"http:count": b"3",
                b"rq:job:default|ok": b"4",
                b"rq:dsum:default": b"1.25",
                b"rq:dcnt:default": b"4",
                b"ocr:ok": b"2",
                b"lo:ok": b"1",
            }
            with patch("library.services.telemetry._get_redis_client", return_value=bytes_redis):
                rsnap = telemetry.read_prometheus_telemetry()
                self.assertEqual(rsnap["http_requests"]["GET|2xx"], 3)
                self.assertEqual(rsnap["http_latency_buckets"]["0.1"], 2)
                self.assertAlmostEqual(rsnap["http_latency_sum"], 0.25)
                self.assertEqual(rsnap["rq_duration_count"]["default"], 4)
                self.assertEqual(rsnap["ocr_runs"]["ok"], 2)
                self.assertEqual(rsnap["libreoffice_runs"]["ok"], 1)
        finally:
            telemetry.reset_telemetry_for_tests()
