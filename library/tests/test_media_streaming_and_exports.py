import datetime
import io
import json
from pathlib import Path
import tempfile
from unittest.mock import patch
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import load_workbook
from PIL import Image
from pypdf import PdfWriter

from library.models import (
    ArchiveGroup,
    CollectionItem,
    Folder,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialCollection,
    MaterialVersion,
    PublicationMetadata,
    UserAccountState,
)
from library.services import exports as exports_service
from library.services import publication_compile
from library.services.preview import media as preview_media
from library.services.storage_governance import estimate_orphan_storage, run_storage_gc

User = get_user_model()


def _make_image_bytes(fmt: str, *, mode: str = "RGB", size: tuple[int, int] = (40, 30), color=(20, 90, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color=color).save(buf, format=fmt)
    return buf.getvalue()


def _make_pdf_bytes(num_pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class PdfJsAndMediaStreamingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self.tmpdir.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.owner = User.objects.create_user(username="m3w2_owner", password="Password123!")
        self.outsider = User.objects.create_user(username="m3w2_outsider", password="Password123!")
        self.group = ArchiveGroup.objects.create(name="M3W2 Streaming Group", is_public=False)
        self.group.members.add(self.owner)
        self.folder = Folder.objects.create(group=self.group, name="Docs", created_by=self.owner)

    def _create_file_material(
        self,
        *,
        title: str,
        filename: str,
        content: bytes,
        ext: str,
        ctype: str,
    ) -> tuple[Material, MaterialVersion]:
        import hashlib

        mat = Material.objects.create(
            title=title,
            uploaded_by=self.owner,
            folder=self.folder,
            record_type=Material.RecordType.MATERIAL,
        )
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile(filename, content, content_type=ctype),
            original_name=filename,
            extension=ext,
            file_size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            content_type=ctype,
            status=MaterialVersion.Status.READY,
            created_by=self.owner,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_pdfjs_viewer_enables_disable_auto_fetch_and_256k_range_chunk_size(self):
        viewer_path = (
            Path(settings.BASE_DIR) / "library" / "static" / "library" / "vendor" / "pdfjs" / "teaminfo-pdf-viewer.mjs"
        )
        source = viewer_path.read_text(encoding="utf-8")
        idx = source.index("pdfjsLib.getDocument({")
        snippet = source[idx : idx + 350]
        self.assertIn("disableAutoFetch: true", snippet)
        self.assertIn("rangeChunkSize: 262144", snippet)
        self.assertIn("cMapUrl: cmapsUrl", snippet)
        self.assertIn("cMapPacked: true", snippet)
        self.assertIn("isEvalSupported: false", snippet)

    def test_alpha_thumbnail_prefers_webp_falls_back_to_png_and_reads_legacy_cache(self):
        rgba_png = _make_image_bytes("PNG", mode="RGBA", size=(120, 90), color=(30, 120, 210, 160))
        mat, ver = self._create_file_material(
            title="Alpha PNG",
            filename="alpha.png",
            content=rgba_png,
            ext=".png",
            ctype="image/png",
        )
        payload, ctype = preview_media.render_image_thumbnail(ver.original_file, ".png", sha256=ver.sha256)
        self.assertEqual(ctype, "image/webp")
        self.assertTrue(payload.startswith(b"RIFF") and payload[8:12] == b"WEBP")

        webp_path = Path(settings.MEDIA_ROOT) / "thumbnails" / ver.sha256[:2] / f"{ver.sha256}_480x300.webp"
        self.assertTrue(webp_path.is_file())

        # storage_governance keeps referenced .webp thumbnails
        dry_stats = estimate_orphan_storage(grace_hours=0)
        self.assertEqual(dry_stats["orphan_thumbnail_count"], 0)
        gc_stats = run_storage_gc(dry_run=False, grace_hours=0)
        self.assertEqual(gc_stats["orphan_thumbnails_deleted"], 0)
        self.assertTrue(webp_path.is_file())

        # Legacy cached .png is still served when .webp is absent
        webp_path.unlink()
        legacy_png = Path(settings.MEDIA_ROOT) / "thumbnails" / ver.sha256[:2] / f"{ver.sha256}_480x300.png"
        legacy_png.write_bytes(rgba_png)
        Path(ver.original_file.path).unlink()
        cached_bytes, cached_ctype = preview_media.render_image_thumbnail(ver.original_file, ".png", sha256=ver.sha256)
        self.assertEqual(cached_ctype, "image/png")
        self.assertEqual(cached_bytes, rgba_png)

        # Fallback to PNG when WEBP encoder raises ValueError/OSError
        legacy_png.unlink()
        rgba_png_2 = _make_image_bytes("PNG", mode="RGBA", size=(90, 60), color=(200, 50, 80, 128))
        _, ver2 = self._create_file_material(
            title="Alpha Fallback PNG",
            filename="alpha2.png",
            content=rgba_png_2,
            ext=".png",
            ctype="image/png",
        )
        real_save = Image.Image.save

        def _fail_webp_save(self_img, fp, format=None, **kwargs):
            if str(format or "").upper() == "WEBP":
                raise ValueError("WEBP disabled")
            return real_save(self_img, fp, format=format, **kwargs)

        with patch.object(Image.Image, "save", new=_fail_webp_save):
            fb_bytes, fb_ctype = preview_media.render_image_thumbnail(ver2.original_file, ".png", sha256=ver2.sha256)
        self.assertEqual(fb_ctype, "image/png")
        self.assertTrue(fb_bytes.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_preview_content_routes_valid_range_to_range_bucket_with_acl_and_caps(self):
        pdf_bytes = _make_pdf_bytes(4)
        mat, _ = self._create_file_material(
            title="Large Range PDF",
            filename="large.pdf",
            content=pdf_bytes,
            ext=".pdf",
            ctype="application/pdf",
        )
        url = reverse("preview_content", args=[mat.pk])

        # Outsider gets 404 even with Range header
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url, HTTP_RANGE="bytes=0-31").status_code, 404)

        self.client.force_login(self.owner)
        with override_settings(PREVIEW_RATE_LIMIT=2, PREVIEW_RANGE_RATE_LIMIT=4, PREVIEW_RATE_WINDOW_SECONDS=60):
            # Exhaust standard preview bucket (limit=2)
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.get(url).status_code, 429)

            # Invalid Range does NOT use range bucket (still hits 429)
            self.assertEqual(self.client.get(url, HTTP_RANGE="bytes=not-a-range").status_code, 429)

            # Valid Range continuation requests use separate range bucket (limit=4)
            for idx in range(4):
                start = idx * 16
                resp = self.client.get(url, HTTP_RANGE=f"bytes={start}-{start + 15}")
                self.assertEqual(resp.status_code, 206)
                self.assertEqual(b"".join(resp.streaming_content), pdf_bytes[start : start + 16])

            # Range bucket also enforces its own strict per-user cap
            blocked_range = self.client.get(url, HTTP_RANGE="bytes=64-79")
            self.assertEqual(blocked_range.status_code, 429)
            self.assertIn("Retry-After", blocked_range)

    def test_material_thumbnail_x_accel_redirect_and_nginx_conf(self):
        rgba_png = _make_image_bytes("PNG", mode="RGBA", size=(100, 80), color=(40, 140, 220, 200))
        mat, ver = self._create_file_material(
            title="Accel Thumb",
            filename="thumb.png",
            content=rgba_png,
            ext=".png",
            ctype="image/png",
        )
        url = reverse("material_thumbnail", args=[mat.pk])
        self.client.force_login(self.owner)

        # 1. USE_X_ACCEL_REDIRECT=True defaults prefix to /internal-files
        with override_settings(NGINX_X_ACCEL_REDIRECT_PREFIX="", USE_X_ACCEL_REDIRECT=True):
            r_accel = self.client.get(url)
            self.assertEqual(r_accel.status_code, 200)
            self.assertEqual(r_accel.content, b"")
            self.assertEqual(r_accel["Content-Type"], "image/webp")
            self.assertEqual(
                r_accel["X-Accel-Redirect"],
                f"/internal-files/thumbnails/{ver.sha256[:2]}/{ver.sha256}_480x300.webp",
            )
            self.assertEqual(r_accel["X-Content-Type-Options"], "nosniff")
            self.assertIn("default-src 'none'", r_accel["Content-Security-Policy"])

            # Cached hit does not invoke render_image_thumbnail or buffer bytes
            with patch("library.views.files.render_image_thumbnail") as spy_render:
                r_cached = self.client.get(url)
            spy_render.assert_not_called()
            self.assertEqual(r_cached.status_code, 200)
            self.assertEqual(r_cached.content, b"")
            self.assertEqual(
                r_cached["X-Accel-Redirect"],
                f"/internal-files/thumbnails/{ver.sha256[:2]}/{ver.sha256}_480x300.webp",
            )

        # 2. NGINX_X_ACCEL_REDIRECT_PREFIX custom prefix works too
        with override_settings(NGINX_X_ACCEL_REDIRECT_PREFIX="/protected-media"):
            r_custom = self.client.get(url)
            self.assertEqual(r_custom.status_code, 200)
            self.assertTrue(r_custom["X-Accel-Redirect"].startswith("/protected-media/thumbnails/"))

        # 3. USE_X_ACCEL_REDIRECT=False falls back to direct bytes response
        with override_settings(NGINX_X_ACCEL_REDIRECT_PREFIX="/internal-files", USE_X_ACCEL_REDIRECT=False):
            r_direct = self.client.get(url)
            self.assertEqual(r_direct.status_code, 200)
            self.assertNotIn("X-Accel-Redirect", r_direct.headers)
            self.assertEqual(r_direct["Content-Type"], "image/webp")
            self.assertTrue(r_direct.content.startswith(b"RIFF"))

        # 4. deploy/nginx.conf /internal-files/ check
        nginx_conf = (Path(settings.BASE_DIR) / "deploy" / "nginx.conf").read_text(encoding="utf-8")
        self.assertIn("location /internal-files/", nginx_conf)
        internal_block = nginx_conf.split("location /internal-files/", 1)[1].split("}", 1)[0]
        self.assertIn("internal;", internal_block)
        self.assertIn("sendfile on;", internal_block)
        self.assertIn("alias /app/data/files/;", internal_block)
        self.assertNotIn("add_header Cache-Control", internal_block)


class BatchNotesExportAndCitationsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.author = User.objects.create_user(username="m3w2_author", password="Password123!")
        self.peer = User.objects.create_user(username="m3w2_peer", password="Password123!")
        self.outsider = User.objects.create_user(username="m3w2_other", password="Password123!")
        self.ops_admin = User.objects.create_user(username="m3w2_ops", password="Password123!", is_staff=True)
        UserAccountState.objects.create(
            user=self.ops_admin,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
            must_change_password=False,
        )

        self.grp_shared = ArchiveGroup.objects.create(name="Shared Lab", is_public=False)
        self.grp_shared.members.add(self.author, self.peer)
        self.grp_secret = ArchiveGroup.objects.create(
            name="Secret Lab", is_public=False, sensitivity=ArchiveGroup.Sensitivity.SECRET
        )
        self.grp_secret.members.add(self.author)

        self.folder_shared = Folder.objects.create(group=self.grp_shared, name="Papers", created_by=self.author)
        self.journal = Journal.objects.create(
            name="IEEE Transactions on Evolutionary Computation",
            abbreviation="TEVC",
            cas_partition="1区",
            ccf_rank="A",
            impact_factor=11.7,
            issn="1089-778X",
            is_active=True,
        )

        self.col_shared = MaterialCollection.objects.create(name="Shared Reading List", created_by=self.author)
        self.col_shared.groups.add(self.grp_shared)
        self.col_secret = MaterialCollection.objects.create(name="Secret Reading List", created_by=self.author)
        self.col_secret.groups.add(self.grp_secret)

        self.pubs: list[Material] = []
        for idx in range(20):
            mat = Material.objects.create(
                title=f"Swarm Routing Paper {idx:02d}",
                description=f"Abstract for paper {idx}.",
                tags="uav, optimization",
                record_type=Material.RecordType.PUBLICATION,
                folder=self.folder_shared,
                uploaded_by=self.author,
            )
            mat.groups.add(self.grp_shared)
            PublicationMetadata.objects.create(
                material=mat,
                authors="Chao Peng, Alice Zhang",
                author_role=PublicationMetadata.AuthorRole.FIRST,
                corresponding_authors="Alice Zhang",
                publication_year=2024,
                publication_date=datetime.date(2024, 5, (idx % 28) + 1),
                journal=self.journal,
                volume="28",
                issue="3",
                pages=f"{100 + idx}-{115 + idx}",
                doi=f"10.1109/TEVC.2024.{1000 + idx}",
                url=f"https://example.org/p/{idx}",
                citation_key=f"peng2024_{idx}",
            )
            CollectionItem.objects.create(
                collection=self.col_shared,
                material=mat,
                position=idx,
                curator_note=f"Visible note {idx}",
            )
            CollectionItem.objects.create(
                collection=self.col_secret,
                material=mat,
                position=idx,
                curator_note=f"SECRET_NOTE_{idx}",
            )
            root_ann = MaterialAnnotation.objects.create(
                material=mat,
                version_number=1,
                location_hint=f"p.{idx + 1}",
                body=f"Root annotation {idx}",
                author=self.author,
            )
            MaterialAnnotation.objects.create(
                material=mat,
                parent=root_ann,
                version_number=1,
                body=f"Reply annotation {idx}",
                author=self.peer,
            )
            self.pubs.append(mat)

        self.secret_mat = Material.objects.create(
            title="Classified Project Paper",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.author,
        )
        self.secret_mat.groups.add(self.grp_secret)
        PublicationMetadata.objects.create(
            material=self.secret_mat,
            authors="Secret Author",
            publication_year=2025,
            doi="10.9999/secret.1",
        )

    def test_batch_notes_markdown_parity_and_constant_sql_queries(self):
        # 1. Byte-for-byte parity with build_material_notes_markdown
        sample_mats = [self.pubs[0], self.pubs[5], self.pubs[19], self.secret_mat]
        batch_map = exports_service.build_materials_notes_markdown_batch(sample_mats, self.peer)
        self.assertNotIn(self.secret_mat.pk, batch_map)
        for mat in sample_mats[:3]:
            single_md = exports_service.build_material_notes_markdown(mat, self.peer)
            self.assertEqual(batch_map[mat.pk], single_md)
            self.assertIn("Visible note", batch_map[mat.pk])
            self.assertNotIn("SECRET_NOTE", batch_map[mat.pk])
            self.assertIn("Reply annotation", batch_map[mat.pk])

        # 2. Constant SQL query count: 5 vs 20 materials in batch helper
        with CaptureQueriesContext(connection) as q5_ctx:
            res5 = exports_service.build_materials_notes_markdown_batch(self.pubs[:5], self.peer)
        with CaptureQueriesContext(connection) as q20_ctx:
            res20 = exports_service.build_materials_notes_markdown_batch(self.pubs[:20], self.peer)
        self.assertEqual(len(res5), 5)
        self.assertEqual(len(res20), 20)
        self.assertEqual(len(q20_ctx), len(q5_ctx))

        # 3. Constant SQL query count in Web bulk_export_notes (5 vs 20)
        self.client.force_login(self.peer)
        pub_url = reverse("publications")
        with CaptureQueriesContext(connection) as web_q5:
            r5 = self.client.post(
                pub_url,
                {"action": "bulk_export_notes", "material_ids": [str(m.pk) for m in self.pubs[:5]]},
            )
        with CaptureQueriesContext(connection) as web_q20:
            r20 = self.client.post(
                pub_url,
                {"action": "bulk_export_notes", "material_ids": [str(m.pk) for m in self.pubs[:20]]},
            )
        self.assertEqual(r5.status_code, 200)
        self.assertEqual(r20.status_code, 200)
        self.assertEqual(len(web_q20), len(web_q5))

        # 4. Constant SQL query count in build_configured_compilation_bundle(include_notes=True)
        with CaptureQueriesContext(connection) as comp_q5:
            out5, stats5 = publication_compile.build_configured_compilation_bundle(
                self.pubs[:5], user=self.peer, include_pdfs=False, include_notes=True
            )
        out5.close()
        with CaptureQueriesContext(connection) as comp_q20:
            out20, stats20 = publication_compile.build_configured_compilation_bundle(
                self.pubs[:20], user=self.peer, include_pdfs=False, include_notes=True
            )
        try:
            self.assertEqual(stats5["item_count"], 5)
            self.assertEqual(stats20["item_count"], 20)
            self.assertEqual(len(comp_q20), len(comp_q5))
            with zipfile.ZipFile(out20, "r") as zf:
                notes_md = zf.read("NOTES.md").decode("utf-8")
                self.assertIn("Swarm Routing Paper 19", notes_md)
                self.assertNotIn("SECRET_NOTE", notes_md)
        finally:
            out20.close()

    def test_build_compilation_bundle_forwarding_proxy_preserves_hooks_and_15_col_headers(self):
        with patch.object(exports_service, "build_folder_bibtex", wraps=exports_service.build_folder_bibtex) as bib_spy:
            out, stats = exports_service.build_compilation_bundle(
                self.pubs[:2],
                user=self.peer,
                title="Proxy Bundle",
            )
        try:
            bib_spy.assert_called_once()
            self.assertEqual(stats["item_count"], 2)
            with zipfile.ZipFile(out, "r") as zf:
                wb = load_workbook(io.BytesIO(zf.read("summary.xlsx")), read_only=True)
                try:
                    header_row = next(wb["成果明细"].iter_rows(min_row=1, max_row=1, values_only=True))
                finally:
                    wb.close()
            self.assertEqual(list(header_row[:15]), exports_service.HEADERS)
        finally:
            out.close()

    def test_publications_citations_endpoint_acl_and_formats(self):
        url = reverse("publications_citations")

        # Unauthenticated redirects to login
        self.assertEqual(self.client.get(url, {"material_id": self.pubs[0].pk}).status_code, 302)

        # Restricted security role gets 404
        self.client.force_login(self.ops_admin)
        self.assertEqual(self.client.get(url, {"material_id": self.pubs[0].pk}).status_code, 404)

        # Outsider gets 404 on single material_id and empty items on unauthorized batch ids
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url, {"material_id": self.pubs[0].pk}).status_code, 404)
        r_outsider_batch = self.client.get(url, {"ids": f"{self.pubs[0].pk},{self.secret_mat.pk}"})
        self.assertEqual(r_outsider_batch.status_code, 200)
        self.assertEqual(r_outsider_batch.json()["items"], [])
        self.assertEqual(r_outsider_batch.json()["combined"], "")

        # Authorized peer: single material_id with format=all
        self.client.force_login(self.peer)
        r_single = self.client.get(url, {"material_id": self.pubs[0].pk})
        self.assertEqual(r_single.status_code, 200)
        payload = r_single.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["format"], "all")
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(
            set(payload["items"][0]["citations"].keys()),
            {"bibtex", "gbt7714", "apa", "ieee", "ris", "csljson"},
        )
        self.assertIsInstance(payload["items"][0]["citations"]["csljson"], str)
        parsed_csl = json.loads(payload["items"][0]["citations"]["csljson"])
        self.assertEqual(parsed_csl["title"], "Swarm Routing Paper 00")

        # Authorized peer cannot view secret material via single material_id (404)
        self.assertEqual(self.client.get(url, {"material_id": self.secret_mat.pk}).status_code, 404)

        # Batch ids (comma-separated + repeated) silently omits secret_mat
        r_batch = self.client.get(
            url,
            {
                "ids": [f"{self.pubs[0].pk},{self.secret_mat.pk}", str(self.pubs[1].pk)],
                "format": "bibtex",
            },
        )
        self.assertEqual(r_batch.status_code, 200)
        batch_data = r_batch.json()
        self.assertEqual([item["id"] for item in batch_data["items"]], [self.pubs[0].pk, self.pubs[1].pk])
        self.assertIn("peng2024_0", batch_data["combined"])
        self.assertIn("peng2024_1", batch_data["combined"])
        self.assertIn("\n\n", batch_data["combined"])

        # csljson combined is valid JSON array
        r_csl = self.client.get(url, {"ids": f"{self.pubs[0].pk},{self.pubs[1].pk}", "format": "csljson"})
        self.assertEqual(r_csl.status_code, 200)
        csl_arr = json.loads(r_csl.json()["combined"])
        self.assertEqual(len(csl_arr), 2)

        # gbt alias maps cleanly to gbt7714
        r_gbt = self.client.get(url, {"ids": str(self.pubs[0].pk), "format": "gbt"})
        self.assertEqual(r_gbt.status_code, 200)
        self.assertEqual(r_gbt.json()["format"], "gbt7714")
        self.assertIn("Swarm Routing Paper 00[J].", r_gbt.json()["combined"])

        # Invalid format returns 400
        self.assertEqual(self.client.get(url, {"ids": str(self.pubs[0].pk), "format": "yaml"}).status_code, 400)
