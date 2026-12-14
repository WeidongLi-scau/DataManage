from datetime import date
import io
import json
from pathlib import Path
import re
import struct
import tempfile
from unittest.mock import patch
import zipfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files import File
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from pypdf import PdfWriter

from library.models import (
    ArchiveGroup,
    Folder,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialRelation,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    UserAccountState,
)
from library.services.metadata_schemas import (
    build_extra_metadata_display,
    extra_metadata_search_text,
    extract_effective_year,
    extract_effective_years,
    material_matches_year,
    normalize_extra_metadata,
)
from library.services.preview import (
    ARCHIVE_PREVIEW_EXTENSIONS,
    CODE_TEXT_PREVIEW_EXTENSIONS,
    OFFICE_PREVIEW_EXTENSIONS,
    can_preview_version,
    decode_text_bytes,
    inspect_zip_archive,
    read_bounded_text,
)
from library.services.search import build_search_snippet, search_document, search_materials
from library.services.tasks import _extract_word_xml_text, _extract_zip_index_text, _is_office_archive, process_version
from library.services.uploads import create_version


def _make_pdf_bytes(text: str = "Converted Office Text") -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": text})
    writer.write(buf)
    return buf.getvalue()


def _make_zip_bytes(entries: dict[str, bytes], *, gbk_names: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    replacements: list[tuple[bytes, bytes]] = []
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
        for idx, (zh_name, content) in enumerate((gbk_names or {}).items()):
            raw_gbk = zh_name.encode("gb18030")
            placeholder = (f"GBK{idx}_" + "X" * len(raw_gbk))[: len(raw_gbk)].encode("ascii")
            zf.writestr(placeholder.decode("ascii"), content)
            replacements.append((placeholder, raw_gbk))
    raw = buf.getvalue()
    for placeholder, raw_gbk in replacements:
        raw = raw.replace(placeholder, raw_gbk)
    return raw


def _make_docm_bytes() -> bytes:
    """Build a realistic macro-enabled .docm package with real .docm main content type."""
    from docx import Document as DocxDocument

    src_buf = io.BytesIO()
    doc = DocxDocument()
    doc.add_paragraph("专利交底书测试正文")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "发明名称"
    table.cell(0, 1).text = "无人机集群路径规划方法"
    doc.save(src_buf)
    src_buf.seek(0)

    out_buf = io.BytesIO()
    with zipfile.ZipFile(src_buf, "r") as zin, zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "[Content_Types].xml":
                data = data.replace(
                    b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                    b"application/vnd.ms-word.document.macroEnabled.main+xml",
                )
            zout.writestr(info, data)
    return out_buf.getvalue()


class SystemAdaptationM1ToM6Tests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp_dir.cleanup)
        cls.enterClassContext(
            override_settings(
                MEDIA_ROOT=cls._tmp_dir.name,
                MEILI_ENABLED=False,
                DEV_SYNC_FILE_PROCESSING=True,
            )
        )

    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.admin = User.objects.create_user(
            "adapt_admin",
            password="SafePassword!2026",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(user=self.admin, must_change_password=False)
        self.member = User.objects.create_user("adapt_member", password="SafePassword!2026")
        UserAccountState.objects.create(user=self.member, must_change_password=False)

        self.public_group, _ = ArchiveGroup.objects.get_or_create(
            name="公共资料", defaults={"is_public": True, "is_active": True}
        )
        self.private_group = ArchiveGroup.objects.create(name="受限科研项目组", is_public=False, is_active=True)
        self.private_group.members.add(self.admin, self.member)
        self.private_group.managers.add(self.admin)
        self.folder = Folder.objects.create(group=self.private_group, name="科研归档", created_by=self.admin)

        _, self.pat_raw = PersonalAccessToken.create_token(
            user=self.admin,
            name="adapt-pat",
            scopes=["read", "write", "delete"],
        )

    def _auth_headers(self):
        return {"HTTP_AUTHORIZATION": f"Bearer {self.pat_raw}"}

    def _make_material(
        self,
        *,
        title: str,
        filename: str = "sample.txt",
        content: bytes = b"hello world",
        record_type: str = Material.RecordType.MATERIAL,
        document_date: date | None = None,
        extra_metadata: dict | None = None,
        group=None,
        folder=None,
    ):
        mat = Material.objects.create(
            title=title,
            record_type=record_type,
            document_date=document_date,
            extra_metadata=extra_metadata or {},
            uploaded_by=self.admin,
            folder=folder or self.folder,
        )
        mat.groups.add(group or self.private_group)
        ver = create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile(filename, content),
            user=self.admin,
            version_number=1,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_m1_record_types_extra_metadata_web_upload_edit_and_detail(self):
        self.client.force_login(self.admin)
        upload_resp = self.client.post(
            reverse("upload"),
            {
                "folder": str(self.folder.pk),
                "groups": [str(self.private_group.pk)],
                "record_type": Material.RecordType.PATENT,
                "title": "无人机路径规划发明专利",
                "document_date": "2025-09-01",
                "extra_patent_number": "CN202310405415.6",
                "extra_legal_status": "已转让",
                "extra_inventors": "彭超达、雷浩",
                "extra_cold_storage_path": "/data/Data/团队冷存储归档/patent_bundle.7z",
                "extra_cold_storage_sha256": "a" * 64,
                "files": SimpleUploadedFile("patent.txt", b"patent text"),
            },
        )
        self.assertEqual(upload_resp.status_code, 302)
        mat = Material.objects.get(title="无人机路径规划发明专利")
        self.assertEqual(mat.record_type, Material.RecordType.PATENT)
        self.assertEqual(mat.document_date, date(2025, 9, 1))
        self.assertEqual(mat.extra_metadata["patent_number"], "CN202310405415.6")
        self.assertEqual(mat.extra_metadata["legal_status"], "已转让")
        self.assertEqual(mat.extra_metadata["cold_storage_sha256"], "a" * 64)

        detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "专利与软著")
        self.assertContains(detail_resp, "CN202310405415.6")
        self.assertContains(detail_resp, "已转让")
        self.assertContains(detail_resp, "冷存储归档路径")
        self.assertContains(detail_resp, "extra-meta-cold_storage_sha256-")

        # Edit switches to PROJECT and preserves document_date + updates extra_metadata
        edit_resp = self.client.post(
            reverse("edit_material", args=[mat.pk]),
            {
                "title": mat.title,
                "description": "项目说明",
                "record_type": Material.RecordType.PROJECT,
                "document_date": "2026-03-15",
                "groups": [str(self.private_group.pk)],
                "extra_project_code": "2026A1515012270",
                "extra_project_year": "2026",
                "extra_project_stage": "任务书",
                "extra_cold_storage_path": "/data/Data/团队冷存储归档/project_bundle.7z",
            },
        )
        self.assertRedirects(edit_resp, reverse("material_detail", args=[mat.pk]))
        mat.refresh_from_db()
        self.assertEqual(mat.record_type, Material.RecordType.PROJECT)
        self.assertEqual(mat.document_date, date(2026, 3, 15))
        self.assertEqual(mat.extra_metadata["project_code"], "2026A1515012270")
        self.assertEqual(mat.extra_metadata["project_year"], "2026")

        # Invalid year rejected cleanly AND preserves user's submitted raw value in re-rendered input
        bad_resp = self.client.post(
            reverse("edit_material", args=[mat.pk]),
            {
                "title": mat.title,
                "record_type": Material.RecordType.PROJECT,
                "groups": [str(self.private_group.pk)],
                "extra_project_year": "9999",
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertContains(bad_resp, "1500–2200")
        self.assertContains(bad_resp, 'name="extra_project_year" value="9999"')

        # Custom imported choice value is preserved in edit <select> options
        mat.extra_metadata = {**mat.extra_metadata, "project_stage": "中期检查（自定义）"}
        mat.save(update_fields=["extra_metadata"])
        edit_page = self.client.get(reverse("edit_material", args=[mat.pk]))
        self.assertEqual(edit_page.status_code, 200)
        self.assertContains(edit_page, 'value="中期检查（自定义）" selected')

    def test_m1_and_m5_cross_type_year_date_extra_search_and_no_residual_pub_leak(self):
        project_mat, project_ver = self._make_material(
            title="2026省自然面上项目书",
            record_type=Material.RecordType.PROJECT,
            document_date=None,
            extra_metadata={
                "project_code": "2026A1515012270",
                "project_year": "2026",
                "funding_agency": "广东省基金委",
            },
        )
        thesis_mat, thesis_ver = self._make_material(
            title="董国兵硕士学位论文",
            record_type=Material.RecordType.THESIS,
            document_date=date(2026, 5, 22),
            extra_metadata={"student_name": "董国兵", "graduation_year": "2026", "advisor": "彭超达"},
        )
        # Switched from publication -> project with residual PublicationMetadata(year=2022) MUST NOT match year=2022
        residual_mat, _ = self._make_material(
            title="切换类型含残留书目",
            record_type=Material.RecordType.PROJECT,
            document_date=None,
            extra_metadata={},
        )
        PublicationMetadata.objects.create(
            material=residual_mat,
            authors="ResidualAuthor",
            publication_year=2022,
            publication_date=date(2022, 4, 1),
        )

        self.assertEqual(extract_effective_year(project_mat), 2026)
        self.assertEqual(extract_effective_year(thesis_mat), 2026)
        self.assertIsNone(extract_effective_year(residual_mat))

        doc = search_document(project_ver)
        self.assertEqual(doc["effective_year"], 2026)
        self.assertIn("2026A1515012270", doc["extra_metadata_text"])
        self.assertIn("广东省基金委", doc["extra_metadata_text"])

        # DB fallback Chinese & ASCII extra_metadata search + snippet highlighting
        zh_hits = list(search_materials(self.admin, "广东省基金委"))
        self.assertEqual([m.pk for m in zh_hits], [project_mat.pk])
        code_hits = list(search_materials(self.admin, "2026A1515012270"))
        self.assertEqual([m.pk for m in code_hits], [project_mat.pk])
        snippet, source = build_search_snippet(project_mat, "广东省基金委")
        self.assertEqual(source, "扩展属性")
        self.assertIn("广东省基金委", str(snippet))

        # Web home ?year=2026 matches project & thesis, ?year=2022 returns 0 (no residual leak!)
        self.client.force_login(self.admin)
        y2026 = self.client.get(reverse("home"), {"year": "2026"})
        self.assertEqual({m.pk for m in y2026.context["page_obj"]}, {project_mat.pk, thesis_mat.pk})
        y2022 = self.client.get(reverse("home"), {"year": "2022"})
        self.assertEqual(y2022.context["page_obj"].paginator.count, 0)

        # Web home ?document_after=2026-05-01 matches non-material record type (thesis)
        doc_after = self.client.get(reverse("home"), {"document_after": "2026-05-01"})
        self.assertEqual([m.pk for m in doc_after.context["page_obj"]], [thesis_mat.pk])

        # Agent API parity for ?year=, ?record_type=, ?document_after=
        api_y2026 = self.client.get("/api/v1/materials/?year=2026", **self._auth_headers())
        self.assertEqual(api_y2026.status_code, 200)
        self.assertEqual({item["id"] for item in api_y2026.json()["items"]}, {project_mat.pk, thesis_mat.pk})

        api_y2022 = self.client.get("/api/v1/materials/?year=2022", **self._auth_headers())
        self.assertEqual(api_y2022.status_code, 200)
        self.assertEqual(api_y2022.json()["items"], [])

        api_thesis = self.client.get(
            "/api/v1/materials/?record_type=thesis&document_after=2026-05-01", **self._auth_headers()
        )
        self.assertEqual([item["id"] for item in api_thesis.json()["items"]], [thesis_mat.pk])

        # SavedFilter quick save default label for new record_type
        sf_resp = self.client.post(
            reverse("saved_filters"),
            {"mode": "quick", "query_string": "record_type=thesis&year=2026"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(sf_resp.status_code, 201)
        self.assertIn("学位论文", sf_resp.json()["filter"]["name"])

    def test_m1_agent_api_upload_and_patch_extra_metadata(self):
        upload = self.client.post(
            "/api/v1/materials/upload/",
            {
                "folder_id": str(self.folder.pk),
                "record_type": Material.RecordType.THESIS,
                "document_date": "2026-06-01",
                "extra_metadata": json.dumps(
                    {"student_name": "黄浚", "graduation_year": "2026", "degree_level": "硕士"}
                ),
                "file": SimpleUploadedFile("thesis.txt", b"thesis content"),
            },
            **self._auth_headers(),
        )
        self.assertEqual(upload.status_code, 201)
        item = upload.json()["items"][0]
        self.assertEqual(item["record_type"], "thesis")
        self.assertEqual(item["document_date"], "2026-06-01")
        self.assertEqual(item["extra_metadata"]["student_name"], "黄浚")

        # Unknown key rejected strictly
        bad_patch = self.client.patch(
            f"/api/v1/materials/{item['id']}/",
            data=json.dumps(
                {
                    "expected_updated_at": item["version_token"],
                    "extra_metadata": {"unknown_key": "bad"},
                }
            ),
            content_type="application/json",
            **self._auth_headers(),
        )
        self.assertEqual(bad_patch.status_code, 400)

        # Partial merge + clear one key
        ok_patch = self.client.patch(
            f"/api/v1/materials/{item['id']}/",
            data=json.dumps(
                {
                    "expected_updated_at": item["version_token"],
                    "extra_metadata": {"advisor": "彭超达", "degree_level": None},
                }
            ),
            content_type="application/json",
            **self._auth_headers(),
        )
        self.assertEqual(ok_patch.status_code, 200)
        patched_meta = ok_patch.json()["extra_metadata"]
        self.assertEqual(patched_meta["student_name"], "黄浚")
        self.assertEqual(patched_meta["advisor"], "彭超达")
        self.assertNotIn("degree_level", patched_meta)

        # Verify normalization utility directly
        cleaned, errs = normalize_extra_metadata({"cold_storage_size": "1.51 GiB", "unknown": "x"}, strict=False)
        self.assertEqual(errs, {})
        self.assertEqual(cleaned, {"cold_storage_size": "1.51 GiB"})
        mat_obj = Material.objects.get(pk=item["id"])
        display_rows = build_extra_metadata_display(mat_obj)
        self.assertEqual([r["key"] for r in display_rows], ["graduation_year", "student_name", "advisor"])

    def test_m2_category_sort_order_description_and_new_relation_types(self):
        self.client.force_login(self.admin)
        r1 = self.client.post(
            reverse("manage_categories"),
            {"name": "实验代码", "sort_order": "50", "description": "清洗后算法源码包", "is_active": "on"},
        )
        self.assertRedirects(r1, reverse("manage_categories"))
        r2 = self.client.post(
            reverse("manage_categories"),
            {"name": "期刊论文", "sort_order": "10", "description": "公开发表期刊论文", "is_active": "on"},
        )
        self.assertRedirects(r2, reverse("manage_categories"))
        # Backward compatible omission of sort_order defaults to 0
        r3 = self.client.post(reverse("manage_categories"), {"name": "置顶分类", "is_active": "on"})
        self.assertRedirects(r3, reverse("manage_categories"))

        ordered_names = list(MaterialCategory.objects.values_list("name", flat=True))
        self.assertEqual(ordered_names, ["置顶分类", "期刊论文", "实验代码"])

        me_resp = self.client.get("/api/v1/me/", **self._auth_headers())
        self.assertEqual(me_resp.status_code, 200)
        cats = me_resp.json()["categories"]
        self.assertEqual([c["name"] for c in cats], ["置顶分类", "期刊论文", "实验代码"])
        self.assertEqual(cats[1]["sort_order"], 10)
        self.assertEqual(cats[1]["description"], "公开发表期刊论文")

        # New relation types work via model and API
        m_thesis, _ = self._make_material(title="论文A", record_type=Material.RecordType.THESIS)
        m_code, _ = self._make_material(title="源码包A", record_type=Material.RecordType.CODE_DATA)
        rel_resp = self.client.post(
            f"/api/v1/materials/{m_thesis.pk}/relations/",
            data=json.dumps(
                {"target_material_id": m_code.pk, "relation_type": MaterialRelation.RelationType.THESIS_CODE}
            ),
            content_type="application/json",
            **self._auth_headers(),
        )
        self.assertEqual(rel_resp.status_code, 201)
        self.assertEqual(rel_resp.json()["relation"]["relation_type"], "thesis_code")
        self.assertEqual(rel_resp.json()["relation"]["relation_label"], "学位论文 ↔ 代码/数据")

    def test_m3_safe_zip_preview_gbk_truncation_indexing_and_no_inline_stream(self):
        self.assertIn(".zip", ARCHIVE_PREVIEW_EXTENSIONS)
        zip_bytes = _make_zip_bytes(
            {
                "ARCHIVE_README.md": "# 算法源码说明\n包含核心 MATLAB 求解器\n".encode(),
                "src/main.m": b"function y = main(x)\ny = x + 1;\nend\n",
                "src/helper.py": b"print('ok')\n",
            },
            gbk_names={"中文目录/实验说明.txt": "中文内容".encode("gb18030")},
        )
        mat, ver = self._make_material(
            title="清洗源码包",
            filename="algo_clean.zip",
            content=zip_bytes,
            record_type=Material.RecordType.CODE_DATA,
        )
        status = process_version(ver.pk, force=True)
        ver.refresh_from_db()
        self.assertEqual(status, MaterialVersion.Status.READY)
        self.assertEqual(ver.content_type, "application/zip")
        self.assertIn("核心 MATLAB 求解器", ver.extracted_text)
        self.assertIn("中文目录/实验说明.txt", ver.extracted_text)
        self.assertIn("src/main.m", ver.extracted_text)
        self.assertTrue(can_preview_version(ver))

        self.client.force_login(self.admin)
        detail = self.client.get(reverse("material_detail", args=[mat.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "中文目录/实验说明.txt")
        self.assertContains(detail, "src/main.m")

        preview_page = self.client.get(reverse("preview_material", args=[mat.pk]))
        self.assertEqual(preview_page.status_code, 200)
        self.assertContains(preview_page, "中文目录/实验说明.txt")

        # CRITICAL SECURITY INVARIANT: preview_content MUST NEVER stream raw .zip inline!
        content_resp = self.client.get(reverse("preview_content", args=[mat.pk]))
        self.assertEqual(content_resp.status_code, 404)

        # Truncation boundary (max_entries=2)
        with override_settings(PREVIEW_ZIP_MAX_ENTRIES=2):
            data = inspect_zip_archive(ver.original_file)
            self.assertEqual(data["total_files"], 4)
            self.assertTrue(data["truncated"])
            self.assertEqual(len(data["entries"]), 2)

        # Zip-bomb immunity: declared huge uncompressed README (>128 KiB / high ratio) must NOT decompress
        bomb_buf = io.BytesIO()
        with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("ARCHIVE_README.md", b"A" * (512 * 1024))
            zf.writestr("code.m", b"x = 1;")
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            tmp.write(bomb_buf.getvalue())
            tmp_path = Path(tmp.name)
        try:
            idx_text = _extract_zip_index_text(tmp_path)
            self.assertNotIn("AAAA" * 1000, idx_text)
            self.assertIn("code.m", idx_text)
        finally:
            tmp_path.unlink(missing_ok=True)

        # Empty valid .zip previews cleanly without error
        empty_zip = b"PK\x05\x06" + b"\x00" * 18
        empty_mat, empty_ver = self._make_material(title="空压缩包", filename="empty.zip", content=empty_zip)
        self.assertEqual(process_version(empty_ver.pk, force=True), MaterialVersion.Status.READY)
        empty_detail = self.client.get(reverse("material_detail", args=[empty_mat.pk]))
        self.assertEqual(empty_detail.status_code, 200)
        self.assertContains(empty_detail, "压缩包内暂无文件")

        # Corrupt .zip fails cleanly
        bad_mat, bad_ver = self._make_material(title="损坏压缩包", filename="corrupt.zip", content=b"not a zip at all")
        bad_status = process_version(bad_ver.pk, force=True)
        self.assertEqual(bad_status, MaterialVersion.Status.FAILED)
        self.assertEqual(self.client.get(reverse("preview_material", args=[bad_mat.pk])).status_code, 302)
        self.assertEqual(self.client.get(reverse("preview_content", args=[bad_mat.pk])).status_code, 404)

    def test_m4_matlab_bib_code_and_legacy_macro_office_support(self):
        self.assertIn(".m", CODE_TEXT_PREVIEW_EXTENSIONS)
        self.assertIn(".bib", CODE_TEXT_PREVIEW_EXTENSIONS)
        for ext in (".doc", ".xls", ".ppt", ".docm"):
            self.assertIn(ext, OFFICE_PREVIEW_EXTENSIONS)

        # .m and .bib code preview + text extraction
        m_mat, m_ver = self._make_material(
            title="MATLAB 算法脚本",
            filename="uav_planner.m",
            content=b"% UAV Planner\nfunction path = uav_planner(map)\npath = map;\nend\n",
        )
        bib_mat, bib_ver = self._make_material(
            title="论文引用文件",
            filename="paper.bib",
            content=b"@article{peng2026,\n  title={UAV Swarm Optimization},\n  year={2026}\n}\n",
        )
        self.assertEqual(process_version(m_ver.pk, force=True), MaterialVersion.Status.READY)
        self.assertEqual(process_version(bib_ver.pk, force=True), MaterialVersion.Status.READY)
        m_ver.refresh_from_db()
        bib_ver.refresh_from_db()
        self.assertIn("uav_planner", m_ver.extracted_text)
        self.assertIn("UAV Swarm Optimization", bib_ver.extracted_text)
        self.assertTrue(can_preview_version(m_ver))
        self.assertTrue(can_preview_version(bib_ver))

        # Valid OLE2 .doc passes signature check and converts via mocked LibreOffice
        ole2_payload = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + struct.pack("<I", 0) * 32
        doc_mat, doc_ver = self._make_material(title="诚信承诺书", filename="promise.doc", content=ole2_payload)
        self.assertTrue(_is_office_archive(doc_ver.original_file.path, ".doc"))

        def fake_office_preview(version, source_path, ext=None):
            version.preview_file.save(f"{version.pk}.pdf", File(io.BytesIO(_make_pdf_bytes("OLE2"))), save=False)

        with patch("library.services.tasks._create_office_preview", side_effect=fake_office_preview):
            self.assertEqual(process_version(doc_ver.pk, force=True), MaterialVersion.Status.READY)
        doc_ver.refresh_from_db()
        self.assertEqual(doc_ver.content_type, "application/msword")
        self.assertTrue(bool(doc_ver.preview_file))
        self.assertTrue(can_preview_version(doc_ver))

        # Valid real .docm extracts paragraph + table text directly from word/document.xml even if LibreOffice fails
        docm_mat, docm_ver = self._make_material(
            title="专利技术交底书", filename="disclosure.docm", content=_make_docm_bytes()
        )
        with patch("library.services.tasks._create_office_preview", side_effect=RuntimeError("libreoffice down")):
            self.assertEqual(process_version(docm_ver.pk, force=True), MaterialVersion.Status.READY)
        docm_ver.refresh_from_db()
        self.assertIn("专利交底书测试正文", docm_ver.extracted_text)
        self.assertIn("无人机集群路径规划方法", docm_ver.extracted_text)
        self.assertIn("在线转换预览暂不可用", docm_ver.error_message)
        with patch("library.services.tasks._create_office_preview", side_effect=fake_office_preview):
            self.assertEqual(process_version(docm_ver.pk, force=True), MaterialVersion.Status.READY)
        docm_ver.refresh_from_db()
        self.assertIn("专利交底书测试正文", docm_ver.extracted_text)
        self.assertIn("无人机集群路径规划方法", docm_ver.extracted_text)
        self.assertTrue(bool(docm_ver.preview_file))
        self.assertIn("无人机集群路径规划方法", _extract_word_xml_text(docm_ver.original_file.path))

        # Valid OLE2 .doc gracefully degrades if LibreOffice conversion fails (remains READY & downloadable)
        degrade_mat, degrade_ver = self._make_material(
            title="转换降级DOC", filename="degrade.doc", content=ole2_payload
        )
        with patch("library.services.tasks._create_office_preview", side_effect=RuntimeError("libreoffice failed")):
            self.assertEqual(process_version(degrade_ver.pk, force=True), MaterialVersion.Status.READY)
        degrade_ver.refresh_from_db()
        self.assertFalse(bool(degrade_ver.preview_file))
        self.assertIn("在线转换预览暂不可用", degrade_ver.error_message)

        # Spoofed .doc with wrong magic fails signature validation
        spoof_mat, spoof_ver = self._make_material(title="伪造DOC", filename="spoof.doc", content=b"plain text spoof")
        self.assertEqual(process_version(spoof_ver.pk, force=True), MaterialVersion.Status.FAILED)

        # Capabilities endpoint exposes updated formats & record/relation types
        caps = self.client.get("/api/v1/capabilities/", **self._auth_headers()).json()
        self.assertIn(".zip", caps["supported_formats"]["previewable_extensions"])
        self.assertIn(".zip", caps["supported_formats"]["archive_preview_extensions"])
        self.assertIn(".m", caps["supported_formats"]["text_extensions"])
        self.assertIn(".bib", caps["supported_formats"]["text_extensions"])
        self.assertIn(".doc", caps["supported_formats"]["office_extensions"])
        self.assertIn(".docm", caps["supported_formats"]["office_extensions"])
        self.assertEqual(len(caps["record_types"]), 7)
        self.assertEqual(len(caps["relation_types"]), 14)
        rel_values = {item["value"] for item in caps["relation_types"]}
        for academic_rel in ("cites", "extends", "rebuttal", "supersedes"):
            self.assertIn(academic_rel, rel_values)

    def test_m5_m6_manage_groups_acl_badges_material_count_and_collection_copy(self):
        self._make_material(title="活跃私有资料", group=self.private_group, folder=self.folder)
        deleted_mat, _ = self._make_material(title="已删资料", group=self.private_group, folder=self.folder)
        deleted_mat.deleted_at = deleted_mat.created_at
        deleted_mat.save(update_fields=["deleted_at"])

        col = MaterialCollection.objects.create(name="低空无人机专题", created_by=self.admin)
        col.groups.add(self.private_group)

        self.client.force_login(self.admin)
        groups_resp = self.client.get(reverse("manage_groups"))
        self.assertEqual(groups_resp.status_code, 200)
        self.assertContains(groups_resp, "acl-badge is-public")
        self.assertContains(groups_resp, "acl-badge is-private")
        self.assertContains(groups_resp, "受限私有")
        group_map = {g.name: g for g in groups_resp.context["groups"]}
        self.assertEqual(group_map["受限科研项目组"].material_count, 1)

        # M6 wording check
        for url_name in ("home", "management_home", "manage_collections", "upload"):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "专题合集")
            self.assertNotContains(resp, "旧资料集合")

    def test_type_switch_no_stale_extra_metadata_leak_and_multi_year_meili_parity(self):
        # Project with distinct document_date (2025) and project_year (2026) + common cold_storage_path
        mat, ver = self._make_material(
            title="2026国自然草稿",
            record_type=Material.RecordType.PROJECT,
            document_date=date(2025, 12, 15),
            extra_metadata={
                "project_code": "NSFC-STALE-CODE",
                "project_year": "2026",
                "funding_agency": "国自然专用字段",
                "cold_storage_path": "/data/Data/团队冷存储归档/nsfc_drafts.7z",
            },
        )
        self.assertEqual(extract_effective_year(mat), 2026)
        self.assertEqual(extract_effective_years(mat), [2025, 2026])
        self.assertTrue(material_matches_year(mat, 2025))
        self.assertTrue(material_matches_year(mat, 2026))
        doc = search_document(ver)
        self.assertEqual(doc["effective_year"], 2026)
        self.assertEqual(doc["effective_years"], [2025, 2026])

        # Switch to PATENT (without document_date) via Web Edit while preserving stale project keys in DB
        self.client.force_login(self.admin)
        edit_resp = self.client.post(
            reverse("edit_material", args=[mat.pk]),
            {
                "title": mat.title,
                "record_type": Material.RecordType.PATENT,
                "document_date": "",
                "groups": [str(self.private_group.pk)],
                "extra_patent_number": "CN20269999999.1",
                "extra_cold_storage_path": "/data/Data/团队冷存储归档/nsfc_drafts.7z",
                # Inactive section garbage in no-JS POST must be ignored, not reject form
                "extra_graduation_year": "not-a-year",
            },
        )
        self.assertRedirects(edit_resp, reverse("material_detail", args=[mat.pk]))
        mat.refresh_from_db()
        self.assertEqual(mat.record_type, Material.RecordType.PATENT)
        # Stale project keys are preserved non-destructively in DB, but NEVER leak to display/search/year
        self.assertEqual(mat.extra_metadata["project_year"], "2026")
        display_keys = [r["key"] for r in build_extra_metadata_display(mat)]
        self.assertIn("patent_number", display_keys)
        self.assertIn("cold_storage_path", display_keys)
        self.assertNotIn("project_code", display_keys)
        self.assertNotIn("project_year", display_keys)
        self.assertNotIn("funding_agency", display_keys)

        detail_resp = self.client.get(reverse("material_detail", args=[mat.pk]))
        self.assertContains(detail_resp, "CN20269999999.1")
        self.assertContains(detail_resp, "/data/Data/团队冷存储归档/nsfc_drafts.7z")
        detail_html = detail_resp.content.decode()
        active_detail_html = re.sub(
            r'<section id="audit-history-section".*?</section>',
            "",
            detail_html,
            flags=re.DOTALL,
        )
        self.assertNotIn("NSFC-STALE-CODE", active_detail_html)
        self.assertNotIn("国自然专用字段", active_detail_html)

        self.assertNotIn("NSFC-STALE-CODE", extra_metadata_search_text(mat))
        self.assertIn("CN20269999999.1", extra_metadata_search_text(mat))
        self.assertIn("nsfc_drafts.7z", extra_metadata_search_text(mat))
        self.assertEqual(list(search_materials(self.admin, "NSFC-STALE-CODE")), [])
        self.assertEqual([m.pk for m in search_materials(self.admin, "CN20269999999.1")], [mat.pk])
        self.assertEqual([m.pk for m in search_materials(self.admin, "nsfc_drafts.7z")], [mat.pk])

        # Year filter must NOT leak stale project_year=2026 after switching to PATENT
        self.assertIsNone(extract_effective_year(mat))
        self.assertEqual(extract_effective_years(mat), [])
        self.assertFalse(material_matches_year(mat, 2026))
        self.assertEqual(self.client.get(reverse("home"), {"year": "2026"}).context["page_obj"].paginator.count, 0)
        api_y = self.client.get("/api/v1/materials/?year=2026", **self._auth_headers())
        self.assertEqual(api_y.json()["items"], [])

        # Existing int year stored directly in JSONField is normalized and preserved on Web Edit
        mat_int, _ = self._make_material(
            title="整型年份记录",
            record_type=Material.RecordType.PROJECT,
            extra_metadata={"project_year": 2025, "project_code": "INT-2025"},
        )
        r_keep = self.client.post(
            reverse("edit_material", args=[mat_int.pk]),
            {
                "title": mat_int.title,
                "record_type": Material.RecordType.PROJECT,
                "groups": [str(self.private_group.pk)],
                "extra_project_code": "INT-2025",
            },
        )
        self.assertRedirects(r_keep, reverse("material_detail", args=[mat_int.pk]))
        mat_int.refresh_from_db()
        self.assertEqual(mat_int.extra_metadata["project_year"], "2025")

    def test_gb18030_matlab_decoding_and_zip_edge_cases(self):
        # 1. GB18030-encoded .m file decodes cleanly in both preview and background indexing
        gbk_matlab = "% 产生均匀分布的权重向量\nfunction w = generateWeight(n)\nw = ones(n, 1);\nend\n".encode(
            "gb18030"
        )
        m_mat, m_ver = self._make_material(title="GBK MATLAB脚本", filename="generateWeight.m", content=gbk_matlab)
        self.assertEqual(process_version(m_ver.pk, force=True), MaterialVersion.Status.READY)
        m_ver.refresh_from_db()
        self.assertIn("产生均匀分布的权重向量", m_ver.extracted_text)
        self.assertNotIn("\ufffd", m_ver.extracted_text)
        preview_text, _, _ = read_bounded_text(m_ver.original_file)
        self.assertIn("产生均匀分布的权重向量", preview_text)
        self.assertNotIn("\ufffd", preview_text)

        # Truncated UTF-8 multi-byte character at boundary does not fall back to GB18030 mojibake
        utf8_bytes = "中文路径规划测试".encode()
        decoded_trunc = decode_text_bytes(utf8_bytes[:7], truncated=True)
        self.assertEqual(decoded_trunc, "中文")

        # 2. Windows backslash ZIP entries normalize cleanly + README fallback when first README is oversized
        win_buf = io.BytesIO()
        with zipfile.ZipFile(win_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("v1.0\\dir\\", b"")
            zf.writestr("v1.0\\README", b"no ext readme")
            zf.writestr("ARCHIVE_README.md", b"X" * (200 * 1024))
            zf.writestr("README.md", "备用说明文档：多目标进化算法\n".encode("gb18030"))
        win_mat, win_ver = self._make_material(title="Win路径ZIP", filename="win_paths.zip", content=win_buf.getvalue())
        zip_info = inspect_zip_archive(win_ver.original_file)
        self.assertEqual(zip_info["dir_count"], 1)
        self.assertEqual(zip_info["total_files"], 3)
        ext_map = {item["ext"]: item["count"] for item in zip_info["top_extensions"]}
        self.assertIn("(无扩展名)", ext_map)
        self.assertNotIn(".0\\readme", ext_map)

        idx_text = _extract_zip_index_text(win_ver.original_file.path)
        self.assertIn("备用说明文档：多目标进化算法", idx_text)
        self.assertIn("v1.0/README", idx_text)

        # preview_material parses ZIP Central Directory only once
        self.client.force_login(self.admin)
        with patch("library.views.files.inspect_zip_archive", wraps=inspect_zip_archive) as mock_inspect:
            with patch("library.services.preview.inspect_zip_archive", wraps=inspect_zip_archive) as mock_srv_inspect:
                resp = self.client.get(reverse("preview_material", args=[win_mat.pk]))
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(mock_inspect.call_count, 1)
                self.assertEqual(mock_srv_inspect.call_count, 0)

    def test_agent_cli_supports_all_record_types_relation_types_and_extra_metadata(self):
        import importlib.util

        cli_path = Path(__file__).resolve().parents[2] / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"
        spec = importlib.util.spec_from_file_location("teaminfo_cli_adapt_test", cli_path)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        parser = cli.build_parser()

        for rt in Material.RecordType.values:
            ns_search = parser.parse_args(["search", "--record-type", rt])
            self.assertEqual(ns_search.record_type, rt)
            ns_up = parser.parse_args(
                ["upload", "a.pdf", "--record-type", rt, "--extra-metadata-json", '{"source_note":"ok"}']
            )
            self.assertEqual(ns_up.record_type, rt)
            self.assertEqual(ns_up.extra_metadata_json, '{"source_note":"ok"}')
            ns_upd = parser.parse_args(
                ["update", "1", "--expected-updated-at", "tok", "--record-type", rt, "--extra-metadata-json", "{}"]
            )
            self.assertEqual(ns_upd.record_type, rt)
            self.assertEqual(ns_upd.extra_metadata_json, "{}")

        for rel in MaterialRelation.RelationType.values:
            ns_rel = parser.parse_args(["relate", "add", "1", "2", "--type", rel])
            self.assertEqual(ns_rel.relation_type, rel)

    def test_process_version_sanitizes_pdf_utf16_surrogates(self):
        """pypdf can emit lone/paired UTF-16 surrogates for math glyphs; ensure UTF-8 safe persistence."""
        from types import SimpleNamespace

        from library.services.tasks import _sanitize_extracted_text, process_version

        raw_math = "模型 \ud835fire 与变量 \ud835\udc5b\ud835\udc61\x00测试"
        sanitized = _sanitize_extracted_text(raw_math)
        self.assertEqual(sanitized, "模型 fire 与变量 𝑛𝑡测试")
        sanitized.encode("utf-8")

        _, version = self._make_material(
            title="含数学符号PDF",
            filename="math_surrogates.pdf",
            content=b"%PDF-1.4\n%%EOF\n",
        )
        fake_reader = SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: raw_math)])
        with patch("library.services.tasks.PdfReader", return_value=fake_reader):
            status = process_version(version.pk, force=True)

        version.refresh_from_db()
        self.assertEqual(status, MaterialVersion.Status.READY)
        self.assertEqual(version.status, MaterialVersion.Status.READY)
        self.assertEqual(version.extracted_text, "模型 fire 与变量 𝑛𝑡测试")
        version.extracted_text.encode("utf-8")

    def test_p2_2_system_status_5_orphan_categories_rq_depths_and_audit_action(self):
        import sys
        from unittest.mock import MagicMock

        from library.services.audit import AUDIT_ACTION_GROUPS, AUDIT_ACTION_LABELS, describe_audit_action

        self.assertIn("system.storage.refresh", AUDIT_ACTION_GROUPS["system"])
        self.assertIn("system.storage.refresh", AUDIT_ACTION_LABELS)
        self.assertNotEqual(describe_audit_action("system.storage.refresh")[0], "其他")

        fake_orphans = {
            "orphan_stored_file_count": 1,
            "orphan_stored_file_bytes": 100,
            "orphan_preview_count": 2,
            "orphan_preview_bytes": 200,
            "untracked_object_count": 3,
            "untracked_object_bytes": 300,
            "orphan_original_count": 4,
            "orphan_original_bytes": 400,
            "orphan_thumbnail_count": 5,
            "orphan_thumbnail_bytes": 500,
            "orphan_file_count": 15,
            "orphan_reclaimable_bytes": 1500,
        }

        queue_depths = {"default": 7, "search": 11, "notifications": 13, "ocr": 17}
        failed_counts = {"default": 2, "search": 3, "notifications": 4, "ocr": 6}

        def _fake_queue(name, connection=None):
            q = MagicMock()
            q.count = queue_depths[name]
            return q

        def _fake_failed_registry(name, connection=None):
            reg = MagicMock()
            reg.count = failed_counts[name]
            return reg

        fake_redis_mod = MagicMock()
        fake_rq_mod = MagicMock()
        fake_rq_mod.Worker.all.return_value = [MagicMock()]
        fake_rq_mod.Queue.side_effect = _fake_queue
        fake_rq_reg_mod = MagicMock()
        fake_rq_reg_mod.FailedJobRegistry.side_effect = _fake_failed_registry

        self.client.force_login(self.admin)
        with (
            override_settings(DEV_SYNC_FILE_PROCESSING=False, REDIS_URL="redis://127.0.0.1:6379/0"),
            patch("library.views.system.estimate_orphan_storage", return_value=fake_orphans),
            patch.dict(
                sys.modules,
                {"redis": fake_redis_mod, "rq": fake_rq_mod, "rq.registry": fake_rq_reg_mod},
            ),
        ):
            resp = self.client.get(reverse("system_status"))

        self.assertEqual(resp.status_code, 200)
        for key, val in fake_orphans.items():
            self.assertEqual(resp.context[key], val, f"Missing/mismatched context key {key}")
        self.assertEqual(resp.context["rq_queue_depth"], 7)
        self.assertEqual(resp.context["rq_search_queue_depth"], 11)
        self.assertEqual(resp.context["rq_notifications_queue_depth"], 13)
        self.assertEqual(resp.context["rq_ocr_queue_depth"], 17)
        self.assertEqual(resp.context["rq_failed_job_count"], 15)
        html = resp.content.decode("utf-8")
        self.assertIn("11", html)
        self.assertIn("15", html)
        self.assertIn("5", html)
        self.assertIn("4", html)
