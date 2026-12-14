from __future__ import annotations

import io
import tarfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from pypdf import PdfReader, PdfWriter

from library.models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Material,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    UserAccountState,
)
from library.services.material_ops.suggested_metadata import (
    adopt_material_suggested_metadata,
    title_is_filename,
)
from library.services.metadata_extract import (
    extract_ooxml_metadata,
    extract_pdf_metadata,
    extract_text_identifiers,
    normalize_doi_value,
)
from library.views._helpers import _version_token
from library.views.materials.metadata import adopt_metadata, convert_to_zip

User = get_user_model()


def _make_user(username: str, *, security_role=UserAccountState.SecurityRole.STANDARD, is_staff=False):
    user = User.objects.create_user(username=username, password="pw", is_staff=is_staff)
    UserAccountState.objects.create(user=user, must_change_password=False, security_role=security_role)
    return user


def _minimal_pdf_bytes() -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(buf)
    return buf.getvalue()


def _make_tgz_bytes(name: str = "doc.txt", body: bytes = b"hello archive") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name)
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


@override_settings(MEILI_ENABLED=False, CLAMAV_ENABLED=False)
class MetadataExtractAndTitleHeuristicTests(TestCase):
    def test_title_is_filename_preserves_natural_titles_and_catches_placeholders(self):
        # Natural-language multi-word English & CJK titles (especially with (VENUE YEAR)) MUST return False
        self.assertFalse(
            title_is_filename(
                "Evolutionary Multi-Objective Path Planning for UAVs (TEVC 2026)",
                "Evolutionary Multi-Objective Path Planning for UAVs (TEVC 2026).pdf",
            )
        )
        self.assertFalse(
            title_is_filename(
                "Safe Navigation in Cluttered Environments (ICRA 2024)",
                "Safe Navigation in Cluttered Environments (ICRA 2024).pdf",
            )
        )
        self.assertFalse(
            title_is_filename(
                "基于多智能体强化学习的路径规划研究 (自动化学报 2025)",
                "基于多智能体强化学习的路径规划研究 (自动化学报 2025).pdf",
            )
        )
        self.assertFalse(
            title_is_filename(
                "基于深度学习的医学影像分割综述",
                "基于深度学习的医学影像分割综述.pdf",
            )
        )
        self.assertFalse(title_is_filename("Federated Learning", "Federated Learning.pdf"))

        # Machine / placeholder / raw extension / stem titles MUST return True
        for raw_title, orig in [
            ("", "a.pdf"),
            ("   ", "a.pdf"),
            ("paper.pdf", "paper.pdf"),
            ("raw_filename.docx", "raw_filename.docx"),
            ("auto_filename", "auto_filename.pdf"),
            ("my-draft-v2", "my-draft-v2.pdf"),
            ("IMG_20250101_1234", "IMG_20250101_1234.jpg"),
            ("Scan_0042", "Scan_0042.pdf"),
            ("Document1", "Document1.docx"),
            ("Untitled", "Untitled.pdf"),
            ("Untitled Document", ""),
            ("未命名", ""),
            ("扫描件_01", ""),
            ("20260101", "20260101.pdf"),
            ("2026-01-01", "2026-01-01.pdf"),
            ("550e8400-e29b-41d4-a716-446655440000", ""),
            ("a1b2c3d4e5f6a7b8c9d0", "a1b2c3d4e5f6a7b8c9d0.pdf"),
            ("wa", "wa.pdf"),
        ]:
            with self.subTest(title=raw_title, orig=orig):
                self.assertTrue(title_is_filename(raw_title, orig))

    def test_extract_pdf_author_fake_doi_and_running_header_noise_filtering(self):
        noisy_authors = [
            "A",
            "AB",
            "86158",
            "123456789",
            "researcher@example.com",
            "Bad\ufffdName",
            "Lenovo",
            "CamScanner",
            "Admin",
            "Administrator",
            "User",
            "Windows",
            "Microsoft",
            "WPS",
            "Adobe",
            "Scanner",
            "DESKTOP-9A8B7C",
        ]
        for bad_author in noisy_authors:
            buf = io.BytesIO()
            w = PdfWriter()
            w.add_blank_page(width=200, height=200)
            w.add_metadata({"/Author": bad_author, "/Title": "Untitled"})
            w.write(buf)
            reader = PdfReader(io.BytesIO(buf.getvalue()))
            res = extract_pdf_metadata(reader)
            self.assertNotIn("authors", res, f"Noise author leaked: {bad_author!r}")
            self.assertNotIn("title", res)

        # Fake template DOIs filtered while real DOI after a template DOI is retained
        self.assertEqual(normalize_doi_value("10.3850/981-973-0000-00-0"), "")
        self.assertEqual(normalize_doi_value("10.1109/0000-0000"), "")
        self.assertEqual(normalize_doi_value("10.1109/TEVC.2026.12345"), "10.1109/tevc.2026.12345")

        text_with_noise = (
            "IEEE TRANSACTIONS ON EVOLUTIONARY COMPUTATION, VOL. 28, NO. 1, FEBRUARY 2026\n"
            "Citation: Author A, Author B (2026) Demo\n"
            "Page 1 of 12\n"
            "Available online at https://example.org/template\n"
            "Template DOI: 10.3850/981-973-0000-00-0\n"
            "Adaptive Evolutionary Path Planning for Multi-UAV Swarms\n"
            "Abstract: We propose a cooperative planner for cluttered environments.\n"
            "Published DOI: 10.1109/TEVC.2026.998877\n"
        )
        hints = extract_text_identifiers(text_with_noise)
        self.assertEqual(hints.get("doi"), "10.1109/TEVC.2026.998877")
        self.assertEqual(
            hints.get("candidate_title"),
            "Adaptive Evolutionary Path Planning for Multi-UAV Swarms",
        )

        # Document with only template DOI yields no doi
        only_fake = extract_text_identifiers("DOI: 10.3850/981-973-0000-00-0\nShort")
        self.assertNotIn("doi", only_fake)

        # OOXML noise creator filtered
        from pathlib import Path
        import tempfile
        import zipfile

        with tempfile.TemporaryDirectory() as tmpd:
            docx_path = Path(tmpd) / "noise.docx"
            with zipfile.ZipFile(docx_path, "w") as zf:
                zf.writestr(
                    "docProps/core.xml",
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                    'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    "<dc:title>Valid OOXML Title</dc:title>"
                    "<dc:creator>CamScanner</dc:creator>"
                    "</cp:coreProperties>",
                )
            ooxml_res = extract_ooxml_metadata(docx_path)
            self.assertEqual(ooxml_res.get("title"), "Valid OOXML Title")
            self.assertNotIn("authors", ooxml_res)


@override_settings(MEILI_ENABLED=False, CLAMAV_ENABLED=False)
class SuggestedMetadataQueueDenoiseAndPaginationTests(TestCase):
    def setUp(self):
        self.editor = _make_user("mq_editor")
        self.grp = ArchiveGroup.objects.create(name="MQ Group", is_active=True, is_public=False)
        GroupMembership.objects.create(user=self.editor, group=self.grp, role=GroupMembership.Role.EDITOR)
        self.grp.members.add(self.editor)
        self.folder = Folder.objects.create(group=self.grp, name="MQ Folder", created_by=self.editor)
        _, self.tok_raw = PersonalAccessToken.create_token(
            user=self.editor,
            name="mq-rw",
            scopes=["read", "write"],
        )

    def _create_mat(
        self,
        title: str,
        *,
        record_type: str = Material.RecordType.MATERIAL,
        original_name: str = "file.pdf",
        suggested_metadata: dict | None = None,
    ) -> Material:
        mat = Material.objects.create(
            title=title,
            record_type=record_type,
            folder=self.folder,
            uploaded_by=self.editor,
        )
        mat.groups.add(self.grp)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name=original_name,
            extension=".pdf",
            file_size=128,
            sha256=f"{mat.pk:064x}",
            status=MaterialVersion.Status.READY,
            suggested_metadata=suggested_metadata or {},
            created_by=self.editor,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat

    def test_queue_excludes_non_pub_bare_author_and_venue_year_false_positives(self):
        # Non-publication with (TEVC 2026) title + bare author suggestion MUST NOT appear in queue
        m_tevc_mat = self._create_mat(
            "Multi-UAV Trajectory Optimization (TEVC 2026)",
            record_type=Material.RecordType.MATERIAL,
            original_name="Multi-UAV Trajectory Optimization (TEVC 2026).pdf",
            suggested_metadata={
                "title": "Multi-UAV Trajectory Optimization",
                "authors": "Alice Smith",
                "source": "pdf",
            },
        )
        # Non-publication with blank description still appears
        m_desc_mat = self._create_mat(
            "Technical Report (ICRA 2024)",
            record_type=Material.RecordType.MATERIAL,
            original_name="Technical Report (ICRA 2024).pdf",
            suggested_metadata={
                "description": "Detailed experimental summary.",
                "source": "pdf",
            },
        )
        # Publication with (TEVC 2026) title & blank author DOES appear (only author blank, not title!)
        m_pub = self._create_mat(
            "Swarm Coordination (TEVC 2026)",
            record_type=Material.RecordType.PUBLICATION,
            original_name="Swarm Coordination (TEVC 2026).pdf",
            suggested_metadata={
                "title": "Swarm Coordination",
                "authors": "Bob Lee",
                "source": "pdf",
            },
        )
        # Real placeholder filename paper.pdf appears with title blank
        m_paper = self._create_mat(
            "paper.pdf",
            record_type=Material.RecordType.PUBLICATION,
            original_name="paper.pdf",
            suggested_metadata={"title": "Recovered Paper Title", "source": "pdf"},
        )

        self.client.force_login(self.editor)
        r_web = self.client.get(reverse("suggested_metadata_queue"))
        self.assertEqual(r_web.status_code, 200)
        web_ids = {e["material"].pk for e in r_web.context["entries"]}
        self.assertNotIn(m_tevc_mat.pk, web_ids)
        self.assertIn(m_desc_mat.pk, web_ids)
        self.assertIn(m_pub.pk, web_ids)
        self.assertIn(m_paper.pk, web_ids)

        r_api = self.client.get(
            "/api/v1/materials/suggested-metadata/",
            HTTP_AUTHORIZATION=f"Bearer {self.tok_raw}",
        )
        self.assertEqual(r_api.status_code, 200)
        by_id = {item["material_id"]: item for item in r_api.json()["items"]}
        self.assertNotIn(m_tevc_mat.pk, by_id)
        self.assertIn(m_desc_mat.pk, by_id)
        self.assertIn(m_pub.pk, by_id)
        self.assertIn(m_paper.pk, by_id)
        self.assertNotIn("title", [f["key"] for f in by_id[m_pub.pk]["blank_fields"]])
        self.assertIn("title", [f["key"] for f in by_id[m_paper.pk]["blank_fields"]])

    def test_queue_db_excludes_dismissed_and_paginates_past_260_records(self):
        # 5 older pending items created first (so they have lowest updated_at/pk, beyond offset 250 if dismissed weren't excluded!)
        pending_ids: list[int] = []
        for idx in range(5):
            m = self._create_mat(
                f"paper_{idx}.pdf",
                record_type=Material.RecordType.PUBLICATION,
                original_name=f"paper_{idx}.pdf",
                suggested_metadata={"title": f"Real Pending {idx}", "source": "pdf"},
            )
            pending_ids.append(m.pk)

        # 265 newer dismissed records (previously [:250] hid all 5 pending items!)
        dismissed_mats = []
        for idx in range(265):
            m = Material(
                title=f"dismissed_{idx}.pdf",
                record_type=Material.RecordType.PUBLICATION,
                folder=self.folder,
                uploaded_by=self.editor,
            )
            dismissed_mats.append(m)
        Material.objects.bulk_create(dismissed_mats)
        through_cls = Material.groups.through
        through_cls.objects.bulk_create(
            [through_cls(material_id=m.pk, archivegroup_id=self.grp.pk) for m in dismissed_mats]
        )
        vers = [
            MaterialVersion(
                material_id=m.pk,
                version_number=1,
                original_name=f"dismissed_{i}.pdf",
                extension=".pdf",
                file_size=64,
                sha256=f"{1000 + i:064x}",
                status=MaterialVersion.Status.READY,
                suggested_metadata={"title": f"Dismissed {i}", "queue_dismissed": True},
                created_by=self.editor,
            )
            for i, m in enumerate(dismissed_mats)
        ]
        MaterialVersion.objects.bulk_create(vers)
        for m, v in zip(dismissed_mats, vers, strict=True):
            m.current_version_id = v.pk
        Material.objects.bulk_update(dismissed_mats, ["current_version"])

        self.client.force_login(self.editor)
        r_web = self.client.get(reverse("suggested_metadata_queue"))
        self.assertEqual(r_web.status_code, 200)
        self.assertEqual(r_web.context["total_count"], 5)
        self.assertEqual({e["material"].pk for e in r_web.context["entries"]}, set(pending_ids))

        r_api = self.client.get(
            "/api/v1/materials/suggested-metadata/",
            HTTP_AUTHORIZATION=f"Bearer {self.tok_raw}",
        )
        self.assertEqual(r_api.status_code, 200)
        self.assertEqual(r_api.json()["pagination"]["total_items"], 5)
        self.assertEqual({item["material_id"] for item in r_api.json()["items"]}, set(pending_ids))

        # Now test >260 active pending records across pages (un-dismiss 260 records -> 265 pending)
        MaterialVersion.objects.filter(pk__in=[v.pk for v in vers[:260]]).update(
            suggested_metadata={"title": "Un-dismissed Pending"}
        )
        r_web_p11 = self.client.get(reverse("suggested_metadata_queue") + "?page=11")
        self.assertEqual(r_web_p11.status_code, 200)
        self.assertEqual(r_web_p11.context["total_count"], 265)
        self.assertEqual(len(r_web_p11.context["entries"]), 15)

        r_api_p11 = self.client.get(
            "/api/v1/materials/suggested-metadata/?page=11&page_size=25",
            HTTP_AUTHORIZATION=f"Bearer {self.tok_raw}",
        )
        self.assertEqual(r_api_p11.status_code, 200)
        api_data = r_api_p11.json()
        self.assertEqual(api_data["pagination"]["total_items"], 265)
        self.assertEqual(len(api_data["items"]), 15)


@override_settings(MEILI_ENABLED=False, CLAMAV_ENABLED=False)
class MetadataViewsCoverageTests(TestCase):
    def setUp(self):
        self.manager = _make_user("mv_mgr")
        self.viewer = _make_user("mv_viewer")
        self.editor = _make_user("mv_editor")
        self.grp = ArchiveGroup.objects.create(name="MV Group", is_active=True, is_public=False)
        GroupMembership.objects.create(user=self.manager, group=self.grp, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.editor, group=self.grp, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(user=self.viewer, group=self.grp, role=GroupMembership.Role.VIEWER)
        self.grp.members.add(self.manager, self.editor, self.viewer)
        self.grp.managers.add(self.manager)
        self.folder = Folder.objects.create(group=self.grp, name="MV Dir", created_by=self.manager)
        self.locked_folder = Folder.objects.create(
            group=self.grp, name="MV Locked", is_locked=True, created_by=self.manager
        )

    def _create_mat(
        self,
        *,
        title: str = "draft.pdf",
        filename: str = "draft.pdf",
        content: bytes | None = None,
        ext: str = ".pdf",
        folder: Folder | None = None,
        record_type: str = Material.RecordType.PUBLICATION,
        lifecycle_status: str = Material.LifecycleStatus.APPROVED,
        suggested_metadata: dict | None = None,
        sha_seed: str = "a",
    ) -> tuple[Material, MaterialVersion]:
        raw_bytes = content if content is not None else _minimal_pdf_bytes()
        mat = Material.objects.create(
            title=title,
            record_type=record_type,
            folder=folder or self.folder,
            uploaded_by=self.manager,
            lifecycle_status=lifecycle_status,
        )
        mat.groups.add(self.grp)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile(filename, raw_bytes),
            original_name=filename,
            extension=ext,
            file_size=len(raw_bytes),
            sha256=sha_seed * 64,
            status=MaterialVersion.Status.READY,
            suggested_metadata=suggested_metadata or {},
            created_by=self.manager,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_adopt_metadata_all_branches_and_edge_paths(self):
        rf = RequestFactory()
        req_missing = rf.post("/materials/adopt-metadata/")
        req_missing.user = self.manager
        with self.assertRaises(Http404):
            adopt_metadata(req_missing)

        # Permission denied on locked folder (non-manager editor): JSON 403 & HTML 302
        m_locked, _ = self._create_mat(
            folder=self.locked_folder,
            suggested_metadata={"title": "Locked New Title"},
            sha_seed="1",
        )
        self.client.force_login(self.editor)
        r_lock_json = self.client.post(
            reverse("material_adopt_metadata", args=[m_locked.pk]),
            {"fields": ["title"]},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_lock_json.status_code, 403)
        r_lock_html = self.client.post(
            reverse("material_adopt_metadata", args=[m_locked.pk]),
            {"fields": ["title"]},
        )
        self.assertEqual(r_lock_html.status_code, 302)

        # Viewer permission denied (unlocked material, non-editor): JSON 403 & HTML 302
        m_ok, _ = self._create_mat(
            title="Existing Title",
            filename="Existing Title.pdf",
            suggested_metadata={"title": "Existing Title"},
            sha_seed="2",
        )
        self.client.force_login(self.viewer)
        self.assertEqual(
            self.client.post(
                reverse("material_adopt_metadata", args=[m_ok.pk]),
                {"fields": ["title"]},
                HTTP_ACCEPT="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("material_adopt_metadata", args=[m_ok.pk]),
                {"fields": ["title"]},
            ).status_code,
            302,
        )

        # Empty suggested_metadata -> JSON 400 & HTML 302
        m_empty, _ = self._create_mat(suggested_metadata={}, sha_seed="3")
        self.client.force_login(self.manager)
        self.assertEqual(
            self.client.post(
                reverse("material_adopt_metadata", args=[m_empty.pk]),
                {"mode": "blank_only"},
                HTTP_ACCEPT="application/json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("material_adopt_metadata", args=[m_empty.pk]),
                {"mode": "blank_only"},
            ).status_code,
            302,
        )

        # Noop (requested field yields no changes) -> JSON 200 adopted_fields=[] & HTML 302
        self.assertEqual(
            self.client.post(
                reverse("material_adopt_metadata", args=[m_ok.pk]),
                {"fields": ["title"]},
                HTTP_ACCEPT="application/json",
            ).json()["adopted_fields"],
            [],
        )
        self.assertEqual(
            self.client.post(
                reverse("material_adopt_metadata", args=[m_ok.pk]),
                {"fields": ["title"]},
            ).status_code,
            302,
        )

        # HTML 409 concurrency conflict
        m_conf, _ = self._create_mat(
            suggested_metadata={"title": "Conflict Target Title"},
            sha_seed="4",
        )
        r_html_409 = self.client.post(
            reverse("material_adopt_metadata", args=[m_conf.pk]),
            {"fields": ["title"], "expected_updated_at": "1"},
        )
        self.assertEqual(r_html_409.status_code, 409)

        # Service returning not_found / forbidden(archived) / forbidden(other) / no_suggestions inside atomic
        for mock_res, is_json, expected_status in [
            ({"status": "not_found", "material_id": m_conf.pk}, False, 404),
            ({"status": "forbidden", "reason": "archived", "material_id": m_conf.pk}, True, 403),
            ({"status": "forbidden", "reason": "archived", "material_id": m_conf.pk}, False, 403),
            ({"status": "forbidden", "reason": "not_editable", "material_id": m_conf.pk}, False, 404),
            ({"status": "no_suggestions", "material_id": m_conf.pk}, True, 400),
            ({"status": "no_suggestions", "material_id": m_conf.pk}, False, 302),
        ]:
            headers = {"HTTP_ACCEPT": "application/json"} if is_json else {}
            with patch(
                "library.views.materials.metadata.adopt_material_suggested_metadata",
                return_value=mock_res,
            ):
                r_mock = self.client.post(
                    reverse("material_adopt_metadata", args=[m_conf.pk]),
                    {"fields": ["title"]},
                    **headers,
                )
            self.assertEqual(r_mock.status_code, expected_status)

        # Verify journal matching branch inside service too
        from library.models import Journal

        j = Journal.objects.create(name="Journal of Evolutionary Tests", issn="", is_active=True)
        m_j, _ = self._create_mat(
            suggested_metadata={"journal_name": "Journal of Evolutionary Tests", "issn": "1234-5678"},
            sha_seed="5",
        )
        res_j = adopt_material_suggested_metadata(
            self.manager,
            m_j.pk,
            mode="blank_only",
            expected_updated_at=_version_token(m_j.updated_at),
        )
        self.assertEqual(res_j["status"], "adopted")
        j.refresh_from_db()
        self.assertEqual(j.issn, "1234-5678")
        PublicationMetadata.objects.filter(material=m_j).exists()

    def test_convert_to_zip_all_branches_and_edge_paths(self):
        rf = RequestFactory()
        req_missing = rf.post("/materials/convert-to-zip/")
        req_missing.user = self.manager
        with self.assertRaises(Http404):
            convert_to_zip(req_missing)

        # Locked folder denied for editor (JSON 403 & HTML 302)
        m_locked, _ = self._create_mat(
            title="lock.tar.gz",
            filename="lock.tar.gz",
            content=_make_tgz_bytes(),
            ext=".tar.gz",
            folder=self.locked_folder,
            sha_seed="6",
        )
        self.client.force_login(self.editor)
        self.assertEqual(
            self.client.post(
                reverse("material_convert_to_zip", args=[m_locked.pk]),
                HTTP_ACCEPT="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("material_convert_to_zip", args=[m_locked.pk])).status_code,
            302,
        )

        # Non-editor viewer denied (JSON 403 & HTML 302)
        m_tgz, _ = self._create_mat(
            title="bundle.tar.gz",
            filename="bundle.tar.gz",
            content=_make_tgz_bytes(),
            ext=".tar.gz",
            sha_seed="7",
        )
        self.client.force_login(self.viewer)
        self.assertEqual(
            self.client.post(
                reverse("material_convert_to_zip", args=[m_tgz.pk]),
                HTTP_ACCEPT="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("material_convert_to_zip", args=[m_tgz.pk])).status_code,
            302,
        )

        # Non-archive PDF -> JSON 400 & HTML 302
        m_pdf, _ = self._create_mat(title="plain.pdf", filename="plain.pdf", sha_seed="8")
        self.client.force_login(self.manager)
        self.assertEqual(
            self.client.post(
                reverse("material_convert_to_zip", args=[m_pdf.pk]),
                HTTP_ACCEPT="application/json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(reverse("material_convert_to_zip", args=[m_pdf.pk])).status_code,
            302,
        )

        # Already ZIP -> HTML 302
        import zipfile

        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("a.txt", b"ok")
        m_zip, _ = self._create_mat(
            title="already.zip",
            filename="already.zip",
            content=zbuf.getvalue(),
            ext=".zip",
            sha_seed="9",
        )
        self.assertEqual(
            self.client.post(reverse("material_convert_to_zip", args=[m_zip.pk])).status_code,
            302,
        )

        # ValidationError / ValueError error path -> JSON 400 & HTML 302
        with patch(
            "library.views.materials.convert_archive_to_zip_bytes",
            side_effect=ValidationError("invalid archive stream"),
        ):
            r_err_json = self.client.post(
                reverse("material_convert_to_zip", args=[m_tgz.pk]),
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r_err_json.status_code, 400)
            r_err_html = self.client.post(reverse("material_convert_to_zip", args=[m_tgz.pk]))
            self.assertEqual(r_err_html.status_code, 302)

        # Locked version missing original_file inside atomic -> JSON 400
        saved_file_name = m_tgz.current_version.original_file.name
        orig_s4u = Folder.objects.select_for_update

        def _s4u_clear(*args, **kwargs):
            MaterialVersion.objects.filter(pk=m_tgz.current_version_id).update(original_file="")
            return orig_s4u(*args, **kwargs)

        with patch.object(Folder.objects, "select_for_update", side_effect=_s4u_clear):
            r_no_file = self.client.post(
                reverse("material_convert_to_zip", args=[m_tgz.pk]),
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r_no_file.status_code, 400)
        MaterialVersion.objects.filter(pk=m_tgz.current_version_id).update(original_file=saved_file_name)
        m_tgz.refresh_from_db()

        # Concurrent deletion / non-archived permission loss inside atomic -> 404
        with patch(
            "library.views.materials.metadata.can_modify_material_content",
            side_effect=[True, False],
        ):
            self.assertEqual(
                self.client.post(
                    reverse("material_convert_to_zip", args=[m_tgz.pk]),
                    HTTP_ACCEPT="application/json",
                ).status_code,
                404,
            )

        def _s4u_soft_delete(*args, **kwargs):
            Material.objects.filter(pk=m_tgz.pk).update(deleted_at=m_tgz.updated_at)
            return orig_s4u(*args, **kwargs)

        with patch.object(Folder.objects, "select_for_update", side_effect=_s4u_soft_delete):
            self.assertEqual(
                self.client.post(
                    reverse("material_convert_to_zip", args=[m_tgz.pk]),
                    HTTP_ACCEPT="application/json",
                ).status_code,
                404,
            )
        Material.objects.filter(pk=m_tgz.pk).update(deleted_at=None)
        m_tgz.refresh_from_db()

        # Concurrent ARCHIVED permission loss inside atomic -> JSON 403 & HTML 403
        with patch(
            "library.views.materials.metadata.can_modify_material_content",
            side_effect=[True, False],
        ):
            m_tgz.lifecycle_status = Material.LifecycleStatus.ARCHIVED
            m_tgz.save(update_fields=["lifecycle_status"])
            self.assertEqual(
                self.client.post(
                    reverse("material_convert_to_zip", args=[m_tgz.pk]),
                    HTTP_ACCEPT="application/json",
                ).status_code,
                403,
            )
        with patch(
            "library.views.materials.metadata.can_modify_material_content",
            side_effect=[True, False],
        ):
            self.assertEqual(
                self.client.post(reverse("material_convert_to_zip", args=[m_tgz.pk])).status_code,
                403,
            )
        m_tgz.lifecycle_status = Material.LifecycleStatus.APPROVED
        m_tgz.save(update_fields=["lifecycle_status"])

        # Successful HTML conversion -> 302 redirect
        r_ok_html = self.client.post(reverse("material_convert_to_zip", args=[m_tgz.pk]))
        self.assertEqual(r_ok_html.status_code, 302)
        m_tgz.refresh_from_db()
        self.assertEqual(m_tgz.current_version.extension, ".zip")
