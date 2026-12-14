import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from PIL import Image
from pypdf import PdfWriter

from library.models import ArchiveGroup, Folder, GroupMembership, Material, MaterialVersion
from library.services import ocr as ocr_service
from library.services import tasks as tasks_service
from library.services import telemetry as telemetry_service

User = get_user_model()


def _make_blank_pdf_bytes(num_pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_image_bytes(fmt: str = "PNG", size: tuple[int, int] = (40, 20)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=(255, 255, 255)).save(buf, format=fmt)
    return buf.getvalue()


class TrackCOcrAndIngestionTests(TestCase):
    def setUp(self):
        telemetry_service.reset_telemetry_for_tests()
        self.user = User.objects.create_user("trackc_m2a_user", "m2a@example.com", "StrongPass!234")
        self.group = ArchiveGroup.objects.create(name="TrackC M2A Group", is_public=False)
        self.group.managers.add(self.user)
        GroupMembership.objects.get_or_create(
            user=self.user, group=self.group, defaults={"role": GroupMembership.Role.MANAGER}
        )
        self.folder = Folder.objects.create(name="M2AFolder", group=self.group, created_by=self.user)

    def _create_version(self, *, title: str, filename: str, content: bytes) -> tuple[Material, MaterialVersion]:
        ext = Path(filename).suffix.lower()
        mat = Material.objects.create(title=title, uploaded_by=self.user, folder=self.folder)
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name=filename,
            extension=ext,
            file_size=len(content),
            original_file=SimpleUploadedFile(filename, content),
            created_by=self.user,
            status=MaterialVersion.Status.PROCESSING,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_ipynb_extraction_strips_base64_and_indexes_text_streams_results_errors(self):
        b64_blob = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=" * 4
        nb_payload = {
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {"kernelspec": {"language": "python"}},
            "cells": [
                {
                    "cell_type": "markdown",
                    "source": [
                        "# Quantum Optics Notes\n",
                        f"Inline pic: ![diagram](data:image/png;base64,{b64_blob})\n",
                        f"Standalone uri: data:image/jpeg;base64,{b64_blob}\n",
                        "Key insight on squeezed states.",
                    ],
                    "attachments": {"fig1.png": {"image/png": b64_blob}},
                },
                {
                    "cell_type": "code",
                    "source": "print('hello notebook')\n1 / 0",
                    "outputs": [
                        {
                            "output_type": "stream",
                            "name": "stdout",
                            "text": ["Stream line alpha\n", "Stream line beta"],
                        },
                        {
                            "output_type": "execute_result",
                            "data": {"text/plain": "ResultPlainValue", "image/png": b64_blob},
                        },
                        {
                            "output_type": "display_data",
                            "data": {"image/svg+xml": f"<svg>{b64_blob}</svg>", "text/plain": "DisplayPlainSummary"},
                        },
                        {
                            "output_type": "error",
                            "ename": "ZeroDivisionError",
                            "evalue": "division by zero",
                            "traceback": ["ignored tb"],
                        },
                    ],
                },
            ],
        }
        _, ver = self._create_version(
            title="Optics Notebook",
            filename="optics.ipynb",
            content=json.dumps(nb_payload).encode("utf-8"),
        )
        with mock.patch("library.services.tasks.index_version"):
            status = tasks_service.process_version(ver.pk, force=True)

        self.assertEqual(status, MaterialVersion.Status.READY)
        ver.refresh_from_db()
        self.assertEqual(ver.content_type, "application/x-ipynb+json")
        self.assertIn("Quantum Optics Notes", ver.extracted_text)
        self.assertIn("Key insight on squeezed states.", ver.extracted_text)
        self.assertIn("Stream line alpha", ver.extracted_text)
        self.assertIn("ResultPlainValue", ver.extracted_text)
        self.assertIn("DisplayPlainSummary", ver.extracted_text)
        self.assertIn("ZeroDivisionError: division by zero", ver.extracted_text)
        self.assertNotIn("QUJDREVGR0hJSktMTU5P", ver.extracted_text)
        self.assertNotIn("data:image/", ver.extracted_text)
        self.assertGreaterEqual(ver.text_chunks.count(), 1)

    def test_unified_archive_indexing_tar_gz_and_7z_and_graceful_degradation(self):
        # 1) .tar.gz with README.md, code file, and unsafe symlink
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            readme_bytes = b"# Archive Overview\nWaveguide simulation dataset.\n"
            info_readme = tarfile.TarInfo("README.md")
            info_readme.size = len(readme_bytes)
            tf.addfile(info_readme, io.BytesIO(readme_bytes))

            code_bytes = b"def simulate():\n    return 42\n"
            info_code = tarfile.TarInfo("src/sim.py")
            info_code.size = len(code_bytes)
            tf.addfile(info_code, io.BytesIO(code_bytes))

            info_sym = tarfile.TarInfo("bad/secret_link")
            info_sym.type = tarfile.SYMTYPE
            info_sym.linkname = "/etc/passwd"
            tf.addfile(info_sym)

        _, tar_ver = self._create_version(
            title="Waveguide Tarball",
            filename="dataset.tar.gz",
            content=tar_buf.getvalue(),
        )
        with mock.patch("library.services.tasks.index_version"):
            status = tasks_service.process_version(tar_ver.pk, force=True)

        self.assertEqual(status, MaterialVersion.Status.READY)
        tar_ver.refresh_from_db()
        self.assertEqual(tar_ver.content_type, "application/gzip")
        self.assertIn("Waveguide simulation dataset.", tar_ver.extracted_text)
        self.assertIn("src/sim.py", tar_ver.extracted_text)
        self.assertGreaterEqual(tar_ver.text_chunks.count(), 1)

        # 2) .7z indexing via archives.inspect_archive + read_archive_member_bytes
        _, sz_ver = self._create_version(
            title="SevenZip Archive",
            filename="bundle.7z",
            content=b"7z\xbc\xaf\x27\x1c\x00\x04dummy",
        )
        fake_listing = {
            "archive_format": "7z",
            "total_files": 2,
            "entries": [
                {"path": "README.md", "size": 24, "is_safe": True},
                {"path": "data/matrix.csv", "size": 100, "is_safe": True},
            ],
        }
        with (
            mock.patch("library.services.tasks.inspect_archive", return_value=fake_listing),
            mock.patch(
                "library.services.tasks.read_archive_member_bytes",
                return_value={"data": b"7z Readme Photonics Text"},
            ),
            mock.patch("library.services.tasks.index_version"),
        ):
            sz_status = tasks_service.process_version(sz_ver.pk, force=True)
        self.assertEqual(sz_status, MaterialVersion.Status.READY)
        sz_ver.refresh_from_db()
        self.assertEqual(sz_ver.content_type, "application/x-7z-compressed")
        self.assertIn("7z Readme Photonics Text", sz_ver.extracted_text)
        self.assertIn("data/matrix.csv", sz_ver.extracted_text)

        # 3) Missing tool / encrypted / corrupt non-zip archive degrades gracefully without FAILED
        _, corrupt_tar = self._create_version(
            title="Corrupt Tar",
            filename="broken.tar.gz",
            content=b"not-a-valid-gzip-stream",
        )
        with mock.patch("library.services.tasks.index_version"):
            corrupt_status = tasks_service.process_version(corrupt_tar.pk, force=True)
        self.assertEqual(corrupt_status, MaterialVersion.Status.READY)
        corrupt_tar.refresh_from_db()
        self.assertEqual(corrupt_tar.extracted_text, "")

    def test_selective_pdf_ocr_selection_merge_truncation_guard_and_contiguous_render(self):
        # 1) Mixed >100-page selection & truncation guard
        pages = [f"Embedded page {i} " + ("X" * 40) for i in range(1, 106)]
        pages[1] = ""  # page 2 blank
        pages[2] = "tiny"  # page 3 low-text
        pages[49] = "  "  # page 50 blank
        pages[102] = ""  # page 103 > OCR_MAX_PAGES (100)

        selected, skipped = ocr_service.select_pdf_pages_for_ocr(pages, min_chars_per_page=30, max_pages=100)
        self.assertEqual(selected, [2, 3, 50])
        self.assertEqual(skipped, 5)

        # Guard against max_chars truncation falsely marking un-extracted tail pages as 0-char
        truncated_pages = ["Long page 1 " + ("A" * 50), "Long page 2 " + ("B" * 50), "", "", ""]
        selected_trunc, _ = ocr_service.select_pdf_pages_for_ocr(
            truncated_pages, min_chars_per_page=30, max_pages=100, evaluated_pages=2
        )
        self.assertEqual(selected_trunc, [])

        # 2) merge_pdf_page_texts preserves richer text & returns "" for all-blank
        self.assertEqual(ocr_service.merge_pdf_page_texts(["", "   "], [(1, ""), (2, "\n")]), "")
        merged = ocr_service.merge_pdf_page_texts(
            ["Rich embedded page 1 text", "", "Rich embedded page 3 text"],
            [(1, "poor"), (2, "OCR rescued page 2")],
        )
        merged_parts = merged.split("\f")
        self.assertEqual(len(merged_parts), 3)
        self.assertEqual(merged_parts[0].strip(), "Rich embedded page 1 text")
        self.assertEqual(merged_parts[1].strip(), "OCR rescued page 2")
        self.assertEqual(merged_parts[2].strip(), "Rich embedded page 3 text")

        # 3) _render_pdf_pages batches contiguous ranges [2, 3, 6] -> 2 subprocess calls
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            png_bytes = _make_image_bytes("PNG")
            cmds: list[list[str]] = []

            def fake_pdftoppm(cmd, **kwargs):
                cmds.append(list(cmd))
                f_val = int(cmd[cmd.index("-f") + 1])
                l_val = int(cmd[cmd.index("-l") + 1])
                prefix = Path(cmd[-1])
                for p in range(f_val, l_val + 1):
                    (prefix.parent / f"page-{p:03d}.png").write_bytes(png_bytes)
                return mock.MagicMock(returncode=0)

            with (
                mock.patch("library.services.ocr.shutil.which", return_value="/usr/bin/pdftoppm"),
                mock.patch("library.services.ocr.subprocess.run", side_effect=fake_pdftoppm),
            ):
                rendered = ocr_service._render_pdf_pages(
                    tmp_path / "doc.pdf",
                    tmp_path / "out",
                    max_pages=100,
                    timeout=30,
                    page_numbers=[2, 3, 6],
                )
            self.assertEqual(len(cmds), 2)
            self.assertEqual([p for p, _ in rendered], [2, 3, 6])

        # 4) End-to-end mixed 102-page PDF in process_version & reindex_pdf_pages
        _, pdf_ver = self._create_version(
            title="Mixed 102p PDF",
            filename="mixed_102.pdf",
            content=_make_blank_pdf_bytes(102),
        )
        fake_pages = []
        for pno in range(1, 103):
            p = mock.MagicMock()
            if pno in {2, 50, 102}:
                p.extract_text.return_value = ""
            else:
                p.extract_text.return_value = f"Embedded content on page {pno} " + ("Z" * 40)
            fake_pages.append(p)
        fake_reader = mock.MagicMock(pages=fake_pages)

        observed_page_numbers: list[list[int]] = []

        def fake_run_ocr(path, ext, *, page_numbers=None, **kwargs):
            observed_page_numbers.append(list(page_numbers or []))
            return ocr_service.OCRResult(
                pages=[(2, "OCR Text Page Two"), (50, "OCR Text Page Fifty")],
                combined_text="OCR Text Page Two\n\f\nOCR Text Page Fifty",
                backend_used="tesseract",
                ocr_applied=True,
                page_count=2,
                avg_chars_per_page=18.0,
                status="ok",
                attempted_pages=2,
                succeeded_pages=2,
            )

        with (
            override_settings(OCR_ENABLED=True, OCR_MAX_PAGES=100, OCR_MIN_CHARS_PER_PAGE=30),
            mock.patch("library.services.tasks.PdfReader", return_value=fake_reader),
            mock.patch("library.services.tasks.run_ocr", side_effect=fake_run_ocr),
            mock.patch("library.services.tasks.index_version"),
        ):
            proc_status = tasks_service.process_version(pdf_ver.pk, force=True)

        self.assertEqual(proc_status, MaterialVersion.Status.READY)
        self.assertEqual(observed_page_numbers, [[2, 50]])
        pdf_ver.refresh_from_db()
        split_pages = pdf_ver.extracted_text.split("\f")
        self.assertEqual(len(split_pages), 102)
        self.assertIn("Embedded content on page 1", split_pages[0])
        self.assertEqual(split_pages[1].strip(), "OCR Text Page Two")
        self.assertEqual(split_pages[49].strip(), "OCR Text Page Fifty")
        self.assertIn("Embedded content on page 101", split_pages[100])
        self.assertEqual(pdf_ver.extraction_meta.get("page_count"), 102)
        self.assertEqual(pdf_ver.extraction_meta.get("ocr_skipped_pages_over_limit"), 2)

        # Verify reindex_pdf_pages also uses selective per-page OCR & preserves embedded text
        pdf_ver.extracted_text = "\n\f\n".join(
            "" if i in {2, 50, 102} else f"Embedded content on page {i} " + ("Z" * 40) for i in range(1, 103)
        )
        pdf_ver.extraction_meta = {"page_count": 102, "ocr_applied": False, "ocr_status": "unavailable"}
        pdf_ver.save(update_fields=["extracted_text", "extraction_meta"])
        observed_page_numbers.clear()
        with (
            override_settings(OCR_ENABLED=True, OCR_MAX_PAGES=100, OCR_MIN_CHARS_PER_PAGE=30),
            mock.patch("library.management.commands.reindex_pdf_pages.PdfReader", return_value=fake_reader),
            mock.patch("library.management.commands.reindex_pdf_pages.run_ocr", side_effect=fake_run_ocr),
            mock.patch("library.management.commands.reindex_pdf_pages.index_versions", return_value=1),
        ):
            call_command("reindex_pdf_pages", material_id=pdf_ver.material_id, stdout=io.StringIO())
        self.assertEqual(observed_page_numbers, [[2, 50]])
        pdf_ver.refresh_from_db()
        self.assertIn("Embedded content on page 101", pdf_ver.extracted_text)
        self.assertIn("OCR Text Page Fifty", pdf_ver.extracted_text)

    def test_whole_document_deadline_and_per_page_fault_tolerance(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p1 = tmp_path / "page-1.png"
            p2 = tmp_path / "page-2.png"
            p3 = tmp_path / "page-3.png"
            for p in (p1, p2, p3):
                p.write_bytes(_make_image_bytes("PNG"))

            # 1) Single-page failure inside _run_rapidocr_images continues and returns status="partial"
            calls = {"n": 0}

            def flaky_rapidocr(_img):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("corrupt page 2")
                return ([[[[0, 0]], f"Text {calls['n']}", 0.99]], None)

            pdf_file = tmp_path / "sample.pdf"
            pdf_file.write_bytes(_make_blank_pdf_bytes(3))
            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="rapidocr", OCR_HTTP_URL=""),
                mock.patch("library.services.ocr._render_pdf_pages", return_value=[(1, p1), (2, p2), (3, p3)]),
                mock.patch("library.services.ocr._get_rapidocr_engine", return_value=flaky_rapidocr),
            ):
                res_partial = ocr_service.run_ocr(pdf_file, ".pdf")

            self.assertEqual(res_partial.status, "partial")
            self.assertTrue(res_partial.ocr_applied)
            self.assertEqual(res_partial.pages, [(1, "Text 1"), (3, "Text 3")])
            self.assertEqual(res_partial.failed_pages, [2])
            meta = res_partial.to_extraction_meta()
            self.assertIn("page_count", meta)
            self.assertIn("avg_chars_per_page", meta)
            self.assertEqual(meta["ocr_attempted_pages"], 3)
            self.assertEqual(meta["ocr_succeeded_pages"], 2)
            self.assertEqual(meta["ocr_failed_pages"], [2])
            self.assertEqual(meta["ocr_failed_page_count"], 1)
            self.assertFalse(meta["ocr_timed_out"])

            # 2) Deadline timeout mid-document returns partial pages & timed_out=True
            clock = {"now": 100.0}

            def fake_monotonic():
                return clock["now"]

            def slow_rapidocr(_img):
                clock["now"] += 2.0  # exceeds 3s budget after 2nd page? Check: 100->102->104 (>103)
                return ([[[[0, 0]], "Page OK", 0.99]], None)

            with (
                override_settings(OCR_ENABLED=True, OCR_BACKEND="rapidocr", OCR_HTTP_URL=""),
                mock.patch("library.services.ocr.time.monotonic", side_effect=fake_monotonic),
                mock.patch("library.services.ocr._render_pdf_pages", return_value=[(1, p1), (2, p2), (3, p3)]),
                mock.patch("library.services.ocr._get_rapidocr_engine", return_value=slow_rapidocr),
            ):
                res_timeout = ocr_service.run_ocr(pdf_file, ".pdf", timeout=3)

            self.assertEqual(res_timeout.status, "partial")
            self.assertTrue(res_timeout.timed_out)
            self.assertEqual(len(res_timeout.pages), 2)
            self.assertTrue(res_timeout.to_extraction_meta()["ocr_timed_out"])

            # 3) Per-page failure inside _run_tesseract_images (1 fails, 1 succeeds)
            with (
                mock.patch("library.services.ocr.shutil.which", return_value="/usr/bin/tesseract"),
                mock.patch(
                    "library.services.ocr.subprocess.run",
                    side_effect=[
                        mock.MagicMock(returncode=0, stdout="Tess Page 1 Long Text Here"),
                        mock.MagicMock(returncode=1, stdout=""),
                        mock.MagicMock(returncode=1, stdout=""),
                    ],
                ),
            ):
                tess_stats: dict = {}
                tess_pages = ocr_service._run_tesseract_images([(1, p1), (2, p2)], timeout=10, stats=tess_stats)
            self.assertEqual(tess_pages, [(1, "Tess Page 1 Long Text Here")])
            self.assertEqual(tess_stats["failed_pages"], [2])

    def test_max_image_pixels_enforcement_and_http_ocr_safety(self):
        # 1) Oversized .tif & .bmp rejected in process_version and _prepare_image_pages -> unavailable
        tif_bytes = _make_image_bytes("TIFF", size=(50, 50))
        bmp_bytes = _make_image_bytes("BMP", size=(50, 50))

        _, tif_ver = self._create_version(title="Big TIFF", filename="big.tif", content=tif_bytes)
        _, bmp_ver = self._create_version(title="Big BMP", filename="big.bmp", content=bmp_bytes)

        with (
            override_settings(MAX_IMAGE_PIXELS=1000),
            mock.patch("library.services.tasks.index_version"),
        ):
            self.assertEqual(tasks_service.process_version(tif_ver.pk, force=True), MaterialVersion.Status.FAILED)
            self.assertEqual(tasks_service.process_version(bmp_ver.pk, force=True), MaterialVersion.Status.FAILED)

        # Valid small .bmp passes _validate_image_file and process_version
        small_bmp = _make_image_bytes("BMP", size=(20, 20))
        _, small_bmp_ver = self._create_version(title="Small BMP", filename="small.bmp", content=small_bmp)
        with (
            override_settings(OCR_ENABLED=False, MAX_IMAGE_PIXELS=10000),
            mock.patch("library.services.tasks.index_version"),
        ):
            self.assertEqual(tasks_service.process_version(small_bmp_ver.pk, force=True), MaterialVersion.Status.READY)
        small_bmp_ver.refresh_from_db()
        self.assertEqual(small_bmp_ver.content_type, "image/bmp")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            corrupt_png = tmp_path / "corrupt.png"
            corrupt_png.write_bytes(b"not-an-image")
            self.assertEqual(ocr_service._prepare_image_pages(corrupt_png, ".png", tmp_path / "out", max_pages=5), [])
            with override_settings(OCR_ENABLED=True, OCR_BACKEND="auto", OCR_HTTP_URL=""):
                res_corrupt = ocr_service.run_ocr(corrupt_png, ".png")
            self.assertEqual(res_corrupt.status, "unavailable")
            self.assertEqual(res_corrupt.backend_used, "unavailable")

            # 2) _run_http_ocr redirect rejection, oversize Content-Length / streamed bytes, target_pages filter
            valid_png = tmp_path / "ok.png"
            valid_png.write_bytes(_make_image_bytes("PNG"))

            redir_resp = mock.MagicMock(status_code=302)
            with mock.patch("library.services.ocr.requests.post", return_value=redir_resp) as m_post:
                self.assertIsNone(
                    ocr_service._run_http_ocr(
                        valid_png, extension=".png", url="https://ocr.local/v1", token="", timeout=5
                    )
                )
                self.assertFalse(m_post.call_args.kwargs.get("allow_redirects"))
                self.assertTrue(m_post.call_args.kwargs.get("stream"))

            big_resp = mock.MagicMock(status_code=200, headers={"Content-Length": str(20 * 1024 * 1024)})
            with (
                override_settings(OCR_HTTP_MAX_RESPONSE_BYTES=1024),
                mock.patch("library.services.ocr.requests.post", return_value=big_resp),
            ):
                self.assertIsNone(
                    ocr_service._run_http_ocr(
                        valid_png, extension=".png", url="https://ocr.local/v1", token="", timeout=5
                    )
                )

            stream_big_resp = mock.MagicMock(status_code=200, headers={})
            stream_big_resp.iter_content.return_value = [b"a" * 800, b"b" * 800]
            with (
                override_settings(OCR_HTTP_MAX_RESPONSE_BYTES=1024),
                mock.patch("library.services.ocr.requests.post", return_value=stream_big_resp),
            ):
                self.assertIsNone(
                    ocr_service._run_http_ocr(
                        valid_png, extension=".png", url="https://ocr.local/v1", token="", timeout=5
                    )
                )

            filtered_resp = mock.MagicMock(status_code=200, headers={})
            filtered_resp.iter_content.return_value = [
                json.dumps(
                    {"pages": [{"page": 1, "text": "P1"}, {"page": 2, "text": "P2"}, {"page": 5, "text": "P5"}]}
                ).encode()
            ]
            with mock.patch("library.services.ocr.requests.post", return_value=filtered_resp):
                self.assertEqual(
                    ocr_service._run_http_ocr(
                        valid_png,
                        extension=".pdf",
                        url="https://ocr.local/v1",
                        token="",
                        timeout=5,
                        page_numbers=[2],
                        max_pages=4,
                    ),
                    [(2, "P2")],
                )

    def test_rq_queue_routing_and_telemetry_hooks(self):
        _, pdf_ver = self._create_version(title="Queue PDF", filename="q.pdf", content=_make_blank_pdf_bytes(1))
        _, png_ver = self._create_version(title="Queue PNG", filename="q.png", content=_make_image_bytes("PNG"))
        _, txt_ver = self._create_version(title="Queue TXT", filename="q.txt", content=b"hello")

        with (
            override_settings(
                RQ_QUEUES={"default": {"URL": "redis://localhost:6379/0"}, "ocr": {"URL": "redis://localhost:6379/0"}}
            ),
            mock.patch("django_rq.get_queue") as m_get_queue,
        ):
            tasks_service.enqueue_process_version(pdf_ver.pk)
            tasks_service.enqueue_process_version(png_ver.pk)
            tasks_service.enqueue_process_version(txt_ver.pk)
        self.assertEqual([c.args[0] for c in m_get_queue.call_args_list], ["ocr", "ocr", "default"])

        with (
            override_settings(RQ_QUEUES={"default": {"URL": "redis://localhost:6379/0"}}),
            mock.patch("django_rq.get_queue") as m_get_queue_no_ocr,
        ):
            tasks_service.enqueue_process_version(pdf_ver.pk)
        m_get_queue_no_ocr.assert_called_once_with("default")

        # Telemetry hooks: OCR, LibreOffice, RQ job
        telemetry_service.reset_telemetry_for_tests()
        with (
            override_settings(OCR_ENABLED=True, OCR_BACKEND="rapidocr", OCR_HTTP_URL=""),
            mock.patch("library.services.ocr._render_pdf_pages", return_value=[(1, Path("/tmp/nonexistent.png"))]),
            mock.patch("library.services.ocr._run_rapidocr_images", return_value=[(1, "OCR OK")]),
        ):
            with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp_pdf:
                tmp_pdf.write(_make_blank_pdf_bytes(1))
                tmp_pdf.flush()
                ocr_service.run_ocr(tmp_pdf.name, ".pdf")
                # Disabled should NOT record as failed
                with override_settings(OCR_ENABLED=False):
                    ocr_service.run_ocr(tmp_pdf.name, ".pdf")

        with mock.patch(
            "library.services.tasks.subprocess.run", side_effect=subprocess.TimeoutExpired("libreoffice", 120)
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                tasks_service._create_office_preview(txt_ver, Path(__file__), ".docx")

        with mock.patch("library.services.tasks.index_versions", return_value=1):
            tasks_service.index_versions_task([txt_ver.pk])
        with mock.patch("library.services.tasks.index_version"):
            tasks_service.process_version(txt_ver.pk, force=True)

        snap = telemetry_service.read_prometheus_telemetry()
        self.assertEqual(snap["ocr_runs"]["ok"], 1)
        self.assertEqual(snap["ocr_runs"]["failed"], 0)
        self.assertEqual(snap["libreoffice_runs"]["timeout"], 1)
        self.assertGreaterEqual(snap["rq_jobs"]["search|ok"], 1)
        self.assertGreaterEqual(snap["rq_jobs"]["default|ok"], 1)

    def test_ipynb_extraction_strips_line_wrapped_base64_data_uri(self):
        wrapped_b64 = ("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0NTY3ODkwMTIz\n" * 600).strip()
        nb_payload = {
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {"kernelspec": {"language": "python"}},
            "cells": [
                {
                    "cell_type": "markdown",
                    "source": [
                        "# Wrapped Base64 Regression\n",
                        f'<img src="data:image/png;base64,{wrapped_b64}" alt="plot" />\n',
                        "Readable conclusion paragraph after image.",
                    ],
                },
            ],
        }
        _, ver = self._create_version(
            title="Wrapped Base64 Notebook",
            filename="wrapped_b64.ipynb",
            content=json.dumps(nb_payload).encode("utf-8"),
        )
        with mock.patch("library.services.tasks.index_version"):
            status = tasks_service.process_version(ver.pk, force=True)

        self.assertEqual(status, MaterialVersion.Status.READY)
        ver.refresh_from_db()
        self.assertIn("Wrapped Base64 Regression", ver.extracted_text)
        self.assertIn("Readable conclusion paragraph after image.", ver.extracted_text)
        self.assertNotIn("QUJDREVGR0hJSktMTU5P", ver.extracted_text)
        self.assertLess(len(ver.extracted_text), 1000)
