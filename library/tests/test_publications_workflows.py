import io
import json
from unittest.mock import patch
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import load_workbook

from ..models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    GroupMembership,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialCollection,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    UserAccountState,
)
from ..services.bib_import import MATCH_MODE_REPLACE_EXISTING, attach_matched_pdfs, stage_match_pdfs_and_preview
from ..services.bibliography import infer_author_role
from ..services.metadata_extract import (
    _parse_arxiv_atom_xml,
    _parse_crossref_json,
    enrich_material_from_external,
    merge_suggested_metadata,
)
from ..views._helpers import _version_token

User = get_user_model()


def _minimal_pdf_bytes(marker: bytes = b"Test PDF") -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/MediaBox[0 0 200 200]/Parent 2 0 R/Contents 4 0 R>>endobj\n"
        b"4 0 obj<</Length 20>>stream\nBT (" + marker + b") Tj ET\nendstream endobj\n"
        b"xref\n0 5\n0000000000 65535 f \n0000000009 00000 n \n0000000054 00000 n \n0000000105 00000 n \n0000000180 00000 n \n"
        b"trailer<</Size 5/Root 1 0 R>>\nstartxref\n250\n%%EOF\n"
    )


class PublicationsWorkflowsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(username="p2_mgr", password="pw")
        UserAccountState.objects.create(user=cls.manager, must_change_password=False)

        cls.editor = User.objects.create_user(username="p2_ed", password="pw")
        UserAccountState.objects.create(user=cls.editor, must_change_password=False)

        cls.viewer = User.objects.create_user(username="p2_view", password="pw")
        UserAccountState.objects.create(user=cls.viewer, must_change_password=False)

        cls.outsider = User.objects.create_user(username="p2_out", password="pw")
        UserAccountState.objects.create(user=cls.outsider, must_change_password=False)

        cls.auditor = User.objects.create_user(username="p2_aud", password="pw", is_staff=True)
        UserAccountState.objects.create(
            user=cls.auditor, must_change_password=False, security_role=UserAccountState.SecurityRole.AUDITOR
        )

        cls.ops_admin = User.objects.create_user(username="p2_ops", password="pw", is_staff=True)
        UserAccountState.objects.create(
            user=cls.ops_admin, must_change_password=False, security_role=UserAccountState.SecurityRole.OPS_ADMIN
        )

        cls.group = ArchiveGroup.objects.create(
            name="P2 Lab",
            publication_author_rules={
                "first_authors": ["Alice Chen"],
                "corresponding_authors": ["Prof. Bob"],
                "member_aliases": {"Alice Chen": ["A. Chen", "Chen, Alice"]},
            },
        )
        cls.other_group = ArchiveGroup.objects.create(name="P2 Other")

        GroupMembership.objects.create(group=cls.group, user=cls.manager, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=cls.group, user=cls.editor, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(group=cls.group, user=cls.viewer, role=GroupMembership.Role.VIEWER)
        GroupMembership.objects.create(group=cls.other_group, user=cls.outsider, role=GroupMembership.Role.MANAGER)

        cls.folder = Folder.objects.create(group=cls.group, name="Papers")
        cls.locked_folder = Folder.objects.create(group=cls.group, name="LockedDir", is_locked=True)
        cls.other_folder = Folder.objects.create(group=cls.other_group, name="OtherDir")

        cls.journal_by_issn = Journal.objects.create(
            name="Journal of P2 Systems",
            abbreviation="JPS",
            issn="1234-567X",
            cas_partition="1区",
            ccf_rank="A",
            is_active=True,
        )
        cls.journal_blank_issn = Journal.objects.create(
            name="Conference on Neural P2",
            abbreviation="CNP2",
            issn="",
            cas_partition="2区",
            ccf_rank="B",
            is_active=True,
        )

    def _create_pub(
        self,
        title: str,
        *,
        user=None,
        group=None,
        folder=None,
        with_version: bool = True,
        suggested_metadata: dict | None = None,
        authors: str = "",
        year: int | None = None,
        doi: str = "",
        journal=None,
        journal_name: str = "",
        description: str = "",
        is_locked: bool = False,
        lifecycle_status: str = Material.LifecycleStatus.APPROVED,
    ) -> Material:
        owner = user or self.editor
        grp = group or self.group
        fld = folder or self.folder
        mat = Material.objects.create(
            title=title,
            description=description,
            record_type=Material.RecordType.PUBLICATION,
            folder=fld,
            uploaded_by=owner,
            is_locked=is_locked,
            lifecycle_status=lifecycle_status,
        )
        mat.groups.add(grp)
        PublicationMetadata.objects.create(
            material=mat,
            authors=authors,
            publication_year=year,
            doi=doi,
            journal=journal,
            journal_name=journal_name,
        )
        if with_version:
            ver = MaterialVersion.objects.create(
                material=mat,
                version_number=1,
                original_file=SimpleUploadedFile(f"{title[:10]}.pdf", _minimal_pdf_bytes()),
                original_name=f"{title[:10]}.pdf",
                extension=".pdf",
                content_type="application/pdf",
                file_size=260,
                sha256="a" * 64,
                status=MaterialVersion.Status.READY,
                suggested_metadata=suggested_metadata or {},
                created_by=owner,
            )
            mat.current_version = ver
            mat.save(update_fields=["current_version"])
        return mat

    def test_crossref_arxiv_full_writeback_and_journal_linking(self):
        cr_raw = json.dumps(
            {
                "message": {
                    "title": ["Full Crossref Paper"],
                    "author": [{"given": "Alice", "family": "Chen"}, {"given": "Bob", "family": "Wu"}],
                    "published-print": {"date-parts": [[2025, 3, 14]]},
                    "abstract": "<jats:p>Detailed study abstract.</jats:p>",
                    "container-title": ["Some Alias Name"],
                    "ISSN": ["1234-567x"],
                    "volume": "42",
                    "issue": "7",
                    "page": "101-118",
                    "DOI": "10.1000/p2.full",
                    "URL": "https://example.org/p2-full",
                }
            }
        ).encode("utf-8")
        parsed_cr = _parse_crossref_json(cr_raw, doi="10.1000/p2.full")
        self.assertEqual(parsed_cr["publication_year"], 2025)
        self.assertEqual(parsed_cr["publication_month"], 3)
        self.assertEqual(parsed_cr["publication_date"], "2025-03-14")
        self.assertEqual(parsed_cr["issn"], "1234-567X")
        self.assertEqual(parsed_cr["volume"], "42")
        self.assertEqual(parsed_cr["issue"], "7")
        self.assertEqual(parsed_cr["pages"], "101-118")
        self.assertEqual(parsed_cr["url"], "https://example.org/p2-full")
        self.assertEqual(parsed_cr["abstract"], "Detailed study abstract.")

        ax_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
            b"<entry><id>http://arxiv.org/abs/2501.12345v2</id><title>arXiv Full Title</title>"
            b"<summary>arXiv abstract text.</summary><author><name>Alice Chen</name></author>"
            b"<published>2025-01-09T12:00:00Z</published>"
            b"<arxiv:journal_ref>Conference on Neural P2</arxiv:journal_ref>"
            b"<arxiv:doi>10.1000/ax.full</arxiv:doi></entry></feed>"
        )
        parsed_ax = _parse_arxiv_atom_xml(ax_xml, arxiv_id="2501.12345")
        self.assertEqual(parsed_ax["publication_month"], 1)
        self.assertEqual(parsed_ax["publication_date"], "2025-01-09")
        self.assertEqual(parsed_ax["journal_name"], "Conference on Neural P2")
        self.assertEqual(parsed_ax["url"], "https://arxiv.org/abs/2501.12345")

        merged = merge_suggested_metadata({"volume": "99"}, parsed_cr)
        self.assertEqual(merged["volume"], "99")
        self.assertEqual(merged["issue"], "7")
        self.assertEqual(merged["issn"], "1234-567X")

        # Keep manual description and volume; fill blank fields and link Journal by ISSN
        mat = self._create_pub(
            "Manual Paper Title",
            description="Keep Manual Desc",
            authors="",
            doi="10.1000/p2.full",
        )
        mat.publication.volume = "10"
        mat.publication.save(update_fields=["volume"])

        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
            self.client.force_login(self.editor)
            with patch("library.views.materials.enrich_metadata_from_external", return_value=parsed_cr):
                r_ok = self.client.post(
                    reverse("material_detail", args=[mat.pk]),
                    {
                        "action": "enrich_metadata",
                        "doi": "10.1000/p2.full",
                        "expected_updated_at": _version_token(mat.updated_at),
                    },
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
            self.assertEqual(r_ok.status_code, 200)
            payload = r_ok.json()
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["journal_linked"])

            mat.refresh_from_db()
            mat.current_version.refresh_from_db()
            mat.publication.refresh_from_db()
            self.assertEqual(mat.description, "Keep Manual Desc")
            self.assertEqual(mat.publication.volume, "10")
            self.assertEqual(mat.publication.issue, "7")
            self.assertEqual(mat.publication.pages, "101-118")
            self.assertEqual(mat.publication.publication_month, 3)
            self.assertEqual(mat.publication.publication_date.isoformat(), "2025-03-14")
            self.assertEqual(mat.publication.url, "https://example.org/p2-full")
            self.assertEqual(mat.publication.journal_id, self.journal_by_issn.pk)
            self.assertEqual(mat.current_version.suggested_metadata.get("enriched_source"), "crossref")

            # Stale token returns 409
            with patch("library.views.materials.enrich_metadata_from_external", return_value=parsed_cr):
                r_409 = self.client.post(
                    reverse("material_detail", args=[mat.pk]),
                    {
                        "action": "enrich_metadata",
                        "doi": "10.1000/p2.full",
                        "expected_updated_at": "1999-01-01T00:00:00Z",
                    },
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
            self.assertEqual(r_409.status_code, 409)

        # Backfill blank journal.issn when matched by journal_name
        mat2 = self._create_pub("Second Paper", with_version=False)
        res2 = enrich_material_from_external(
            mat2,
            actor=self.editor,
            enriched={
                "journal_name": "Conference on Neural P2",
                "issn": "8888-9999",
                "source": "crossref",
            },
        )
        self.assertTrue(res2["journal_linked"])
        self.journal_blank_issn.refresh_from_db()
        self.assertEqual(self.journal_blank_issn.issn, "8888-9999")

    def test_suggested_metadata_queue_acl_blank_only_409_and_batch(self):
        m_own = self._create_pub(
            "Queue Item One",
            description="Existing Manual Abstract",
            suggested_metadata={
                "title": "Overwrite Attempt Title",
                "description": "Suggested Abstract Ignored",
                "authors": "Alice Chen",
                "volume": "15",
                "issn": "1234-567X",
                "source": "pdf",
            },
        )
        m_dismiss = self._create_pub(
            "Queue Item Two",
            suggested_metadata={"authors": "Bob Wu", "source": "pdf"},
        )
        m_locked = self._create_pub(
            "Queue Locked Item",
            folder=self.locked_folder,
            suggested_metadata={"authors": "Locked Author", "source": "pdf"},
        )
        m_other = self._create_pub(
            "Other Group Queue",
            user=self.outsider,
            group=self.other_group,
            folder=self.other_folder,
            suggested_metadata={"authors": "Secret Author", "source": "pdf"},
        )

        # SoD auditor blocked (403)
        self.client.force_login(self.auditor)
        self.assertEqual(self.client.get(reverse("suggested_metadata_queue")).status_code, 403)

        self.client.force_login(self.editor)
        r_get = self.client.get(reverse("suggested_metadata_queue"))
        self.assertEqual(r_get.status_code, 200)
        self.assertContains(r_get, "Queue Item One")
        self.assertContains(r_get, "Queue Item Two")
        self.assertNotContains(r_get, "Queue Locked Item")
        self.assertNotContains(r_get, "Other Group Queue")

        # Cross-group accept returns 404
        r_404 = self.client.post(
            reverse("suggested_metadata_queue"),
            {"action": "accept_one", "material_id": str(m_other.pk)},
        )
        self.assertEqual(r_404.status_code, 404)

        # Locked folder accept returns 403
        r_403 = self.client.post(
            reverse("suggested_metadata_queue"),
            {"action": "accept_one", "material_id": str(m_locked.pk)},
        )
        self.assertEqual(r_403.status_code, 403)

        # Stale expected_updated_at returns 409
        r_409 = self.client.post(
            reverse("suggested_metadata_queue"),
            {
                "action": "accept_one",
                "material_id": str(m_own.pk),
                "expected_updated_at": "1999-01-01T00:00:00Z",
            },
        )
        self.assertEqual(r_409.status_code, 409)

        # accept_one fills blanks only, preserves manual title/description, links journal
        r_acc = self.client.post(
            reverse("suggested_metadata_queue"),
            {
                "action": "accept_one",
                "material_id": str(m_own.pk),
                "expected_updated_at": _version_token(m_own.updated_at),
            },
        )
        self.assertEqual(r_acc.status_code, 302)
        m_own.refresh_from_db()
        m_own.publication.refresh_from_db()
        self.assertEqual(m_own.title, "Queue Item One")
        self.assertEqual(m_own.description, "Existing Manual Abstract")
        self.assertEqual(m_own.publication.authors, "Alice Chen")
        self.assertEqual(m_own.publication.volume, "15")
        self.assertEqual(m_own.publication.journal_id, self.journal_by_issn.pk)

        # batch_dismiss removes item from queue
        r_dis = self.client.post(
            reverse("suggested_metadata_queue"),
            {
                "action": "batch_dismiss",
                "material_ids": [str(m_dismiss.pk)],
                f"expected_updated_at_{m_dismiss.pk}": _version_token(m_dismiss.updated_at),
            },
        )
        self.assertEqual(r_dis.status_code, 302)
        m_dismiss.current_version.refresh_from_db()
        self.assertTrue(m_dismiss.current_version.suggested_metadata.get("queue_dismissed"))

    def test_infer_author_role_and_publications_bulk_actions_and_sql_budget(self):
        # Unit checks for infer_author_role
        self.assertEqual(infer_author_role("A. Chen and Other Author", group=self.group), "first")
        self.assertEqual(infer_author_role("Other Author and Prof. Bob", group=self.group), "corresponding")
        self.assertEqual(infer_author_role("Chen, Alice and Prof. Bob", group=self.group), "first_corresponding")
        self.assertEqual(infer_author_role("Other† and Alice Chen†", group=self.group), "co_first")
        self.assertEqual(infer_author_role("Someone Else and Nobody", group=self.group), "")
        self.assertEqual(
            infer_author_role("Jane Doe and John Roe", first_author_names="Jane Doe", corresponding_names="John Roe"),
            "first_corresponding",
        )

        # BibTeX import preview pre-fills inferred author_role using group rules
        self.client.force_login(self.manager)
        bib_txt = "@article{p2rule2025, title={Rule Paper}, author={A. Chen and Prof. Bob}, journal={JPS}, year={2025}}"
        r_prev = self.client.post(
            reverse("publications_import_bib"),
            {"step": "preview", "groups": [str(self.group.pk)], "bibtex_text": bib_txt},
        )
        self.assertEqual(r_prev.status_code, 200)
        self.assertEqual(r_prev.context["entries"][0]["author_role"], "first_corresponding")

        # Publications bulk actions + SQL query budget (<= 20)
        p1 = self._create_pub("Bulk Pub 1", authors="Alice Chen", year=2025, doi="10.1000/b1")
        p2 = self._create_pub("Bulk Pub 2", authors="Prof. Bob", year=2024, doi="10.1000/b2")
        p_other = self._create_pub(
            "Foreign Pub",
            user=self.outsider,
            group=self.other_group,
            folder=self.other_folder,
            authors="Outsider",
        )
        MaterialAnnotation.objects.create(material=p1, author=self.editor, body="Note body 1")

        col_own = MaterialCollection.objects.create(name="P2 Col", created_by=self.manager)
        col_own.groups.add(self.group)
        col_other = MaterialCollection.objects.create(name="Other Col", created_by=self.outsider)
        col_other.groups.add(self.other_group)

        self.client.force_login(self.editor)
        with CaptureQueriesContext(connection) as queries:
            r_list = self.client.get(reverse("publications"))
        self.assertEqual(r_list.status_code, 200)
        self.assertLessEqual(len(queries), 20)
        self.assertNotContains(r_list, "/system/")

        # Disabled enricher -> 403
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=False):
            r_dis = self.client.post(
                reverse("publications"),
                {"action": "batch_enrich", "material_ids": [str(p1.pk)]},
            )
            self.assertEqual(r_dis.status_code, 403)

        # Enabled batch_enrich
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
            with patch(
                "library.views.workflows.enrich_metadata_from_external",
                return_value={"volume": "88", "issn": "1234-567X", "source": "crossref"},
            ):
                r_enr = self.client.post(
                    reverse("publications"),
                    {
                        "action": "batch_enrich",
                        "material_ids": [str(p1.pk)],
                        f"expected_updated_at_{p1.pk}": _version_token(p1.updated_at),
                    },
                )
            self.assertEqual(r_enr.status_code, 302)
        p1.publication.refresh_from_db()
        self.assertEqual(p1.publication.volume, "88")
        self.assertEqual(p1.publication.journal_id, self.journal_by_issn.pk)

        # bulk_set_author_role + invalid role 400 + stale 409
        r_bad_role = self.client.post(
            reverse("publications"),
            {"action": "bulk_set_author_role", "author_role": "invalid_role", "material_ids": [str(p1.pk)]},
        )
        self.assertEqual(r_bad_role.status_code, 400)

        p1.refresh_from_db()
        r_stale_role = self.client.post(
            reverse("publications"),
            {
                "action": "bulk_set_author_role",
                "author_role": "first",
                "material_ids": [str(p1.pk)],
                f"expected_updated_at_{p1.pk}": "1999-01-01T00:00:00Z",
            },
        )
        self.assertEqual(r_stale_role.status_code, 409)

        r_role_ok = self.client.post(
            reverse("publications"),
            {
                "action": "bulk_set_author_role",
                "author_role": "first_corresponding",
                "material_ids": [str(p1.pk), str(p2.pk)],
            },
        )
        self.assertEqual(r_role_ok.status_code, 302)
        p1.publication.refresh_from_db()
        self.assertEqual(p1.publication.author_role, "first_corresponding")

        # bulk_export_notes exports only ACL-accessible notes
        r_notes = self.client.post(
            reverse("publications"),
            {"action": "bulk_export_notes", "material_ids": [str(p1.pk), str(p_other.pk)]},
        )
        self.assertEqual(r_notes.status_code, 200)
        notes_md = r_notes.content.decode("utf-8")
        self.assertIn("Note body 1", notes_md)
        self.assertNotIn("Foreign Pub", notes_md)

        # bulk_tag_or_collect
        r_bad_col = self.client.post(
            reverse("publications"),
            {
                "action": "bulk_tag_or_collect",
                "collection_id": str(col_other.pk),
                "material_ids": [str(p1.pk)],
            },
        )
        self.assertEqual(r_bad_col.status_code, 403)

        self.client.force_login(self.manager)
        r_tag_col = self.client.post(
            reverse("publications"),
            {
                "action": "bulk_tag_or_collect",
                "add_tags": "P2Tag, AI",
                "collection_id": str(col_own.pk),
                "material_ids": [str(p1.pk)],
            },
        )
        self.assertEqual(r_tag_col.status_code, 302)
        p1.refresh_from_db()
        self.assertIn("P2Tag", p1.tags)
        self.assertTrue(col_own.materials.filter(pk=p1.pk).exists())

        # Auditor blocked from mutating bulk actions
        self.client.force_login(self.auditor)
        self.assertEqual(
            self.client.post(
                reverse("publications"),
                {"action": "bulk_set_author_role", "author_role": "first", "material_ids": [str(p1.pk)]},
            ).status_code,
            403,
        )

    def test_publications_match_replace_existing_mode(self):
        target = self._create_pub(
            "Replaceable Survey Paper",
            doi="10.1000/rep.2025",
            with_version=True,
        )
        locked_target = self._create_pub(
            "Locked Replace Target",
            folder=self.locked_folder,
            doi="10.1000/locked.rep",
            with_version=True,
        )
        self.assertEqual(target.versions.count(), 1)

        self.client.force_login(self.editor)
        r_get = self.client.get(reverse("publications_match_pdfs"), {"mode": "replace_existing"})
        self.assertEqual(r_get.status_code, 200)
        self.assertContains(r_get, "替换已有 PDF 模式")
        self.assertContains(r_get, "当前可替换已有附件成果：1 条")

        new_pdf = SimpleUploadedFile(
            "replacement.pdf", _minimal_pdf_bytes(b"v2 content"), content_type="application/pdf"
        )
        with (
            patch("library.views.publications_match._call_enqueue_processing"),
            patch("library.views.publications_match._call_enqueue_index_materials"),
        ):
            r_prev = self.client.post(
                reverse("publications_match_pdfs"),
                {"step": "preview", "mode": "replace_existing", "pdf_files": [new_pdf]},
            )
            self.assertEqual(r_prev.status_code, 200)
            self.assertContains(r_prev, "Replaceable Survey Paper")
            token = r_prev.context["staging_token"]

            # Stale expected_updated_at triggers 409
            r_409 = self.client.post(
                reverse("publications_match_pdfs"),
                {
                    "step": "confirm",
                    "mode": "replace_existing",
                    "staging_token": token,
                    "match_pdf_0": str(target.pk),
                    f"expected_updated_at_{target.pk}": "1999-01-01T00:00:00Z",
                },
            )
            self.assertEqual(r_409.status_code, 409)

            # Valid confirm creates v2 and audits publication.replace_pdf
            r_ok = self.client.post(
                reverse("publications_match_pdfs"),
                {
                    "step": "confirm",
                    "mode": "replace_existing",
                    "staging_token": token,
                    "match_pdf_0": str(target.pk),
                    f"expected_updated_at_{target.pk}": _version_token(target.updated_at),
                },
            )
            self.assertEqual(r_ok.status_code, 302)

        target.refresh_from_db()
        self.assertEqual(target.versions.count(), 2)
        self.assertEqual(target.current_version.version_number, 2)
        self.assertTrue(AuditLog.objects.filter(action="publication.replace_pdf", object_id=str(target.pk)).exists())

        # Locked folder target rejected (403) via service
        locked_pdf = SimpleUploadedFile("locked.pdf", _minimal_pdf_bytes(b"locked"), content_type="application/pdf")
        with patch("library.services.bib_import.uploads_service.scan_upload_content_security"):
            prev_res = stage_match_pdfs_and_preview(self.editor, [locked_pdf], mode=MATCH_MODE_REPLACE_EXISTING)
            with self.assertRaises(Exception) as ctx:
                attach_matched_pdfs(
                    self.editor,
                    assignments=[{"pdf_index": 0, "material_id": locked_target.pk}],
                    staged_items_by_idx={0: prev_res["staged_items"][0]},
                    mode=MATCH_MODE_REPLACE_EXISTING,
                )
            self.assertEqual(getattr(ctx.exception, "status", None), 403)

    def test_publications_compile_interactive_config_and_bundle_options(self):
        p1 = self._create_pub(
            "Compile P2 Paper",
            authors="Alice Chen",
            year=2025,
            journal=self.journal_by_issn,
            with_version=True,
        )
        MaterialAnnotation.objects.create(material=p1, author=self.editor, body="Compile note body")
        _, raw_pat = PersonalAccessToken.create_token(user=self.editor, name="p2-api", scopes=["read"])

        self.client.force_login(self.editor)
        # GET without download=1 renders interactive config page (200)
        r_cfg = self.client.get(reverse("publications_compile"), {"ids": str(p1.pk), "format": "ieee"})
        self.assertEqual(r_cfg.status_code, 200)
        self.assertContains(r_cfg, "配置年度 / 基金科研成果汇编包")
        self.assertContains(r_cfg, "Compile note body" if False else "1 篇")

        # GET with download=1 streams ZIP immediately
        r_dl = self.client.get(reverse("publications_compile"), {"ids": str(p1.pk), "download": "1"})
        self.assertEqual(r_dl.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(b"".join(r_dl.streaming_content))) as zf:
            names = zf.namelist()
            self.assertIn("summary.xlsx", names)
            self.assertIn("REPORT.md", names)
            self.assertIn("references.bib", names)
            self.assertTrue(any(n.startswith("attachments/") for n in names))

        # POST configured options: include_pdfs=0, include_notes=1, include_stats_sheet=0, custom title
        r_post = self.client.post(
            reverse("publications_compile"),
            {
                "_compile_form": "1",
                "ids": str(p1.pk),
                "bundle_title": "NSFC 2025 Custom",
                "include_notes": "1",
                "format": "gbt7714",
            },
        )
        self.assertEqual(r_post.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(b"".join(r_post.streaming_content))) as zf:
            names = zf.namelist()
            self.assertFalse(any(n.startswith("attachments/") for n in names))
            self.assertIn("NOTES.md", names)
            self.assertIn("citations_gbt7714.txt", names)
            self.assertIn("Compile note body", zf.read("NOTES.md").decode("utf-8"))
            self.assertIn("NSFC 2025 Custom", zf.read("REPORT.md").decode("utf-8"))
            wb = load_workbook(io.BytesIO(zf.read("summary.xlsx")))
            self.assertIn("成果明细", wb.sheetnames)
            self.assertNotIn("统计汇总", wb.sheetnames)

        # API compile endpoint stays direct ZIP download
        self.client.logout()
        r_api = self.client.get(
            reverse("agent_api:publications_compile"),
            HTTP_AUTHORIZATION=f"Bearer {raw_pat}",
        )
        self.assertEqual(r_api.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(b"".join(r_api.streaming_content))) as zf:
            self.assertIn("REPORT.md", zf.namelist())

    def test_publications_edge_cases_acl_sod_batch_accept_15col_headers_and_compile_variants(self):
        from ..services.exports import HEADERS as PUB_EXPORT_HEADERS

        # 1) 15-column publication export backward compatibility
        self.assertEqual(len(PUB_EXPORT_HEADERS), 15)

        # 2) enrich_metadata gating (disabled -> 403), viewer ACL (403), ops_admin SoD (403), and arXiv writeback
        mat_arx = self._create_pub("arXiv Blank Paper", with_version=False)
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=False):
            self.client.force_login(self.editor)
            r_off = self.client.post(
                reverse("material_detail", args=[mat_arx.pk]),
                {"action": "enrich_metadata", "arxiv_id": "2501.12345"},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(r_off.status_code, 403)

        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
            for blocked, expected_status in (
                (self.viewer, 403),
                (self.auditor, 404),
                (self.ops_admin, 404),
            ):
                self.client.force_login(blocked)
                r_blk = self.client.post(
                    reverse("material_detail", args=[mat_arx.pk]),
                    {"action": "enrich_metadata", "arxiv_id": "2501.12345"},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(r_blk.status_code, expected_status)

        res_ax = enrich_material_from_external(
            mat_arx,
            actor=self.editor,
            enriched={
                "source": "arxiv",
                "arxiv_id": "2501.12345",
                "abstract": "arXiv abstract filled into description.",
                "publication_year": 2025,
                "publication_month": 1,
                "publication_date": "2025-01-09",
                "url": "https://arxiv.org/abs/2501.12345",
                "journal_name": "CNP2",
            },
        )
        self.assertTrue(res_ax["journal_linked"])
        mat_arx.refresh_from_db()
        mat_arx.publication.refresh_from_db()
        self.assertEqual(mat_arx.description, "arXiv abstract filled into description.")
        self.assertEqual(mat_arx.publication.publication_month, 1)
        self.assertEqual(mat_arx.publication.publication_date.isoformat(), "2025-01-09")
        self.assertEqual(mat_arx.extra_metadata.get("arxiv_id"), "2501.12345")
        self.assertEqual(mat_arx.publication.journal_id, self.journal_blank_issn.pk)

        # 3) Suggested Metadata Queue: ops_admin SoD (403), viewer cannot see/accept (403),
        #    ARCHIVED material (editor 403, manager ok), and batch_accept + AuditLog
        q_b1 = self._create_pub(
            "Batch Queue One",
            suggested_metadata={"authors": "Alice Chen", "volume": "21", "source": "pdf"},
        )
        q_b2 = self._create_pub(
            "Batch Queue Two",
            suggested_metadata={"authors": "Prof. Bob", "issue": "4", "source": "pdf"},
        )
        q_arch = self._create_pub(
            "Archived Queue Item",
            user=self.manager,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
            suggested_metadata={"authors": "Archived Author", "source": "pdf"},
        )

        self.client.force_login(self.ops_admin)
        self.assertEqual(self.client.get(reverse("suggested_metadata_queue")).status_code, 403)

        self.client.force_login(self.viewer)
        r_view_q = self.client.get(reverse("suggested_metadata_queue"))
        self.assertEqual(r_view_q.status_code, 200)
        self.assertNotContains(r_view_q, "Batch Queue One")
        self.assertEqual(
            self.client.post(
                reverse("suggested_metadata_queue"),
                {"action": "accept_one", "material_id": str(q_b1.pk)},
            ).status_code,
            403,
        )

        self.client.force_login(self.editor)
        self.assertEqual(
            self.client.post(
                reverse("suggested_metadata_queue"),
                {"action": "accept_one", "material_id": str(q_arch.pk)},
            ).status_code,
            403,
        )

        r_batch_acc = self.client.post(
            reverse("suggested_metadata_queue"),
            {
                "action": "batch_accept",
                "material_ids": [str(q_b1.pk), str(q_b2.pk)],
                f"expected_updated_at_{q_b1.pk}": _version_token(q_b1.updated_at),
                f"expected_updated_at_{q_b2.pk}": _version_token(q_b2.updated_at),
            },
        )
        self.assertEqual(r_batch_acc.status_code, 302)
        q_b1.publication.refresh_from_db()
        q_b2.publication.refresh_from_db()
        self.assertEqual(q_b1.publication.volume, "21")
        self.assertEqual(q_b2.publication.issue, "4")
        self.assertTrue(AuditLog.objects.filter(action="material.metadata.adopt", object_id=str(q_b1.pk)).exists())

        # Manager CAN accept on archived item
        self.client.force_login(self.manager)
        r_mgr_arch = self.client.post(
            reverse("suggested_metadata_queue"),
            {
                "action": "accept_one",
                "material_id": str(q_arch.pk),
                "expected_updated_at": _version_token(q_arch.updated_at),
            },
        )
        self.assertEqual(r_mgr_arch.status_code, 302)
        q_arch.publication.refresh_from_db()
        self.assertEqual(q_arch.publication.authors, "Archived Author")

        # 4) /publications/ preview_author_roles, ops_admin SoD, and 15-col CSV export
        self.client.force_login(self.editor)
        r_role_prev = self.client.post(
            reverse("publications"),
            {"action": "preview_author_roles", "material_ids": [str(q_b1.pk), str(q_b2.pk)]},
        )
        self.assertEqual(r_role_prev.status_code, 200)
        preview_rows = {row["material_id"]: row["suggested_role"] for row in r_role_prev.context["role_infer_preview"]}
        self.assertEqual(preview_rows[q_b1.pk], "first")
        self.assertEqual(preview_rows[q_b2.pk], "corresponding")

        r_csv = self.client.get(reverse("publications"), {"format": "csv"})
        self.assertEqual(r_csv.status_code, 200)
        self.assertIn("text/csv", r_csv["Content-Type"])
        first_line = r_csv.content.decode("utf-8-sig").splitlines()[0]
        self.assertEqual(len(first_line.split(",")), 15)

        self.client.force_login(self.ops_admin)
        self.assertEqual(
            self.client.post(
                reverse("publications"),
                {"action": "bulk_set_author_role", "author_role": "first", "material_ids": [str(q_b1.pk)]},
            ).status_code,
            403,
        )

        # 5) Match PDFs replace_existing: SoD (auditor/ops_admin 403), viewer 403, is_locked 403
        for blocked in (self.auditor, self.ops_admin):
            self.client.force_login(blocked)
            self.assertEqual(
                self.client.post(
                    reverse("publications_match_pdfs"),
                    {"step": "preview", "mode": "replace_existing"},
                ).status_code,
                403,
            )

        self.client.force_login(self.viewer)
        r_v_match = self.client.get(reverse("publications_match_pdfs"), {"mode": "replace_existing"})
        self.assertEqual(r_v_match.status_code, 200)
        self.assertEqual(r_v_match.context["candidates_count"], 0)
        pdf_v = SimpleUploadedFile("v.pdf", _minimal_pdf_bytes(b"v"), content_type="application/pdf")
        with (
            patch("library.views.publications_match._call_enqueue_processing"),
            patch("library.views.publications_match._call_enqueue_index_materials"),
        ):
            r_v_prev = self.client.post(
                reverse("publications_match_pdfs"),
                {"step": "preview", "mode": "replace_existing", "pdf_files": [pdf_v]},
            )
            v_tok = r_v_prev.context["staging_token"]
            r_v_conf = self.client.post(
                reverse("publications_match_pdfs"),
                {
                    "step": "confirm",
                    "mode": "replace_existing",
                    "staging_token": v_tok,
                    "match_pdf_0": str(q_b1.pk),
                },
            )
            self.assertEqual(r_v_conf.status_code, 403)

        # 6) /publications/compile/ with include_pdfs=1 + include_stats_sheet=1 + filter preservation + API options/ACL
        p_compile = self._create_pub(
            "Compile Full Edge Paper",
            authors="Alice Chen",
            year=2025,
            journal=self.journal_by_issn,
            with_version=True,
        )
        MaterialAnnotation.objects.create(material=p_compile, author=self.editor, body="Edge compile note")
        _, raw_pat = PersonalAccessToken.create_token(user=self.editor, name="p2-edge-api", scopes=["read"])

        self.client.force_login(self.editor)
        r_cfg_filters = self.client.get(
            reverse("publications_compile"),
            {
                "group": str(self.group.pk),
                "year_from": "2024",
                "year_to": "2025",
                "cas_partition": "1区",
                "ccf_rank": "A",
                "author_role": "first",
                "q": "Compile",
            },
        )
        self.assertEqual(r_cfg_filters.status_code, 200)
        self.assertContains(r_cfg_filters, 'name="year_from" value="2024"')
        self.assertContains(r_cfg_filters, '<option value="1区" selected>')
        self.assertEqual(r_cfg_filters.context["filters"]["ccf_rank"], "A")
        self.assertEqual(r_cfg_filters.context["filters"]["author_role"], "first")

        r_post_full = self.client.post(
            reverse("publications_compile"),
            {
                "_compile_form": "1",
                "ids": str(p_compile.pk),
                "bundle_title": "Full Bundle 2025",
                "include_pdfs": "1",
                "include_notes": "1",
                "include_stats_sheet": "1",
                "format": "bibtex",
            },
        )
        self.assertEqual(r_post_full.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(b"".join(r_post_full.streaming_content))) as zf:
            names = zf.namelist()
            self.assertTrue(any(n.startswith("attachments/") for n in names))
            self.assertIn("NOTES.md", names)
            wb_full = load_workbook(io.BytesIO(zf.read("summary.xlsx")))
            self.assertIn("统计汇总", wb_full.sheetnames)

        # API compile preserves direct ZIP download, ?title= support, and group ACL (404 on unauthorized group)
        self.client.logout()
        r_api_opts = self.client.get(
            reverse("agent_api:publications_compile"),
            {
                "ids": str(p_compile.pk),
                "title": "API Custom Title",
            },
            HTTP_AUTHORIZATION=f"Bearer {raw_pat}",
        )
        self.assertEqual(r_api_opts.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(b"".join(r_api_opts.streaming_content))) as zf:
            self.assertTrue(any(n.startswith("attachments/") for n in zf.namelist()))
            self.assertIn("API Custom Title", zf.read("REPORT.md").decode("utf-8"))
            wb_api = load_workbook(io.BytesIO(zf.read("summary.xlsx")))
            self.assertIn("成果明细", wb_api.sheetnames)

        r_api_404 = self.client.get(
            reverse("agent_api:publications_compile"),
            {"group": str(self.other_group.pk)},
            HTTP_AUTHORIZATION=f"Bearer {raw_pat}",
        )
        self.assertEqual(r_api_404.status_code, 404)

    def test_gate_repairs_role_clear_archived_enrich_collection_acl_match_mode_and_sql_budget(self):
        # 1) bulk_set_author_role clearing "" (both bulk toolbar and per_row)
        p_clear1 = self._create_pub("Clear Role 1", authors="Alice Chen", year=2025)
        p_clear1.publication.author_role = PublicationMetadata.AuthorRole.FIRST
        p_clear1.publication.save(update_fields=["author_role"])
        p_clear2 = self._create_pub("Clear Role 2", authors="Prof. Bob", year=2025)
        p_clear2.publication.author_role = PublicationMetadata.AuthorRole.CORRESPONDING
        p_clear2.publication.save(update_fields=["author_role"])

        self.client.force_login(self.editor)
        r_clr_bulk = self.client.post(
            reverse("publications"),
            {"action": "bulk_set_author_role", "author_role": "", "material_ids": [str(p_clear1.pk)]},
        )
        self.assertEqual(r_clr_bulk.status_code, 302)
        p_clear1.publication.refresh_from_db()
        self.assertEqual(p_clear1.publication.author_role, "")

        r_clr_row = self.client.post(
            reverse("publications"),
            {
                "action": "bulk_set_author_role",
                "author_role_mode": "per_row",
                "material_ids": [str(p_clear2.pk)],
                f"inferred_role_{p_clear2.pk}": "",
            },
        )
        self.assertEqual(r_clr_row.status_code, 302)
        p_clear2.publication.refresh_from_db()
        self.assertEqual(p_clear2.publication.author_role, "")

        # 2) /publications/?q=... SQL count <= 16
        with CaptureQueriesContext(connection) as queries_q:
            r_q = self.client.get(reverse("publications"), {"q": "Alice Chen"})
        self.assertEqual(r_q.status_code, 200)
        self.assertLessEqual(len(queries_q), 16)

        # 3) detail.py enrich_metadata enforces ARCHIVED lock & concurrent deleted-folder recheck
        p_arch = self._create_pub(
            "Archived Enrich Pub",
            user=self.manager,
            doi="10.1000/arch.1",
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
        )
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
            r_arch_ed = self.client.post(
                reverse("material_detail", args=[p_arch.pk]),
                {"action": "enrich_metadata", "doi": "10.1000/arch.1"},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(r_arch_ed.status_code, 403)

            # Deleted folder detected inside transaction.atomic() returns 404 without mutating
            temp_folder = Folder.objects.create(group=self.group, name="TempDelFolder")
            p_del_f = self._create_pub("Concurrent Del Folder", folder=temp_folder, doi="10.1000/df.1")

            def _soft_delete_folder_during_fetch(*, doi="", arxiv_id=""):
                from django.utils import timezone

                Folder.objects.filter(pk=temp_folder.pk).update(deleted_at=timezone.now())
                return {"volume": "77", "source": "crossref"}

            with patch(
                "library.views.materials.enrich_metadata_from_external", side_effect=_soft_delete_folder_during_fetch
            ):
                r_df_404 = self.client.post(
                    reverse("material_detail", args=[p_del_f.pk]),
                    {"action": "enrich_metadata", "doi": "10.1000/df.1"},
                )
            self.assertEqual(r_df_404.status_code, 404)
            p_del_f.publication.refresh_from_db()
            self.assertEqual(p_del_f.publication.volume, "")

        # 4) bulk_tag_or_collect validates collection ACL BEFORE saving tags
        GroupMembership.objects.create(group=self.other_group, user=self.manager, role=GroupMembership.Role.MANAGER)
        col_other_mgr = MaterialCollection.objects.create(name="Other Group Col", created_by=self.manager)
        col_other_mgr.groups.add(self.other_group)
        p_tag_guard = self._create_pub("Tag Guard Pub", authors="Alice Chen")
        before_tags = p_tag_guard.tags
        audit_before = AuditLog.objects.filter(
            object_id=str(p_tag_guard.pk), action="publication.bulk_organize"
        ).count()

        self.client.force_login(self.manager)
        r_col_guard = self.client.post(
            reverse("publications"),
            {
                "action": "bulk_tag_or_collect",
                "add_tags": "ShouldNotPersist",
                "collection_id": str(col_other_mgr.pk),
                "material_ids": [str(p_tag_guard.pk)],
            },
        )
        self.assertEqual(r_col_guard.status_code, 403)
        p_tag_guard.refresh_from_db()
        self.assertEqual(p_tag_guard.tags, before_tags)
        self.assertEqual(
            AuditLog.objects.filter(object_id=str(p_tag_guard.pk), action="publication.bulk_organize").count(),
            audit_before,
        )

        # 5) publications_match_pdfs confirm honors staged["manifest"]["mode"] over tampered POST mode
        self.client.force_login(self.editor)
        rep_pub = self._create_pub("Manifest Mode Pub", doi="10.1000/manifest.1", with_version=True)
        rep_pdf = SimpleUploadedFile("manifest.pdf", _minimal_pdf_bytes(b"manifest v2"), content_type="application/pdf")
        with (
            patch("library.views.publications_match._call_enqueue_processing"),
            patch("library.views.publications_match._call_enqueue_index_materials"),
        ):
            r_stage = self.client.post(
                reverse("publications_match_pdfs"),
                {"step": "preview", "mode": "replace_existing", "pdf_files": [rep_pdf]},
            )
            self.assertEqual(r_stage.status_code, 200)
            tok = r_stage.context["staging_token"]
            r_tampered_confirm = self.client.post(
                reverse("publications_match_pdfs"),
                {
                    "step": "confirm",
                    "mode": "unattached",
                    "staging_token": tok,
                    "match_pdf_0": str(rep_pub.pk),
                },
            )
            self.assertEqual(r_tampered_confirm.status_code, 302)
        rep_pub.refresh_from_db()
        self.assertEqual(rep_pub.versions.count(), 2)

    def test_suggested_metadata_queue_comprehensive_coverage(self):
        url = reverse("suggested_metadata_queue")
        m1 = self._create_pub(
            "Queue Cov 1",
            suggested_metadata={"authors": "Alice Chen", "volume": "12", "issn": "1234-567X", "source": "pdf"},
        )
        m2 = self._create_pub(
            "Queue Cov 2",
            suggested_metadata={"authors": "Bob Wu", "issue": "3", "source": "pdf"},
        )
        m_arch = self._create_pub(
            "Queue Archived",
            user=self.manager,
            lifecycle_status=Material.LifecycleStatus.ARCHIVED,
            suggested_metadata={"authors": "Arch Author", "source": "pdf"},
        )
        m_noop = self._create_pub(
            "Queue Noop",
            authors="Already Filled",
            suggested_metadata={"authors": "Already Filled", "source": "pdf"},
        )
        m_other = self._create_pub(
            "Queue Foreign",
            user=self.outsider,
            group=self.other_group,
            folder=self.other_folder,
            suggested_metadata={"authors": "Secret", "source": "pdf"},
        )

        # SoD JSON 403
        self.client.force_login(self.auditor)
        self.assertEqual(self.client.get(url, HTTP_ACCEPT="application/json").status_code, 403)

        self.client.force_login(self.editor)
        # GET filters by group id, group name, and search query
        self.assertEqual(self.client.get(url, {"group": str(self.group.pk), "q": "Queue Cov 1"}).status_code, 200)
        self.assertEqual(self.client.get(url, {"group": self.group.name}).status_code, 200)

        # Invalid action / invalid material_id / empty batch JSON & HTML
        self.assertEqual(
            self.client.post(url, {"action": "unknown_op"}, HTTP_ACCEPT="application/json").status_code, 400
        )
        self.assertEqual(self.client.post(url, {"action": "unknown_op"}).status_code, 302)
        self.assertEqual(
            self.client.post(
                url, {"action": "accept_one", "material_id": "abc"}, HTTP_ACCEPT="application/json"
            ).status_code,
            400,
        )
        self.assertEqual(self.client.post(url, {"action": "accept_one", "material_id": "abc"}).status_code, 302)
        self.assertEqual(
            self.client.post(url, {"action": "batch_accept"}, HTTP_ACCEPT="application/json").status_code, 400
        )
        self.assertEqual(self.client.post(url, {"action": "batch_accept"}).status_code, 302)

        # Single accept_one JSON: 404, 403 (archived), 409, noop, and success
        self.assertEqual(
            self.client.post(
                url, {"action": "accept_one", "material_id": str(m_other.pk)}, HTTP_ACCEPT="application/json"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                url, {"action": "accept_one", "material_id": str(m_arch.pk)}, HTTP_ACCEPT="application/json"
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                url,
                {"action": "accept_one", "material_id": str(m1.pk), "expected_updated_at": "1999-01-01T00:00:00Z"},
                HTTP_ACCEPT="application/json",
            ).status_code,
            409,
        )
        r_noop = self.client.post(
            url, {"action": "accept_one", "material_id": str(m_noop.pk)}, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(r_noop.status_code, 200)
        self.assertEqual(r_noop.json()["status"], "noop")

        # Single dismiss_one JSON + HTML
        r_dis_json = self.client.post(
            url,
            {"action": "dismiss_one", "material_id": str(m2.pk), "expected_updated_at": _version_token(m2.updated_at)},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_dis_json.status_code, 200)
        self.assertEqual(r_dis_json.json()["status"], "dismissed")

        # Batch accept JSON with comma-separated ids, mixed conflict/forbidden/not_found/success
        self.assertEqual(
            self.client.post(
                url,
                {
                    "action": "batch_accept",
                    "ids": str(m1.pk),
                    f"expected_updated_at_{m1.pk}": "1999-01-01T00:00:00Z",
                },
                HTTP_ACCEPT="application/json",
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                url,
                {"action": "batch_accept", "ids": str(m_arch.pk)},
                HTTP_ACCEPT="application/json",
            ).status_code,
            403,
        )
        r_batch_mix = self.client.post(
            url,
            {
                "action": "batch_accept",
                "ids": f"{m1.pk},{m_arch.pk},{m_other.pk},{m_noop.pk}",
                f"expected_updated_at_{m1.pk}": _version_token(m1.updated_at),
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_batch_mix.status_code, 200)
        data_mix = r_batch_mix.json()
        self.assertEqual(data_mix["succeeded"], 1)
        self.assertEqual(data_mix["forbidden"], 1)
        self.assertEqual(data_mix["not_found"], 1)
        self.assertEqual(data_mix["noop"], 1)

    def test_suggested_metadata_queue_all_branches_and_record_types(self):
        url = reverse("suggested_metadata_queue")

        # 1) Publication with filename title, arXiv/month/date/journal_name/issn/pages/url/keywords/description
        mat_pub = self._create_pub(
            "auto_filename",
            with_version=False,
        )
        ver_pub = MaterialVersion.objects.create(
            material=mat_pub,
            version_number=1,
            original_file=SimpleUploadedFile("auto_filename.pdf", _minimal_pdf_bytes()),
            original_name="auto_filename.pdf",
            extension=".pdf",
            content_type="application/pdf",
            file_size=260,
            sha256="b" * 64,
            status=MaterialVersion.Status.READY,
            suggested_metadata={
                "title": "Recovered Paper Title",
                "description": "Recovered abstract",
                "keywords": "ML, Optimization",
                "authors": "Alice Chen",
                "arxiv_id": "2502.00001",
                "publication_month": 4,
                "publication_date": "2025-04-12",
                "journal_name": "Conference on Neural P2",
                "issn": "7777-6666",
                "volume": "9",
                "issue": "2",
                "pages": "10-20",
                "url": "javascript:alert(1)",
                "source": "pdf",
            },
            created_by=self.editor,
        )
        mat_pub.current_version = ver_pub
        mat_pub.save(update_fields=["current_version"])

        # 2) Subset selected_fields adoption
        self.client.force_login(self.editor)
        r_subset = self.client.post(
            url,
            {
                "action": "accept_one",
                "material_id": str(mat_pub.pk),
                "selected_fields": ["description", "keywords"],
                "expected_updated_at": _version_token(mat_pub.updated_at),
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_subset.status_code, 200)
        self.assertEqual(set(r_subset.json()["adopted_fields"]), {"description", "keywords"})
        mat_pub.refresh_from_db()
        self.assertEqual(mat_pub.title, "auto_filename")  # not in selected_fields
        self.assertEqual(mat_pub.description, "Recovered abstract")
        self.assertEqual(mat_pub.tags, "ML, Optimization")

        # Un-dismiss queue_dismissed for full accept_one pass of remaining blank fields
        ver_pub.refresh_from_db()
        sugg = dict(ver_pub.suggested_metadata)
        sugg.pop("queue_dismissed", None)
        ver_pub.suggested_metadata = sugg
        ver_pub.save(update_fields=["suggested_metadata"])

        r_full = self.client.post(
            url,
            {
                "action": "accept_one",
                "material_id": str(mat_pub.pk),
                "expected_updated_at": _version_token(mat_pub.updated_at),
            },
        )
        self.assertEqual(r_full.status_code, 302)
        mat_pub.refresh_from_db()
        mat_pub.publication.refresh_from_db()
        self.assertEqual(mat_pub.title, "Recovered Paper Title")
        self.assertEqual(mat_pub.extra_metadata.get("arxiv_id"), "2502.00001")
        self.assertEqual(mat_pub.publication.publication_month, 4)
        self.assertEqual(mat_pub.publication.publication_date.isoformat(), "2025-04-12")
        self.assertEqual(mat_pub.publication.volume, "9")
        self.assertEqual(mat_pub.publication.issue, "2")
        self.assertEqual(mat_pub.publication.pages, "10-20")
        # javascript:alert(1) rejected; arxiv_id fallback URL applied
        self.assertEqual(mat_pub.publication.url, "https://arxiv.org/abs/2502.00001")
        self.assertEqual(mat_pub.publication.journal_id, self.journal_blank_issn.pk)

        # 3) Non-publication record types: THESIS, PROJECT, MATERIAL
        def _make_non_pub(title: str, rt: str, sugg_meta: dict) -> Material:
            m = Material.objects.create(
                title=title,
                record_type=rt,
                folder=self.folder,
                uploaded_by=self.editor,
                lifecycle_status=Material.LifecycleStatus.APPROVED,
            )
            m.groups.add(self.group)
            v = MaterialVersion.objects.create(
                material=m,
                version_number=1,
                original_file=SimpleUploadedFile(f"{rt}.pdf", _minimal_pdf_bytes()),
                original_name=f"{rt}.pdf",
                extension=".pdf",
                content_type="application/pdf",
                file_size=260,
                sha256="c" * 64,
                status=MaterialVersion.Status.READY,
                suggested_metadata=sugg_meta,
                created_by=self.editor,
            )
            m.current_version = v
            m.save(update_fields=["current_version"])
            return m

        m_thesis = _make_non_pub(
            "Thesis Title",
            Material.RecordType.THESIS,
            {"authors": "Student Lin", "year": 2024, "document_date": "2024-06-01", "source": "pdf"},
        )
        m_project = _make_non_pub(
            "Project Title",
            Material.RecordType.PROJECT,
            {"year": 2025, "source": "pdf"},
        )
        m_mat = _make_non_pub(
            "Tech Report",
            Material.RecordType.MATERIAL,
            {
                "authors": "Dr. Report",
                "doi": "10.1000/rep",
                "year": 2023,
                "document_date": "2023-08-15",
                "source": "pdf",
            },
        )

        r_nonpub = self.client.post(
            url,
            {
                "action": "batch_accept",
                "material_ids": [str(m_thesis.pk), str(m_project.pk), str(m_mat.pk)],
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_nonpub.status_code, 200)
        self.assertEqual(r_nonpub.json()["succeeded"], 3)
        m_thesis.refresh_from_db()
        m_project.refresh_from_db()
        m_mat.refresh_from_db()
        self.assertEqual(m_thesis.extra_metadata.get("student_name"), "Student Lin")
        self.assertEqual(m_thesis.extra_metadata.get("graduation_year"), "2024")
        self.assertEqual(m_thesis.document_date.isoformat(), "2024-06-01")
        self.assertEqual(m_project.extra_metadata.get("project_year"), "2025")
        self.assertIn("作者: Dr. Report", m_mat.extra_metadata.get("source_note", ""))
        self.assertIn("DOI: 10.1000/rep", m_mat.extra_metadata.get("source_note", ""))
        self.assertEqual(m_mat.document_date.isoformat(), "2023-08-15")

        # 4) Invalid raw JSON payload to web queue returns 400 cleanly (never 500)
        r_raw_json = self.client.post(
            url,
            data=json.dumps({"action": "batch_accept", "material_ids": [m_mat.pk]}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_raw_json.status_code, 400)

        # 5) HTML 409 / 403 / dismiss_one + batch_dismiss mixed locked & stale
        m_d1 = self._create_pub("Dismiss HTML", suggested_metadata={"authors": "D1", "source": "pdf"})
        m_d2 = self._create_pub("Dismiss Mix", suggested_metadata={"authors": "D2", "source": "pdf"})
        m_locked = self._create_pub(
            "Locked Queue", folder=self.locked_folder, suggested_metadata={"authors": "L1", "source": "pdf"}
        )
        self.assertEqual(
            self.client.post(
                url,
                {"action": "accept_one", "material_id": str(m_d1.pk), "expected_updated_at": "1999-01-01T00:00:00Z"},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                url,
                {"action": "accept_one", "material_id": str(m_locked.pk)},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(url, {"action": "dismiss_one", "material_id": str(m_d1.pk)}).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                url,
                {
                    "action": "batch_dismiss",
                    "material_ids": [str(m_d2.pk)],
                    f"expected_updated_at_{m_d2.pk}": "1999-01-01T00:00:00Z",
                },
            ).status_code,
            409,
        )
        r_dis_mix = self.client.post(
            url,
            {
                "action": "batch_dismiss",
                "material_ids": [str(m_d2.pk), str(m_locked.pk)],
                f"expected_updated_at_{m_d2.pk}": _version_token(m_d2.updated_at),
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_dis_mix.status_code, 200)
        self.assertEqual(r_dis_mix.json()["succeeded"], 1)
        self.assertEqual(r_dis_mix.json()["forbidden"], 1)

    def test_publications_bulk_ops_and_compile_edge_cases(self):
        p_valid = self._create_pub("Workflow Valid", authors="Alice Chen", year=2025, doi="10.1000/wf.valid")
        p_nodoi = self._create_pub("Workflow No DOI", authors="Prof. Bob", year=2024, doi="")
        p_locked = self._create_pub(
            "Workflow Locked", folder=self.locked_folder, authors="Alice Chen", year=2025, doi="10.1000/wf.lock"
        )
        p_stale = self._create_pub("Workflow Stale", authors="Alice Chen", year=2025, doi="10.1000/wf.stale")
        p_other = self._create_pub(
            "Workflow Foreign",
            user=self.outsider,
            group=self.other_group,
            folder=self.other_folder,
            authors="Other",
            doi="10.1000/wf.other",
        )

        self.client.force_login(self.editor)
        pub_url = reverse("publications")

        # 1) preview_author_roles excludes foreign/locked items & per_row confirm works
        r_prev = self.client.post(
            pub_url,
            {
                "action": "preview_author_roles",
                "material_ids": [str(p_valid.pk), str(p_nodoi.pk), str(p_locked.pk), str(p_other.pk)],
            },
        )
        self.assertEqual(r_prev.status_code, 200)
        preview_map = {r["material_id"]: r["suggested_role"] for r in r_prev.context["role_infer_preview"]}
        self.assertEqual(preview_map, {p_valid.pk: "first", p_nodoi.pk: "corresponding"})

        r_per_row = self.client.post(
            pub_url,
            {
                "action": "bulk_set_author_role",
                "author_role_mode": "per_row",
                "material_ids": [str(p_valid.pk), str(p_nodoi.pk)],
                f"inferred_role_{p_valid.pk}": "first",
                f"inferred_role_{p_nodoi.pk}": "corresponding",
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_per_row.status_code, 200)
        self.assertEqual(r_per_row.json()["succeeded"], 2)

        # 2) bulk_export_notes on materials WITHOUT annotations/notes + ACL isolation
        r_notes = self.client.post(
            pub_url,
            {"action": "bulk_export_notes", "material_ids": [str(p_nodoi.pk), str(p_other.pk)]},
        )
        self.assertEqual(r_notes.status_code, 200)
        md_text = r_notes.content.decode("utf-8")
        self.assertIn("Workflow No DOI", md_text)
        self.assertNotIn("Workflow Foreign", md_text)
        self.assertEqual(
            self.client.post(
                pub_url,
                {"action": "bulk_export_notes", "material_ids": [str(p_other.pk)]},
                HTTP_ACCEPT="application/json",
            ).status_code,
            404,
        )

        # 3) bulk_tag_or_collect: duplicate tags deduplicated, missing collection 403, invalid collection id 400
        r_dup_tags = self.client.post(
            pub_url,
            {
                "action": "bulk_tag_or_collect",
                "add_tags": "DupTag, duptag, SecondTag",
                "material_ids": [str(p_valid.pk)],
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_dup_tags.status_code, 200)
        p_valid.refresh_from_db()
        self.assertEqual(p_valid.tags, "DupTag, SecondTag")

        self.assertEqual(
            self.client.post(
                pub_url,
                {"action": "bulk_tag_or_collect", "collection_id": "999999", "material_ids": [str(p_valid.pk)]},
                HTTP_ACCEPT="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                pub_url,
                {"action": "bulk_tag_or_collect", "collection_id": "abc", "material_ids": [str(p_valid.pk)]},
                HTTP_ACCEPT="application/json",
            ).status_code,
            400,
        )

        # 4) batch_enrich disabled JSON 403 + mixed valid / missing DOI / locked / 409 stale
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=False):
            self.assertEqual(
                self.client.post(
                    pub_url,
                    {"action": "batch_enrich", "material_ids": [str(p_valid.pk)]},
                    HTTP_ACCEPT="application/json",
                ).status_code,
                403,
            )

        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
            with patch(
                "library.views.workflows.enrich_metadata_from_external",
                return_value={"volume": "55", "issn": "1234-567X", "source": "crossref"},
            ):
                r_mix_enrich = self.client.post(
                    pub_url,
                    {
                        "action": "batch_enrich",
                        "material_ids": [str(p_valid.pk), str(p_nodoi.pk), str(p_locked.pk), str(p_stale.pk)],
                        f"expected_updated_at_{p_valid.pk}": _version_token(p_valid.updated_at),
                        f"expected_updated_at_{p_stale.pk}": "1999-01-01T00:00:00Z",
                    },
                    HTTP_ACCEPT="application/json",
                )
        self.assertEqual(r_mix_enrich.status_code, 200)
        enrich_data = r_mix_enrich.json()
        self.assertEqual(enrich_data["succeeded"], 1)
        self.assertEqual(enrich_data["skipped"], 1)
        self.assertEqual(enrich_data["forbidden"], 1)
        self.assertEqual(enrich_data["conflicts"], 1)

        # 5) /publications/compile/ POST edge cases: include_pdfs=0, include_notes=0, include_stats_sheet=0, invalid format
        r_compile_edge = self.client.post(
            reverse("publications_compile"),
            {
                "_compile_form": "1",
                "ids": str(p_valid.pk),
                "include_pdfs": "0",
                "include_notes": "0",
                "include_stats_sheet": "0",
                "format": "not_a_real_format",
            },
        )
        self.assertEqual(r_compile_edge.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(b"".join(r_compile_edge.streaming_content))) as zf:
            names = zf.namelist()
            self.assertFalse(any(n.startswith("attachments/") for n in names))
            self.assertNotIn("NOTES.md", names)
            self.assertIn("references.bib", names)
            report_md = zf.read("REPORT.md").decode("utf-8")
            self.assertNotIn("分类统计概览", report_md)
            wb = load_workbook(io.BytesIO(zf.read("summary.xlsx")))
            self.assertIn("成果明细", wb.sheetnames)
            self.assertNotIn("统计汇总", wb.sheetnames)

        # Invalid year range on /publications/compile/ redirects cleanly
        r_bad_yr = self.client.get(reverse("publications_compile"), {"year_from": "2026", "year_to": "2020"})
        self.assertEqual(r_bad_yr.status_code, 302)

    def test_suggested_metadata_and_compile_regressions(self):
        from ..services.metadata_schemas import normalize_extra_metadata

        # BUG-4: normalize_extra_metadata preserves arxiv_id and issn cleanly
        cleaned_meta, errors_meta = normalize_extra_metadata(
            {"arxiv_id": "2502.00001", "issn": "1089-778X"}, strict=True
        )
        self.assertEqual(errors_meta, {})
        self.assertEqual(cleaned_meta, {"arxiv_id": "2502.00001", "issn": "1089-778X"})

        # BUG-3: JSON/AJAX error paths on /publications/ return clean JSON tuples instead of 500
        p1 = self._create_pub("Bug3 Pub", authors="Alice Chen", year=2025, doi="10.1000/b3")
        p_locked = self._create_pub("Bug3 Locked", folder=self.locked_folder, authors="Alice Chen")
        self.client.force_login(self.editor)
        pub_url = reverse("publications")
        ajax = {"HTTP_ACCEPT": "application/json"}

        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=False):
            r_dis = self.client.post(pub_url, {"action": "batch_enrich", "material_ids": [str(p1.pk)]}, **ajax)
            self.assertEqual(r_dis.status_code, 403)
            self.assertFalse(r_dis.json()["ok"])

        r_empty = self.client.post(pub_url, {"action": "bulk_set_author_role", "author_role": "first"}, **ajax)
        self.assertEqual(r_empty.status_code, 400)
        self.assertFalse(r_empty.json()["ok"])

        r_bad_role = self.client.post(
            pub_url, {"action": "bulk_set_author_role", "author_role": "bad", "material_ids": [str(p1.pk)]}, **ajax
        )
        self.assertEqual(r_bad_role.status_code, 400)

        r_409 = self.client.post(
            pub_url,
            {
                "action": "bulk_set_author_role",
                "author_role": "first",
                "material_ids": [str(p1.pk)],
                f"expected_updated_at_{p1.pk}": "1999-01-01T00:00:00Z",
            },
            **ajax,
        )
        self.assertEqual(r_409.status_code, 409)
        self.assertTrue(r_409.json()["conflict"])

        r_403_lock = self.client.post(
            pub_url,
            {"action": "bulk_set_author_role", "author_role": "first", "material_ids": [str(p_locked.pk)]},
            **ajax,
        )
        self.assertEqual(r_403_lock.status_code, 403)

        r_tag_empty = self.client.post(pub_url, {"action": "bulk_tag_or_collect", "material_ids": [str(p1.pk)]}, **ajax)
        self.assertEqual(r_tag_empty.status_code, 400)

        r_unknown = self.client.post(pub_url, {"action": "does_not_exist", "material_ids": [str(p1.pk)]}, **ajax)
        self.assertEqual(r_unknown.status_code, 400)

        self.client.force_login(self.auditor)
        r_sod = self.client.post(
            pub_url, {"action": "bulk_set_author_role", "author_role": "first", "material_ids": [str(p1.pk)]}, **ajax
        )
        self.assertEqual(r_sod.status_code, 403)

        # BUG-5: bulk_materials organize enforces stale expected_updated_ats JSON map (409)
        self.client.force_login(self.editor)
        r_bulk_409 = self.client.post(
            reverse("bulk_materials"),
            {
                "action": "organize",
                "confirmed": "yes",
                "materials": [str(p1.pk)],
                "tags_mode": "add",
                "tags_value": "ShouldConflict",
                "expected_updated_ats": json.dumps({str(p1.pk): "1999-01-01T00:00:00Z"}),
            },
        )
        self.assertEqual(r_bulk_409.status_code, 409)
        p1.refresh_from_db()
        self.assertNotIn("ShouldConflict", p1.tags)

    def test_suggested_metadata_all_fields_and_workflows_extra_branches(self):
        # 1) Suggested metadata queue: full field adoption across PUBLICATION (15 keys), THESIS, PROJECT, MATERIAL
        j_target = Journal.objects.create(name="P2 Auto Link Journal", cas_partition="1区", ccf_rank="A")
        p_full = self._create_pub(
            "p2_raw_full.pdf",
            authors="",
            year=None,
            doi="",
            description="",
        )
        ver_full = p_full.current_version
        ver_full.original_name = "p2_raw_full.pdf"
        ver_full.suggested_metadata = {
            "source": "doi",
            "title": "P2 Full Adopted Paper",
            "author": "Alice Chen, Bob Lee",
            "doi": "10.1109/FULL.2025.1",
            "arxiv_id": "2501.00010",
            "year": "2025",
            "publication_month": "8",
            "publication_date": "2025-08-15",
            "journal_name": "P2 Auto Link Journal",
            "issn": "2169-9999",
            "volume": "42",
            "issue": "9",
            "pages": "101-115",
            "url": "https://example.org/paper/full",
            "description": "Full adopted abstract",
            "keywords": "evolutionary, optimization",
        }
        ver_full.save(update_fields=["original_name", "suggested_metadata"])

        # THESIS, PROJECT, and GENERAL MATERIAL branches
        m_thesis = Material.objects.create(
            title="thesis_raw.pdf",
            record_type=Material.RecordType.THESIS,
            folder=self.folder,
            uploaded_by=self.editor,
        )
        m_thesis.groups.add(self.group)
        v_th = MaterialVersion.objects.create(
            material=m_thesis,
            version_number=1,
            original_file=SimpleUploadedFile("thesis_raw.pdf", _minimal_pdf_bytes(), content_type="application/pdf"),
            original_name="thesis_raw.pdf",
            extension=".pdf",
            file_size=100,
            sha256="t" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.editor,
            suggested_metadata={
                "source": "pdf",
                "author": "Thesis Student",
                "year": "2024",
                "document_date": "2024-06-01",
            },
        )
        m_thesis.current_version = v_th
        m_thesis.save(update_fields=["current_version"])

        m_proj = Material.objects.create(
            title="proj_raw.pdf",
            record_type=Material.RecordType.PROJECT,
            folder=self.folder,
            uploaded_by=self.editor,
        )
        m_proj.groups.add(self.group)
        v_pr = MaterialVersion.objects.create(
            material=m_proj,
            version_number=1,
            original_file=SimpleUploadedFile("proj_raw.pdf", _minimal_pdf_bytes(), content_type="application/pdf"),
            original_name="proj_raw.pdf",
            extension=".pdf",
            file_size=100,
            sha256="p" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.editor,
            suggested_metadata={"source": "pdf", "year": "2023", "document_date": "2023-03-15"},
        )
        m_proj.current_version = v_pr
        m_proj.save(update_fields=["current_version"])

        m_gen = Material.objects.create(
            title="gen_raw.pdf",
            record_type=Material.RecordType.MATERIAL,
            folder=self.folder,
            uploaded_by=self.editor,
        )
        m_gen.groups.add(self.group)
        v_gn = MaterialVersion.objects.create(
            material=m_gen,
            version_number=1,
            original_file=SimpleUploadedFile("gen_raw.pdf", _minimal_pdf_bytes(), content_type="application/pdf"),
            original_name="gen_raw.pdf",
            extension=".pdf",
            file_size=100,
            sha256="g" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.editor,
            suggested_metadata={"source": "pdf", "author": "Note Author", "doi": "10.1000/gen", "year": "2022"},
        )
        m_gen.current_version = v_gn
        m_gen.save(update_fields=["current_version"])

        self.client.force_login(self.editor)
        q_url = reverse("suggested_metadata_queue")
        # batch_accept across all 4 record types
        r_batch = self.client.post(
            q_url,
            {
                "action": "batch_accept",
                "material_ids": [str(p_full.pk), str(m_thesis.pk), str(m_proj.pk), str(m_gen.pk)],
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_batch.status_code, 200)
        self.assertEqual(r_batch.json()["succeeded"], 4)

        p_full.refresh_from_db()
        p_full.publication.refresh_from_db()
        j_target.refresh_from_db()
        self.assertEqual(p_full.title, "P2 Full Adopted Paper")
        self.assertEqual(p_full.publication.journal_id, j_target.pk)
        self.assertEqual(p_full.publication.volume, "42")
        self.assertEqual(p_full.publication.issue, "9")
        self.assertEqual(p_full.publication.pages, "101-115")
        self.assertEqual(p_full.publication.publication_month, 8)
        self.assertEqual(p_full.publication.url, "https://doi.org/10.1109/FULL.2025.1")
        self.assertEqual(j_target.issn, "2169-9999")

        # Separate accept_one for direct suggested url (no doi/arxiv_id)
        p_url_only = self._create_pub("p2_url_only.pdf", doi="")
        p_url_only.current_version.suggested_metadata = {"source": "pdf", "url": "https://example.org/direct"}
        p_url_only.current_version.save(update_fields=["suggested_metadata"])
        r_url_only = self.client.post(
            q_url,
            {"action": "accept_one", "material_id": str(p_url_only.pk)},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_url_only.status_code, 200)
        p_url_only.publication.refresh_from_db()
        self.assertEqual(p_url_only.publication.url, "https://example.org/direct")

        m_thesis.refresh_from_db()
        m_proj.refresh_from_db()
        m_gen.refresh_from_db()
        self.assertEqual(m_thesis.extra_metadata.get("student_name"), "Thesis Student")
        self.assertEqual(m_thesis.extra_metadata.get("graduation_year"), "2024")
        self.assertEqual(m_proj.extra_metadata.get("project_year"), "2023")
        self.assertIn("DOI: 10.1000/gen", m_gen.extra_metadata.get("source_note", ""))

        # 2) /publications/ batch_enrich mixed outcomes & bulk_export_notes edge branches
        p_enr1 = self._create_pub("Enrich Mixed 1", doi="10.1000/mix.1")
        p_enr2 = self._create_pub("Enrich Mixed 2", doi="10.1000/mix.2")
        p_enr3 = self._create_pub("Enrich Mixed 3", doi="10.1000/mix.3")
        MaterialAnnotation.objects.create(material=p_enr1, author=self.editor, body="Mixed note 1")

        def _fake_fetch(*, doi="", arxiv_id=""):
            if doi == "10.1000/mix.1":
                return {"volume": "77", "source": "crossref"}
            return {}

        with (
            override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True),
            patch("library.views.workflows.enrich_metadata_from_external", side_effect=_fake_fetch),
        ):
            r_mix = self.client.post(
                reverse("publications"),
                {"action": "batch_enrich", "material_ids": [str(p_enr1.pk), str(p_enr2.pk), str(p_enr3.pk)]},
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(r_mix.status_code, 200)
            self.assertEqual(r_mix.json()["succeeded"], 1)

        # bulk_export_notes empty selection -> redirect 302, valid selection -> ZIP/MD
        self.assertEqual(
            self.client.post(reverse("publications"), {"action": "bulk_export_notes"}).status_code,
            302,
        )
        r_notes = self.client.post(
            reverse("publications"),
            {"action": "bulk_export_notes", "material_ids": [str(p_enr1.pk)]},
        )
        self.assertEqual(r_notes.status_code, 200)
        self.assertIn(b"Mixed note 1", r_notes.content)

        # 3) /publications/compile/ across citation formats & flags
        for fmt in ("gbt7714", "apa", "ieee", "ris", "csljson"):
            r_fmt = self.client.post(
                reverse("publications_compile"),
                {
                    "bundle_title": f"Bundle {fmt}",
                    "format": fmt,
                    "include_pdfs": "",
                    "include_notes": "1",
                    "include_stats_sheet": "",
                },
            )
            self.assertEqual(r_fmt.status_code, 200, fmt)

        # 4) metadata_extract parser & network failure edge cases
        self.assertEqual(_parse_crossref_json(b"{}", doi="10.1000/empty"), {})
        with self.assertRaises(ValueError):
            _parse_crossref_json(b"not-json", doi="10.1000/bad")
        import xml.etree.ElementTree as ET

        with self.assertRaises(ET.ParseError):
            _parse_arxiv_atom_xml(b"<not-xml", arxiv_id="2401.00001")
        self.assertEqual(
            _parse_arxiv_atom_xml(
                b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>',
                arxiv_id="2401.00001",
            ),
            {},
        )
        from library.services.metadata_extract import enrich_metadata_from_external

        self.assertEqual(enrich_metadata_from_external(doi="", arxiv_id=""), {})
        res_empty = enrich_material_from_external(p_enr1, actor=self.manager, enriched={})
        self.assertFalse(res_empty["enriched"])
        with (
            override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True),
            patch("library.services.metadata_extract._fetch_external_bytes", side_effect=OSError("offline")),
        ):
            res_net = enrich_material_from_external(p_enr1, actor=self.manager)
            self.assertFalse(res_net["enriched"])

    def test_publications_filters_bulk_collect_and_search_export_extra_branches(self):
        from library.models import ArchiveGroup, GroupMembership, MaterialCollection

        other_group = ArchiveGroup.objects.create(name="P2 Other Group")
        col_own = MaterialCollection.objects.create(name="P2 Own Col", created_by=self.manager)
        col_own.groups.add(self.group)
        col_other = MaterialCollection.objects.create(name="P2 Other Col", created_by=self.manager)
        col_other.groups.add(other_group)

        p_col = self._create_pub("P2 Bulk Collect Paper", doi="10.1000/col.1")
        p_col.tags = "existing"
        p_col.save(update_fields=["tags"])

        # 1) POST /publications/ bulk_tag_or_collect error + success branches (JSON & HTML)
        self.client.force_login(self.manager)
        self.assertEqual(
            self.client.post(
                reverse("publications"),
                {"action": "bulk_tag_or_collect", "material_ids": [str(p_col.pk)], "collection_id": "bad"},
                HTTP_ACCEPT="application/json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("publications"),
                {"action": "bulk_tag_or_collect", "material_ids": [str(p_col.pk)], "collection_id": "9999999"},
                HTTP_ACCEPT="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("publications"),
                {"action": "bulk_tag_or_collect", "material_ids": [str(p_col.pk)]},
                HTTP_ACCEPT="application/json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("publications"),
                {
                    "action": "bulk_tag_or_collect",
                    "material_ids": [str(p_col.pk)],
                    "add_tags": "tag1",
                    "expected_updated_at": "1999-01-01T00:00:00Z",
                },
                HTTP_ACCEPT="application/json",
            ).status_code,
            409,
        )
        # Non-admin cross-group collection restriction -> 403
        GroupMembership.objects.get_or_create(user=self.editor, group=other_group, defaults={"role": "manager"})
        self.client.force_login(self.editor)
        self.assertEqual(
            self.client.post(
                reverse("publications"),
                {
                    "action": "bulk_tag_or_collect",
                    "material_ids": [str(p_col.pk)],
                    "collection_id": str(col_other.pk),
                },
                HTTP_ACCEPT="application/json",
            ).status_code,
            403,
        )
        self.client.force_login(self.manager)
        r_col_ok = self.client.post(
            reverse("publications"),
            {
                "action": "bulk_tag_or_collect",
                "material_ids": [str(p_col.pk)],
                "add_tags": "added_tag",
                "collection_id": str(col_own.pk),
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_col_ok.status_code, 200)
        self.assertEqual(r_col_ok.json()["succeeded"], 1)
        self.assertEqual(
            self.client.post(
                reverse("publications"),
                {"action": "unknown_bulk_action", "material_ids": [str(p_col.pk)]},
                HTTP_ACCEPT="application/json",
            ).status_code,
            400,
        )

        # 2) GET /publications/ all filter chips + invalid filter warnings + 404 group
        r_chips = self.client.get(
            reverse("publications"),
            {
                "year_from": "2020",
                "year_to": "2026",
                "author": "Alice",
                "author_role": "first",
                "journal": "IEEE",
                "cas_partition": "unclassified",
                "ccf_rank": "unclassified",
                "group": str(self.group.pk),
                "tag": "added_tag",
                "starred": "0",
                "has_file": "0",
                "status": "ready",
            },
        )
        self.assertEqual(r_chips.status_code, 200)
        r_warn = self.client.get(
            reverse("publications"),
            {
                "cas_partition": "invalid_part",
                "ccf_rank": "Z",
                "year_from": "2026",
                "year_to": "2020",
            },
        )
        self.assertEqual(r_warn.status_code, 200)
        self.assertEqual(self.client.get(reverse("publications"), {"group": "9999999"}).status_code, 404)

        # 3) /export/search/ search export (csv/xlsx/bad + SEARCH_EXPORT_MAX_ROWS redirect) & collection candidate search
        self.assertEqual(self.client.get(reverse("export_search"), {"format": "bad"}).status_code, 400)
        for fmt in ("csv", "xlsx"):
            r_exp = self.client.get(reverse("export_search"), {"q": "P2 Bulk Collect", "format": fmt})
            self.assertEqual(r_exp.status_code, 200, fmt)
        with override_settings(SEARCH_EXPORT_MAX_ROWS=0):
            # SEARCH_EXPORT_MAX_ROWS is clamped with max(1, ...); create 2 matching items to exceed 1
            self._create_pub("P2 Bulk Collect Extra", doi="10.1000/col.2")
            r_max = self.client.get(reverse("export_search"), {"format": "csv"})
            self.assertEqual(r_max.status_code, 302)

        r_cand = self.client.get(reverse("collection_candidate_materials_search", args=[col_own.pk]), {"q": "P2"})
        self.assertEqual(r_cand.status_code, 200)
        self.assertTrue(r_cand.json()["ok"])
        self.client.force_login(self.editor)
        self.assertEqual(
            self.client.get(reverse("collection_candidate_materials_search", args=[col_own.pk])).status_code,
            404,
        )

    def test_publications_import_bib_preview_infer_and_confirm_branches(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from library.models import Material

        self.client.force_login(self.manager)
        bib_url = reverse("publications_import_bib")

        # Empty & invalid preview
        self.assertEqual(self.client.get(bib_url).status_code, 200)
        r_empty = self.client.post(bib_url, {"step": "preview", "bibtex_text": ""})
        self.assertEqual(r_empty.status_code, 200)
        r_bad = self.client.post(bib_url, {"step": "preview", "bibtex_text": "not-bibtex"})
        self.assertEqual(r_bad.status_code, 200)

        # Valid preview via uploaded .bib file
        bib_content = (
            b"@article{bibimp2025,\n"
            b"  title = {BibTeX Branch Coverage Paper},\n"
            b"  author = {Alice Chen and Bob Li},\n"
            b"  journal = {IEEE Transactions on Evolutionary Computation},\n"
            b"  year = {2025},\n"
            b"  month = {5},\n"
            b"  volume = {29},\n"
            b"  number = {2},\n"
            b"  pages = {10--25},\n"
            b"  doi = {10.1109/TEVC.2025.999},\n"
            b"  url = {https://example.org/bibimp}\n"
            b"}\n"
        )
        r_prev = self.client.post(
            bib_url,
            {
                "step": "preview",
                "groups": [str(self.group.pk)],
                "bib_file": SimpleUploadedFile("refs.bib", bib_content, content_type="text/plain"),
            },
        )
        self.assertEqual(r_prev.status_code, 200)

        # Confirm step with infer_roles & save_author_rules=1
        r_infer = self.client.post(
            bib_url,
            {
                "step": "confirm",
                "sub_action": "infer_roles",
                "save_author_rules": "1",
                "first_author_names": "Alice Chen",
                "corresponding_names": "Bob Li",
                "groups": [str(self.group.pk)],
                "entry_indices": ["0"],
                "entry_0_title": "BibTeX Branch Coverage Paper",
                "entry_0_authors": "Alice Chen, Bob Li",
                "entry_0_journal_name": "IEEE Transactions on Evolutionary Computation",
                "entry_0_publication_year": "2025",
                "entry_0_bibtex_raw": bib_content.decode("utf-8"),
            },
        )
        self.assertEqual(r_infer.status_code, 200)
        self.group.refresh_from_db()
        self.assertIn("Alice Chen", (self.group.publication_author_rules or {}).get("first_authors", []))

        # Confirm validation error branches (missing group, missing selected, bad year/month/date/url/empty title)
        r_val_err = self.client.post(
            bib_url,
            {
                "step": "confirm",
                "groups": [str(self.group.pk)],
                "entry_indices": ["0"],
                "selected_entries": ["0"],
                "entry_0_title": "",
                "entry_0_publication_year": "999",
                "entry_0_publication_month": "13",
                "entry_0_publication_date": "bad-date",
                "entry_0_url": "not a valid url ::::////",
            },
        )
        self.assertEqual(r_val_err.status_code, 200)

        # Confirm valid import -> 302 redirect to publications
        r_ok = self.client.post(
            bib_url,
            {
                "step": "confirm",
                "groups": [str(self.group.pk)],
                "entry_indices": ["0"],
                "selected_entries": ["0"],
                "entry_0_title": "BibTeX Branch Coverage Paper",
                "entry_0_authors": "Alice Chen, Bob Li",
                "entry_0_author_role": "first",
                "entry_0_corresponding_authors": "Bob Li",
                "entry_0_journal_name": "IEEE Transactions on Evolutionary Computation",
                "entry_0_publication_year": "2025",
                "entry_0_publication_month": "5",
                "entry_0_publication_date": "2025-05-01",
                "entry_0_volume": "29",
                "entry_0_issue": "2",
                "entry_0_pages": "10-25",
                "entry_0_doi": "10.1109/TEVC.2025.999",
                "entry_0_url": "https://example.org/bibimp",
                "entry_0_bibtex_raw": bib_content.decode("utf-8"),
            },
        )
        self.assertEqual(r_ok.status_code, 302)
        self.assertTrue(Material.objects.filter(title="BibTeX Branch Coverage Paper").exists())

        # /publications/ preview_author_roles, /projects/<id>/?preview_template_id, restore_version
        from library.models import FolderTemplate, MaterialVersion

        p_sugg = self._create_pub("Suggest Role Pub", authors="Alice Chen, Bob Li")
        r_sugg = self.client.post(
            reverse("publications"),
            {
                "action": "preview_author_roles",
                "material_ids": [str(p_sugg.pk)],
                "first_author_names": "Alice Chen",
                "corresponding_names": "Bob Li",
            },
        )
        self.assertEqual(r_sugg.status_code, 200)

        tpl = FolderTemplate.objects.create(
            name="P2 Preview Tpl",
            group=self.group,
            structure_json=[{"name": "Deliverable_1", "required": True}],
            created_by=self.manager,
        )
        self.assertEqual(
            self.client.get(
                reverse("project_detail", args=[self.group.pk]), {"preview_template_id": str(tpl.pk)}
            ).status_code,
            200,
        )

        # restore_version GET & POST
        p_ver_mat = self._create_pub("Version Restore Pub")
        ver1 = p_ver_mat.current_version
        ver2 = MaterialVersion.objects.create(
            material=p_ver_mat,
            version_number=2,
            original_file=SimpleUploadedFile("v2.pdf", b"%PDF-1.4\n%v2"),
            original_name="v2.pdf",
            extension="pdf",
            status=MaterialVersion.Status.READY,
            created_by=self.manager,
        )
        p_ver_mat.current_version = ver2
        p_ver_mat.save(update_fields=["current_version"])
        rest_url = reverse("restore_version", args=[p_ver_mat.pk, ver1.pk])
        self.assertEqual(self.client.get(rest_url).status_code, 200)
        self.assertEqual(
            self.client.post(rest_url, {"change_note": "Rollback to v1", "version_label": "v1-restored"}).status_code,
            302,
        )

        # /materials/bulk/ delete confirmed + conflict 409 + lifecycle conflict 409 + invalid action
        from library.models import MaterialCategory
        from library.services.material_ops import version_token_for_datetime

        m_bulk_a = self._create_pub("Bulk Delete Target")
        bulk_url = reverse("bulk_materials")
        # Invalid action -> 200 error page
        self.assertEqual(
            self.client.post(bulk_url, {"materials": [str(m_bulk_a.pk)], "action": "bad_action"}).status_code,
            200,
        )
        # Category confirm
        cat = MaterialCategory.objects.create(name="P2 Bulk Cat")
        self.assertEqual(
            self.client.post(
                bulk_url,
                {
                    "materials": [str(m_bulk_a.pk)],
                    "action": "category",
                    "target": str(cat.pk),
                    "confirmed": "yes",
                },
            ).status_code,
            302,
        )
        # Stale expected_updated_at on delete -> 409
        self.assertEqual(
            self.client.post(
                bulk_url,
                {
                    "materials": [str(m_bulk_a.pk)],
                    f"expected_updated_at_{m_bulk_a.pk}": "1999-01-01T00:00:00Z",
                    "action": "delete",
                    "confirmed": "yes",
                },
            ).status_code,
            409,
        )
        # Valid delete confirmed -> 302
        m_bulk_a.refresh_from_db()
        self.assertEqual(
            self.client.post(
                bulk_url,
                {
                    "materials": [str(m_bulk_a.pk)],
                    f"expected_updated_at_{m_bulk_a.pk}": version_token_for_datetime(m_bulk_a.updated_at),
                    "action": "delete",
                    "confirmed": "yes",
                },
            ).status_code,
            302,
        )
        m_bulk_a.refresh_from_db()
        self.assertIsNotNone(m_bulk_a.deleted_at)

        # /materials/bulk/ download ZIP + add_collection / remove_collection / add_group / remove_group + conflict 409
        from library.models import ArchiveGroup, MaterialCollection

        m_bulk_b = self._create_pub("Bulk Col Group Target")
        bulk_col = MaterialCollection.objects.create(name="P2 Bulk Col", created_by=self.manager)
        bulk_col.groups.add(self.group)
        bulk_g2 = ArchiveGroup.objects.create(name="P2 Bulk G2")
        from library.models import GroupMembership

        GroupMembership.objects.create(user=self.manager, group=bulk_g2, role="manager")

        # Download ZIP
        r_dl = self.client.post(bulk_url, {"materials": [str(m_bulk_b.pk)], "action": "download"})
        self.assertEqual(r_dl.status_code, 200)
        # Dry-run preview + confirmed add_collection / remove_collection / add_group / remove_group
        for act, tgt in (
            ("add_collection", bulk_col.pk),
            ("remove_collection", bulk_col.pk),
            ("add_group", bulk_g2.pk),
            ("remove_group", bulk_g2.pk),
        ):
            self.assertEqual(
                self.client.post(
                    bulk_url,
                    {"materials": [str(m_bulk_b.pk)], "action": act, "target": str(tgt)},
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    bulk_url,
                    {"materials": [str(m_bulk_b.pk)], "action": act, "target": str(tgt), "confirmed": "yes"},
                ).status_code,
                302,
            )
        # Conflict 409 on category
        self.assertEqual(
            self.client.post(
                bulk_url,
                {
                    "materials": [str(m_bulk_b.pk)],
                    f"expected_updated_at_{m_bulk_b.pk}": "1999-01-01T00:00:00Z",
                    "action": "category",
                    "target": str(cat.pk),
                    "confirmed": "yes",
                },
            ).status_code,
            409,
        )

        # /publications/ HTML-mode error/conflict/redirect branches + bib_import PdfMatchBatchError guards
        from django.contrib.auth import get_user_model

        from library.models import UserAccountState
        from library.services.bib_import import (
            MATCH_PDF_MAX_BATCH,
            PdfMatchBatchError,
            attach_matched_pdfs,
            validate_pdf_upload_batch,
        )

        pub_url = reverse("publications")
        p_html = self._create_pub("HTML Bulk Pub", doi="10.1000/html.1")
        # batch_enrich disabled -> 403 HTML
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=False):
            self.assertEqual(
                self.client.post(pub_url, {"action": "batch_enrich", "material_ids": [str(p_html.pk)]}).status_code,
                403,
            )
        # bulk_tag_or_collect HTML errors (bad col_id, 403 col, empty tags/col, conflict 409, unknown action)
        for post_data, expected_code in (
            ({"action": "bulk_tag_or_collect", "material_ids": [str(p_html.pk)], "collection_id": "bad"}, 400),
            ({"action": "bulk_tag_or_collect", "material_ids": [str(p_html.pk)], "collection_id": "9999999"}, 403),
            ({"action": "bulk_tag_or_collect", "material_ids": [str(p_html.pk)]}, 400),
            (
                {
                    "action": "bulk_tag_or_collect",
                    "material_ids": [str(p_html.pk)],
                    "add_tags": "html_tag",
                    "expected_updated_at": "1999-01-01T00:00:00Z",
                },
                409,
            ),
            ({"action": "unknown_html_action", "material_ids": [str(p_html.pk)]}, 400),
        ):
            self.assertEqual(self.client.post(pub_url, post_data).status_code, expected_code, post_data)
        self.assertEqual(
            self.client.post(
                pub_url,
                {"action": "bulk_tag_or_collect", "material_ids": [str(p_html.pk)], "add_tags": "html_tag"},
            ).status_code,
            302,
        )
        # bulk_set_author_role HTML conflict 409 + success 302
        self.assertEqual(
            self.client.post(
                pub_url,
                {
                    "action": "bulk_set_author_role",
                    "material_ids": [str(p_html.pk)],
                    "author_role": "first",
                    "expected_updated_at": "1999-01-01T00:00:00Z",
                },
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                pub_url,
                {"action": "bulk_set_author_role", "material_ids": [str(p_html.pk)], "author_role": "first"},
            ).status_code,
            302,
        )

        # bib_import error & edge guards
        User = get_user_model()
        aud_bib = User.objects.create_user(username="p2_bib_aud", password="x")
        UserAccountState.objects.create(user=aud_bib, security_role="auditor", must_change_password=False)
        for call_fn in (
            lambda: validate_pdf_upload_batch([]),
            lambda: validate_pdf_upload_batch(
                [SimpleUploadedFile(f"f{i}.pdf", b"%PDF-1.4") for i in range(MATCH_PDF_MAX_BATCH + 1)]
            ),
            lambda: validate_pdf_upload_batch([SimpleUploadedFile("not_pdf.txt", b"hello")]),
            lambda: validate_pdf_upload_batch([SimpleUploadedFile("bad_hdr.pdf", b"NOTPDF")]),
            lambda: attach_matched_pdfs(self.manager, assignments=[], mode="bogus"),
            lambda: attach_matched_pdfs(aud_bib, assignments=[{"pdf_index": 0, "material_id": p_html.pk}]),
            lambda: attach_matched_pdfs(self.manager, assignments=[]),
            lambda: attach_matched_pdfs(
                self.manager,
                assignments=[{"pdf_index": i, "material_id": i + 1} for i in range(MATCH_PDF_MAX_BATCH + 1)],
            ),
            lambda: attach_matched_pdfs(self.manager, assignments=[{"pdf_index": "bad", "material_id": 1}]),
            lambda: attach_matched_pdfs(
                self.manager,
                assignments=[{"pdf_index": 0, "material_id": 1}, {"pdf_index": 0, "material_id": 2}],
            ),
        ):
            with self.assertRaises(PdfMatchBatchError):
                call_fn()
