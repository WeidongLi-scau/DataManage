import io
from pathlib import Path
import re
import tempfile
import tracemalloc
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import zipfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image
from pypdf import PdfWriter

from library.models import ArchiveGroup, Folder, Material, MaterialVersion, UserAccountState
from library.services.preview import (
    can_preview_version,
    parse_bounded_csv,
    read_bounded_text,
    render_safe_markdown,
    validate_image_stream,
)
from library.services.tasks import (
    _extract_pptx_text,
    _extract_xlsx_text,
    _is_office_archive,
    _read_zip_xml_root,
    process_version,
)
from library.services.uploads import create_version


def _build_minimal_pptx(slide_text="Slide One Title", notes_text="Presenter Notes") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "ppt/presentation.xml",
            '<?xml version="1.0" encoding="UTF-8"?><p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>',
        )
        zf.writestr(
            "ppt/slides/slide1.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{slide_text}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>"
                "</p:sld>"
            ),
        )
        zf.writestr(
            "ppt/notesSlides/notesSlide1.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{notes_text}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>"
                "</p:notes>"
            ),
        )
    return buf.getvalue()


def _build_minimal_xlsx(shared_label="Experiment Metric", numeric_val="42.5", inline_label="InlineNote") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
        )
        zf.writestr(
            "xl/sharedStrings.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<si><t>{shared_label}</t></si>"
                "</sst>"
            ),
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetData><row r="1">'
                '<c r="A1" t="s"><v>0</v></c>'
                f'<c r="B1"><v>{numeric_val}</v></c>'
                f'<c r="C1" t="inlineStr"><is><t>{inline_label}</t></is></c>'
                "</row></sheetData></worksheet>"
            ),
        )
    return buf.getvalue()


class Phase3PreviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.alice = User.objects.create_user("preview-alice", password="Safe-password-!2026")
        cls.bob = User.objects.create_user("preview-bob", password="Safe-password-!2026")
        UserAccountState.objects.create(user=cls.alice, must_change_password=False)
        UserAccountState.objects.create(user=cls.bob, must_change_password=False)

        cls.group_a = ArchiveGroup.objects.create(name="预览测试组A")
        cls.group_b = ArchiveGroup.objects.create(name="预览测试组B")
        cls.group_a.members.add(cls.alice)
        cls.group_b.members.add(cls.bob)
        cls.folder_a = Folder.objects.create(group=cls.group_a, name="实验记录", created_by=cls.alice)

    def setUp(self):
        cache.clear()

    def _create_material(self, *, title, filename, content, content_type="application/octet-stream", folder=None):
        material = Material.objects.create(
            title=title,
            uploaded_by=self.alice,
            folder=folder or self.folder_a,
        )
        material.groups.add(self.group_a)
        version = create_version(
            material=material,
            uploaded_file=SimpleUploadedFile(filename, content, content_type=content_type),
            user=self.alice,
            version_number=1,
        )
        material.current_version = version
        material.save(update_fields=["current_version"])
        return material, version

    def test_jpg_jpeg_webp_valid_spoofed_and_decompression_bomb(self):
        jpg_buf = io.BytesIO()
        Image.new("RGB", (6, 6), color=(12, 34, 56)).save(jpg_buf, format="JPEG")
        webp_buf = io.BytesIO()
        Image.new("RGB", (6, 6), color=(78, 90, 12)).save(webp_buf, format="WEBP")
        png_buf = io.BytesIO()
        Image.new("RGB", (6, 6), color=(1, 2, 3)).save(png_buf, format="PNG")

        self.client.force_login(self.alice)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            for ext, payload, expected_mime in (
                (".jpg", jpg_buf.getvalue(), "image/jpeg"),
                (".jpeg", jpg_buf.getvalue(), "image/jpeg"),
                (".webp", webp_buf.getvalue(), "image/webp"),
            ):
                mat, ver = self._create_material(title=f"图像{ext}", filename=f"sample{ext}", content=payload)
                with patch("library.tasks.index_version"):
                    self.assertEqual(process_version(ver.pk), MaterialVersion.Status.READY)
                ver.refresh_from_db()
                self.assertEqual(ver.content_type, expected_mime)
                self.assertTrue(can_preview_version(ver))

                prev_page = self.client.get(reverse("preview_material", args=[mat.pk]))
                self.assertEqual(prev_page.status_code, 200)
                self.assertIn("data-preview-img", prev_page.content.decode())

                content_resp = self.client.get(reverse("preview_content", args=[mat.pk]))
                self.assertEqual(content_resp.status_code, 200)
                self.assertEqual(content_resp["Content-Type"], expected_mime)
                self.assertEqual(content_resp["X-Content-Type-Options"], "nosniff")
                self.assertEqual(content_resp["Cache-Control"], "private, no-store")
                self.assertIn("default-src 'none'", content_resp["Content-Security-Policy"])
                if getattr(content_resp, "streaming", False):
                    b"".join(content_resp.streaming_content)

                ranged = self.client.get(reverse("preview_content", args=[mat.pk]), HTTP_RANGE="bytes=0-3")
                self.assertEqual(ranged.status_code, 206)
                self.assertEqual(b"".join(ranged.streaming_content), payload[:4])

            # Spoofed magic bytes (PNG bytes in .jpg, script tag in .webp)
            for fname, bad_bytes in (("fake.jpg", png_buf.getvalue()), ("xss.webp", b"<script>alert(1)</script>")):
                bad_mat, bad_ver = self._create_material(title=f"伪造-{fname}", filename=fname, content=bad_bytes)
                with patch("library.tasks.index_version"):
                    self.assertEqual(process_version(bad_ver.pk), MaterialVersion.Status.FAILED)
                prev_resp = self.client.get(reverse("preview_material", args=[bad_mat.pk]))
                self.assertEqual(prev_resp.status_code, 302)
                cont_resp = self.client.get(reverse("preview_content", args=[bad_mat.pk]))
                self.assertEqual(cont_resp.status_code, 404)

            # DecompressionBombError handling
            with patch("library.services.preview.Image.open", side_effect=Image.DecompressionBombError("too large")):
                with self.assertRaises(ValueError):
                    validate_image_stream(io.BytesIO(jpg_buf.getvalue()), ".jpg")

    def test_markdown_sanitization_strips_all_xss_vectors_and_renders_safe_html(self):
        md_payload = (
            "# 实验总结\n\n"
            "正文含 [安全链接](https://example.org/paper) 与 [恶意链接](javascript:alert(1))。\n\n"
            '<script>alert("xss1")</script>\n'
            "<style>body{display:none}</style>\n"
            '<iframe src="https://evil.example/frame"></iframe>\n'
            '<object data="https://evil.example/obj"></object>\n'
            '<embed src="https://evil.example/emb">\n'
            '<svg onload="alert(2)"><circle r="10"/></svg>\n'
            '<img src="https://example.org/fig.png" alt="图1" onerror="alert(3)" style="position:fixed">\n'
            '<div onclick="alert(4)" style="color:red">文本</div>\n\n'
            "| 指标 | 数值 |\n| --- | --- |\n| F1 | 0.94 |\n"
        )
        cleaned = str(render_safe_markdown(md_payload))
        self.assertIn("<h1>实验总结</h1>", cleaned)
        self.assertIn('href="https://example.org/paper"', cleaned)
        self.assertIn('rel="noopener noreferrer"', cleaned)
        self.assertIn("<table>", cleaned)
        for forbidden in (
            "<script",
            "<style",
            "<iframe",
            "<object",
            "<embed",
            "<svg",
            "onerror=",
            "onclick=",
            "onload=",
            "javascript:",
            "style=",
        ):
            self.assertNotIn(forbidden, cleaned.lower())

        self.client.force_login(self.alice)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mat, ver = self._create_material(
                title="Markdown 笔记",
                filename="notes.md",
                content=md_payload.encode("utf-8"),
            )
            with patch("library.tasks.index_version"):
                self.assertEqual(process_version(ver.pk), MaterialVersion.Status.READY)
            detail_html = self.client.get(reverse("material_detail", args=[mat.pk])).content.decode()
            self.assertIn('class="markdown-preview prose"', detail_html)
            self.assertIn("<h1>实验总结</h1>", detail_html)
            md_stage = detail_html.split('class="markdown-preview prose"', 1)[1].split('id="panel-preview-text"', 1)[0]
            for forbidden in (
                'alert("xss1")',
                "alert(2)",
                "alert(3)",
                "alert(4)",
                "onerror=",
                "onclick=",
                "onload=",
                "javascript:",
            ):
                self.assertNotIn(forbidden, md_stage)
            self.assertNotIn("<script", md_stage.lower())
            detail_text_html = self.client.get(
                reverse("material_detail", args=[mat.pk]), {"view": "text"}
            ).content.decode()
            self.assertIn("&lt;script&gt;alert(&quot;xss1&quot;)&lt;/script&gt;", detail_text_html)

            preview_html = self.client.get(reverse("preview_material", args=[mat.pk])).content.decode()
            self.assertIn('class="markdown-preview prose"', preview_html)
            preview_md_stage = preview_html.split('class="markdown-preview prose"', 1)[1].split("</section>", 1)[0]
            for forbidden in (
                "<script",
                "<iframe",
                "<svg",
                "onerror=",
                "onclick=",
                "onload=",
                "javascript:",
            ):
                self.assertNotIn(forbidden, preview_md_stage.lower())

            raw_resp = self.client.get(reverse("preview_content", args=[mat.pk]))
            self.assertEqual(raw_resp.status_code, 200)
            self.assertEqual(raw_resp["Content-Type"], "text/plain; charset=utf-8")
            self.assertEqual(raw_resp["X-Content-Type-Options"], "nosniff")
            self.assertEqual(raw_resp["Cache-Control"], "private, no-store")

    def test_text_code_formats_bounded_read_and_nul_byte_stripping(self):
        self.client.force_login(self.alice)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            samples = [
                ("readme.txt", b"hello\x00world\nline2", "text/plain"),
                ("config.json", b'{"lr": 0.001, "epochs": 10}', "application/json"),
                ("params.yaml", b"seed: 42\nmodel: vit\n", "application/yaml"),
                ("alt.yml", b"batch_size: 32\n", "application/yaml"),
                ("train.py", b"def run():\n    return 1\n", "text/x-python"),
                ("paper.tex", b"\\section{Intro}\nHello \\LaTeX.\n", "application/x-tex"),
            ]
            for fname, body, expected_ct in samples:
                mat, ver = self._create_material(title=f"文本-{fname}", filename=fname, content=body)
                with patch("library.tasks.index_version"):
                    self.assertEqual(process_version(ver.pk), MaterialVersion.Status.READY)
                ver.refresh_from_db()
                self.assertEqual(ver.content_type, expected_ct)
                self.assertNotIn("\x00", ver.extracted_text)
                self.assertTrue(can_preview_version(ver))

                detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
                self.assertEqual(detail_resp.status_code, 200)
                self.assertIn('class="code-preview"', detail_resp.content.decode())

                cont_resp = self.client.get(reverse("preview_content", args=[mat.pk]))
                self.assertEqual(cont_resp.status_code, 200)
                self.assertEqual(cont_resp["Content-Type"], "text/plain; charset=utf-8")
                self.assertEqual(cont_resp["X-Content-Type-Options"], "nosniff")

            # Bounded text truncation
            big_mat, big_ver = self._create_material(
                title="超长日志",
                filename="large.txt",
                content=(b"A" * 80) + b"\x00" + (b"B" * 40),
            )
            with override_settings(PREVIEW_TEXT_MAX_BYTES=64):
                text, truncated, total = read_bounded_text(big_ver.original_file)
                self.assertTrue(truncated)
                self.assertEqual(len(text), 64)
                self.assertEqual(total, 121)
                detail_resp = self.client.get(reverse("material_detail", args=[big_mat.pk]))
                self.assertIn("preview-truncation-banner", detail_resp.content.decode())

    def test_csv_bounded_rows_and_cols_preview(self):
        csv_lines = ["c0,c1,c2,c3,c4,c5"] + [f"r{i},1,2,3,4,5" for i in range(12)]
        csv_bytes = "\n".join(csv_lines).encode("utf-8")

        parsed = parse_bounded_csv(csv_bytes.decode("utf-8"), max_rows=5, max_cols=4)
        self.assertEqual(parsed["headers"], ["c0", "c1", "c2", "c3"])
        self.assertEqual(len(parsed["rows"]), 5)
        self.assertTrue(parsed["rows_truncated"])
        self.assertTrue(parsed["cols_truncated"])

        self.client.force_login(self.alice)
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(MEDIA_ROOT=Path(directory), PREVIEW_CSV_MAX_ROWS=5, PREVIEW_CSV_MAX_COLS=4),
        ):
            mat, ver = self._create_material(title="实验数据表", filename="metrics.csv", content=csv_bytes)
            with patch("library.tasks.index_version"):
                self.assertEqual(process_version(ver.pk), MaterialVersion.Status.READY)
            html = self.client.get(reverse("material_detail", args=[mat.pk])).content.decode()
            self.assertIn('class="csv-preview-table"', html)
            self.assertIn("仅展示前 5 行、4 列内容", html)
            self.assertIn('<th scope="col">c0</th>', html)
            self.assertNotIn('<th scope="col">c4</th>', html)

    def test_preview_rate_limit_enforced_429_and_detail_degrades_gracefully(self):
        self.client.force_login(self.alice)
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(MEDIA_ROOT=Path(directory), PREVIEW_RATE_LIMIT=2, PREVIEW_RATE_WINDOW_SECONDS=60),
        ):
            mat, ver = self._create_material(title="限流测试", filename="sample.txt", content=b"rate limit test")
            with patch("library.tasks.index_version"):
                process_version(ver.pk)

            self.assertEqual(self.client.get(reverse("preview_content", args=[mat.pk])).status_code, 200)
            self.assertEqual(self.client.get(reverse("preview_content", args=[mat.pk])).status_code, 200)
            blocked = self.client.get(reverse("preview_content", args=[mat.pk]))
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("Retry-After", blocked)
            self.assertEqual(blocked["X-Content-Type-Options"], "nosniff")

            blocked_page = self.client.get(reverse("preview_material", args=[mat.pk]))
            self.assertEqual(blocked_page.status_code, 429)

            detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
            self.assertEqual(detail_resp.status_code, 200)
            self.assertIn("预览请求过于频繁", detail_resp.content.decode())

    def test_pptx_and_xlsx_zip_bomb_extraction_and_libreoffice_sandbox(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            # Zip-bomb checks
            bad_pptx = Path(directory) / "bad.pptx"
            bad_pptx.write_bytes(b"not-a-zip")
            self.assertFalse(_is_office_archive(bad_pptx, ".pptx"))

            bomb_xlsx = Path(directory) / "bomb.xlsx"
            with zipfile.ZipFile(bomb_xlsx, "w") as zf:
                zf.writestr("xl/workbook.xml", "<workbook/>")
            fake_infos = [MagicMock(filename="xl/workbook.xml", file_size=200_000_000, compress_size=1000)]
            with patch("library.services.tasks.zipfile.ZipFile") as mock_zf:
                mock_zf.return_value.__enter__.return_value.infolist.return_value = fake_infos
                self.assertFalse(_is_office_archive(bomb_xlsx, ".xlsx"))

            # Valid PPTX and XLSX processing with sandboxed LibreOffice stub
            pdf_writer = PdfWriter()
            pdf_writer.add_blank_page(width=200, height=200)
            pdf_out = io.BytesIO()
            pdf_writer.write(pdf_out)
            sample_pdf = pdf_out.getvalue()

            def fake_lo_run(cmd, **kwargs):
                outdir = Path(cmd[cmd.index("--outdir") + 1])
                (outdir / "source.pdf").write_bytes(sample_pdf)
                return SimpleNamespace(returncode=0)

            pptx_mat, pptx_ver = self._create_material(
                title="组会汇报",
                filename="slides.pptx",
                content=_build_minimal_pptx("Transformer Ablation", "Compare baseline"),
            )
            xlsx_mat, xlsx_ver = self._create_material(
                title="实验结果表",
                filename="results.xlsx",
                content=_build_minimal_xlsx("Accuracy", "98.2", "Verified"),
            )

            with (
                patch("library.tasks.subprocess.run", side_effect=fake_lo_run) as run_mock,
                patch("library.tasks.index_version"),
            ):
                self.assertEqual(process_version(pptx_ver.pk), MaterialVersion.Status.READY)
                self.assertEqual(process_version(xlsx_ver.pk), MaterialVersion.Status.READY)

            self.assertEqual(run_mock.call_count, 2)
            for call in run_mock.call_args_list:
                cmd = call.args[0]
                self.assertTrue(any(arg.startswith("-env:UserInstallation=file://") for arg in cmd))
                for flag in ("--headless", "--nologo", "--nodefault", "--norestore", "--nolockcheck"):
                    self.assertIn(flag, cmd)
                self.assertEqual(call.kwargs["timeout"], 120)
                self.assertIn("HOME", call.kwargs["env"])

            pptx_ver.refresh_from_db()
            xlsx_ver.refresh_from_db()
            self.assertIn("Transformer Ablation", pptx_ver.extracted_text)
            self.assertIn("Compare baseline", pptx_ver.extracted_text)
            self.assertTrue(bool(pptx_ver.preview_file))
            self.assertTrue(can_preview_version(pptx_ver))

            self.assertIn("Accuracy", xlsx_ver.extracted_text)
            self.assertIn("98.2", xlsx_ver.extracted_text)
            self.assertIn("Verified", xlsx_ver.extracted_text)
            self.assertTrue(bool(xlsx_ver.preview_file))
            self.assertTrue(can_preview_version(xlsx_ver))

            self.client.force_login(self.alice)
            for office_mat in (pptx_mat, xlsx_mat):
                cont = self.client.get(reverse("preview_content", args=[office_mat.pk]))
                self.assertEqual(cont.status_code, 200)
                self.assertEqual(cont["Content-Type"], "application/pdf")
                if getattr(cont, "streaming", False):
                    b"".join(cont.streaming_content)

            # Graceful fallback when LibreOffice fails on PPTX
            fail_lo_mat, fail_lo_ver = self._create_material(
                title="无LibreOffice回退",
                filename="fallback.pptx",
                content=_build_minimal_pptx("Fallback Slide Text", ""),
            )
            with (
                patch("library.tasks.subprocess.run", side_effect=RuntimeError("libreoffice missing")),
                patch("library.tasks.index_version"),
            ):
                self.assertEqual(process_version(fail_lo_ver.pk), MaterialVersion.Status.READY)
            fail_lo_ver.refresh_from_db()
            self.assertIn("Fallback Slide Text", fail_lo_ver.extracted_text)
            self.assertIn("暂不可用", fail_lo_ver.error_message)
            self.assertFalse(can_preview_version(fail_lo_ver))
            fail_detail_html = self.client.get(reverse("material_detail", args=[fail_lo_mat.pk])).content.decode()
            self.assertIn("Fallback Slide Text", fail_detail_html)
            self.assertNotIn(">在线预览<", fail_detail_html)

            # Empty XML text falls back to PdfReader on converted preview_file
            _, empty_xml_ver = self._create_material(
                title="空XML回退PDF",
                filename="empty_xml.pptx",
                content=_build_minimal_pptx("", ""),
            )
            fake_reader = MagicMock()
            fake_reader.pages = [SimpleNamespace(extract_text=lambda: "PDF Fallback\x00Text")]
            with (
                patch("library.tasks.subprocess.run", side_effect=fake_lo_run),
                patch("library.services.tasks.PdfReader", return_value=fake_reader),
                patch("library.tasks.index_version"),
            ):
                self.assertEqual(process_version(empty_xml_ver.pk), MaterialVersion.Status.READY)
            empty_xml_ver.refresh_from_db()
            self.assertEqual(empty_xml_ver.extracted_text, "PDF FallbackText")

    def test_detail_view_text_mode_tabs_resizer_and_clean_markup(self):
        self.client.force_login(self.alice)
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mat, ver = self._create_material(
                title="全文切换测试",
                filename="code.py",
                content=b"def compute(x):\n    return x * 2\n",
            )
            with patch("library.tasks.index_version"):
                process_version(ver.pk)

            orig_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
            self.assertEqual(orig_resp.status_code, 200)
            orig_html = orig_resp.content.decode()
            self.assertIn('data-preview-mode="original"', orig_html)
            self.assertIn('data-preview-mode="text"', orig_html)
            self.assertIn("data-detail-resizer", orig_html)
            self.assertIn('role="separator"', orig_html)
            self.assertIn('aria-orientation="vertical"', orig_html)
            self.assertIn('href="?view=text"', orig_html)

            text_resp = self.client.get(f"{reverse('material_detail', args=[mat.pk])}?view=text")
            self.assertEqual(text_resp.status_code, 200)
            text_html = text_resp.content.decode()
            self.assertEqual(text_resp.context["active_preview_mode"], "text")
            self.assertIn(
                'id="panel-preview-original" role="tabpanel" aria-labelledby="tab-preview-original" data-preview-panel="original" hidden',
                text_html,
            )
            self.assertIn(
                'id="panel-preview-text" role="tabpanel" aria-labelledby="tab-preview-text" data-preview-panel="text">',
                text_html,
            )
            self.assertIn("def compute(x):", text_html)

            # Verify zero inline style= or on*= attributes and single aria-current="page" inside nav.main-nav
            self.assertNotRegex(orig_html, r"\sstyle\s*=")
            self.assertNotRegex(orig_html, r"\son[a-z]+\s*=")
            main_nav_match = re.search(r'<nav class="main-nav"[^>]*>(.*?)</nav>', orig_html, re.DOTALL)
            self.assertIsNotNone(main_nav_match)
            self.assertEqual(main_nav_match.group(1).count('aria-current="page"'), 1)

    def test_preview_permission_concealment_across_new_formats(self):
        jpg_buf = io.BytesIO()
        Image.new("RGB", (4, 4), color=(10, 20, 30)).save(jpg_buf, format="JPEG")

        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            mats = [
                self._create_material(title="私有JPG", filename="secret.jpg", content=jpg_buf.getvalue())[0],
                self._create_material(title="私有MD", filename="secret.md", content=b"# Secret")[0],
                self._create_material(title="私有CSV", filename="secret.csv", content=b"a,b\n1,2")[0],
                self._create_material(title="私有PPTX", filename="secret.pptx", content=_build_minimal_pptx())[0],
            ]
            self.client.force_login(self.bob)
            for mat in mats:
                self.assertEqual(self.client.get(reverse("material_detail", args=[mat.pk])).status_code, 404)
                self.assertEqual(
                    self.client.get(f"{reverse('material_detail', args=[mat.pk])}?view=text").status_code, 404
                )
                self.assertEqual(self.client.get(reverse("preview_material", args=[mat.pk])).status_code, 404)
                self.assertEqual(self.client.get(reverse("preview_content", args=[mat.pk])).status_code, 404)

    def test_xlsx_shared_strings_amplification_and_pptx_char_budget_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            amp_xlsx = Path(directory) / "amp.xlsx"
            shared_payload = "A" * 100_000
            rows_xml = "".join(f'<row r="{i}"><c r="A{i}" t="s"><v>0</v></c></row>' for i in range(1, 2001))
            with zipfile.ZipFile(amp_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    "xl/workbook.xml",
                    '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
                )
                zf.writestr(
                    "xl/sharedStrings.xml",
                    (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                        f"<si><t>{shared_payload}</t></si>"
                        f"<si><t>{'B' * 1_200_000}</t></si>"
                        "</sst>"
                    ),
                )
                zf.writestr(
                    "xl/worksheets/sheet1.xml",
                    (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                        f"<sheetData>{rows_xml}</sheetData></worksheet>"
                    ),
                )
                zf.writestr(
                    "xl/worksheets/sheet2.xml",
                    (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                        '<sheetData><row r="1"><c r="A1" t="s"><v>1</v></c></row></sheetData></worksheet>'
                    ),
                )

            self.assertTrue(_is_office_archive(amp_xlsx, ".xlsx"))
            tracemalloc.start()
            try:
                extracted = _extract_xlsx_text(amp_xlsx)
                _, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            self.assertEqual(len(extracted), 1_000_000)
            self.assertLess(peak_bytes, 25 * 1024 * 1024)

            # PPTX multi-slide extraction also stops cleanly at 1,000,000 chars
            amp_pptx = Path(directory) / "amp.pptx"
            chunk = "P" * 300_000
            with zipfile.ZipFile(amp_pptx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    "ppt/presentation.xml",
                    '<?xml version="1.0" encoding="UTF-8"?><p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>',
                )
                for idx in range(1, 6):
                    zf.writestr(
                        f"ppt/slides/slide{idx}.xml",
                        (
                            '<?xml version="1.0" encoding="UTF-8"?>'
                            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                            f"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{chunk}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>"
                            "</p:sld>"
                        ),
                    )
            pptx_text = _extract_pptx_text(amp_pptx)
            self.assertEqual(len(pptx_text), 1_000_000)

    def test_csv_mid_file_error_fallback_does_not_duplicate_rows_or_inject_header(self):
        oversized_csv = 'a,b\nr1,1\nr2,2\nr3,"' + ("X" * 140_000) + '"\nr4,4\n'
        parsed = parse_bounded_csv(oversized_csv)
        self.assertEqual(parsed["headers"], ["a", "b"])
        self.assertEqual(len(parsed["rows"]), 4)
        self.assertEqual([row[0] for row in parsed["rows"]], ["r1", "r2", "r3", "r4"])
        self.assertFalse(parsed["rows_truncated"])
        self.assertFalse(parsed["cols_truncated"])

        # Also verify pre-error cols_truncated flag does not leak if fallback fits within col_limit
        truncated_then_error = 'a,b,c\nr1,1,2\nr2,"' + ("Y" * 140_000) + '"\n'
        parsed_clean = parse_bounded_csv(truncated_then_error, max_rows=5, max_cols=3)
        self.assertEqual(parsed_clean["headers"], ["a", "b", "c"])
        self.assertEqual(len(parsed_clean["rows"]), 2)
        self.assertFalse(parsed_clean["cols_truncated"])

    def test_read_zip_xml_root_and_pptx_reject_utf16_and_utf32_doctype_entity(self):
        entity_xml = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>&lol2;</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>"
            "</p:sld>"
        )
        lowercase_doctype = '<?xml version="1.0"?><!doctype root [<!entity x "val">]><root>&x;</root>'

        for encoding, payload in (
            ("utf-16", entity_xml.encode("utf-16")),
            ("utf-16-le", b"\xff\xfe" + entity_xml.encode("utf-16-le")),
            ("utf-16-be", b"\xfe\xff" + entity_xml.encode("utf-16-be")),
            ("utf-16-le-nobom", entity_xml.encode("utf-16-le")),
            ("utf-16-be-nobom", entity_xml.encode("utf-16-be")),
            ("utf-32", lowercase_doctype.encode("utf-32")),
        ):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("ppt/presentation.xml", "<p:presentation/>")
                zf.writestr("ppt/slides/slide1.xml", payload)
            buf.seek(0)
            with zipfile.ZipFile(buf, "r") as zf:
                with self.assertRaises(ValueError, msg=f"Expected rejection for {encoding}") as ctx:
                    _read_zip_xml_root(zf, "ppt/slides/slide1.xml", 1_000_000)
                self.assertIn("DOCTYPE/ENTITY", str(ctx.exception))

        # End-to-end PPTX extraction raises on UTF-16 entity slide and process_version refuses entity expansion
        pptx_buf = io.BytesIO()
        with zipfile.ZipFile(pptx_buf, "w") as zf:
            zf.writestr(
                "ppt/presentation.xml",
                '<?xml version="1.0" encoding="UTF-8"?><p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>',
            )
            zf.writestr("ppt/slides/slide1.xml", entity_xml.encode("utf-16-be"))

        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            pptx_path = Path(directory) / "utf16_entity.pptx"
            pptx_path.write_bytes(pptx_buf.getvalue())
            with self.assertRaises(ValueError):
                _extract_pptx_text(pptx_path)

            _, ver = self._create_material(
                title="UTF16实体PPTX",
                filename="utf16_entity.pptx",
                content=pptx_buf.getvalue(),
            )
            with (
                patch("library.tasks.subprocess.run", side_effect=RuntimeError("skip lo")),
                patch("library.tasks.index_version"),
            ):
                self.assertEqual(process_version(ver.pk), MaterialVersion.Status.READY)
            ver.refresh_from_db()
            self.assertEqual(ver.extracted_text, "")
