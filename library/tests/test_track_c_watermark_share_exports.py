import hashlib
import io
import json
from pathlib import Path
import tempfile
import zipfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image
from pypdf import PdfReader, PdfWriter

from library.models import (
    ArchiveGroup,
    CollectionItem,
    Folder,
    Journal,
    Material,
    MaterialCollection,
    MaterialVersion,
    PublicationMetadata,
    UserAccountState,
)
from library.services.exports import (
    PRECOMPRESSED_ZIP_EXTENSIONS,
    build_collection_zip,
    build_compilation_bundle,
    build_folder_archive_zip,
)
from library.services.shares import create_external_share_link
from library.services.watermark import (
    EncryptedPdfWatermarkError,
    apply_pdf_watermark,
    apply_pdf_watermark_to_file,
    get_or_build_watermarked_pdf_file,
    prune_watermark_disk_cache,
)

User = get_user_model()


def _make_pdf_bytes(*, pages: int = 1, user_password: str = "", owner_password: str = "") -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    if user_password or owner_password:
        writer.encrypt(user_password, owner_password or user_password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_multipage_tiff_bytes(page_count: int = 2) -> bytes:
    frames = [Image.new("RGB", (32, 32), color=(40 * (idx + 1), 80, 140)) for idx in range(page_count)]
    buf = io.BytesIO()
    frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    return buf.getvalue()


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color=(15, 110, 180)).save(buf, format="PNG")
    return buf.getvalue()


class TrackCWatermarkUnitTests(TestCase):
    def test_ascii_vector_and_cjk_shared_xobject_reuse_across_multipage_pdf(self):
        raw_1p = _make_pdf_bytes(pages=1)
        raw_20p = _make_pdf_bytes(pages=20)

        # ASCII watermark uses pure vector Form XObject (zero /Image XObjects), shared once
        ascii_20p = apply_pdf_watermark(raw_20p, username="alice_researcher")
        reader_ascii = PdfReader(io.BytesIO(ascii_20p))
        self.assertEqual(len(reader_ascii.pages), 20)
        wm_refs = {
            (
                page["/Resources"]["/XObject"].raw_get("/Wm").idnum,
                page["/Resources"]["/XObject"].raw_get("/Wm").generation,
            )
            for page in reader_ascii.pages
        }
        self.assertEqual(len(wm_refs), 1)
        wm_form = reader_ascii.pages[0]["/Resources"]["/XObject"]["/Wm"].get_object()
        self.assertEqual(wm_form["/Subtype"], "/Form")
        self.assertNotIn("/XObject", wm_form.get("/Resources", {}))
        self.assertIn("/Font", wm_form["/Resources"])

        # Non-ASCII / CJK watermark embeds ONE shared Image + SMask + Form XObject across all 20 pages
        cjk_1p = apply_pdf_watermark(raw_1p, username="张博士")
        cjk_20p = apply_pdf_watermark(raw_20p, username="张博士")
        reader_cjk = PdfReader(io.BytesIO(cjk_20p))
        self.assertEqual(len(reader_cjk.pages), 20)
        cjk_wm_refs = {
            (
                page["/Resources"]["/XObject"].raw_get("/Wm").idnum,
                page["/Resources"]["/XObject"].raw_get("/Wm").generation,
            )
            for page in reader_cjk.pages
        }
        cjk_img_refs = {
            (
                page["/Resources"]["/XObject"]["/Wm"]["/Resources"]["/XObject"].raw_get("/Im1").idnum,
                page["/Resources"]["/XObject"]["/Wm"]["/Resources"]["/XObject"].raw_get("/Im1").generation,
            )
            for page in reader_cjk.pages
        }
        self.assertEqual(len(cjk_wm_refs), 1)
        self.assertEqual(len(cjk_img_refs), 1)
        # O(1) stamp tile scaling: 20 pages shouldn't multiply the image byte footprint by 20x
        self.assertLess(len(cjk_20p), len(cjk_1p) + 8192)

    def test_encrypted_pdf_owner_only_succeeds_and_user_password_raises(self):
        owner_only = _make_pdf_bytes(pages=1, user_password="", owner_password="owner-secret")
        out = apply_pdf_watermark(owner_only, username="bob")
        self.assertTrue(out.startswith(b"%PDF-"))

        user_locked = _make_pdf_bytes(pages=1, user_password="user-secret", owner_password="owner-secret")
        with self.assertRaises(EncryptedPdfWatermarkError):
            apply_pdf_watermark(user_locked, username="bob")

        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "locked.pdf"
            dst = Path(tmpdir) / "out.pdf"
            src.write_bytes(user_locked)
            with self.assertRaises(EncryptedPdfWatermarkError):
                apply_pdf_watermark_to_file(src, dst, username="bob")
            self.assertFalse(dst.exists())

    def test_disk_cache_hit_identity_isolation_and_prune(self):
        raw_pdf = _make_pdf_bytes(pages=2)
        sha = hashlib.sha256(raw_pdf).hexdigest()
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=Path(tmpdir)):
            src = Path(tmpdir) / "source.pdf"
            src.write_bytes(raw_pdf)

            p_user_1 = get_or_build_watermarked_pdf_file(
                src,
                file_sha256=sha,
                watermark_identity="user:1:alice",
                username="alice",
                request_id="req-111",
            )
            p_user_2 = get_or_build_watermarked_pdf_file(
                src,
                file_sha256=sha,
                watermark_identity="user:1:alice",
                username="alice",
                request_id="req-222",
            )
            p_share = get_or_build_watermarked_pdf_file(
                src,
                file_sha256=sha,
                watermark_identity="share:9:ti_shr_abc",
                username="share:ti_shr_abc",
                request_id="req-333",
            )
            self.assertEqual(p_user_1, p_user_2)
            self.assertNotEqual(p_user_1, p_share)
            self.assertEqual(p_user_1.parent, Path(tmpdir) / "_watermark_cache")
            self.assertEqual(p_user_1.read_bytes(), p_user_2.read_bytes())

            # Size-based eviction keeps at most max_bytes
            stats_size = prune_watermark_disk_cache(ttl_seconds=300, max_bytes=p_user_1.stat().st_size)
            self.assertEqual(stats_size["removed_files"], 1)
            self.assertGreater(stats_size["reclaimed_bytes"], 0)

            # TTL=0 evicts remaining cached PDF
            stats_ttl = prune_watermark_disk_cache(ttl_seconds=0, max_bytes=1024 * 1024)
            self.assertEqual(stats_ttl["removed_files"], 1)


class TrackCStreamingRangeShareAndExportTests(TestCase):
    def setUp(self):
        cache.clear()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=Path(self._tmpdir.name))
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.owner = User.objects.create_user(username="trackc_owner", password="Password123!")
        UserAccountState.objects.create(user=self.owner, must_change_password=False)

        self.conf_group = ArchiveGroup.objects.create(
            name="TrackC Conf Group",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.CONFIDENTIAL,
            allow_external_share=True,
        )
        self.conf_group.members.add(self.owner)
        self.conf_group.managers.add(self.owner)

        self.pub_group = ArchiveGroup.objects.create(
            name="TrackC Public Group",
            is_active=True,
            sensitivity=ArchiveGroup.Sensitivity.INTERNAL,
            allow_external_share=True,
        )
        self.pub_group.members.add(self.owner)
        self.pub_group.managers.add(self.owner)

        self.folder = Folder.objects.create(group=self.conf_group, name="ConfFolder", created_by=self.owner)
        self.journal = Journal.objects.create(name="IEEE TrackC", cas_partition="1区", ccf_rank="A")

    def tearDown(self):
        cache.clear()

    def _create_material(self, *, group, folder=None, title, filename, content, is_pub=False):
        mat = Material.objects.create(
            title=title,
            uploaded_by=self.owner,
            folder=folder,
            record_type=Material.RecordType.PUBLICATION if is_pub else Material.RecordType.MATERIAL,
        )
        mat.groups.add(group)
        if is_pub:
            PublicationMetadata.objects.create(
                material=mat,
                authors="Alice Smith",
                journal=self.journal,
                journal_name=self.journal.name,
                publication_year=2026,
            )
        ext = Path(filename).suffix.lower()
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile(filename, content, content_type="application/octet-stream"),
            original_name=filename,
            extension=ext,
            file_size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            status=MaterialVersion.Status.READY,
            created_by=self.owner,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_watermarked_pdf_range_206_416_and_headers_on_web_and_share(self):
        pdf_bytes = _make_pdf_bytes(pages=3)
        mat, _ = self._create_material(
            group=self.conf_group,
            folder=self.folder,
            title="Ranged Conf PDF",
            filename="ranged.pdf",
            content=pdf_bytes,
        )
        self.client.force_login(self.owner)

        with override_settings(NGINX_X_ACCEL_REDIRECT_PREFIX="/internal-files"):
            full = self.client.get(reverse("preview_content", args=[mat.pk]))
            self.assertEqual(full.status_code, 200)
            self.assertEqual(full["Accept-Ranges"], "bytes")
            self.assertEqual(full["X-Watermark-Applied"], "1")
            self.assertEqual(full["X-Content-Type-Options"], "nosniff")
            self.assertIn("no-store", full["Cache-Control"])
            self.assertNotIn("ETag", full.headers)
            self.assertNotIn("X-Accel-Redirect", full.headers)
            full_bytes = b"".join(full.streaming_content)
            self.assertTrue(full_bytes.startswith(b"%PDF-"))

            part = self.client.get(reverse("preview_content", args=[mat.pk]), HTTP_RANGE="bytes=0-31")
            self.assertEqual(part.status_code, 206)
            self.assertEqual(part["Accept-Ranges"], "bytes")
            self.assertEqual(part["X-Watermark-Applied"], "1")
            self.assertEqual(part["Content-Range"], f"bytes 0-31/{len(full_bytes)}")
            self.assertNotIn("ETag", part.headers)
            self.assertNotIn("X-Accel-Redirect", part.headers)
            self.assertEqual(b"".join(part.streaming_content), full_bytes[:32])

            invalid = self.client.get(
                reverse("preview_content", args=[mat.pk]),
                HTTP_RANGE=f"bytes={len(full_bytes) + 100}-",
            )
            self.assertEqual(invalid.status_code, 416)
            self.assertEqual(invalid["Content-Range"], f"bytes */{len(full_bytes)}")
            self.assertNotIn("ETag", invalid.headers)

        # Public share watermarked PDF streaming Range + headers
        _, raw_tok = create_external_share_link(material=mat, created_by=self.owner, allow_download=True)
        share_url = reverse("share_public", args=[raw_tok])
        anon = Client()
        with override_settings(NGINX_X_ACCEL_REDIRECT_PREFIX="/internal-files"):
            s_full = anon.get(f"{share_url}?preview=1")
            self.assertEqual(s_full.status_code, 200)
            self.assertEqual(s_full["Accept-Ranges"], "bytes")
            self.assertEqual(s_full["X-Watermark-Applied"], "1")
            self.assertNotIn("ETag", s_full.headers)
            self.assertNotIn("X-Accel-Redirect", s_full.headers)
            self.assertIn("default-src 'none'", s_full["Content-Security-Policy"])
            s_bytes = b"".join(s_full.streaming_content)

            s_part = anon.get(f"{share_url}?preview=1", HTTP_RANGE="bytes=0-15")
            self.assertEqual(s_part.status_code, 206)
            self.assertEqual(s_part["Content-Range"], f"bytes 0-15/{len(s_bytes)}")
            self.assertEqual(b"".join(s_part.streaming_content), s_bytes[:16])

    def test_unwatermarked_share_file_uses_x_accel_or_range_and_etag(self):
        png_bytes = _make_png_bytes()
        mat, _ = self._create_material(
            group=self.pub_group,
            title="Public Share PNG",
            filename="figure.png",
            content=png_bytes,
        )
        _, raw_tok = create_external_share_link(material=mat, created_by=self.owner, allow_download=True)
        share_url = reverse("share_public", args=[raw_tok])
        anon = Client()

        # Without X-Accel-Redirect: ETag + Range 206 + sandbox CSP
        r_full = anon.get(f"{share_url}?preview=1")
        self.assertEqual(r_full.status_code, 200)
        self.assertIn("ETag", r_full.headers)
        self.assertEqual(r_full["Accept-Ranges"], "bytes")
        self.assertIn("default-src 'none'", r_full["Content-Security-Policy"])
        self.assertEqual(b"".join(r_full.streaming_content), png_bytes)

        r_part = anon.get(f"{share_url}?preview=1", HTTP_RANGE="bytes=0-7")
        self.assertEqual(r_part.status_code, 206)
        self.assertEqual(b"".join(r_part.streaming_content), png_bytes[:8])

        # With NGINX_X_ACCEL_REDIRECT_PREFIX: emits X-Accel-Redirect + ETag
        with override_settings(NGINX_X_ACCEL_REDIRECT_PREFIX="/internal-files"):
            r_accel = anon.get(f"{share_url}?preview=1")
            self.assertEqual(r_accel.status_code, 200)
            self.assertIn("X-Accel-Redirect", r_accel.headers)
            self.assertTrue(r_accel["X-Accel-Redirect"].startswith("/internal-files/"))
            self.assertIn("ETag", r_accel.headers)

    def test_share_public_embedded_preview_allow_download_false_max_views_1_tiff_and_csp(self):
        # 1. PDF share with allow_download=False -> embedded preview stage, no download link, strict CSP
        pdf_mat, _ = self._create_material(
            group=self.conf_group,
            folder=self.folder,
            title="Shared Embedded PDF",
            filename="embedded.pdf",
            content=_make_pdf_bytes(pages=2),
        )
        _, tok_pdf = create_external_share_link(material=pdf_mat, created_by=self.owner, allow_download=False)
        anon = Client()
        r_pdf_page = anon.get(reverse("share_public", args=[tok_pdf]))
        self.assertEqual(r_pdf_page.status_code, 200)
        html_pdf = r_pdf_page.content.decode("utf-8")
        self.assertIn("data-pdf-viewer", html_pdf)
        self.assertIn('data-page-matches-url=""', html_pdf)
        self.assertIn('data-can-annotate="0"', html_pdf)
        self.assertIn("teaminfo-pdf-viewer.mjs", html_pdf)
        self.assertIn("detail.css", html_pdf)
        self.assertIn("data-pdf-fallback", html_pdf)
        self.assertNotIn("?download=1", html_pdf)
        self.assertNotIn('href=""', html_pdf)
        self.assertNotRegex(html_pdf, r"\sstyle\s*=")
        self.assertNotRegex(html_pdf, r"\son[a-z]+\s*=")
        self.assertIn("script-src 'self' 'nonce-", r_pdf_page["Content-Security-Policy"])

        # 2. Markdown share loads katex scripts
        md_mat, _ = self._create_material(
            group=self.pub_group,
            title="Shared Markdown",
            filename="notes.md",
            content=b"# Title\n\n$E = mc^2$\n",
        )
        _, tok_md = create_external_share_link(material=md_mat, created_by=self.owner, allow_download=False)
        r_md = anon.get(reverse("share_public", args=[tok_md]))
        self.assertEqual(r_md.status_code, 200)
        html_md = r_md.content.decode("utf-8")
        self.assertIn("markdown-preview prose", html_md)
        self.assertIn("katex.min.js", html_md)
        self.assertIn("katex-render.js", html_md)

        # 3. ZIP share hides login-only member action routes
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("readme.txt", "hello share")
        zip_mat, _ = self._create_material(
            group=self.pub_group,
            title="Shared Archive",
            filename="bundle.zip",
            content=zip_buf.getvalue(),
        )
        _, tok_zip = create_external_share_link(material=zip_mat, created_by=self.owner, allow_download=True)
        r_zip = anon.get(reverse("share_public", args=[tok_zip]))
        self.assertEqual(r_zip.status_code, 200)
        html_zip = r_zip.content.decode("utf-8")
        self.assertIn("zip-preview-table", html_zip)
        self.assertIn("readme.txt", html_zip)
        self.assertNotIn("zip-entries", html_zip)

        # 4. Multi-page TIFF share with max_views=1 preserves active_grant across ?tiff_page=2 and ?preview=1&page=2
        tiff_mat, _ = self._create_material(
            group=self.pub_group,
            title="Shared Multi-TIFF",
            filename="scan.tiff",
            content=_make_multipage_tiff_bytes(3),
        )
        link_tiff, tok_tiff = create_external_share_link(
            material=tiff_mat,
            created_by=self.owner,
            max_views=1,
            allow_download=False,
        )
        tiff_url = reverse("share_public", args=[tok_tiff])
        s_tiff = Client()
        r_t1 = s_tiff.get(tiff_url)
        self.assertEqual(r_t1.status_code, 200)
        self.assertIn("?preview=1&amp;page=1", r_t1.content.decode("utf-8"))
        link_tiff.refresh_from_db()
        self.assertEqual(link_tiff.view_count, 1)

        r_t2 = s_tiff.get(f"{tiff_url}?tiff_page=2")
        self.assertEqual(r_t2.status_code, 200)
        self.assertIn("?preview=1&amp;page=2", r_t2.content.decode("utf-8"))
        link_tiff.refresh_from_db()
        self.assertEqual(link_tiff.view_count, 1)

        r_img2 = s_tiff.get(f"{tiff_url}?preview=1&page=2")
        self.assertEqual(r_img2.status_code, 200)
        self.assertEqual(r_img2["Content-Type"], "image/png")
        self.assertTrue(r_img2.content.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_zip_compression_types_and_encrypted_pdf_skip_across_all_exporters(self):
        normal_pdf = _make_pdf_bytes(pages=1)
        locked_pdf = _make_pdf_bytes(pages=1, user_password="secret", owner_password="owner")
        png_bytes = _make_png_bytes()
        text_bytes = b"Experiment log line 1\n" * 10

        mat_pdf_ok, _ = self._create_material(
            group=self.conf_group,
            folder=self.folder,
            title="Normal Conf Pub",
            filename="normal.pdf",
            content=normal_pdf,
            is_pub=True,
        )
        mat_pdf_locked, _ = self._create_material(
            group=self.conf_group,
            folder=self.folder,
            title="Locked Encrypted Pub",
            filename="locked.pdf",
            content=locked_pdf,
            is_pub=True,
        )
        mat_png, _ = self._create_material(
            group=self.conf_group,
            folder=self.folder,
            title="Figure PNG",
            filename="chart.png",
            content=png_bytes,
            is_pub=True,
        )
        mat_txt, _ = self._create_material(
            group=self.conf_group,
            folder=self.folder,
            title="Text Log",
            filename="notes.txt",
            content=text_bytes,
            is_pub=True,
        )

        # 1. build_collection_zip: ZIP_STORED for precompressed, ZIP_DEFLATED for text/manifests, encrypted PDF skipped
        col = MaterialCollection.objects.create(name="TrackC Col", created_by=self.owner)
        col.groups.add(self.conf_group)
        for pos, mat in enumerate((mat_pdf_ok, mat_pdf_locked, mat_png, mat_txt), start=1):
            CollectionItem.objects.create(collection=col, material=mat, position=pos, added_by=self.owner)

        col_out, col_items = build_collection_zip(col, self.owner)
        with col_out, zipfile.ZipFile(col_out, "r") as zf:
            infos = {info.filename: info for info in zf.infolist()}
            self.assertIn("README_SKIPPED.txt", infos)
            self.assertIn("Locked Encrypted Pub", zf.read("README_SKIPPED.txt").decode("utf-8"))
            self.assertIn("Locked Encrypted Pub", zf.read("INDEX.md").decode("utf-8"))
            self.assertEqual(infos["INDEX.md"].compress_type, zipfile.ZIP_DEFLATED)
            self.assertEqual(infos["MANIFEST.json"].compress_type, zipfile.ZIP_DEFLATED)
            self.assertEqual(infos["references.bib"].compress_type, zipfile.ZIP_DEFLATED)

            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertEqual(manifest["material_count"], 3)
            self.assertEqual(len(manifest["materials"]), 3)
            self.assertEqual(len(manifest["skipped_files"]), 1)
            self.assertEqual(len(col_items), 3)

            exported_names = [n for n in infos if n.startswith("files/")]
            self.assertFalse(any("locked.pdf" in n for n in exported_names))
            for name in exported_names:
                ext = Path(name).suffix.lower()
                expected = zipfile.ZIP_STORED if ext in PRECOMPRESSED_ZIP_EXTENSIONS else zipfile.ZIP_DEFLATED
                self.assertEqual(infos[name].compress_type, expected, f"Wrong compress_type for {name}")
                if ext == ".pdf":
                    self.assertNotEqual(zf.read(name), normal_pdf)

        # 2. build_compilation_bundle: ZIP_STORED for attachments, skipped encrypted PDF not counted in attachment_count
        comp_out, stats = build_compilation_bundle(
            [mat_pdf_ok, mat_pdf_locked, mat_png, mat_txt],
            user=self.owner,
            title="TrackC Compilation",
        )
        with comp_out, zipfile.ZipFile(comp_out, "r") as zf:
            infos = {info.filename: info for info in zf.infolist()}
            self.assertEqual(stats["item_count"], 4)
            self.assertEqual(stats["attachment_count"], 3)
            self.assertIn("README_SKIPPED.txt", infos)
            report_md = zf.read("REPORT.md").decode("utf-8")
            self.assertIn("已跳过（加密 PDF 无法嵌入水印）", report_md)
            self.assertEqual(infos["REPORT.md"].compress_type, zipfile.ZIP_DEFLATED)
            self.assertEqual(infos["summary.xlsx"].compress_type, zipfile.ZIP_DEFLATED)
            for name in infos:
                if name.startswith("attachments/"):
                    ext = Path(name).suffix.lower()
                    expected = zipfile.ZIP_STORED if ext in PRECOMPRESSED_ZIP_EXTENSIONS else zipfile.ZIP_DEFLATED
                    self.assertEqual(infos[name].compress_type, expected)

        # 3. build_folder_archive_zip (with manifest & bib)
        fld_out, fld_items = build_folder_archive_zip(
            self.owner,
            self.folder,
            include_manifest=True,
            include_bib=True,
        )
        with fld_out, zipfile.ZipFile(fld_out, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("README_SKIPPED.txt", names)
            self.assertFalse(any("locked.pdf" in n for n in names))
            self.assertTrue(any("normal.pdf" in n for n in names))
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertEqual(manifest["material_count"], 3)
            self.assertEqual(len(fld_items), 3)
            self.assertEqual(len(manifest["skipped_files"]), 1)

        # 4. folder_download view (without manifest/bib)
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("folder_download", args=[self.folder.pk]))
        self.assertEqual(resp.status_code, 200)
        zip_bytes = b"".join(resp.streaming_content)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("README_SKIPPED.txt", names)
            self.assertFalse(any("locked.pdf" in n for n in names))
            norm_entry = next(n for n in names if n.endswith("normal.pdf"))
            self.assertNotEqual(zf.read(norm_entry), normal_pdf)
