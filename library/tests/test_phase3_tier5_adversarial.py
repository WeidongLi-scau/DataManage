from html.parser import HTMLParser
import io
from pathlib import Path
import struct
import tempfile
from unittest.mock import patch
import zipfile
import zlib

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from library.models import ArchiveGroup, Folder, Material, MaterialVersion, UploadBatchItem, UserAccountState
from library.services.preview import validate_image_stream
from library.services.tasks import _is_docx, _is_office_archive, process_version
from library.services.uploads import create_version
from library.templatetags.library_extras import friendly_error


class _InlineMarkupInspector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inline_style_tags = 0
        self.style_attrs = []
        self.event_attrs = []
        self.unnonced_inline_scripts = []
        self._in_script = False
        self._script_has_src = False
        self._script_type = ""
        self._script_nonce = ""
        self._script_buf = []

    def handle_starttag(self, tag, attrs):
        tag_l = tag.lower()
        if tag_l == "style":
            self.inline_style_tags += 1
        attr_map = {}
        for k, v in attrs:
            kl = k.lower()
            attr_map[kl] = v or ""
            if kl == "style":
                self.style_attrs.append(tag_l)
            if kl.startswith("on"):
                self.event_attrs.append((tag_l, kl))
        if tag_l == "script":
            self._in_script = True
            self._script_has_src = "src" in attr_map
            self._script_type = attr_map.get("type", "").strip().lower()
            self._script_nonce = attr_map.get("nonce", "")
            self._script_buf = []

    def handle_data(self, data):
        if self._in_script:
            self._script_buf.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self._in_script:
            body = "".join(self._script_buf).strip()
            if not self._script_has_src and body and self._script_type != "application/json" and not self._script_nonce:
                self.unnonced_inline_scripts.append(body[:80])
            self._in_script = False


def _build_header_spoofed_office_zip(
    entry_name: str,
    payload: bytes,
    *,
    compression: int = zipfile.ZIP_DEFLATED,
    spoofed_file_size: int = 10,
    forge_crc: bool = False,
) -> bytes:
    """Create a real zip whose local header and central directory lie about file_size."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        zf.writestr(entry_name, payload)
    raw = bytearray(buf.getvalue())

    c_idx = raw.rfind(b"PK\x01\x02")
    assert c_idx != -1
    assert raw[0:4] == b"PK\x03\x04"

    packed_size = struct.pack("<I", spoofed_file_size)
    raw[22:26] = packed_size
    raw[c_idx + 24 : c_idx + 28] = packed_size

    if forge_crc:
        fake_crc = struct.pack("<I", zlib.crc32(payload[:spoofed_file_size]) & 0xFFFFFFFF)
        raw[14:18] = fake_crc
        raw[c_idx + 16 : c_idx + 20] = fake_crc

    return bytes(raw)


class Phase3Tier5AdversarialTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.staff = User.objects.create_user(
            "t5_p3_staff",
            password="StrongPassword!123",
            is_staff=True,
            is_superuser=True,
            first_name="明",
            last_name="张",
        )
        UserAccountState.objects.create(user=cls.staff, must_change_password=False)

        cls.member = User.objects.create_user(
            "t5_p3_member",
            password="StrongPassword!123",
            first_name="华",
            last_name="李",
        )
        UserAccountState.objects.create(user=cls.member, must_change_password=False)

        cls.group = ArchiveGroup.objects.create(name="Tier5 Adversarial Group")
        cls.group.members.add(cls.staff, cls.member)
        cls.group.managers.add(cls.staff)
        cls.folder = Folder.objects.create(group=cls.group, name="Adversarial Folder", created_by=cls.staff)

    def _create_material(self, *, title, filename, content, content_type="application/octet-stream"):
        material = Material.objects.create(
            title=title,
            uploaded_by=self.staff,
            folder=self.folder,
        )
        material.groups.add(self.group)
        version = create_version(
            material=material,
            uploaded_file=SimpleUploadedFile(filename, content, content_type=content_type),
            user=self.staff,
            version_number=1,
        )
        material.current_version = version
        material.save(update_fields=["current_version"])
        return material, version

    # ------------------------------------------------------------------
    # Gap 2: Custom CSRF_FAILURE_VIEW compliant with StrictCSPMiddleware
    # ------------------------------------------------------------------
    def test_csrf_failure_view_debug_false_strict_csp_zero_inline_style(self):
        self.assertEqual(settings.CSRF_FAILURE_VIEW, "library.views.system.csrf_failure")

        with override_settings(DEBUG=False, ALLOWED_HOSTS=["testserver"]):
            # Unauthenticated POST missing CSRF token
            anon_client = Client(enforce_csrf_checks=True)
            resp = anon_client.post(reverse("system_reindex_search"))
            self.assertEqual(resp.status_code, 403)

            csp = resp.get("Content-Security-Policy", "")
            self.assertIn("script-src 'self' 'nonce-", csp)
            self.assertIn("style-src 'self'", csp)
            self.assertNotIn("style-src 'self' 'nonce-", csp)
            self.assertNotIn("'unsafe-inline'", csp)
            self.assertEqual(resp.get("Referrer-Policy"), "same-origin")
            self.assertEqual(resp.get("Cross-Origin-Opener-Policy"), "same-origin")
            self.assertEqual(resp.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(resp.get("X-Frame-Options"), "SAMEORIGIN")

            html = resp.content.decode()
            inspector = _InlineMarkupInspector()
            inspector.feed(html)
            self.assertEqual(inspector.inline_style_tags, 0)
            self.assertEqual(inspector.style_attrs, [])
            self.assertEqual(inspector.event_attrs, [])
            self.assertEqual(inspector.unnonced_inline_scripts, [])
            self.assertIn('id="error-403-title"', html)
            self.assertIn("安全校验未通过", html)
            self.assertNotIn("CSRF cookie not set", html)
            self.assertNotIn("CSRF token missing", html)

            # Authenticated user submitting an invalid CSRF token
            auth_client = Client(enforce_csrf_checks=True)
            auth_client.force_login(self.staff)
            bad_csrf_resp = auth_client.post(
                reverse("system_reindex_search"),
                data={"csrfmiddlewaretoken": "invalid-forged-token"},
            )
            self.assertEqual(bad_csrf_resp.status_code, 403)
            auth_html = bad_csrf_resp.content.decode()
            auth_inspector = _InlineMarkupInspector()
            auth_inspector.feed(auth_html)
            self.assertEqual(auth_inspector.inline_style_tags, 0)
            self.assertEqual(auth_inspector.style_attrs, [])
            self.assertEqual(auth_inspector.event_attrs, [])
            self.assertIn("返回资料检索", auth_html)
            self.assertNotIn("CSRF token from POST incorrect", auth_html)

    # ------------------------------------------------------------------
    # Gap 3: Spoofed ZIP header file_size bypass & streaming byte budget
    # ------------------------------------------------------------------
    def test_spoofed_zip_header_file_size_rejected_without_mocking_infolist(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            large_xml = b"<root>" + (b"A" * 5_000_000) + b"</root>"

            for forge_crc in (False, True):
                spoof_docx = Path(directory) / f"spoof_{forge_crc}.docx"
                spoof_docx.write_bytes(
                    _build_header_spoofed_office_zip("word/document.xml", large_xml, forge_crc=forge_crc)
                )
                with zipfile.ZipFile(spoof_docx) as zf:
                    info = zf.infolist()[0]
                    self.assertEqual(info.file_size, 10)

                self.assertFalse(_is_docx(spoof_docx))
                self.assertFalse(_is_office_archive(spoof_docx, ".docx"))

                spoof_pptx = Path(directory) / f"spoof_{forge_crc}.pptx"
                spoof_pptx.write_bytes(
                    _build_header_spoofed_office_zip("ppt/presentation.xml", large_xml, forge_crc=forge_crc)
                )
                self.assertFalse(_is_office_archive(spoof_pptx, ".pptx"))

                spoof_xlsx = Path(directory) / f"spoof_{forge_crc}.xlsx"
                spoof_xlsx.write_bytes(
                    _build_header_spoofed_office_zip("xl/workbook.xml", large_xml, forge_crc=forge_crc)
                )
                self.assertFalse(_is_office_archive(spoof_xlsx, ".xlsx"))

            # Unspoofed >50 MB high-ratio .docx is also rejected by unified ratio guard
            unspoofed_ratio_docx = Path(directory) / "ratio_bomb.docx"
            with zipfile.ZipFile(unspoofed_ratio_docx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("word/document.xml", b"<w:document>" + (b"B" * 55_000_000) + b"</w:document>")
            self.assertFalse(_is_docx(unspoofed_ratio_docx))

            # Legitimate archives continue passing
            valid_pptx = Path(directory) / "valid.pptx"
            with zipfile.ZipFile(valid_pptx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("ppt/presentation.xml", b"<p:presentation/>")
            self.assertTrue(_is_office_archive(valid_pptx, ".pptx"))

            valid_xlsx = Path(directory) / "valid.xlsx"
            with zipfile.ZipFile(valid_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("xl/workbook.xml", b"<workbook/>")
            self.assertTrue(_is_office_archive(valid_xlsx, ".xlsx"))

            # End-to-end process_version fails safely on spoofed .docx without calling DocxDocument or libreoffice
            spoof_bytes = _build_header_spoofed_office_zip("word/document.xml", large_xml, forge_crc=True)
            mat, ver = self._create_material(title="伪造头DOCX", filename="spoof.docx", content=spoof_bytes)
            with (
                patch("library.services.tasks.DocxDocument", side_effect=AssertionError("DocxDocument must not run")),
                patch("library.tasks.subprocess.run", side_effect=AssertionError("LibreOffice must not run")),
                patch("library.tasks.index_version"),
            ):
                self.assertEqual(process_version(ver.pk), MaterialVersion.Status.FAILED)
            ver.refresh_from_db()
            self.assertEqual(ver.status, MaterialVersion.Status.FAILED)
            self.assertFalse(bool(ver.preview_file))

    def test_spoofed_bzip2_and_lzma_office_archives_rejected_without_mocking_infolist(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            large_xml = b"<root>" + (b"A" * 5_000_000) + b"</root>"

            for comp_name, comp in (("bzip2", zipfile.ZIP_BZIP2), ("lzma", zipfile.ZIP_LZMA)):
                for ext, marker in (
                    (".docx", "word/document.xml"),
                    (".pptx", "ppt/presentation.xml"),
                    (".xlsx", "xl/workbook.xml"),
                ):
                    spoof_bytes = _build_header_spoofed_office_zip(
                        marker,
                        large_xml,
                        compression=comp,
                        spoofed_file_size=10,
                        forge_crc=True,
                    )
                    archive_path = Path(directory) / f"spoof_{comp_name}{ext}"
                    archive_path.write_bytes(spoof_bytes)

                    with zipfile.ZipFile(archive_path) as zf:
                        info = zf.infolist()[0]
                        self.assertEqual(info.compress_type, comp)
                        self.assertEqual(info.file_size, 10)

                    if ext == ".docx":
                        self.assertFalse(_is_docx(archive_path))
                    self.assertFalse(_is_office_archive(archive_path, ext))

                    mat, ver = self._create_material(
                        title=f"伪造{comp_name.upper()}-{ext}",
                        filename=f"spoof_{comp_name}{ext}",
                        content=spoof_bytes,
                    )
                    with (
                        patch(
                            "library.services.tasks.DocxDocument",
                            side_effect=AssertionError("DocxDocument must not run"),
                        ),
                        patch(
                            "library.services.tasks.subprocess.run",
                            side_effect=AssertionError("LibreOffice must not run"),
                        ),
                        patch(
                            "library.tasks.subprocess.run",
                            side_effect=AssertionError("LibreOffice must not run"),
                        ),
                        patch("library.tasks.index_version"),
                    ):
                        self.assertEqual(process_version(ver.pk), MaterialVersion.Status.FAILED)
                    ver.refresh_from_db()
                    self.assertEqual(ver.status, MaterialVersion.Status.FAILED)
                    self.assertFalse(bool(ver.preview_file))

    # ------------------------------------------------------------------
    # Gap 4: /system/ masks raw version.error_message via friendly_error
    # ------------------------------------------------------------------
    def test_system_status_masks_raw_exception_names_via_friendly_error(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mat, ver = self._create_material(
                title="损坏PPTX系统页测试",
                filename="bad_sys.pptx",
                content=b"not-a-zip",
            )
            with patch("library.tasks.index_version"):
                self.assertEqual(process_version(ver.pk), MaterialVersion.Status.FAILED)
            ver.refresh_from_db()
            self.assertEqual(ver.error_message, "文件解析失败：ValueError")

            # Add dotted and TimeoutExpired failed records too
            mat2, ver2 = self._create_material(
                title="超时记录",
                filename="timeout.pptx",
                content=b"not-a-zip-2",
            )
            ver2.status = MaterialVersion.Status.FAILED
            ver2.error_message = "文件解析失败：subprocess.TimeoutExpired"
            ver2.save(update_fields=["status", "error_message"])

            self.client.force_login(self.staff)
            sys_resp = self.client.get(reverse("system_status"))
            self.assertEqual(sys_resp.status_code, 200)
            sys_html = sys_resp.content.decode()
            self.assertIn("损坏PPTX系统页测试", sys_html)
            self.assertIn("超时记录", sys_html)
            self.assertIn("文件解析失败", sys_html)
            self.assertNotIn("ValueError", sys_html)
            self.assertNotIn("TimeoutExpired", sys_html)
            self.assertNotIn("subprocess.", sys_html)

            # Verify upload_batch.html:59 preserves raw error_message for Phase 1/2 compatibility
            with self.captureOnCommitCallbacks(execute=True), patch("library.tasks.index_version"):
                batch_resp = self.client.post(
                    reverse("upload"),
                    data={
                        "record_type": "material",
                        "groups": [str(self.group.pk)],
                        "files": [SimpleUploadedFile("bad_batch.pptx", b"not-a-zip")],
                    },
                )
            self.assertEqual(batch_resp.status_code, 302)
            batch_detail = self.client.get(batch_resp["Location"])
            self.assertEqual(batch_detail.status_code, 200)
            self.assertIn("文件解析失败：ValueError", batch_detail.content.decode())
            self.assertTrue(UploadBatchItem.objects.filter(error_message="文件解析失败：ValueError").exists())

    # ------------------------------------------------------------------
    # Gap 5: _PY_EXC_RE dotted prefixes & TimeoutExpired/LargeZipFile
    # ------------------------------------------------------------------
    def test_friendly_error_dotted_prefixes_timeout_largezip_and_false_positives(self):
        self.assertEqual(friendly_error("文件解析失败：xml.etree.ElementTree.ParseError"), "文件解析失败")
        self.assertEqual(friendly_error("文件解析失败：subprocess.TimeoutExpired"), "文件解析失败")
        self.assertEqual(friendly_error("文件解析失败：TimeoutExpired"), "文件解析失败")
        self.assertEqual(friendly_error("文件解析失败：zipfile.LargeZipFile"), "文件解析失败")
        self.assertEqual(friendly_error("文件解析失败：LargeZipFile"), "文件解析失败")
        self.assertEqual(friendly_error("文件解析失败：zipfile.BadZipFile"), "文件解析失败")
        self.assertEqual(friendly_error("文件解析失败：zlib.error"), "文件解析失败")
        self.assertEqual(
            friendly_error("zlib.error"),
            "文件解析或转换未通过，请重试或下载原件检查。",
        )
        self.assertEqual(
            friendly_error("TimeoutExpired"),
            "文件解析或转换未通过，请重试或下载原件检查。",
        )
        self.assertEqual(
            friendly_error("LargeZipFile"),
            "文件解析或转换未通过，请重试或下载原件检查。",
        )
        self.assertEqual(
            friendly_error("xml.etree.ElementTree.ParseError(语法错误)"),
            "语法错误",
        )

        # False-positive guards must remain intact
        self.assertEqual(friendly_error("ErrorCode: E001"), "ErrorCode: E001")
        self.assertEqual(friendly_error("CustomErrorHandling: ok"), "CustomErrorHandling: ok")
        self.assertEqual(friendly_error("文件解析失败：error"), "文件解析失败：error")
        self.assertEqual(friendly_error("error_rate: 0.05"), "error_rate: 0.05")
        self.assertEqual(friendly_error("Error: something failed"), "Error: something failed")

    # ------------------------------------------------------------------
    # Gap 6: Truncated JPEG after 0xffda SOS marker rejected cleanly
    # ------------------------------------------------------------------
    def test_truncated_jpeg_after_sos_marker_rejected_while_valid_images_pass(self):
        jpg_buf = io.BytesIO()
        Image.new("RGB", (16, 16), color=(45, 90, 135)).save(jpg_buf, format="JPEG")
        valid_jpg = jpg_buf.getvalue()

        sos_idx = valid_jpg.index(b"\xff\xda")
        truncated_jpg = valid_jpg[: sos_idx + 14]
        self.assertLess(len(truncated_jpg), len(valid_jpg))

        for ext in (".jpg", ".jpeg"):
            self.assertEqual(validate_image_stream(io.BytesIO(valid_jpg), ext), "image/jpeg")
            with self.assertRaises(ValueError):
                validate_image_stream(io.BytesIO(truncated_jpg), ext)

        png_buf = io.BytesIO()
        Image.new("RGB", (16, 16), color=(1, 2, 3)).save(png_buf, format="PNG")
        self.assertEqual(validate_image_stream(io.BytesIO(png_buf.getvalue()), ".png"), "image/png")

        webp_buf = io.BytesIO()
        Image.new("RGB", (16, 16), color=(4, 5, 6)).save(webp_buf, format="WEBP")
        self.assertEqual(validate_image_stream(io.BytesIO(webp_buf.getvalue()), ".webp"), "image/webp")

        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mat, ver = self._create_material(
                title="截断JPEG测试",
                filename="truncated_sos.jpg",
                content=truncated_jpg,
            )
            with patch("library.tasks.index_version"):
                self.assertEqual(process_version(ver.pk), MaterialVersion.Status.FAILED)
            ver.refresh_from_db()
            self.assertEqual(ver.status, MaterialVersion.Status.FAILED)

            self.client.force_login(self.staff)
            self.assertEqual(self.client.get(reverse("preview_material", args=[mat.pk])).status_code, 302)
            self.assertEqual(self.client.get(reverse("preview_content", args=[mat.pk])).status_code, 404)
