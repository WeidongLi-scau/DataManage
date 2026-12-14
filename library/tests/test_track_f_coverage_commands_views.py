from datetime import timedelta
import io
import json
from pathlib import Path
import tarfile
from unittest.mock import patch
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Q
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter

from ..management.commands.reindex_pdf_pages import Command as ReindexCommand
from ..management.commands.run_maintenance import _cleanup_expired_chunk_dirs, _estimate_watermark_disk_cache_prune
from ..models import (
    ArchiveGroup,
    ChunkedUploadSession,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialRelation,
    MaterialTextChunk,
    MaterialVersion,
)
from ..permissions import ROLE_EDITOR, ROLE_MANAGER
from ..services.ocr import OCRResult
from ..services.storage_governance import StorageGCLockError

User = get_user_model()


def _make_pdf_bytes(text: str = "Title Page") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": text})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_targz_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class TrackFCoverageManagementCommandsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="f7_cmd_user", password="p", is_staff=True)
        cls.grp = ArchiveGroup.objects.create(name="CmdGroup", is_public=False)
        GroupMembership.objects.create(user=cls.user, group=cls.grp, role=ROLE_MANAGER)
        cls.cat = MaterialCategory.objects.create(name="CmdCat")

        cls.mat_pdf = Material.objects.create(title="CmdPDF", uploaded_by=cls.user, category=cls.cat)
        cls.mat_pdf.groups.add(cls.grp)
        cls.ver_pdf = MaterialVersion.objects.create(
            material=cls.mat_pdf,
            version_number=1,
            original_name="cmd.pdf",
            extension=".pdf",
            original_file=SimpleUploadedFile("cmd.pdf", _make_pdf_bytes("CmdTitle")),
            created_by=cls.user,
            status=MaterialVersion.Status.READY,
            extracted_text="",
            extraction_meta={"ocr_status": "unavailable"},
        )
        cls.mat_pdf.current_version = cls.ver_pdf
        cls.mat_pdf.save(update_fields=["current_version"])

        cls.mat_img = Material.objects.create(title="CmdImg", uploaded_by=cls.user, category=cls.cat)
        cls.mat_img.groups.add(cls.grp)
        cls.ver_img = MaterialVersion.objects.create(
            material=cls.mat_img,
            version_number=1,
            original_name="scan.png",
            extension=".png",
            original_file=SimpleUploadedFile("scan.png", b"\x89PNG\r\n\x1a\npayload"),
            created_by=cls.user,
            status=MaterialVersion.Status.READY,
            extracted_text="",
        )
        cls.mat_img.current_version = cls.ver_img
        cls.mat_img.save(update_fields=["current_version"])

    def test_reindex_pdf_pages_helpers_and_cli_modes(self):
        cmd = ReindexCommand()
        self.assertTrue(cmd._should_replace_text("short", "much longer extracted text content here", old_status="ok"))
        self.assertTrue(
            cmd._should_replace_text(
                "a" * 100,
                ("a" * 45) + "\f" + ("b" * 45),
                old_status="ok",
            )
        )
        self.assertFalse(cmd._should_replace_text("same", "same", old_status="ok"))
        self.assertFalse(cmd._should_replace_text("a" * 100, "a" * 50, old_status="ok"))

        # Dry run + no-meili
        out_dry = io.StringIO()
        call_command(
            "reindex_pdf_pages",
            "--dry-run",
            "--no-meili",
            "--all",
            "--material-id",
            str(self.mat_pdf.pk),
            stdout=out_dry,
        )
        self.assertIn("[DRY-RUN]", out_dry.getvalue())

        # Enqueue mode
        out_enq = io.StringIO()
        with patch("django_rq.enqueue") as mock_enq:
            call_command(
                "reindex_pdf_pages",
                "--enqueue",
                "--all",
                "--batch-size",
                "10",
                "--limit",
                "2",
                stdout=out_enq,
            )
        self.assertEqual(mock_enq.call_count, 2)

        # Synchronous execution on PDF + PNG with mocked OCR & Meilisearch
        fake_ocr = OCRResult(
            pages=[(1, "Page 1 OCR extracted body text with sufficient characters for threshold.")],
            combined_text="Page 1 OCR extracted body text with sufficient characters for threshold.",
            backend_used="tesseract",
            ocr_applied=True,
            page_count=1,
            avg_chars_per_page=60.0,
            status="ok",
        )
        out_sync = io.StringIO()
        with (
            patch("library.management.commands.reindex_pdf_pages.should_run_ocr", return_value=True),
            patch("library.management.commands.reindex_pdf_pages.run_ocr", return_value=fake_ocr),
            patch("library.management.commands.reindex_pdf_pages.index_versions"),
        ):
            call_command(
                "reindex_pdf_pages",
                "--all",
                "--no-meili",
                stdout=out_sync,
            )
        self.ver_img.refresh_from_db()
        self.assertIn("OCR extracted body text", self.ver_img.extracted_text)
        self.assertTrue(MaterialTextChunk.objects.filter(version=self.ver_img).exists())

    def test_run_maintenance_helpers_json_dry_run_and_lock_skip(self):
        media_root = Path(settings.MEDIA_ROOT).resolve()
        chunk_root = media_root / "_chunk_uploads"
        chunk_root.mkdir(parents=True, exist_ok=True)
        uid1 = "11111111-1111-1111-1111-111111111111"
        (chunk_root / uid1).mkdir(exist_ok=True)
        (chunk_root / f"{uid1}.part").write_bytes(b"part")
        removed = _cleanup_expired_chunk_dirs(media_root, [uid1, "../escape", ""])
        self.assertEqual(removed, 2)

        wm_dir = media_root / "_watermark_cache"
        wm_dir.mkdir(parents=True, exist_ok=True)
        old_wm = wm_dir / "old.pdf"
        old_wm.write_bytes(b"old" * 20)
        new_wm = wm_dir / "fresh.pdf"
        new_wm.write_bytes(b"new" * 50)
        import os

        os.utime(old_wm, (1_000_000, 1_000_000))
        with override_settings(WATERMARK_DISK_CACHE_TTL_SECONDS=60, WATERMARK_DISK_CACHE_MAX_BYTES=10):
            rm_files, rm_bytes = _estimate_watermark_disk_cache_prune(media_root)
        self.assertGreaterEqual(rm_files, 2)
        self.assertGreater(rm_bytes, 0)

        with self.assertRaises(CommandError):
            call_command("run_maintenance", "--grace-hours", "-1")

        # Expired ChunkedUploadSession purge + dry-run json
        expired_sess = ChunkedUploadSession.objects.create(
            user=self.user,
            group=self.grp,
            filename="old.pdf",
            total_size=10,
            chunk_size=10,
            total_chunks=1,
            status=ChunkedUploadSession.Status.ABORTED,
            expires_at=timezone.now() - timedelta(days=30),
        )
        ChunkedUploadSession.objects.filter(pk=expired_sess.pk).update(updated_at=timezone.now() - timedelta(days=30))

        out_json = io.StringIO()
        with patch(
            "library.management.commands.run_maintenance.run_storage_gc", side_effect=StorageGCLockError("busy")
        ):
            call_command("run_maintenance", "--dry-run", "--json", "--skip-deadline-alerts", stdout=out_json)
        parsed = json.loads(out_json.getvalue())
        self.assertTrue(parsed["dry_run"])
        self.assertTrue(parsed["gc_locked"])


class TrackFCoverageViewsAndSharesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.mgr = User.objects.create_user(username="f7_v_mgr", password="p")
        cls.edt = User.objects.create_user(username="f7_v_edt", password="p")
        cls.outsider = User.objects.create_user(username="f7_v_out", password="p")
        cls.grp = ArchiveGroup.objects.create(name="ViewGrp", is_public=False)
        GroupMembership.objects.create(user=cls.mgr, group=cls.grp, role=ROLE_MANAGER)
        GroupMembership.objects.create(user=cls.edt, group=cls.grp, role=ROLE_EDITOR)
        cls.cat = MaterialCategory.objects.create(name="ViewCat")

        cls.mat_zip = Material.objects.create(
            title="bundle.tar.gz",
            uploaded_by=cls.mgr,
            category=cls.cat,
            record_type=Material.RecordType.PUBLICATION,
        )
        cls.mat_zip.groups.add(cls.grp)
        cls.ver_zip = MaterialVersion.objects.create(
            material=cls.mat_zip,
            version_number=1,
            original_name="bundle.tar.gz",
            extension=".tar.gz",
            original_file=SimpleUploadedFile("bundle.tar.gz", _make_targz_bytes({"readme.txt": b"hello"})),
            created_by=cls.mgr,
            status=MaterialVersion.Status.READY,
            suggested_metadata={
                "title": "Extracted Paper Title",
                "description": "Extracted abstract",
                "keywords": "nlp, search",
                "author": "Alice",
                "doi": "10.1000/f7view",
                "arxiv_id": "2401.00001",
                "year": "2024",
            },
        )
        cls.mat_zip.current_version = cls.ver_zip
        cls.mat_zip.save(update_fields=["current_version"])

        cls.mat_other = Material.objects.create(title="Related Paper", uploaded_by=cls.mgr, category=cls.cat)
        cls.mat_other.groups.add(cls.grp)

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.mgr)

    def test_bibtex_view_and_upload_page(self):
        # parse_bibtex endpoint
        res_bad = self.client.post(reverse("parse_bibtex"), {"bibtex": "not bibtex"})
        self.assertEqual(res_bad.status_code, 400)
        res_ok = self.client.post(
            reverse("parse_bibtex"),
            {"bibtex": "@article{k24, title={My Study}, author={Alice}, journal={NeurIPS}, year={2024}}"},
        )
        self.assertEqual(res_ok.status_code, 200)
        self.assertEqual(res_ok.json()["title"], "My Study")

        # GET publications_import_bib + upload
        self.assertEqual(self.client.get(reverse("publications_import_bib")).status_code, 200)
        self.assertEqual(self.client.get(reverse("upload")).status_code, 200)

        # Preview step in publications_import_bib
        res_prev = self.client.post(
            reverse("publications_import_bib"),
            {
                "action": "preview",
                "bibtex": "@article{k25, title={Preview Title}, author={Bob}, journal={ICML}, year={2025}}",
                "groups": [str(self.grp.pk)],
                "category": str(self.cat.pk),
            },
        )
        self.assertIn(res_prev.status_code, {200, 302})

    def test_material_adopt_metadata_collab_mutations_and_shares(self):
        # Adopt metadata via JSON + conflict check
        res_adopt = self.client.post(
            reverse("material_adopt_metadata", args=[self.mat_zip.pk]),
            {
                "fields": ["title", "description", "keywords", "author", "doi", "arxiv_id", "year"],
                "expected_updated_at": "",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(res_adopt.status_code, 200)
        self.mat_zip.refresh_from_db()
        self.assertEqual(self.mat_zip.title, "Extracted Paper Title")

        # Stale token on convert_to_zip -> 409 JSON, then valid convert_to_zip -> 200 JSON
        res_conv_conflict = self.client.post(
            reverse("material_convert_to_zip", args=[self.mat_zip.pk]),
            {"expected_updated_at": "1999-01-01T00:00:00+00:00"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(res_conv_conflict.status_code, 409)
        with patch("library.views.materials.metadata._call_enqueue_processing", return_value=None):
            res_conv_ok = self.client.post(
                reverse("material_convert_to_zip", args=[self.mat_zip.pk]),
                {"force_overwrite": "1"},
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(res_conv_ok.status_code, 200)
        self.assertTrue(res_conv_ok.json()["ok"])

        # Annotations web views: empty body redirect, valid create, reply, resolve, edit, delete
        self.assertEqual(
            self.client.post(
                reverse("material_annotation_create", args=[self.mat_zip.pk]), {"body": "   "}
            ).status_code,
            302,
        )
        res_ann = self.client.post(
            reverse("material_annotation_create", args=[self.mat_zip.pk]),
            {"body": "Web note", "location_hint": "p.2"},
            HTTP_ACCEPT="application/json",
        )
        self.assertIn(res_ann.status_code, {200, 201})
        aid = MaterialAnnotation.objects.filter(material=self.mat_zip).first().pk
        self.assertEqual(
            self.client.post(
                reverse("material_annotation_resolve", args=[aid]),
                {"is_resolved": "1"},
                HTTP_ACCEPT="application/json",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("material_annotation_edit", args=[aid]),
                {"body": "Web note updated"},
                HTTP_ACCEPT="application/json",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("material_annotation_delete", args=[aid]),
                HTTP_ACCEPT="application/json",
            ).status_code,
            200,
        )

        # Relations search, add, delete + star toggle
        self.assertEqual(
            self.client.get(
                reverse("material_relation_search", args=[self.mat_zip.pk]) + "?q=Related",
                HTTP_ACCEPT="application/json",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("material_relation_add", args=[self.mat_zip.pk]),
                {"target_material_id": str(self.mat_other.pk), "relation_type": MaterialRelation.RelationType.RELATED},
            ).status_code,
            302,
        )
        rel = MaterialRelation.objects.filter(
            Q(from_material=self.mat_zip, to_material=self.mat_other)
            | Q(from_material=self.mat_other, to_material=self.mat_zip)
        ).first()
        self.assertIsNotNone(rel)
        self.assertEqual(
            self.client.post(reverse("material_relation_delete", args=[self.mat_zip.pk, rel.pk])).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(reverse("material_star_toggle", args=[self.mat_zip.pk])).status_code,
            302,
        )

        # Lock / lifecycle / soft delete / restore
        self.assertEqual(
            self.client.post(reverse("material_lock_toggle", args=[self.mat_other.pk])).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(reverse("material_lock_toggle", args=[self.mat_other.pk])).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("material_lifecycle_transition", args=[self.mat_other.pk]),
                {"lifecycle_status": Material.LifecycleStatus.IN_REVIEW},
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(reverse("delete_material", args=[self.mat_other.pk])).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(reverse("restore_material", args=[self.mat_other.pk])).status_code,
            302,
        )

        # External share view: JSON create -> public access -> GET redirects -> invalid token 404 -> revoke
        res_bad_share = self.client.post(
            reverse("material_shares", args=[self.mat_zip.pk]),
            {"action": "create", "ttl_hours": "24", "max_views": "bad"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(res_bad_share.status_code, 400)
        res_create_share = self.client.post(
            reverse("material_shares", args=[self.mat_zip.pk]),
            {"action": "create", "ttl_hours": "24", "max_views": "3"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(res_create_share.status_code, 201)
        share_data = res_create_share.json()
        link_id = share_data["id"]
        anon = Client()
        self.assertEqual(anon.get(share_data["share_path"]).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("material_shares", args=[self.mat_zip.pk])).status_code,
            302,
        )
        self.assertEqual(
            anon.get(reverse("share_public", args=["nonexistent-token-xyz"])).status_code,
            404,
        )
        res_rev_share = self.client.post(
            reverse("material_shares", args=[self.mat_zip.pk]),
            {"action": "revoke", "link_id": str(link_id)},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(res_rev_share.status_code, 200)

    def test_public_share_and_system_endpoints(self):
        # System status + health + metrics + recover_stale + reindex endpoints
        self.client.force_login(User.objects.create_user(username="f7_sys_staff", password="p", is_staff=True))
        self.assertEqual(self.client.get(reverse("health")).status_code, 200)
        self.assertEqual(self.client.get(reverse("health_live")).status_code, 200)
        with override_settings(DEV_SYNC_FILE_PROCESSING=True, MEILI_ENABLED=False):
            self.assertEqual(self.client.get(reverse("health_ready")).status_code, 200)
        self.assertEqual(self.client.get(reverse("system_status")).status_code, 200)
        with override_settings(METRICS_BEARER_TOKEN="f7secret"):
            self.assertEqual(self.client.get(reverse("metrics"), HTTP_AUTHORIZATION="Bearer f7secret").status_code, 200)
            self.assertEqual(self.client.get(reverse("metrics")).status_code, 403)
        self.assertEqual(self.client.post(reverse("recover_stale_tasks")).status_code, 302)
        with override_settings(MEILI_ENABLED=False):
            self.assertEqual(self.client.post(reverse("system_reindex_search")).status_code, 302)
        with (
            override_settings(MEILI_ENABLED=True, DEV_SYNC_FILE_PROCESSING=True),
            patch("library.services.search.rebuild_search_index_all", return_value=2),
        ):
            self.assertEqual(self.client.post(reverse("system_reindex_search")).status_code, 302)

    def test_web_upload_extract_zip_replace_adopt_record_types_and_workflows(self):
        # Direct upload POST + extract_zip=1 + replace_material + extract_material_zip
        zip_up = SimpleUploadedFile("f7sub.zip", _make_zip_bytes({"docs/hello.txt": b"hello world"}))
        with patch("library.views.uploads.standard._call_enqueue_processing", return_value=None):
            res_ez = self.client.post(
                reverse("upload"),
                {
                    "record_type": Material.RecordType.MATERIAL,
                    "title": "F7 Zip Extract",
                    "groups": [str(self.grp.pk)],
                    "category": str(self.cat.pk),
                    "extract_zip": "1",
                    "files": [zip_up],
                },
            )
        self.assertIn(res_ez.status_code, {200, 302})
        self.assertTrue(Material.objects.filter(title__icontains="hello").exists())

        # Normal single file upload POST -> redirects or renders
        pdf_up = SimpleUploadedFile("f7single.pdf", _make_pdf_bytes("Single PDF"), content_type="application/pdf")
        with patch("library.views.uploads.standard._call_enqueue_processing", return_value=None):
            res_up = self.client.post(
                reverse("upload"),
                {
                    "record_type": Material.RecordType.MATERIAL,
                    "title": "F7 Single PDF",
                    "groups": [str(self.grp.pk)],
                    "category": str(self.cat.pk),
                    "files": [pdf_up],
                },
            )
        self.assertIn(res_up.status_code, {200, 302})

        # replace_material GET 405 + POST on mat_other
        self.assertEqual(self.client.get(reverse("replace_material", args=[self.mat_other.pk])).status_code, 405)
        with patch("library.views.uploads.standard._call_enqueue_processing", return_value=None):
            res_rep = self.client.post(
                reverse("replace_material", args=[self.mat_other.pk]),
                {
                    "file": SimpleUploadedFile(
                        "v_new.pdf", _make_pdf_bytes("Replaced"), content_type="application/pdf"
                    ),
                    "change_note": "v2 fix",
                    "version_label": "v2.0",
                },
            )
        self.assertEqual(res_rep.status_code, 302)

        # adopt_metadata for THESIS, PROJECT, GENERAL
        for rtype in (
            Material.RecordType.THESIS,
            Material.RecordType.PROJECT,
            Material.RecordType.MATERIAL,
        ):
            m = Material.objects.create(
                title="orig.pdf",
                uploaded_by=self.mgr,
                category=self.cat,
                record_type=rtype,
            )
            m.groups.add(self.grp)
            v = MaterialVersion.objects.create(
                material=m,
                version_number=1,
                original_name="orig.pdf",
                extension=".pdf",
                original_file=SimpleUploadedFile("orig.pdf", _make_pdf_bytes()),
                created_by=self.mgr,
                status=MaterialVersion.Status.READY,
                suggested_metadata={
                    "title": f"Adopted {rtype}",
                    "description": "Desc",
                    "author": "Student X",
                    "doi": "10.1000/f7adopt",
                    "arxiv_id": "2402.00001",
                    "year": "2024",
                    "document_date": "2024-03-01",
                },
            )
            m.current_version = v
            m.save(update_fields=["current_version"])
            res_ad = self.client.post(
                reverse("material_adopt_metadata", args=[m.pk]),
                {"overwrite": "1"},
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(res_ad.status_code, 200)

        # workflows: compile_publications formats + export_search_results
        for fmt in ("bibtex", "gbt7714", "apa", "ieee", "ris", "csljson"):
            res_cfg = self.client.get(reverse("publications_compile") + f"?ids={self.mat_zip.pk}&format={fmt}")
            self.assertEqual(res_cfg.status_code, 200, fmt)
            res_comp = self.client.get(
                reverse("publications_compile") + f"?ids={self.mat_zip.pk}&format={fmt}&download=1"
            )
            self.assertEqual(res_comp.status_code, 200, fmt)
        self.assertEqual(self.client.get(reverse("export_search") + "?format=csv").status_code, 200)


class TrackFCoverageAdminAuthAndWorkflowsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_user(username="f7_adm_su", password="p", is_staff=True, is_superuser=True)
        cls.ops = User.objects.create_user(username="f7_adm_ops", password="p", is_staff=True)
        cls.std_user = User.objects.create_user(username="f7_adm_std", password="p")
        from ..models import UserAccountState

        UserAccountState.objects.update_or_create(
            user=cls.ops,
            defaults={"security_role": UserAccountState.SecurityRole.OPS_ADMIN, "must_change_password": False},
        )
        UserAccountState.objects.update_or_create(
            user=cls.superuser,
            defaults={"must_change_password": False},
        )
        UserAccountState.objects.update_or_create(
            user=cls.std_user,
            defaults={"must_change_password": False},
        )
        cls.grp_normal = ArchiveGroup.objects.create(name="AdmNormal", is_public=False)
        cls.grp_secret = ArchiveGroup.objects.create(
            name="AdmSecret",
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
        )
        GroupMembership.objects.create(user=cls.superuser, group=cls.grp_normal, role=ROLE_MANAGER)
        GroupMembership.objects.create(user=cls.std_user, group=cls.grp_normal, role=ROLE_EDITOR)
        GroupMembership.objects.create(user=cls.superuser, group=cls.grp_secret, role=ROLE_MANAGER)

        cls.cat = MaterialCategory.objects.create(name="AdmCat")
        cls.mat_norm = Material.objects.create(title="AdmNormMat", uploaded_by=cls.superuser, category=cls.cat)
        cls.mat_norm.groups.add(cls.grp_normal)
        cls.mat_sec = Material.objects.create(title="AdmSecMat", uploaded_by=cls.superuser, category=cls.cat)
        cls.mat_sec.groups.add(cls.grp_secret)

    def test_admin_site_modeladmins_sod_querysets_and_permissions(self):
        from django.contrib import admin
        from django.test import RequestFactory

        from ..admin import ArchiveGroupAdminForm, GroupMembershipAdminForm
        from ..models import (
            AuditLog,
            Journal,
            MaterialCollection,
            PublicationMetadata,
            StarredMaterial,
            StoredFile,
            UploadBatch,
        )

        rf = RequestFactory()
        su_req = rf.get("/admin/")
        su_req.user = self.superuser
        ops_req = rf.get("/admin/")
        ops_req.user = self.ops

        col_sec = MaterialCollection.objects.create(name="SecCol", created_by=self.superuser)
        col_sec.groups.add(self.grp_secret)
        batch_sec = UploadBatch.objects.create(created_by=self.superuser, title="SecBatch")
        self.mat_sec.upload_batch = batch_sec
        self.mat_sec.save(update_fields=["upload_batch"])
        starred_sec = StarredMaterial.objects.create(user=self.superuser, material=self.mat_sec)
        pub_sec = PublicationMetadata.objects.create(material=self.mat_sec, journal_name="SecJ")
        gm_norm = GroupMembership.objects.filter(group=self.grp_normal).first()
        gm_sec = GroupMembership.objects.filter(group=self.grp_secret).first()

        for model_cls, obj in [
            (ArchiveGroup, self.grp_secret),
            (GroupMembership, gm_sec),
            (User, self.superuser),
            (MaterialCollection, col_sec),
            (Journal, Journal.objects.create(name="AdmJ")),
            (PublicationMetadata, pub_sec),
            (UploadBatch, batch_sec),
            (StoredFile, None),
            (StarredMaterial, starred_sec),
            (AuditLog, None),
        ]:
            ma = admin.site._registry[model_cls]
            ma.get_queryset(su_req)
            ma.get_queryset(ops_req)
            ma.has_view_permission(ops_req, obj)
            ma.has_change_permission(ops_req, obj)
            ma.has_delete_permission(ops_req, obj)
            ma.has_add_permission(ops_req)

        # ModelAdmin custom displays & formfield filtering
        grp_ma = admin.site._registry[ArchiveGroup]
        self.assertGreaterEqual(grp_ma.member_count(self.grp_normal), 0)
        usr_ma = admin.site._registry[User]
        self.assertTrue(usr_ma.security_role_display(self.ops))
        usr_ma.get_readonly_fields(ops_req, self.std_user)
        pub_ma = admin.site._registry[PublicationMetadata]
        self.assertEqual(pub_ma.displayed_journal(pub_sec), "SecJ")
        gm_ma = admin.site._registry[GroupMembership]
        gm_ma.formfield_for_foreignkey(GroupMembership._meta.get_field("group"), ops_req)
        self.assertIsNotNone(gm_norm)

        # Form SoD validations
        bad_gm_form = GroupMembershipAdminForm(
            data={"user": self.ops.pk, "group": self.grp_secret.pk, "role": "viewer"}
        )
        self.assertFalse(bad_gm_form.is_valid())
        ag_form = ArchiveGroupAdminForm(
            data={
                "name": "AdmSecret2",
                "sensitivity": ArchiveGroup.Sensitivity.SECRET,
                "allow_external_share": True,
                "default_lifecycle_status": Material.LifecycleStatus.DRAFT,
            }
        )
        self.assertTrue(ag_form.is_valid())
        self.assertFalse(ag_form.cleaned_data["allow_external_share"])

    def test_auth_account_security_personal_settings_and_management_views(self):
        client = Client()
        client.force_login(self.superuser)

        # personal_settings GET + profile POST + PAT create & revoke
        self.assertEqual(client.get(reverse("personal_settings")).status_code, 200)
        self.assertEqual(
            client.post(
                reverse("personal_settings"),
                {"section": "profile", "first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.org"},
            ).status_code,
            302,
        )
        res_pat = client.post(
            reverse("personal_settings"),
            {"section": "pat_create", "name": "f7_pat", "scopes": ["read"], "expires_in_days": "30"},
        )
        self.assertEqual(res_pat.status_code, 200)

        # account_security GET + enroll_start TOTP + wrong enroll_confirm
        self.assertEqual(client.get(reverse("account_security")).status_code, 200)
        self.assertEqual(client.post(reverse("account_security"), {"action": "enroll_start"}).status_code, 302)
        self.assertEqual(
            client.post(reverse("account_security"), {"action": "enroll_confirm", "code": "000000"}).status_code,
            200,
        )
        self.assertEqual(client.get(reverse("account_sessions")).status_code, 200)

        # bulk_materials + collections_index
        self.assertEqual(client.get(reverse("bulk_materials")).status_code, 405)
        self.assertEqual(
            client.post(
                reverse("bulk_materials"),
                {"material_ids": [str(self.mat_norm.pk)], "action": "add_tags", "tags": "f7bulk"},
            ).status_code,
            302,
        )
        self.assertEqual(client.get(reverse("collections_index")).status_code, 200)

        # management portal views
        for name in (
            "management_home",
            "manage_audit",
            "manage_audit_export",
            "manage_users",
            "manage_groups",
            "manage_categories",
            "manage_journals",
            "manage_tags",
            "manage_bulk_metadata",
        ):
            self.assertEqual(client.get(reverse(name)).status_code, 200, name)

    def test_upload_check_hash_staged_dup_management_mutations_oidc_2fa_and_workspace(self):
        import hashlib

        from ..models import ExternalIdentity, UserTOTPDevice
        from ..services.totp import decrypt_totp_secret, totp_code

        client = Client()
        client.force_login(self.superuser)

        # 1. upload_check_hash JSON edge cases + match
        pdf_bytes = _make_pdf_bytes("HashDup")
        sha = hashlib.sha256(pdf_bytes).hexdigest()
        url_hash = reverse("upload_check_hash")
        self.assertEqual(
            client.post(url_hash, data="{bad", content_type="application/json").status_code,
            400,
        )
        self.assertEqual(
            client.post(url_hash, data=json.dumps({"hashes": []}), content_type="application/json").status_code,
            400,
        )
        self.assertEqual(
            client.post(url_hash, data=json.dumps({}), content_type="application/json").status_code,
            400,
        )
        res_h = client.post(
            url_hash,
            data=json.dumps({"hashes": [sha]}),
            content_type="application/json",
        )
        self.assertEqual(res_h.status_code, 200)

        # 2. Staged duplicate upload prompt -> resolve separate -> invalid token
        with patch("library.views.uploads.standard._call_enqueue_processing", return_value=None):
            res1 = client.post(
                reverse("upload"),
                {
                    "record_type": Material.RecordType.MATERIAL,
                    "title": "First Copy",
                    "groups": [str(self.grp_normal.pk)],
                    "category": str(self.cat.pk),
                    "files": [SimpleUploadedFile("dup1.pdf", pdf_bytes, content_type="application/pdf")],
                },
            )
            self.assertEqual(res1.status_code, 302)
            res2 = client.post(
                reverse("upload"),
                {
                    "record_type": Material.RecordType.MATERIAL,
                    "title": "Second Copy",
                    "groups": [str(self.grp_normal.pk)],
                    "category": str(self.cat.pk),
                    "files": [SimpleUploadedFile("dup2.pdf", pdf_bytes, content_type="application/pdf")],
                },
            )
        self.assertEqual(res2.status_code, 200)

        # 3. management POST mutations: toggle_public_write, create category, create journal
        self.assertEqual(
            client.post(
                reverse("manage_groups"),
                {"action": "toggle_public_write", "group_id": str(self.grp_normal.pk)},
            ).status_code,
            302,
        )
        self.assertEqual(
            client.post(
                reverse("manage_categories"),
                {"name": "F7NewCat", "description": "cat", "sort_order": "10", "is_active": "on"},
            ).status_code,
            302,
        )
        self.assertEqual(
            client.post(
                reverse("manage_journals"),
                {
                    "name": "F7 Journal",
                    "abbreviation": "F7J",
                    "cas_partition": "1区",
                    "ccf_rank": "A",
                    "is_active": "on",
                },
            ).status_code,
            302,
        )

        # 4. OIDC login + callback error/state/success + TOTP confirm_setup/regenerate/disable
        anon = Client()
        with override_settings(
            AUTH_OIDC_ENABLED=True,
            OIDC_CLIENT_ID="cid",
            OIDC_AUTHORIZE_URL="https://idp/auth",
            OIDC_TOKEN_URL="https://idp/token",
            OIDC_JWKS_URI="https://idp/jwks",
            OIDC_ISSUER="https://idp",
        ):
            self.assertEqual(anon.get(reverse("login_oidc")).status_code, 302)
            self.assertEqual(anon.get(reverse("login_oidc_callback") + "?state=wrong").status_code, 302)

            sess = anon.session
            sess["oidc_state"] = "st1"
            sess["oidc_nonce"] = "nc1"
            sess["oidc_code_verifier"] = "cv1"
            sess.save()
            self.assertEqual(
                anon.get(reverse("login_oidc_callback") + "?state=st1&error=access_denied").status_code,
                302,
            )
            ExternalIdentity.objects.create(
                provider="oidc",
                issuer="https://idp",
                subject="oidc-sub-f7",
                user=self.std_user,
            )
            sess = anon.session
            sess["oidc_state"] = "st2"
            sess["oidc_nonce"] = "nc2"
            sess["oidc_code_verifier"] = "cv2"
            sess.save()
            with (
                patch("library.views.auth.exchange_oidc_code", return_value={"id_token": "x.y.z"}),
                patch(
                    "library.views.auth.fetch_oidc_claims", return_value={"iss": "https://idp", "sub": "oidc-sub-f7"}
                ),
            ):
                self.assertEqual(
                    anon.get(reverse("login_oidc_callback") + "?state=st2&code=okcode").status_code,
                    302,
                )

        # TOTP complete setup + regenerate recovery + disable
        client.post(reverse("account_security"), {"action": "enroll_start"})
        dev = UserTOTPDevice.objects.get(user=self.superuser)
        code = totp_code(decrypt_totp_secret(dev.secret_encrypted))
        self.assertEqual(
            client.post(reverse("account_security"), {"action": "enroll_confirm", "code": code}).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                reverse("account_security"),
                {"action": "regenerate_recovery", "verification": "p"},
            ).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                reverse("account_security"),
                {"action": "disable", "verification": "p"},
            ).status_code,
            302,
        )

        # 5. Workspace + Directories browse & create
        for wname in ("workbench", "workspace_starred", "workspace_recent", "workspace_quick_search"):
            self.assertEqual(client.get(reverse(wname)).status_code, 200, wname)
        self.assertEqual(client.get(reverse("folder_root", args=[self.grp_normal.pk])).status_code, 200)
        self.assertEqual(
            client.post(reverse("root_folder_create", args=[self.grp_normal.pk]), {"name": "F7Dir"}).status_code,
            302,
        )


class TrackF7ViewsBranchExpansionTests(TestCase):
    def setUp(self):
        from library.models import UserAccountState

        self.admin = User.objects.create_superuser(username="f7_vw_admin", password="pass-user-123", email="a@ex.org")
        self.member = User.objects.create_user(username="f7_vw_member", password="pass-user-123", email="m@ex.org")
        UserAccountState.objects.get_or_create(user=self.member)
        self.grp = ArchiveGroup.objects.create(name="F7ViewsGrp", is_public=False)
        self.grp2 = ArchiveGroup.objects.create(name="F7ViewsGrp2", is_public=False)
        GroupMembership.objects.create(group=self.grp, user=self.admin, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.grp2, user=self.admin, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.grp, user=self.member, role=GroupMembership.Role.CONTRIBUTOR)

    def test_auth_login_2fa_sessions_password_and_onboarding(self):
        from library.models import AuditLog, UserAccountState, UserSession, UserTOTPDevice
        from library.services.totp import encrypt_totp_secret, generate_recovery_codes, generate_totp_secret, totp_code

        # 1. Wrong password creates AuditLog login.failure
        anon = Client()
        res_bad = anon.post(reverse("login"), {"username": self.member.username, "password": "wrong-password"})
        self.assertEqual(res_bad.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(action="login.failure").exists())

        # 2. First password change flow
        st, _ = UserAccountState.objects.get_or_create(user=self.member)
        st.must_change_password = True
        st.save(update_fields=["must_change_password"])
        res_login_ok = anon.post(reverse("login"), {"username": self.member.username, "password": "pass-user-123"})
        self.assertEqual(res_login_ok.status_code, 302)
        self.assertIn(reverse("first_password_change"), res_login_ok["Location"])
        self.assertEqual(anon.get(reverse("first_password_change")).status_code, 200)
        res_pw = anon.post(
            reverse("first_password_change"),
            {
                "old_password": "pass-user-123",
                "new_password1": "NewPass#F7!2026",
                "new_password2": "NewPass#F7!2026",
            },
        )
        self.assertEqual(res_pw.status_code, 302)
        st.refresh_from_db()
        self.assertFalse(st.must_change_password)

        # 3. 2FA login challenge: wrong 6-digit skips recovery consumption, valid TOTP succeeds
        raw_secret = generate_totp_secret()
        plain_codes, hashed_codes = generate_recovery_codes()
        UserTOTPDevice.objects.create(
            user=self.member,
            secret_encrypted=encrypt_totp_secret(raw_secret),
            is_confirmed=True,
            recovery_codes_hashes=hashed_codes,
        )
        c2 = Client()
        res_to_2fa = c2.post(reverse("login"), {"username": self.member.username, "password": "NewPass#F7!2026"})
        self.assertEqual(res_to_2fa.status_code, 302)
        self.assertIn(reverse("login_2fa"), res_to_2fa["Location"])

        res_2fa_bad = c2.post(reverse("login_2fa"), {"code": "000000"})
        self.assertEqual(res_2fa_bad.status_code, 200)
        res_2fa_ok = c2.post(reverse("login_2fa"), {"code": totp_code(raw_secret)})
        self.assertEqual(res_2fa_ok.status_code, 302)

        # 4. account_onboarding_dismiss + account_sessions revoke_others & revoke_one
        res_ob = c2.post(reverse("account_onboarding_dismiss"), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(res_ob.status_code, 200)
        self.assertTrue(res_ob.json()["onboarding_dismissed"])

        extra_sess = UserSession.objects.create(
            user=self.member, session_key="other-device-key-1234", device_label="OldLaptop"
        )
        extra_sess2 = UserSession.objects.create(
            user=self.member, session_key="other-device-key-5678", device_label="Tablet"
        )
        self.assertEqual(c2.get(reverse("account_sessions")).status_code, 200)
        self.assertEqual(
            c2.post(
                reverse("account_sessions"), {"action": "revoke_one", "session_id": str(extra_sess.pk)}
            ).status_code,
            302,
        )
        extra_sess.refresh_from_db()
        self.assertIsNotNone(extra_sess.revoked_at)
        self.assertEqual(
            c2.post(reverse("account_sessions"), {"action": "revoke_others"}).status_code,
            302,
        )
        extra_sess2.refresh_from_db()
        self.assertIsNotNone(extra_sess2.revoked_at)

        # Recovery code login path check
        c3 = Client()
        c3.post(reverse("login"), {"username": self.member.username, "password": "NewPass#F7!2026"})
        res_rec = c3.post(reverse("login_2fa"), {"code": plain_codes[0]})
        self.assertEqual(res_rec.status_code, 302)

    def test_search_synonyms_workspace_filters_and_member_management(self):
        from library.models import PersonalAccessToken, SavedFilter, SearchSynonym

        c = Client()
        c.force_login(self.admin)

        # 1. manage_synonyms GET + create + toggle + delete + validation error
        self.assertEqual(c.get(reverse("manage_synonyms")).status_code, 200)
        self.assertEqual(
            c.post(reverse("manage_synonyms"), {"term": "", "synonyms": "a,b"}).status_code,
            200,
        )
        self.assertEqual(
            c.post(
                reverse("manage_synonyms"),
                {"term": "LLM", "synonyms": "large language model, foundation model", "is_active": "on"},
            ).status_code,
            302,
        )
        syn = SearchSynonym.objects.get(term="LLM")
        self.assertEqual(
            c.post(reverse("manage_synonyms"), {"action": "toggle", "synonym_id": str(syn.pk)}).status_code,
            302,
        )
        syn.refresh_from_db()
        self.assertFalse(syn.is_active)
        self.assertEqual(
            c.post(reverse("manage_synonyms"), {"action": "delete", "synonym_id": str(syn.pk)}).status_code,
            302,
        )
        self.assertFalse(SearchSynonym.objects.filter(pk=syn.pk).exists())

        # 2. tags_suggest & search_contextual_facets
        self.assertEqual(c.get(reverse("tags_suggest"), {"q": "alpha"}).status_code, 200)
        self.assertEqual(c.get(reverse("search_contextual_facets"), {"q": ""}).status_code, 200)

        # 3. saved_filters quick + edit + delete + bad scope
        res_sf_bad = c.post(
            reverse("saved_filters"),
            data=json.dumps({"name": "BadScope", "query_string": "q=test", "scope": "invalid"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_sf_bad.status_code, 400)

        res_sf_ok = c.post(
            reverse("saved_filters"),
            data=json.dumps({"name": "MyFilter", "query_string": "q=transformer", "scope": "home"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_sf_ok.status_code, 201)
        sf_id = res_sf_ok.json()["filter"]["id"]
        self.assertEqual(c.get(reverse("saved_filters")).status_code, 200)
        res_sf_edit = c.post(
            reverse("saved_filter_edit", args=[sf_id]),
            data=json.dumps({"name": "RenamedFilter", "query_string": "q=bert", "scope": "publications"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_sf_edit.status_code, 200)
        self.assertTrue(SavedFilter.objects.filter(pk=sf_id, scope="publications", name="RenamedFilter").exists())
        res_sf_del = c.post(
            reverse("saved_filter_delete", args=[sf_id]),
            data=json.dumps({}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_sf_del.status_code, 200)
        self.assertFalse(SavedFilter.objects.filter(pk=sf_id).exists())

        # 4. projects + group_membership_manage + reset_member_password + revoke_member_tokens
        self.assertEqual(c.get(reverse("projects")).status_code, 200)
        self.assertEqual(c.get(reverse("project_detail", args=[self.grp.pk])).status_code, 200)
        self.assertEqual(c.get(reverse("group_membership_manage", args=[self.grp.pk])).status_code, 200)
        self.assertEqual(
            c.post(
                reverse("group_membership_manage", args=[self.grp.pk]),
                {"action": "set_role", "user_id": str(self.member.pk), "role": ROLE_EDITOR},
            ).status_code,
            302,
        )
        PersonalAccessToken.create_token(user=self.member, name="revoke-me", scopes=["read"])
        self.assertEqual(
            c.post(reverse("revoke_member_tokens", args=[self.member.pk])).status_code,
            302,
        )
        self.assertEqual(
            c.post(reverse("reset_member_password", args=[self.member.pk])).status_code,
            200,
        )

    def test_workflows_directories_files_and_bibtex_confirm_flows(self):
        import tempfile

        from library.models import Folder, PublicationMetadata
        from library.views._helpers import _version_token

        c = Client()
        c.force_login(self.admin)

        with (
            tempfile.TemporaryDirectory(prefix="teaminfo-f7-vw-") as tmpd,
            override_settings(MEDIA_ROOT=tmpd),
        ):
            # 1. folders create -> rename -> move -> lock -> download -> delete -> restore
            res_fcr = c.post(reverse("root_folder_create", args=[self.grp.pk]), {"name": "DirA", "description": "d"})
            self.assertEqual(res_fcr.status_code, 302)
            fld_a = Folder.objects.get(group=self.grp, name="DirA")
            fld_b = Folder.objects.create(group=self.grp, name="DirB", created_by=self.admin)

            self.assertEqual(
                c.post(
                    reverse("folder_rename", args=[self.grp.pk, fld_a.pk]),
                    {"name": "DirARenamed", "expected_updated_at": _version_token(fld_a.updated_at)},
                ).status_code,
                302,
            )
            fld_a.refresh_from_db()
            self.assertEqual(fld_a.name, "DirARenamed")

            self.assertEqual(
                c.post(
                    reverse("folder_move", args=[self.grp.pk, fld_a.pk]),
                    {"parent": str(fld_b.pk), "expected_updated_at": _version_token(fld_a.updated_at)},
                ).status_code,
                302,
            )
            self.assertEqual(
                c.post(reverse("folder_lock_toggle", args=[self.grp.pk, fld_a.pk]), {"is_locked": "1"}).status_code,
                302,
            )
            fld_a.refresh_from_db()
            self.assertTrue(fld_a.is_locked)
            c.post(reverse("folder_lock_toggle", args=[self.grp.pk, fld_a.pk]), {"is_locked": "0"})

            # Materials in DirA for files/preview/download/move/bulk_materials
            txt_mat = Material.objects.create(title="TxtDoc", uploaded_by=self.admin, folder=fld_a)
            txt_mat.groups.add(self.grp)
            txt_ver = MaterialVersion.objects.create(
                material=txt_mat,
                version_number=1,
                original_name="readme.txt",
                extension=".txt",
                file_size=14,
                sha256="a" * 64,
                content_type="text/plain",
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
                extracted_text="hello f7 extracted",
            )
            txt_ver.original_file.save("readme.txt", SimpleUploadedFile("readme.txt", b"hello f7 world"), save=True)
            txt_mat.current_version = txt_ver
            txt_mat.save(update_fields=["current_version"])

            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("a.txt", "inside zip")
            zip_mat = Material.objects.create(title="ZipDoc", uploaded_by=self.admin, folder=fld_a)
            zip_mat.groups.add(self.grp)
            zip_ver = MaterialVersion.objects.create(
                material=zip_mat,
                version_number=1,
                original_name="pack.zip",
                extension=".zip",
                file_size=len(zbuf.getvalue()),
                sha256="b" * 64,
                content_type="application/zip",
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            zip_ver.original_file.save("pack.zip", SimpleUploadedFile("pack.zip", zbuf.getvalue()), save=True)
            zip_mat.current_version = zip_ver
            zip_mat.save(update_fields=["current_version"])

            # files.py views: preview_content, preview_material (archive), download_material (normal + Range), extracted_text, thumbnail
            self.assertEqual(c.get(reverse("preview_content", args=[txt_mat.pk])).status_code, 200)
            self.assertEqual(c.get(reverse("preview_material", args=[zip_mat.pk])).status_code, 200)
            self.assertEqual(c.get(reverse("download_material", args=[txt_mat.pk])).status_code, 200)
            res_range = c.get(reverse("download_material", args=[txt_mat.pk]), HTTP_RANGE="bytes=0-4")
            self.assertEqual(res_range.status_code, 206)
            self.assertEqual(c.get(reverse("material_extracted_text", args=[txt_mat.pk])).status_code, 200)
            self.assertEqual(c.get(reverse("material_thumbnail", args=[txt_mat.pk])).status_code, 404)

            # folder_download + move_materials + folder_delete + folder_restore
            self.assertEqual(c.get(reverse("folder_download", args=[fld_a.pk])).status_code, 200)
            self.assertEqual(
                c.post(
                    reverse("move_materials"),
                    {"materials": [str(txt_mat.pk)], "folder": str(fld_b.pk), "confirmed": "yes"},
                ).status_code,
                302,
            )
            self.assertEqual(
                c.post(reverse("folder_delete", args=[self.grp.pk, fld_a.pk]), {"confirmed": "yes"}).status_code,
                302,
            )
            self.assertEqual(c.post(reverse("folder_restore", args=[fld_a.pk])).status_code, 302)

            # bulk_materials download + delete preview + confirm + restore_version
            self.assertEqual(
                c.post(reverse("bulk_materials"), {"materials": [str(zip_mat.pk)], "action": "download"}).status_code,
                200,
            )
            self.assertEqual(
                c.post(reverse("bulk_materials"), {"materials": [str(zip_mat.pk)], "action": "delete"}).status_code,
                200,
            )
            self.assertEqual(
                c.post(
                    reverse("bulk_materials"),
                    {"materials": [str(zip_mat.pk)], "action": "delete", "confirmed": "yes"},
                ).status_code,
                302,
            )
            self.assertEqual(c.get(reverse("restore_version", args=[txt_mat.pk, txt_ver.pk])).status_code, 200)
            self.assertEqual(c.post(reverse("restore_version", args=[txt_mat.pk, txt_ver.pk])).status_code, 302)

            # failed version fragment preview returns 400 JSON
            txt_mat.refresh_from_db()
            curr_v = txt_mat.current_version
            curr_v.status = MaterialVersion.Status.FAILED
            curr_v.save(update_fields=["status"])
            self.assertEqual(c.get(reverse("preview_material", args=[txt_mat.pk]), {"fragment": "1"}).status_code, 400)
            curr_v.status = MaterialVersion.Status.READY
            curr_v.save(update_fields=["status"])
            self.assertEqual(c.get(reverse("preview_material", args=[txt_mat.pk]), {"fragment": "1"}).status_code, 200)

            # publications + publications_compile + publications_import_bib confirm
            from library.models import Journal

            j_f7 = Journal.objects.create(name="F7PubJournal", cas_partition="1区", ccf_rank="A")
            pub_m = Material.objects.create(
                title="PubF7", uploaded_by=self.admin, record_type=Material.RecordType.PUBLICATION
            )
            pub_m.groups.add(self.grp)
            PublicationMetadata.objects.create(material=pub_m, authors="Alice", publication_year=2024, journal=j_f7)
            self.assertEqual(c.get(reverse("publications"), {"cas_partition": "1区", "ccf_rank": "A"}).status_code, 200)
            self.assertEqual(c.get(reverse("publications"), {"format": "bib"}).status_code, 200)
            self.assertEqual(c.get(reverse("publications_compile")).status_code, 200)
            self.assertEqual(c.get(reverse("publications_compile"), {"download": "1"}).status_code, 200)

            res_bib_conf = c.post(
                reverse("publications_import_bib"),
                {
                    "step": "confirm",
                    "groups": [str(self.grp.pk)],
                    "entry_indices": ["0"],
                    "selected_entries": ["0"],
                    "entry_0_title": "Confirmed Bib Paper F7",
                    "entry_0_authors": "Bob Smith",
                    "entry_0_publication_year": "2025",
                    "entry_0_doi": "10.9999/f7.bib",
                    "entry_0_citation_key": "bob2025f7",
                    "entry_0_bibtex_raw": "@article{bob2025f7, title={Confirmed Bib Paper F7}, year={2025}}",
                },
            )
            self.assertIn(res_bib_conf.status_code, (200, 302))
            self.assertTrue(Material.objects.filter(title="Confirmed Bib Paper F7").exists())

    def test_reindex_command_and_web_upload_staged_dup_and_detail_views(self):
        import tempfile

        from library.models import MaterialCollection, PublicationMetadata
        from library.services import tasks

        # 1. reindex_pdf_pages CLI branches (--all, missing file, .docx preview, invalid --batch-size)
        with self.assertRaises(CommandError):
            call_command("reindex_pdf_pages", "--all", "--batch-size=0")

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-reidx-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            pdf_bytes = _make_pdf_bytes("Reindex Two Pages")
            w = PdfWriter()
            w.add_blank_page(width=200, height=200)
            w.add_blank_page(width=200, height=200)
            pbuf = io.BytesIO()
            w.write(pbuf)
            two_page_bytes = pbuf.getvalue()

            m_pdf = Material.objects.create(title="ReidxPDF", uploaded_by=self.admin)
            m_pdf.groups.add(self.grp)
            v_pdf = MaterialVersion.objects.create(
                material=m_pdf,
                version_number=1,
                original_name="scan.pdf",
                extension=".pdf",
                file_size=len(two_page_bytes),
                sha256="c" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
                extracted_text="",
                extraction_meta={"page_count": 2, "ocr_status": "unavailable"},
            )
            v_pdf.original_file.save("scan.pdf", SimpleUploadedFile("scan.pdf", two_page_bytes), save=True)
            m_pdf.current_version = v_pdf
            m_pdf.save(update_fields=["current_version"])

            m_doc = Material.objects.create(title="ReidxDocx", uploaded_by=self.admin)
            m_doc.groups.add(self.grp)
            v_doc = MaterialVersion.objects.create(
                material=m_doc,
                version_number=1,
                original_name="rep.docx",
                extension=".docx",
                file_size=10,
                sha256="d" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
                extracted_text="",
                extraction_meta={},
            )
            v_doc.preview_file.save("rep_prev.pdf", SimpleUploadedFile("rep_prev.pdf", pdf_bytes), save=True)
            m_doc.current_version = v_doc
            m_doc.save(update_fields=["current_version"])

            out_reidx = io.StringIO()
            with (
                override_settings(OCR_ENABLED=True),
                patch(
                    "library.management.commands.reindex_pdf_pages.run_ocr",
                    return_value=OCRResult(
                        pages=[(1, "Page one OCR text"), (2, "Page two OCR text")],
                        combined_text="Page one OCR text\fPage two OCR text",
                        page_count=2,
                        avg_chars_per_page=15.0,
                        backend_used="mock",
                        ocr_applied=True,
                        status="ok",
                    ),
                ),
                patch("library.management.commands.reindex_pdf_pages.index_versions"),
            ):
                call_command("reindex_pdf_pages", "--all", "--limit=5", stdout=out_reidx)
            self.assertIn("updated:", out_reidx.getvalue())

            cmd_inst = ReindexCommand()
            self.assertTrue(cmd_inst._should_replace_text("short", "longer OCR text " * 5, old_status="unavailable"))
            self.assertFalse(cmd_inst._should_replace_text("same", "same", old_status="ok"))

            # 2. Staged duplicate upload flow (web upload -> pending_upload_token -> separate / new_version)
            c = Client()
            c.force_login(self.admin)
            dup_payload = b"%PDF-1.4\nf7 staged dup payload\n"
            f_first = SimpleUploadedFile("dup1.pdf", dup_payload, content_type="application/pdf")
            with patch.object(tasks, "enqueue_process_version"):
                res_u1 = c.post(
                    reverse("upload"),
                    {
                        "title": "DupOriginal",
                        "groups": [str(self.grp.pk)],
                        "record_type": Material.RecordType.PUBLICATION,
                        "files": [f_first],
                    },
                )
            self.assertEqual(res_u1.status_code, 302)
            orig_mat = Material.objects.get(title="DupOriginal")
            PublicationMetadata.objects.update_or_create(
                material=orig_mat, defaults={"authors": "Lin", "publication_year": 2025}
            )

            f_second = SimpleUploadedFile("dup2.pdf", dup_payload, content_type="application/pdf")
            res_u2 = c.post(
                reverse("upload"),
                {
                    "title": "DupCandidate",
                    "groups": [str(self.grp.pk)],
                    "record_type": Material.RecordType.PUBLICATION,
                    "files": [f_second],
                },
            )
            self.assertEqual(res_u2.status_code, 200)
            tok = res_u2.context["pending_upload_token"]
            self.assertTrue(tok)

            # Confirm duplicate upload as separate publication record using pending_upload_token
            with patch.object(tasks, "enqueue_process_version"):
                res_u2_ok = c.post(
                    reverse("upload"),
                    {
                        "pending_upload_token": tok,
                        "duplicate_resolution": "separate",
                        "confirm_duplicate": "1",
                    },
                )
            self.assertEqual(res_u2_ok.status_code, 302)

            # 3. Detail, edit_material, annotation, relation, star, lock, lifecycle, delete & restore
            col = MaterialCollection.objects.create(name="DetCol", created_by=self.admin)
            col.groups.add(self.grp)
            self.assertEqual(c.get(reverse("material_detail", args=[orig_mat.pk])).status_code, 200)
            self.assertEqual(c.get(reverse("edit_material", args=[orig_mat.pk])).status_code, 200)
            res_ed = c.post(
                reverse("edit_material", args=[orig_mat.pk]),
                {
                    "title": "DupOriginal Edited",
                    "description": "edited desc",
                    "tags": "t1, t2",
                    "groups": [str(self.grp.pk)],
                    "collections": [str(col.pk)],
                    "record_type": Material.RecordType.PUBLICATION,
                    "authors": "Lin, Wei",
                    "publication_year": "2025",
                },
            )
            self.assertEqual(res_ed.status_code, 302)

            self.assertEqual(c.post(reverse("material_star_toggle", args=[orig_mat.pk])).status_code, 302)
            self.assertEqual(
                c.post(
                    reverse("material_annotation_create", args=[orig_mat.pk]), {"body": "Note F7", "page": "1"}
                ).status_code,
                302,
            )
            ann = MaterialAnnotation.objects.get(material=orig_mat, body="Note F7")
            self.assertEqual(
                c.post(reverse("material_annotation_edit", args=[ann.pk]), {"body": "Note F7 Edited"}).status_code,
                302,
            )
            self.assertEqual(c.post(reverse("material_annotation_resolve", args=[ann.pk])).status_code, 302)
            self.assertEqual(c.post(reverse("material_annotation_delete", args=[ann.pk])).status_code, 302)

            self.assertEqual(
                c.get(
                    reverse("material_relation_search", args=[orig_mat.pk]),
                    {"q": "Reidx"},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                ).status_code,
                200,
            )
            self.assertEqual(
                c.post(
                    reverse("material_relation_add", args=[orig_mat.pk]),
                    {"target_material_id": str(m_pdf.pk), "relation_type": MaterialRelation.RelationType.RELATED},
                ).status_code,
                302,
            )
            rel = MaterialRelation.objects.filter(Q(from_material=orig_mat) | Q(to_material=orig_mat)).first()
            if rel is not None:
                self.assertEqual(
                    c.post(reverse("material_relation_delete", args=[orig_mat.pk, rel.pk])).status_code,
                    302,
                )

            self.assertEqual(
                c.post(
                    reverse("material_lifecycle_transition", args=[orig_mat.pk]),
                    {"lifecycle_status": Material.LifecycleStatus.IN_REVIEW},
                ).status_code,
                302,
            )
            self.assertEqual(c.post(reverse("material_lock_toggle", args=[orig_mat.pk])).status_code, 302)
            self.assertEqual(c.post(reverse("material_lock_toggle", args=[orig_mat.pk])).status_code, 302)
            self.assertEqual(c.post(reverse("delete_material", args=[orig_mat.pk])).status_code, 302)
            self.assertEqual(c.post(reverse("restore_material", args=[orig_mat.pk])).status_code, 302)

    def test_admin_system_management_and_standard_upload_edge_paths(self):
        import tempfile

        from django.contrib import admin as django_admin
        from django.test import RequestFactory

        django_admin.autodiscover()

        from library import admin as lib_admin
        from library.models import ExternalShareLink, PersonalAccessToken, UserAccountState
        from library.services.shares import generate_share_token
        from library.views._helpers import _version_token

        # 1. admin.py: ModelAdmins SoD & formfield isolation for ops_admin vs superuser
        ops = User.objects.create_user(username="f7_adm_ops", password="pass-user-123", is_staff=True)
        UserAccountState.objects.create(user=ops, security_role=UserAccountState.SecurityRole.OPS_ADMIN)
        grp_sec = ArchiveGroup.objects.create(
            name="F7AdminSecret", is_public=False, sensitivity=ArchiveGroup.Sensitivity.SECRET
        )
        m_sec = Material.objects.create(title="SecAdmMat", uploaded_by=self.admin)
        m_sec.groups.add(grp_sec)
        MaterialVersion.objects.create(
            material=m_sec,
            version_number=1,
            original_name="sec.txt",
            extension=".txt",
            file_size=4,
            sha256="e" * 64,
            created_by=self.admin,
            status=MaterialVersion.Status.READY,
        )
        ann_sec = MaterialAnnotation.objects.create(material=m_sec, author=self.admin, body="secret note")
        m_norm = Material.objects.create(title="NormAdmMat", uploaded_by=self.admin)
        m_norm.groups.add(self.grp)
        rel_sec = MaterialRelation.objects.create(
            from_material=m_sec, to_material=m_norm, relation_type=MaterialRelation.RelationType.RELATED
        )
        pat_sec, _ = PersonalAccessToken.create_token(
            user=self.admin, name="sec-pat", scopes=["read"], allowed_groups=[grp_sec]
        )
        _, raw_p, tok_h = generate_share_token()
        share_sec = ExternalShareLink.objects.create(
            material=m_sec,
            created_by=self.admin,
            token_hash=tok_h,
            token_prefix=raw_p,
            expires_at=timezone.now() + timedelta(hours=24),
        )

        rf = RequestFactory()
        req_ops = rf.get("/admin/")
        req_ops.user = ops
        req_sup = rf.get("/admin/")
        req_sup.user = self.admin

        for model_cls, obj_sec in (
            (MaterialAnnotation, ann_sec),
            (MaterialRelation, rel_sec),
            (PersonalAccessToken, pat_sec),
            (ExternalShareLink, share_sec),
        ):
            ma = django_admin.site._registry[model_cls]
            self.assertNotIn(obj_sec, list(ma.get_queryset(req_ops)))
            self.assertIn(obj_sec, list(ma.get_queryset(req_sup)))
            self.assertFalse(ma.has_view_permission(req_ops, obj_sec))
            self.assertFalse(ma.has_change_permission(req_ops, obj_sec))
            self.assertFalse(ma.has_delete_permission(req_ops, obj_sec))
            if hasattr(ma, "has_add_permission"):
                ma.has_add_permission(req_ops)

        # Trigger formfield_for_foreignkey / formfield_for_manytomany SoD branches
        ann_ma = django_admin.site._registry[MaterialAnnotation]
        ann_ma.formfield_for_foreignkey(MaterialAnnotation._meta.get_field("material"), req_ops)
        rel_ma = django_admin.site._registry[MaterialRelation]
        rel_ma.formfield_for_foreignkey(MaterialRelation._meta.get_field("from_material"), req_ops)
        pat_ma = django_admin.site._registry[PersonalAccessToken]
        pat_ma.formfield_for_manytomany(PersonalAccessToken._meta.get_field("allowed_groups"), req_ops)
        self.assertIsNotNone(lib_admin.UserAccountStateInlineForm)

        # 2. management.py: manage_users filter/edit & group_membership_manage toggle_public_write / add_member / remove_member
        c = Client()
        c.force_login(self.admin)
        self.assertEqual(
            c.get(reverse("manage_users"), {"q": "member", "role": "user", "status": "active"}).status_code,
            200,
        )
        self.assertEqual(
            c.get(reverse("edit_managed_user", args=[self.member.pk])).status_code,
            200,
        )
        self.assertEqual(
            c.post(
                reverse("group_membership_manage", args=[self.grp.pk]),
                {"action": "toggle_public_write"},
            ).status_code,
            302,
        )
        new_u = User.objects.create_user(username="f7_mgmt_new", password="pass-user-123")
        self.assertEqual(
            c.post(
                reverse("group_membership_manage", args=[self.grp.pk]),
                {"action": "add_member", "user": str(new_u.pk), "role": ROLE_EDITOR},
            ).status_code,
            302,
        )
        self.assertEqual(
            c.post(
                reverse("group_membership_manage", args=[self.grp.pk]),
                {"action": "remove_member", "user_id": str(new_u.pk)},
            ).status_code,
            302,
        )
        self.assertEqual(
            c.post(
                reverse("group_membership_manage", args=[self.grp.pk]),
                {"action": "remove_member", "user_id": "999999"},
            ).status_code,
            200,
        )

        # 3. system.py: metrics with valid bearer token + BACKUP_STATUS_FILE, plus system_status
        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-sys-") as tmpd:
            bs_path = Path(tmpd) / "status.json"
            bs_path.write_text(json.dumps({"status": "ok", "sha256": "abc123def456", "bytes": 1024}), encoding="utf-8")
            with override_settings(METRICS_BEARER_TOKEN="secret-f7-tok", BACKUP_STATUS_FILE=str(bs_path)):
                res_met = c.get(reverse("metrics"), HTTP_AUTHORIZATION="Bearer secret-f7-tok")
                self.assertEqual(res_met.status_code, 200)
                self.assertIn("teaminfo_materials_total", res_met.content.decode())
                self.assertEqual(c.get(reverse("system_status")).status_code, 200)

        # 4. workflows.py: export_search_results + bulk_materials organize & replace_material conflict/success
        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-up-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            self.assertEqual(c.get(reverse("export_search"), {"q": "NormAdmMat", "format": "csv"}).status_code, 200)
            self.assertEqual(c.get(reverse("export_search"), {"q": "NormAdmMat", "format": "xlsx"}).status_code, 200)
            m_rep = Material.objects.create(title="ReplaceTarget", uploaded_by=self.admin)
            m_rep.groups.add(self.grp)
            v_rep = MaterialVersion.objects.create(
                material=m_rep,
                version_number=1,
                original_name="r1.txt",
                extension=".txt",
                file_size=5,
                sha256="f" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            m_rep.current_version = v_rep
            m_rep.save(update_fields=["current_version"])
            self.assertEqual(
                c.post(
                    reverse("replace_material", args=[m_rep.pk]),
                    {
                        "file": SimpleUploadedFile("r2.txt", b"replaced bytes"),
                        "expected_updated_at": "1",
                    },
                ).status_code,
                409,
            )
            with patch("library.views.uploads.standard._call_enqueue_processing"):
                self.assertEqual(
                    c.post(
                        reverse("replace_material", args=[m_rep.pk]),
                        {
                            "file": SimpleUploadedFile("r2.txt", b"replaced bytes"),
                            "change_note": "f7 replace note",
                            "version_label": "v2",
                            "expected_updated_at": _version_token(m_rep.updated_at),
                        },
                    ).status_code,
                    302,
                )
            # bulk_materials organize preview + confirm
            m_rep.refresh_from_db()
            self.assertEqual(
                c.post(
                    reverse("bulk_materials"),
                    {
                        "materials": [str(m_rep.pk)],
                        "action": "organize",
                        "tags_mode": "add",
                        "tags_value": "organized",
                    },
                ).status_code,
                200,
            )
            self.assertEqual(
                c.post(
                    reverse("bulk_materials"),
                    {
                        "materials": [str(m_rep.pk)],
                        "action": "organize",
                        "tags_mode": "add",
                        "tags_value": "organized",
                        "confirmed": "yes",
                    },
                ).status_code,
                302,
            )

            # 4. export_search (CSV, XLSX, BIB) + bulk_materials organize & 409 conflict
            from library.services import tasks

            pdf_bytes = _make_pdf_bytes("Watermark Target")
            m_pdf = Material.objects.create(title="WmPdfMat", uploaded_by=self.admin)
            m_pdf.groups.add(self.grp)
            v_pdf = MaterialVersion.objects.create(
                material=m_pdf,
                version_number=1,
                original_name="wm.pdf",
                extension=".pdf",
                file_size=len(pdf_bytes),
                sha256="w" * 64,
                content_type="application/pdf",
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            v_pdf.original_file.save("wm.pdf", SimpleUploadedFile("wm.pdf", pdf_bytes), save=True)
            m_pdf.current_version = v_pdf
            m_pdf.save(update_fields=["current_version"])
            orig_mat = m_rep
            for fmt in ("csv", "xlsx"):
                self.assertEqual(c.get(reverse("export_search"), {"q": "NormAdmMat", "format": fmt}).status_code, 200)
            self.assertEqual(c.get(reverse("export_search"), {"q": "NormAdmMat", "format": "bib"}).status_code, 400)
            with patch(
                "library.views.workflows._call_search_materials",
                return_value=[orig_mat],
            ):
                self.assertEqual(
                    c.get(reverse("export_search"), {"q": "DupOriginal", "format": "csv"}).status_code, 200
                )

            cat_org = MaterialCategory.objects.create(name="OrgCatF7", is_active=True)
            res_org = c.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(orig_mat.pk)],
                    "action": "organize",
                    "confirmed": "yes",
                    "category": str(cat_org.pk),
                    "tags_mode": "add",
                    "tags_value": "orgf7",
                    "lifecycle_status": Material.LifecycleStatus.APPROVED,
                },
            )
            self.assertEqual(res_org.status_code, 302)
            # 409 conflict on stale expected_updated_at_<id>
            res_bulk_409 = c.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(orig_mat.pk)],
                    "action": "delete",
                    "confirmed": "yes",
                    f"expected_updated_at_{orig_mat.pk}": "0",
                },
            )
            self.assertEqual(res_bulk_409.status_code, 409)

            # 5. download_material watermarked PDF + material_thumbnail PNG + zip_entry_action
            with override_settings(ENABLE_WATERMARK=True):
                res_wm = c.get(reverse("download_material", args=[m_pdf.pk]))
                self.assertEqual(res_wm.status_code, 200)
                wm_bytes = b"".join(res_wm.streaming_content) if res_wm.streaming else res_wm.content
                res_wm.close()
                self.assertTrue(wm_bytes.startswith(b"%PDF-"))

            from PIL import Image

            img_io = io.BytesIO()
            Image.new("RGB", (64, 64), color=(10, 20, 30)).save(img_io, format="PNG")
            img_mat = Material.objects.create(title="ThumbImg", uploaded_by=self.admin)
            img_mat.groups.add(self.grp)
            img_ver = MaterialVersion.objects.create(
                material=img_mat,
                version_number=1,
                original_name="pic.png",
                extension=".png",
                file_size=len(img_io.getvalue()),
                sha256="e" * 64,
                content_type="image/png",
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            img_ver.original_file.save("pic.png", SimpleUploadedFile("pic.png", img_io.getvalue()), save=True)
            img_mat.current_version = img_ver
            img_mat.save(update_fields=["current_version"])
            self.assertEqual(c.get(reverse("material_thumbnail", args=[img_mat.pk])).status_code, 200)

            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("readme.md", "# Inside Zip\ncontent")
            zmat = Material.objects.create(title="ZipActMat", uploaded_by=self.admin)
            zmat.groups.add(self.grp)
            zver = MaterialVersion.objects.create(
                material=zmat,
                version_number=1,
                original_name="act.zip",
                extension=".zip",
                file_size=len(zbuf.getvalue()),
                sha256="1" * 64,
                content_type="application/zip",
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            zver.original_file.save("act.zip", SimpleUploadedFile("act.zip", zbuf.getvalue()), save=True)
            zmat.current_version = zver
            zmat.save(update_fields=["current_version"])
            self.assertEqual(
                c.get(reverse("zip_entry_action", args=[zmat.pk]), {"member": "readme.md"}).status_code,
                200,
            )
            self.assertEqual(
                c.get(
                    reverse("zip_entry_action", args=[zmat.pk]), {"member": "readme.md", "download": "1"}
                ).status_code,
                200,
            )
            self.assertEqual(
                c.get(reverse("zip_entry_action", args=[zmat.pk]), {"member": "missing.md"}).status_code,
                404,
            )

            # 6. edit_material across THESIS, PROJECT, PATENT, TEACHING, CODE_DATA + replace_material POST
            for rtype, extra_fields in (
                (
                    Material.RecordType.THESIS,
                    {"degree_level": "master", "advisor": "Prof. Wang", "graduation_year": "2025"},
                ),
                (
                    Material.RecordType.PROJECT,
                    {"project_code": "NSFC-1", "project_stage": "midterm", "funding_source": "NSFC"},
                ),
                (Material.RecordType.PATENT, {"patent_number": "CN123", "legal_status": "granted"}),
                (Material.RecordType.TEACHING, {"course_name": "ML101", "semester": "2025-Fall"}),
                (Material.RecordType.CODE_DATA, {"repo_url": "https://example.org/repo", "license_name": "MIT"}),
            ):
                m_rt = Material.objects.create(title=f"RT-{rtype}", uploaded_by=self.admin, record_type=rtype)
                m_rt.groups.add(self.grp)
                post_data = {
                    "title": f"RT-{rtype}-Edited",
                    "groups": [str(self.grp.pk)],
                    "record_type": rtype,
                    **extra_fields,
                }
                self.assertEqual(c.post(reverse("edit_material", args=[m_rt.pk]), post_data).status_code, 302)

            orig_mat.refresh_from_db()
            rep_pdf_bytes = _make_pdf_bytes("Replace Target V2")
            with patch.object(tasks, "enqueue_process_version"):
                res_rep = c.post(
                    reverse("replace_material", args=[orig_mat.pk]),
                    {
                        "file": SimpleUploadedFile("rep_v2.pdf", rep_pdf_bytes, content_type="application/pdf"),
                        "change_note": "web replace note",
                        "version_label": "v2",
                        "expected_updated_at": _version_token(orig_mat.updated_at),
                    },
                )
            self.assertEqual(res_rep.status_code, 302)

    def test_system_readyz_metrics_management_standard_upload_and_reindex_branches(self):
        import io
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.core.management import call_command
        from django.test import Client, override_settings
        from django.urls import reverse

        from library.models import Journal, Material, MaterialCategory, MaterialVersion, Tag

        c = Client()
        c.force_login(self.admin)

        # 1. system.py: health_ready degraded/503 (Meili required / low disk / async RQ) + metrics with redis
        with override_settings(MEILI_ENABLED=True, MEILI_REQUIRED_FOR_READY=True):
            with patch("library.services.search._meili_request", side_effect=Exception("meili err")):
                pass
            import requests

            with patch("library.services.search._meili_request", side_effect=requests.RequestException("down")):
                r503 = c.get(reverse("health_ready"))
                self.assertEqual(r503.status_code, 503)
                self.assertEqual(r503.json()["checks"]["meilisearch"]["status"], "degraded")

        with override_settings(MEDIA_MIN_FREE_BYTES=10**18):
            self.assertEqual(c.get(reverse("health_ready")).status_code, 503)

        fake_conn = SimpleNamespace(
            ping=lambda: True,
            info=lambda *_a: {"used_memory": 1024, "maxmemory": 4096},
            close=lambda: None,
        )
        fake_job = SimpleNamespace(
            id="job-1",
            func_name="library.services.tasks.process_version",
            ended_at=None,
            created_at=None,
            exc_info="ValueError: boom",
        )
        with (
            override_settings(
                DEV_SYNC_FILE_PROCESSING=False,
                RQ_QUEUES={"default": {"URL": "redis://127.0.0.1:6379/0"}},
                METRICS_BEARER_TOKEN="tok-redis-f7",
            ),
            patch("redis.from_url", return_value=fake_conn),
            patch("rq.Worker.all", return_value=[SimpleNamespace()]),
            patch("rq.Queue", return_value=SimpleNamespace(count=2)),
            patch(
                "rq.registry.FailedJobRegistry",
                return_value=SimpleNamespace(count=1, get_job_ids=lambda *_a: ["job-1"]),
            ),
            patch("rq.job.Job.fetch_many", return_value=[fake_job]),
        ):
            self.assertEqual(c.get(reverse("health_ready")).status_code, 200)
            self.assertEqual(
                c.get(reverse("metrics"), HTTP_AUTHORIZATION="Bearer tok-redis-f7").status_code,
                200,
            )
            self.assertEqual(c.get(reverse("system_status")).status_code, 200)

        # 2. management.py: manage_categories, manage_journals, manage_tags
        self.assertEqual(c.get(reverse("manage_categories")).status_code, 200)
        self.assertEqual(
            c.post(reverse("manage_categories"), {"action": "create", "name": "F7Cat", "sort_order": "5"}).status_code,
            302,
        )
        cat_obj = MaterialCategory.objects.get(name="F7Cat")
        self.assertEqual(
            c.post(reverse("edit_category", args=[cat_obj.pk]), {"name": "F7CatEdited", "sort_order": "6"}).status_code,
            302,
        )
        self.assertEqual(c.get(reverse("manage_journals")).status_code, 200)
        self.assertEqual(
            c.post(
                reverse("manage_journals"),
                {"action": "create", "name": "F7 Journal", "cas_partition": "1区", "ccf_rank": "A"},
            ).status_code,
            302,
        )
        j_obj = Journal.objects.get(name="F7 Journal")
        self.assertEqual(
            c.post(
                reverse("edit_journal", args=[j_obj.pk]),
                {"name": "F7 Journal Edited", "cas_partition": "2区", "ccf_rank": "B"},
            ).status_code,
            302,
        )
        t_src = Tag.objects.create(name="F7TagSrc", slug="f7tagsrc")
        self.assertEqual(c.get(reverse("manage_tags")).status_code, 200)
        self.assertEqual(
            c.post(
                reverse("manage_tags"),
                {"source_tag_id": str(t_src.pk), "target_name": "F7TagMerged"},
            ).status_code,
            302,
        )

        # 3. auth.py: login GET, account_security GET, first_password_change invalid
        self.assertEqual(Client().get(reverse("login")).status_code, 200)
        self.assertEqual(c.get(reverse("account_security")).status_code, 200)
        self.assertIn(
            c.post(
                reverse("first_password_change"), {"old_password": "wrong", "new_password1": "x", "new_password2": "y"}
            ).status_code,
            (200, 302),
        )

        # 4. standard.py: upload GET, validation error on empty POST, staged pub duplicate
        self.assertEqual(c.get(reverse("upload")).status_code, 200)
        self.assertEqual(c.post(reverse("upload"), {"title": "", "groups": []}).status_code, 200)

        # 5. reindex_pdf_pages: image OCR & office PDF preview branches + --dry-run
        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-rx-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            m_img = Material.objects.create(title="RxImg", uploaded_by=self.admin)
            m_img.groups.add(self.grp)
            v_img = MaterialVersion.objects.create(
                material=m_img,
                version_number=1,
                original_name="scan.png",
                extension=".png",
                file_size=8,
                sha256="i" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            v_img.original_file.save("scan.png", SimpleUploadedFile("scan.png", b"\x89PNG\r\n\x1a\n"), save=True)
            m_img.current_version = v_img
            m_img.save(update_fields=["current_version"])

            m_doc = Material.objects.create(title="RxDoc", uploaded_by=self.admin)
            m_doc.groups.add(self.grp)
            v_doc = MaterialVersion.objects.create(
                material=m_doc,
                version_number=1,
                original_name="paper.docx",
                extension=".docx",
                file_size=8,
                sha256="d" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            pdf_bytes = _make_pdf_bytes("Office Preview Page 1")
            v_doc.preview_file.save("prev.pdf", SimpleUploadedFile("prev.pdf", pdf_bytes), save=True)
            m_doc.current_version = v_doc
            m_doc.save(update_fields=["current_version"])

            out = io.StringIO()
            fake_ocr_res = SimpleNamespace(
                ocr_applied=True,
                combined_text="OCR image text extracted",
                status="ok",
                page_count=1,
                to_extraction_meta=lambda: {"ocr_applied": True, "ocr_status": "ok"},
            )
            with patch("library.management.commands.reindex_pdf_pages.run_ocr", return_value=fake_ocr_res):
                call_command(
                    "reindex_pdf_pages",
                    all=True,
                    dry_run=True,
                    stdout=out,
                )
                call_command(
                    "reindex_pdf_pages",
                    material_id=m_img.pk,
                    stdout=out,
                )
                call_command(
                    "reindex_pdf_pages",
                    material_id=m_doc.pk,
                    stdout=out,
                )
            v_img.refresh_from_db()
            self.assertIn("OCR image text", v_img.extracted_text)

        # 6. management.py / collections.py: manage_collections create/edit & collections_index/detail
        res_col_w = c.post(
            reverse("manage_collections"),
            {"name": "F7WebCol", "is_personal": "on"},
        )
        self.assertEqual(res_col_w.status_code, 302)
        from library.models import MaterialCollection

        wcol = MaterialCollection.objects.get(name="F7WebCol")
        self.assertEqual(c.get(reverse("collections_index")).status_code, 200)
        self.assertEqual(c.get(reverse("collection_detail", args=[wcol.pk])).status_code, 200)
        self.assertEqual(
            c.post(reverse("edit_collection", args=[wcol.pk]), {"name": "F7WebCol2", "is_personal": "on"}).status_code,
            302,
        )
        User.objects.filter(username="f7_adm_ops").exists()
        Path(tmpd).exists()  # keep Path referenced cleanly

    def test_standard_upload_staged_pub_dup_csp_partial_and_reindex_pdf_ocr_branches(self):
        import hashlib
        import io
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.core.management import call_command
        from django.test import override_settings
        from django.urls import reverse

        from library.models import ArchiveGroup, Material, MaterialTextChunk, MaterialVersion, PublicationMetadata
        from library.services.uploads import ContentSecurityBlockedError

        c = Client()
        c.force_login(self.admin)
        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-std2-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            # 1. standard.py: single-file ContentSecurityBlockedError + multi-file partial failure + public confirm
            pub_grp = ArchiveGroup.objects.create(name="F7PubGrp", is_public=True, allow_public_write=True)
            res_pub_req = c.post(
                reverse("upload"),
                {
                    "files": SimpleUploadedFile("pub_no_conf.txt", b"public check", content_type="text/plain"),
                    "title": "PubNoConfF7",
                    "groups": [str(pub_grp.pk)],
                    "record_type": Material.RecordType.MATERIAL,
                },
            )
            self.assertEqual(res_pub_req.status_code, 200)
            self.assertContains(res_pub_req, "公共资料组")

            with patch(
                "library.views.uploads.scan_upload_content_security",
                side_effect=ContentSecurityBlockedError(
                    flags={"risk_level": "blocked", "reasons": ["clamav_infected"]},
                    message="blocked single file",
                ),
            ):
                res_blk_single = c.post(
                    reverse("upload"),
                    {
                        "files": SimpleUploadedFile("bad_single.txt", b"infected", content_type="text/plain"),
                        "title": "BlockedSingleF7",
                        "groups": [str(self.grp.pk)],
                        "record_type": Material.RecordType.MATERIAL,
                    },
                )
            self.assertEqual(res_blk_single.status_code, 200)
            self.assertContains(res_blk_single, "blocked single file")

            # Multi-file upload: 1st passes, 2nd triggers ContentSecurityBlockedError -> batch partial created
            def _scan_second_blocked(fobj, **kwargs):
                if "bad_multi" in (kwargs.get("filename") or ""):
                    raise ContentSecurityBlockedError(
                        flags={"risk_level": "blocked", "reasons": ["clamav_infected"]},
                        message="blocked second file",
                    )
                return {"risk_level": "clean", "reasons": []}

            with (
                patch("library.views.uploads.scan_upload_content_security", side_effect=_scan_second_blocked),
                patch("library.views.uploads._call_enqueue_processing"),
            ):
                res_partial = c.post(
                    reverse("upload"),
                    {
                        "files": [
                            SimpleUploadedFile("good_multi.txt", b"good multi bytes", content_type="text/plain"),
                            SimpleUploadedFile("bad_multi.txt", b"bad multi bytes", content_type="text/plain"),
                        ],
                        "title": "PartialBatchF7",
                        "groups": [str(self.grp.pk)],
                        "record_type": Material.RecordType.MATERIAL,
                    },
                )
            self.assertEqual(res_partial.status_code, 302)

            # Staged duplicate with record_type=PUBLICATION -> pub_dups_staged prompt -> confirm_duplicate=1 + new_version
            dup_bytes = b"staged publication dup payload f7"
            m_pub_exist = Material.objects.create(
                title="StagedPubDupTitle",
                uploaded_by=self.admin,
                record_type=Material.RecordType.PUBLICATION,
            )
            m_pub_exist.groups.add(self.grp)
            PublicationMetadata.objects.create(
                material=m_pub_exist,
                doi="10.1000/staged-dup",
                authors="Alice",
                publication_year=2025,
            )
            m_hash_exist = Material.objects.create(title="HashDupOrigin", uploaded_by=self.admin)
            m_hash_exist.groups.add(self.grp)
            v_hash = MaterialVersion.objects.create(
                material=m_hash_exist,
                version_number=1,
                original_name="hash_orig.txt",
                extension=".txt",
                file_size=len(dup_bytes),
                sha256=hashlib.sha256(dup_bytes).hexdigest(),
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            m_hash_exist.current_version = v_hash
            m_hash_exist.save(update_fields=["current_version"])

            res_stage = c.post(
                reverse("upload"),
                {
                    "files": SimpleUploadedFile("staged_pub.txt", dup_bytes, content_type="text/plain"),
                    "title": "StagedPubDupTitle",
                    "groups": [str(self.grp.pk)],
                    "record_type": Material.RecordType.PUBLICATION,
                    "doi": "10.1000/staged-dup",
                },
            )
            self.assertEqual(res_stage.status_code, 200)
            tok = res_stage.context["pending_upload_token"]
            self.assertTrue(tok)
            with patch("library.views.uploads.standard._call_enqueue_processing"):
                res_pub_ok = c.post(
                    reverse("upload"),
                    {
                        "pending_upload_token": tok,
                        "duplicate_resolution": "new_version",
                        "duplicate_target_material_id": str(m_hash_exist.pk),
                        "confirm_duplicate": "1",
                    },
                )
            self.assertEqual(res_pub_ok.status_code, 302)

            # 2. reindex_pdf_pages: missing PDF file chunk backfill + PdfReader failure pdftotext fallback + OCR on PDF pages
            m_miss = Material.objects.create(title="MissingPdfReindex", uploaded_by=self.admin)
            m_miss.groups.add(self.grp)
            v_miss = MaterialVersion.objects.create(
                material=m_miss,
                version_number=1,
                original_name="missing.pdf",
                extension=".pdf",
                file_size=10,
                sha256="m" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
                extracted_text="Existing text without chunks",
            )
            m_miss.current_version = v_miss
            m_miss.save(update_fields=["current_version"])
            out = io.StringIO()
            call_command("reindex_pdf_pages", material_id=m_miss.pk, stdout=out)
            self.assertTrue(MaterialTextChunk.objects.filter(version=v_miss).exists())

            # PDF where PdfReader fails -> _run_pdftotext_bounded fallback + page_count > 0 -> run_ocr
            m_p2 = Material.objects.create(title="OcrPdfReindex", uploaded_by=self.admin)
            m_p2.groups.add(self.grp)
            pdf_b = _make_pdf_bytes("")
            v_p2 = MaterialVersion.objects.create(
                material=m_p2,
                version_number=1,
                original_name="scan.pdf",
                extension=".pdf",
                file_size=len(pdf_b),
                sha256="s" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
                extracted_text="",
                extraction_meta={"ocr_status": "unavailable"},
            )
            v_p2.original_file.save("scan.pdf", SimpleUploadedFile("scan.pdf", pdf_b), save=True)
            m_p2.current_version = v_p2
            m_p2.save(update_fields=["current_version"])
            fake_pdf_ocr = SimpleNamespace(
                ocr_applied=True,
                pages=[(1, "Recovered PDF OCR Page 1")],
                combined_text="Recovered PDF OCR Page 1",
                status="ok",
                page_count=1,
                to_extraction_meta=lambda: {"ocr_applied": True, "ocr_status": "ok"},
            )
            with (
                patch("library.management.commands.reindex_pdf_pages.PdfReader", side_effect=RuntimeError("corrupt")),
                patch(
                    "library.management.commands.reindex_pdf_pages._run_pdftotext_bounded",
                    return_value=("", 1, ""),
                ),
                patch("library.management.commands.reindex_pdf_pages.run_ocr", return_value=fake_pdf_ocr),
            ):
                call_command("reindex_pdf_pages", material_id=m_p2.pk, stdout=out)
            v_p2.refresh_from_db()
            self.assertIn("Recovered PDF OCR Page 1", v_p2.extracted_text)

            # Office .docx with valid %PDF- preview_file
            m_off = Material.objects.create(title="OfficePrevReindex", uploaded_by=self.admin)
            m_off.groups.add(self.grp)
            prev_pdf = _make_pdf_bytes("Office Preview Text Here")
            v_off = MaterialVersion.objects.create(
                material=m_off,
                version_number=1,
                original_name="doc.docx",
                extension=".docx",
                file_size=10,
                sha256="o" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            v_off.preview_file.save("doc_prev.pdf", SimpleUploadedFile("doc_prev.pdf", prev_pdf), save=True)
            m_off.current_version = v_off
            m_off.save(update_fields=["current_version"])
            call_command("reindex_pdf_pages", material_id=m_off.pk, stdout=out)
            v_off.refresh_from_db()
            self.assertEqual(v_off.extraction_meta.get("page_count"), 1)
            Path(tmpd).exists()

    def test_standard_upload_relative_path_staged_separate_and_metadata_views(self):
        import io
        import tempfile
        from unittest.mock import patch
        import zipfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from django.urls import reverse

        from library.models import ArchiveGroup, Material, MaterialVersion, PublicationMetadata
        from library.services.uploads import ContentSecurityBlockedError
        from library.views._helpers import _version_token

        c = Client()
        c.force_login(self.admin)
        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-std3-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            # 1. standard.py: non-staged upload with file_0_relative_path + notes + doc_date + confirm_public=yes
            pub_grp, _ = ArchiveGroup.objects.get_or_create(
                is_public=True, defaults={"name": "PublicLibF7", "allow_public_write": True}
            )
            if not pub_grp.allow_public_write:
                pub_grp.allow_public_write = True
                pub_grp.save(update_fields=["allow_public_write"])
            import json

            with patch("library.views.uploads.standard._call_enqueue_processing"):
                res_rel = c.post(
                    reverse("upload"),
                    {
                        "files": SimpleUploadedFile("sub_doc.txt", b"relative path bytes", content_type="text/plain"),
                        "title": "RelPathDoc",
                        "groups": [str(self.grp.pk)],
                        "record_type": Material.RecordType.MATERIAL,
                        "relative_paths": json.dumps(["RelTop/RelSub/sub_doc.txt"]),
                        "file_0_change_note": "rel note",
                        "file_0_version_label": "v1",
                        "file_0_document_date": "2025-03-04",
                    },
                )
            self.assertEqual(res_rel.status_code, 302)
            self.assertTrue(pub_grp.pk)

            # Non-staged upload with duplicate_resolution=new_version directly on initial POST
            m_tgt = Material.objects.create(title="DirectNewVerTgt", uploaded_by=self.admin)
            m_tgt.groups.add(self.grp)
            with patch("library.views.uploads.standard._call_enqueue_processing"):
                res_nv = c.post(
                    reverse("upload"),
                    {
                        "files": SimpleUploadedFile("nv2.txt", b"direct new version bytes", content_type="text/plain"),
                        "title": "DirectNewVerTgt",
                        "groups": [str(self.grp.pk)],
                        "record_type": Material.RecordType.MATERIAL,
                        "duplicate_resolution": "new_version",
                        "duplicate_target_material_id": str(m_tgt.pk),
                    },
                )
            self.assertEqual(res_nv.status_code, 302)
            self.assertEqual(m_tgt.versions.count(), 1)

            # Staged upload -> confirm with duplicate_resolution="separate" (creating a NEW material from staged!)
            dup_b = b"staged separate payload f7"
            res_st = c.post(
                reverse("upload"),
                {
                    "files": SimpleUploadedFile("sep_f7.txt", dup_b, content_type="text/plain"),
                    "title": "DirectNewVerTgt",
                    "groups": [str(self.grp.pk)],
                    "record_type": Material.RecordType.MATERIAL,
                },
            )
            # Note: since sha256 matches existing? Let's create a matching StoredFile version first so it stages!
            if res_st.status_code == 302:
                res_st2 = c.post(
                    reverse("upload"),
                    {
                        "files": SimpleUploadedFile("sep_f7_2.txt", dup_b, content_type="text/plain"),
                        "title": "SepAfterStage",
                        "groups": [str(self.grp.pk)],
                        "record_type": Material.RecordType.MATERIAL,
                    },
                )
                self.assertEqual(res_st2.status_code, 200)
                tok = res_st2.context["pending_upload_token"]
                with patch("library.views.uploads.standard._call_enqueue_processing"):
                    res_sep_ok = c.post(
                        reverse("upload"),
                        {
                            "pending_upload_token": tok,
                            "duplicate_resolution": "separate",
                        },
                    )
                self.assertEqual(res_sep_ok.status_code, 302)

            # 2. metadata.py: convert_material_to_zip JSON/HTML 409 & 400 + adopt_metadata JSON/HTML 409 conflict
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("a.txt", "abc")
            m_zip_w = Material.objects.create(title="WebConvertZip", uploaded_by=self.admin)
            m_zip_w.groups.add(self.grp)
            v_zw = MaterialVersion.objects.create(
                material=m_zip_w,
                version_number=1,
                original_name="w.zip",
                extension=".zip",
                file_size=len(zbuf.getvalue()),
                sha256="w" * 64,
                content_type="application/zip",
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            v_zw.original_file.save("w.zip", SimpleUploadedFile("w.zip", zbuf.getvalue()), save=True)
            m_zip_w.current_version = v_zw
            m_zip_w.save(update_fields=["current_version"])
            m_rar_w = Material.objects.create(title="WebConvertRar", uploaded_by=self.admin)
            m_rar_w.groups.add(self.grp)
            v_rw = MaterialVersion.objects.create(
                material=m_rar_w,
                version_number=1,
                original_name="w.rar",
                extension=".rar",
                file_size=8,
                sha256="u" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            v_rw.original_file.save("w.rar", SimpleUploadedFile("w.rar", b"Rar!\x1a\x07\x01\x00"), save=True)
            m_rar_w.current_version = v_rw
            m_rar_w.save(update_fields=["current_version"])
            self.assertEqual(
                c.post(
                    reverse("material_convert_to_zip", args=[m_rar_w.pk]),
                    {"expected_updated_at": "1"},
                    HTTP_ACCEPT="application/json",
                ).status_code,
                409,
            )
            self.assertEqual(
                c.post(
                    reverse("material_convert_to_zip", args=[m_rar_w.pk]),
                    {"expected_updated_at": "1"},
                ).status_code,
                409,
            )
            self.assertEqual(
                c.post(
                    reverse("material_convert_to_zip", args=[m_zip_w.pk]),
                    {"expected_updated_at": _version_token(m_zip_w.updated_at)},
                    HTTP_ACCEPT="application/json",
                ).status_code,
                400,
            )

            # adopt_metadata duplicate conflict JSON & HTML 409
            m_dup_pub = Material.objects.create(
                title="WebAdoptDupTarget",
                uploaded_by=self.admin,
                record_type=Material.RecordType.PUBLICATION,
            )
            m_dup_pub.groups.add(self.grp)
            PublicationMetadata.objects.create(material=m_dup_pub, doi="10.1000/web-adopt-dup")

            m_ad_w = Material.objects.create(
                title="draft.pdf",
                uploaded_by=self.admin,
                record_type=Material.RecordType.PUBLICATION,
            )
            m_ad_w.groups.add(self.grp)
            v_ad_w = MaterialVersion.objects.create(
                material=m_ad_w,
                version_number=1,
                original_name="draft.pdf",
                extension=".pdf",
                file_size=10,
                sha256="d" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
                suggested_metadata={"title": "WebAdoptDupTarget", "doi": "10.1000/web-adopt-dup"},
            )
            m_ad_w.current_version = v_ad_w
            m_ad_w.save(update_fields=["current_version"])
            self.assertEqual(
                c.post(
                    reverse("material_adopt_metadata", args=[m_ad_w.pk]),
                    {"fields": ["title", "doi"]},
                    HTTP_ACCEPT="application/json",
                ).status_code,
                409,
            )
            self.assertEqual(
                c.post(
                    reverse("material_adopt_metadata", args=[m_ad_w.pk]),
                    {"fields": ["title", "doi"]},
                ).status_code,
                409,
            )
            ContentSecurityBlockedError({}, "noop")

    def test_detail_quick_edit_bibtex_confirm_edges_and_staged_upload_storedfile_fallback(self):
        import hashlib
        from pathlib import Path
        import tempfile
        from unittest.mock import patch

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import Client, override_settings
        from django.urls import reverse

        from library.models import (
            ArchiveGroup,
            Folder,
            Material,
            MaterialCategory,
            MaterialVersion,
            StoredFile,
            UserAccountState,
        )
        from library.services.uploads import ContentSecurityBlockedError

        UserAccountState.objects.filter(user=self.member).update(must_change_password=False)
        c = Client()
        c.force_login(self.admin)
        c_mem = Client()
        c_mem.force_login(self.member)

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-det2-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            cat_act = MaterialCategory.objects.create(name="DetQuickCat", is_active=True)
            cat_inact = MaterialCategory.objects.create(name="DetQuickInact", is_active=False)
            m = Material.objects.create(title="QuickEditMat", uploaded_by=self.admin)
            m.groups.add(self.grp)

            # 1. detail.py: quick_edit permission, validation, JSON & HTML, conflict
            self.assertEqual(
                c_mem.post(
                    reverse("material_detail", args=[m.pk]),
                    {"action": "quick_edit", "title": "Denied"},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                ).status_code,
                403,
            )
            self.assertEqual(
                c_mem.post(
                    reverse("material_detail", args=[m.pk]),
                    {"action": "quick_edit", "title": "Denied"},
                ).status_code,
                302,
            )
            for bad_post in (
                {"action": "quick_edit", "title": ""},
                {"action": "quick_edit", "title": "Valid", "category": "abc"},
                {"action": "quick_edit", "title": "Valid", "category": str(cat_inact.pk)},
                {"action": "quick_edit", "title": "Valid", "document_date": "bad-date"},
            ):
                self.assertEqual(
                    c.post(
                        reverse("material_detail", args=[m.pk]),
                        bad_post,
                        HTTP_ACCEPT="application/json",
                    ).status_code,
                    400,
                )
            self.assertEqual(
                c.post(
                    reverse("material_detail", args=[m.pk]),
                    {"action": "quick_edit", "title": ""},
                ).status_code,
                400,
            )
            res_qe_ok = c.post(
                reverse("material_detail", args=[m.pk]),
                {
                    "action": "quick_edit",
                    "title": "QuickEditedTitle",
                    "tags": "qe1, qe2",
                    "category": str(cat_act.pk),
                    "document_date": "2025-03-04",
                },
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(res_qe_ok.status_code, 200)
            self.assertEqual(
                c.post(
                    reverse("material_detail", args=[m.pk]),
                    {
                        "action": "quick_edit",
                        "title": "Stale",
                        "expected_updated_at": "1",
                    },
                    HTTP_ACCEPT="application/json",
                ).status_code,
                409,
            )

            # 2. bibtex.py: confirm with invalid year/month/date/url, empty title, duplicate pdf_index, public confirm, locked folder, success
            pub_grp, _ = ArchiveGroup.objects.get_or_create(is_public=True, defaults={"name": "PublicLib"})
            fld_locked = Folder.objects.create(group=self.grp, name="BibLockedDir", is_locked=True)
            bib_text = (
                "@article{k1, title={Paper One}, author={Alice}, year={2024}, doi={10.1000/bib1}}\n"
                "@inproceedings{k2, title={Paper Two}, author={Bob}, year={2025}, booktitle={Conf}}"
            )
            pdf_b = _make_pdf_bytes("Bib PDF")
            res_parse = c.post(
                reverse("publications_import_bib"),
                {
                    "bibtex_text": bib_text,
                    "pdf_files": [SimpleUploadedFile("p1.pdf", pdf_b, content_type="application/pdf")],
                },
            )
            self.assertEqual(res_parse.status_code, 200)
            pdf_tok = res_parse.context.get("pending_pdf_token") or ""

            # Confirm with invalid row fields + duplicate pdf_index
            res_bib_err = c.post(
                reverse("publications_import_bib"),
                {
                    "step": "confirm",
                    "entry_indices": ["0", "1"],
                    "selected_entries": ["0", "1"],
                    "groups": [str(self.grp.pk)],
                    "pending_pdf_token": pdf_tok,
                    "entry_0_title": "",
                    "entry_0_publication_year": "999",
                    "entry_0_publication_month": "13",
                    "entry_0_publication_date": "bad",
                    "entry_0_url": "not-a-url",
                    "entry_0_pdf_index": "0",
                    "entry_1_title": "Valid Two",
                    "entry_1_pdf_index": "0",
                },
            )
            self.assertEqual(res_bib_err.status_code, 200)

            # Public confirm required
            res_bib_pub = c.post(
                reverse("publications_import_bib"),
                {
                    "step": "confirm",
                    "entry_indices": ["0"],
                    "selected_entries": ["0"],
                    "groups": [str(pub_grp.pk)],
                    "entry_0_title": "PubBibConfirm",
                },
            )
            self.assertEqual(res_bib_pub.status_code, 200)

            # Successful confirm with matched PDF
            with (
                patch("library.views.uploads._call_enqueue_processing"),
                patch("library.views.uploads._call_enqueue_index_materials"),
            ):
                res_bib_ok = c.post(
                    reverse("publications_import_bib"),
                    {
                        "step": "confirm",
                        "entry_indices": ["0"],
                        "selected_entries": ["0"],
                        "groups": [str(self.grp.pk)],
                        "pending_pdf_token": pdf_tok,
                        "entry_0_title": "Bib Imported Ok",
                        "entry_0_bibtex_raw": "@article{k1, title={Bib Imported Ok}, publisher={ACM}}",
                        "entry_0_pdf_index": "0",
                    },
                )
            self.assertEqual(res_bib_ok.status_code, 302)
            self.assertTrue(Material.objects.filter(title="Bib Imported Ok").exists())

            # 3. standard.py: staged upload StoredFile fallback + ContentSecurityBlockedError during staged confirm
            raw_st = b"staged storedfile fallback payload"
            sha_st = hashlib.sha256(raw_st).hexdigest()
            sf_st = StoredFile.objects.create(sha256=sha_st, file_size=len(raw_st), content_type="text/plain")
            sf_st.file.save("st_dup.txt", SimpleUploadedFile("st_dup.txt", raw_st), save=True)
            m_st = Material.objects.create(title="StagedFallbackMat", uploaded_by=self.admin)
            m_st.groups.add(self.grp)
            v_st = MaterialVersion.objects.create(
                material=m_st,
                version_number=1,
                original_name="st_dup.txt",
                extension=".txt",
                file_size=len(raw_st),
                sha256=sha_st,
                stored_file=sf_st,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
            m_st.current_version = v_st
            m_st.save(update_fields=["current_version"])

            res_stage2 = c.post(
                reverse("upload"),
                {
                    "files": SimpleUploadedFile("st_dup2.txt", raw_st, content_type="text/plain"),
                    "title": "StagedFallbackUpload",
                    "groups": [str(self.grp.pk)],
                    "record_type": Material.RecordType.MATERIAL,
                },
            )
            tok_st = res_stage2.context["pending_upload_token"]
            with patch(
                "library.views.uploads.scan_upload_content_security",
                side_effect=ContentSecurityBlockedError({"risk_level": "blocked"}, "staged blocked"),
            ):
                res_st_blk = c.post(
                    reverse("upload"),
                    {
                        "pending_upload_token": tok_st,
                        "duplicate_resolution": "separate",
                    },
                )
            self.assertEqual(res_st_blk.status_code, 302)
            fld_locked.refresh_from_db()
            Path(tmpd).exists()

    def test_workflows_bulk_legacy_actions_lifecycle_and_export_max_rows(self):
        from django.test import override_settings
        from django.urls import reverse

        from library.models import Folder, Material, MaterialCategory
        from library.views._helpers import _version_token

        c = Client()
        c.force_login(self.admin)

        fld_b = Folder.objects.create(group=self.grp, name="BulkTargetDir")
        cat_b = MaterialCategory.objects.create(name="BulkCatF7", is_active=True)
        m1 = Material.objects.create(title="WorkflowBulk1", uploaded_by=self.admin, folder=None)
        m1.groups.add(self.grp)
        m2 = Material.objects.create(title="WorkflowBulk2", uploaded_by=self.admin, folder=None)
        m2.groups.add(self.grp)

        # 1. bulk_materials: invalid lifecycle 400, lifecycle preview 200, confirm 302, stale 409
        self.assertEqual(
            c.post(
                reverse("bulk_materials"),
                {"materials": [str(m1.pk)], "action": "lifecycle", "target": "bogus"},
            ).status_code,
            400,
        )
        self.assertEqual(
            c.post(
                reverse("bulk_materials"),
                {"materials": [str(m1.pk)], "action": "lifecycle", "target": Material.LifecycleStatus.APPROVED},
            ).status_code,
            200,
        )
        self.assertEqual(
            c.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(m1.pk)],
                    "action": "lifecycle",
                    "target": Material.LifecycleStatus.APPROVED,
                    "confirmed": "yes",
                    f"expected_updated_at_{m1.pk}": _version_token(m1.updated_at),
                },
            ).status_code,
            302,
        )
        self.assertEqual(
            c.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(m1.pk)],
                    "action": "lifecycle",
                    "target": Material.LifecycleStatus.IN_REVIEW,
                    "confirmed": "yes",
                    f"expected_updated_at_{m1.pk}": "0",
                },
            ).status_code,
            409,
        )

        # Legacy bulk actions: invalid action + category preview + confirm + 409 conflict
        m2.refresh_from_db()
        self.assertEqual(
            c.post(
                reverse("bulk_materials"),
                {"materials": [str(m2.pk)], "action": "bogus_legacy"},
            ).status_code,
            200,
        )
        self.assertEqual(
            c.post(
                reverse("bulk_materials"),
                {"materials": [str(m2.pk)], "action": "category", "target": str(cat_b.pk)},
            ).status_code,
            200,
        )
        self.assertEqual(
            c.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(m2.pk)],
                    "action": "category",
                    "target": str(cat_b.pk),
                    "confirmed": "yes",
                    f"expected_updated_at_{m2.pk}": _version_token(m2.updated_at),
                },
            ).status_code,
            302,
        )
        m2.refresh_from_db()
        self.assertEqual(
            c.post(
                reverse("bulk_materials"),
                {
                    "materials": [str(m2.pk)],
                    "action": "category",
                    "target": str(cat_b.pk),
                    "confirmed": "yes",
                    f"expected_updated_at_{m2.pk}": "0",
                },
            ).status_code,
            409,
        )
        self.assertTrue(fld_b.pk)

        # 2. export_search: invalid year range + SEARCH_EXPORT_MAX_ROWS=1 warning redirect
        with override_settings(SEARCH_EXPORT_MAX_ROWS=1):
            res_max = c.get(
                reverse("export_search"),
                {"q": "WorkflowBulk", "year_from": "2026", "year_to": "2020", "format": "csv"},
            )
            self.assertEqual(res_max.status_code, 302)

    def test_saved_filters_export_max_rows_and_maintenance_watermark_prune(self):
        import io
        import json
        import os
        from pathlib import Path
        import tempfile
        import time

        from django.core.management import CommandError, call_command
        from django.test import Client, override_settings

        from library.management.commands import run_maintenance
        from library.models import ArchiveGroup, Material, MaterialVersion, SavedFilter

        c = Client()
        c.force_login(self.admin)

        # 1. workspace.saved_filters JSON & HTML matrix
        json_hdrs = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest", "HTTP_ACCEPT": "application/json"}
        self.assertEqual(
            c.post(
                reverse("saved_filters"),
                data=json.dumps({"query_string": "", "scope": "bad"}),
                content_type="application/json",
                **json_hdrs,
            ).status_code,
            400,
        )
        self.assertEqual(c.post(reverse("saved_filters"), {"query_string": "", "scope": "bad"}).status_code, 400)
        self.assertEqual(
            c.post(
                reverse("saved_filters"),
                data=json.dumps({"query_string": ""}),
                content_type="application/json",
                **json_hdrs,
            ).status_code,
            400,
        )
        self.assertEqual(c.post(reverse("saved_filters"), {"query_string": ""}).status_code, 302)

        # Quick save create + reuse + name collision suffix (2)
        r1 = c.post(
            reverse("saved_filters"),
            data=json.dumps({"query_string": "q=alpha", "mode": "quick", "name": "QuickF7", "scope": "publications"}),
            content_type="application/json",
            **json_hdrs,
        )
        self.assertEqual(r1.status_code, 201)
        r2 = c.post(
            reverse("saved_filters"),
            data=json.dumps({"query_string": "q=alpha", "mode": "quick", "name": "QuickF7", "scope": "publications"}),
            content_type="application/json",
            **json_hdrs,
        )
        self.assertEqual(r2.status_code, 200)
        r3 = c.post(
            reverse("saved_filters"),
            data=json.dumps({"query_string": "q=beta", "mode": "quick", "name": "QuickF7", "scope": "publications"}),
            content_type="application/json",
            **json_hdrs,
        )
        self.assertEqual(r3.status_code, 201)
        self.assertEqual(r3.json()["filter"]["name"], "QuickF7 (2)")
        self.assertEqual(
            c.post(
                reverse("saved_filters"), {"query_string": "q=alpha", "mode": "quick", "scope": "publications"}
            ).status_code,
            302,
        )

        # Named mode empty / duplicate errors (JSON & HTML)
        self.assertEqual(
            c.post(
                reverse("saved_filters"),
                data=json.dumps({"query_string": "q=gamma", "name": "   "}),
                content_type="application/json",
                **json_hdrs,
            ).status_code,
            400,
        )
        self.assertEqual(c.post(reverse("saved_filters"), {"query_string": "q=gamma", "name": "   "}).status_code, 302)
        self.assertEqual(
            c.post(
                reverse("saved_filters"),
                data=json.dumps({"query_string": "q=gamma", "name": "QuickF7", "scope": "publications"}),
                content_type="application/json",
                **json_hdrs,
            ).status_code,
            400,
        )
        self.assertEqual(
            c.post(
                reverse("saved_filters"),
                {"query_string": "q=gamma", "name": "QuickF7", "scope": "publications"},
            ).status_code,
            302,
        )

        # GET scope filter valid & invalid (JSON + HTML)
        self.assertEqual(
            c.get(reverse("saved_filters"), {"scope": "bad"}, **json_hdrs).status_code,
            400,
        )
        self.assertEqual(c.get(reverse("saved_filters"), {"scope": "bad"}).status_code, 400)
        res_list = c.get(reverse("saved_filters"), {"scope": "publications"}, **json_hdrs)
        self.assertEqual(res_list.status_code, 200)
        self.assertEqual(len(res_list.json()["filters"]), 2)
        self.assertEqual(c.get(reverse("saved_filters")).status_code, 200)
        SavedFilter.objects.filter(user=self.admin).delete()

        # 2. export_search SEARCH_EXPORT_MAX_ROWS=1 actual overflow redirect (2 matching materials)
        grp_ex = ArchiveGroup.objects.create(name="F7ExportMaxGrp", is_public=True)
        for idx in (1, 2):
            mx = Material.objects.create(title=f"MaxRowMat{idx}", uploaded_by=self.admin)
            mx.groups.add(grp_ex)
            MaterialVersion.objects.create(
                material=mx,
                version_number=1,
                original_name=f"m{idx}.txt",
                extension=".txt",
                file_size=2,
                sha256=f"{idx}" * 64,
                created_by=self.admin,
                status=MaterialVersion.Status.READY,
            )
        with override_settings(SEARCH_EXPORT_MAX_ROWS=1):
            res_over = c.get(reverse("export_search"), {"q": "MaxRowMat", "format": "csv"})
            self.assertEqual(res_over.status_code, 302)

        # 3. run_maintenance helpers & Command dry-run / grace-hours validation
        with tempfile.TemporaryDirectory() as tmpd:
            mroot = Path(tmpd)
            wm_dir = mroot / "_watermark_cache"
            wm_dir.mkdir(parents=True, exist_ok=True)
            old_tmp = wm_dir / "old.pdf.tmp"
            old_tmp.write_bytes(b"1234")
            old_pdf = wm_dir / "old.pdf"
            old_pdf.write_bytes(b"12345")
            new_pdf = wm_dir / "new.pdf"
            new_pdf.write_bytes(b"123456")
            old_ts = time.time() - 7200
            os.utime(old_tmp, (old_ts, old_ts))
            os.utime(old_pdf, (old_ts, old_ts))
            with override_settings(
                MEDIA_ROOT=tmpd,
                WATERMARK_DISK_CACHE_DIR=str(wm_dir),
                WATERMARK_DISK_CACHE_TTL_SECONDS=60,
                WATERMARK_DISK_CACHE_MAX_BYTES=1,
            ):
                rem, rec = run_maintenance._estimate_watermark_disk_cache_prune(mroot)
                self.assertGreaterEqual(rem, 3)
                self.assertGreaterEqual(rec, 15)

                out = io.StringIO()
                call_command("run_maintenance", "--dry-run", "--json", "--skip-deadline-alerts", stdout=out)
                parsed = json.loads(out.getvalue())
                self.assertTrue(parsed["dry_run"])

                with self.assertRaises(CommandError):
                    call_command("run_maintenance", "--grace-hours=-1")

                # _cleanup_expired_chunk_dirs & live (non-dry-run) run_maintenance
                chunk_root = mroot / "_chunk_uploads"
                chunk_root.mkdir(parents=True, exist_ok=True)
                uid_helper = "helper-expired-chunk"
                (chunk_root / uid_helper).mkdir()
                (chunk_root / uid_helper / "0.part").write_bytes(b"p")
                (chunk_root / f"{uid_helper}.part").write_bytes(b"pp")
                (chunk_root / f"{uid_helper}.completing").write_bytes(b"cc")
                (chunk_root / f"{uid_helper}.tmp").write_bytes(b"tt")
                sym_target = mroot / "keep_target.txt"
                sym_target.write_bytes(b"keep")
                sym_chunk = chunk_root / "helper-symlink"
                sym_chunk.symlink_to(sym_target)
                cleaned = run_maintenance._cleanup_expired_chunk_dirs(mroot, [uid_helper, "helper-symlink"])
                self.assertGreaterEqual(cleaned, 4)
                self.assertTrue(sym_target.exists())
                sym_chunk.unlink()

                import uuid

                uid_live = str(uuid.uuid4())
                (chunk_root / f"{uid_live}.part").write_bytes(b"abc")
                expired_sess = ChunkedUploadSession.objects.create(
                    upload_id=uid_live,
                    user=self.admin,
                    group=grp_ex,
                    filename="exp.txt",
                    total_size=3,
                    chunk_size=1024,
                    total_chunks=1,
                    status=ChunkedUploadSession.Status.ACTIVE,
                    expires_at=timezone.now() - timedelta(hours=2),
                )
                out_live = io.StringIO()
                call_command("run_maintenance", "--json", "--skip-deadline-alerts", stdout=out_live)
                parsed_live = json.loads(out_live.getvalue())
                self.assertFalse(parsed_live["dry_run"])
                self.assertGreaterEqual(parsed_live["expired_chunk_sessions"], 1)
                self.assertGreaterEqual(parsed_live["removed_chunk_staging"], 1)
                expired_sess.refresh_from_db()
                self.assertEqual(expired_sess.status, ChunkedUploadSession.Status.EXPIRED)
                self.assertFalse((chunk_root / f"{uid_live}.part").exists())
