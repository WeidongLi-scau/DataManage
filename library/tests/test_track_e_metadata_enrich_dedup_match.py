from __future__ import annotations

import io
import json
import tempfile
from unittest.mock import MagicMock, patch
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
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
from library.services.bib_import import (
    PdfMatchBatchError,
    attach_matched_pdfs,
    check_bib_public_confirmation,
    create_imported_publications,
    extract_pdf_match_signals,
    format_bib_preview_entries,
    match_pdfs_to_bib_entries,
    prepare_bibtex_preview_entries,
    stage_match_pdfs_and_preview,
    validate_bib_import_rows,
    validate_match_pdf_staging_token,
    validate_pdf_upload_batch,
)
from library.services.bibliography import build_publication_duplicate_maps, find_citation_candidates, save_publication
from library.services.metadata_extract import (
    ExternalEnricherSSRFError,
    _extract_first_pages_text,
    _extract_multiline_title,
    _parse_arxiv_atom_xml,
    _parse_crossref_json,
    _parse_date_string,
    _resolve_and_pin_enricher_url,
    _strip_running_header_noise,
    enrich_metadata_from_external,
    extract_ipynb_metadata,
    extract_markdown_metadata,
    extract_ooxml_metadata,
    extract_pdf_metadata,
    extract_reference_identifiers,
    merge_suggested_metadata,
)
from library.services.tasks import process_version
from library.views._helpers import _version_token

User = get_user_model()


def _make_user(username: str, *, security_role=UserAccountState.SecurityRole.STANDARD, is_staff=False):
    user = User.objects.create_user(username=username, password="pw", is_staff=is_staff)
    UserAccountState.objects.create(user=user, must_change_password=False, security_role=security_role)
    return user


def _make_minimal_pdf_bytes() -> bytes:
    import io

    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(buf)
    return buf.getvalue()


class TrackEMetadataExtractAndEnricherTests(TestCase):
    def setUp(self):
        self.user = _make_user("ext_u1")
        self.grp = ArchiveGroup.objects.create(name="Ext Group", is_active=True, is_public=False)
        GroupMembership.objects.create(user=self.user, group=self.grp, role=GroupMembership.Role.CONTRIBUTOR)
        self.grp.members.add(self.user)
        self.folder = Folder.objects.create(group=self.grp, name="Ext Dir", created_by=self.user)

    def test_pdf_multiline_abstract_ref_ids_md_and_ipynb_extraction(self):
        raw_text = (
            "Deep Multi-Scale Vision Transformers\n"
            "for Scientific Document Analysis\n"
            "Alice Smith, Bob Jones\n"
            "Abstract: We propose a hierarchical attention mechanism for archival PDFs.\n"
            "Keywords: transformer, archival, retrieval\n"
            "DOI: 10.1145/12345.67890\n"
            "arXiv:2401.12345v2\n"
            "References:\n"
            "[1] Vaswani et al. arXiv:1706.03762 and DOI 10.5555/3295222.3295349\n"
            "[2] Classic string theory note arXiv:hep-th/9901001\n"
        )
        pdf_meta = extract_pdf_metadata(text=raw_text)
        self.assertIn("Deep Multi-Scale Vision Transformers", pdf_meta.get("title", ""))
        self.assertIn("hierarchical attention mechanism", pdf_meta.get("description", ""))
        self.assertIn("transformer", pdf_meta.get("keywords", ""))
        self.assertEqual(pdf_meta.get("doi"), "10.1145/12345.67890")
        self.assertEqual(pdf_meta.get("arxiv_id"), "2401.12345")

        refs = extract_reference_identifiers(
            raw_text,
            own_doi=pdf_meta.get("doi", ""),
            own_arxiv_id=pdf_meta.get("arxiv_id", ""),
        )
        self.assertIn("10.5555/3295222.3295349", refs["dois"])
        self.assertNotIn("10.1145/12345.67890", refs["dois"])
        self.assertIn("1706.03762", refs["arxiv_ids"])
        self.assertIn("hep-th/9901001", refs["arxiv_ids"])
        self.assertNotIn("2401.12345", refs["arxiv_ids"])

        # Markdown YAML frontmatter extraction
        md_text = "---\ntitle: YAML Research Note\nauthors: Ada Lovelace\ndoi: 10.1000/yaml.1\nyear: 2024\ntags: [ml, notes]\n---\n# Heading\nBody text.\n"
        md_meta = extract_markdown_metadata(md_text)
        self.assertEqual(md_meta["title"], "YAML Research Note")
        self.assertEqual(md_meta["doi"], "10.1000/yaml.1")
        self.assertEqual(md_meta["publication_year"], 2024)
        self.assertIn("ml", md_meta["keywords"])

        # Jupyter .ipynb extraction
        nb_json = json.dumps(
            {
                "metadata": {"title": "Notebook Study", "authors": ["Grace Hopper"]},
                "cells": [
                    {"cell_type": "markdown", "source": ["# Notebook Heading\n", "DOI: 10.1000/nb.2"]},
                    {"cell_type": "code", "source": ["print('hello')"]},
                ],
            }
        )
        nb_meta = extract_ipynb_metadata(nb_json)
        self.assertEqual(nb_meta["title"], "Notebook Study")
        self.assertEqual(nb_meta["doi"], "10.1000/nb.2")

    @override_settings(MEILI_ENABLED=False, CLAMAV_ENABLED=False)
    def test_process_version_md_ipynb_and_donor_skips_enricher(self):
        mat_md = Material.objects.create(title="raw.md", folder=self.folder, uploaded_by=self.user)
        mat_md.groups.add(self.grp)
        ver_md = MaterialVersion.objects.create(
            material=mat_md,
            version_number=1,
            original_file=SimpleUploadedFile("note.md", b"---\ntitle: Frontmatter Note\ndoi: 10.1000/md.9\n---\nBody"),
            original_name="note.md",
            extension=".md",
            file_size=60,
            sha256="1" * 64,
            created_by=self.user,
        )
        mat_md.current_version = ver_md
        mat_md.save(update_fields=["current_version"])
        process_version(ver_md.pk)
        ver_md.refresh_from_db()
        self.assertEqual(ver_md.status, MaterialVersion.Status.READY)
        self.assertEqual(ver_md.suggested_metadata.get("title"), "Frontmatter Note")

        mat_nb = Material.objects.create(title="raw.ipynb", folder=self.folder, uploaded_by=self.user)
        mat_nb.groups.add(self.grp)
        nb_bytes = json.dumps(
            {
                "metadata": {"title": "Notebook Exp"},
                "cells": [{"cell_type": "markdown", "source": ["# Experiment\nSummary"]}],
            }
        ).encode("utf-8")
        ver_nb = MaterialVersion.objects.create(
            material=mat_nb,
            version_number=1,
            original_file=SimpleUploadedFile("exp.ipynb", nb_bytes),
            original_name="exp.ipynb",
            extension=".ipynb",
            file_size=len(nb_bytes),
            sha256="2" * 64,
            created_by=self.user,
        )
        mat_nb.current_version = ver_nb
        mat_nb.save(update_fields=["current_version"])
        process_version(ver_nb.pk)
        ver_nb.refresh_from_db()
        self.assertEqual(ver_nb.status, MaterialVersion.Status.READY)
        self.assertEqual(ver_nb.suggested_metadata.get("title"), "Notebook Exp")

        # Donor reuse (same sha256 READY version) skips external enricher
        pdf_bytes = _make_minimal_pdf_bytes()
        donor_mat = Material.objects.create(title="Donor", folder=self.folder, uploaded_by=self.user)
        donor_mat.groups.add(self.grp)
        donor_ver = MaterialVersion.objects.create(
            material=donor_mat,
            version_number=1,
            original_file=SimpleUploadedFile("donor.pdf", pdf_bytes),
            original_name="donor.pdf",
            extension=".pdf",
            file_size=len(pdf_bytes),
            sha256="d" * 64,
            extracted_text="Donor extracted text arXiv:2401.11111",
            suggested_metadata={"doi": "10.1000/donor"},
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        donor_mat.current_version = donor_ver
        donor_mat.save(update_fields=["current_version"])

        dup_mat = Material.objects.create(title="Clone", folder=self.folder, uploaded_by=self.user)
        dup_mat.groups.add(self.grp)
        dup_ver = MaterialVersion.objects.create(
            material=dup_mat,
            version_number=1,
            original_file=SimpleUploadedFile("clone.pdf", pdf_bytes),
            original_name="clone.pdf",
            extension=".pdf",
            file_size=len(pdf_bytes),
            sha256="d" * 64,
            status=MaterialVersion.Status.PENDING,
            created_by=self.user,
        )
        dup_mat.current_version = dup_ver
        dup_mat.save(update_fields=["current_version"])

        with (
            override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True),
            patch("library.services.tasks.enrich_metadata_from_external") as mock_enrich,
        ):
            process_version(dup_ver.pk)
        mock_enrich.assert_not_called()

    def test_opt_in_external_enricher_ssrf_redirect_and_xxe_guards(self):
        # Default disabled: zero network I/O and detail POST returns 403
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=False):
            with patch("library.services.metadata_extract.requests.get") as mock_get:
                self.assertEqual(enrich_metadata_from_external(doi="10.1000/test"), {})
            mock_get.assert_not_called()

            mat = Material.objects.create(title="Enrich Target", folder=self.folder, uploaded_by=self.user)
            mat.groups.add(self.grp)
            PublicationMetadata.objects.create(material=mat, doi="10.1000/test")
            self.client.force_login(self.user)
            r_403 = self.client.post(reverse("material_detail", args=[mat.pk]), {"action": "enrich_metadata"})
            self.assertEqual(r_403.status_code, 403)

        # Enabled SSRF & XXE checks
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
            # Non-HTTPS & non-allowlisted host blocked
            with self.assertRaises(ExternalEnricherSSRFError):
                _resolve_and_pin_enricher_url("http://api.crossref.org/works/10.1")
            with self.assertRaises(ExternalEnricherSSRFError):
                _resolve_and_pin_enricher_url("https://evil.example.com/works/10.1")

            # DNS resolving to loopback/private IP blocked
            with (
                patch(
                    "library.services.metadata_extract.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("127.0.0.1", 443))],
                ),
                self.assertRaises(ExternalEnricherSSRFError),
            ):
                _resolve_and_pin_enricher_url("https://api.crossref.org/works/10.1")

            # Redirect 302 rejected
            with (
                patch(
                    "library.services.metadata_extract.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
                ),
                patch(
                    "library.services.metadata_extract.requests.get",
                    return_value=MagicMock(status_code=302, close=lambda: None),
                ),
            ):
                self.assertEqual(enrich_metadata_from_external(doi="10.1000/redir"), {})

            # XXE <!DOCTYPE / <!ENTITY rejected in arXiv Atom parser
            xxe_xml = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><feed></feed>'
            with self.assertRaises(ValueError):
                _parse_arxiv_atom_xml(xxe_xml, arxiv_id="2401.00001")


@override_settings(MEILI_ENABLED=False, CLAMAV_ENABLED=False)
class TrackEDedupCitesAndPdfMatchTests(TestCase):
    def setUp(self):
        self.user = _make_user("match_u1")
        self.outsider = _make_user("match_u2")
        self.ops = _make_user("match_ops", security_role=UserAccountState.SecurityRole.OPS_ADMIN, is_staff=True)

        self.grp = ArchiveGroup.objects.create(name="Match Group", is_active=True, is_public=False)
        self.secret_grp = ArchiveGroup.objects.create(
            name="Secret Match", is_active=True, is_public=False, sensitivity=ArchiveGroup.Sensitivity.SECRET
        )
        GroupMembership.objects.create(user=self.user, group=self.grp, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.outsider, group=self.secret_grp, role=GroupMembership.Role.CONTRIBUTOR)
        self.grp.members.add(self.user)
        self.secret_grp.members.add(self.outsider)

        self.folder = Folder.objects.create(group=self.grp, name="Match Dir", created_by=self.user)
        self.locked_folder = Folder.objects.create(
            group=self.grp, name="Locked Match Dir", is_locked=True, created_by=self.user
        )
        self.secret_folder = Folder.objects.create(group=self.secret_grp, name="Sec Dir", created_by=self.outsider)

        # Existing accessible paper for duplicate / cites / match tests
        self.existing_pub = Material.objects.create(
            title="Attention Is All You Need",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        self.existing_pub.groups.add(self.grp)
        PublicationMetadata.objects.create(
            material=self.existing_pub,
            authors="Ashish Vaswani",
            publication_year=2017,
            doi="10.5555/3295222.3295349",
            url="https://arxiv.org/abs/1706.03762",
        )

        # Private/secret paper that MUST NOT leak in duplicate checks or citation suggestions
        self.secret_pub = Material.objects.create(
            title="Classified Quantum Secret",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.secret_folder,
            uploaded_by=self.outsider,
        )
        self.secret_pub.groups.add(self.secret_grp)
        PublicationMetadata.objects.create(
            material=self.secret_pub,
            authors="Hidden Author",
            publication_year=2025,
            doi="10.9999/secret.doi",
            url="https://arxiv.org/abs/hep-th/9901001",
        )

    def test_acl_isolated_duplicates_and_citation_candidates(self):
        # build_publication_duplicate_maps for self.user excludes secret_pub
        doi_map, title_map, arxiv_map = build_publication_duplicate_maps(self.user)
        self.assertIn("10.5555/3295222.3295349", doi_map)
        self.assertIn("1706.03762", arxiv_map)
        self.assertNotIn("10.9999/secret.doi", doi_map)
        self.assertNotIn("hep-th/9901001", arxiv_map)
        self.assertNotIn("classified quantum secret", title_map)

        # Target paper with suggested metadata matching existing_pub & secret_pub references
        new_mat = Material.objects.create(
            title="Draft Paper",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        new_mat.groups.add(self.grp)
        v1 = MaterialVersion.objects.create(
            material=new_mat,
            version_number=1,
            original_file=SimpleUploadedFile("draft.pdf", _make_minimal_pdf_bytes()),
            original_name="draft.pdf",
            extension=".pdf",
            file_size=100,
            sha256="e" * 64,
            status=MaterialVersion.Status.READY,
            suggested_metadata={
                "title": "Attention Is All You Need",
                "doi": "10.5555/3295222.3295349",
            },
            extraction_meta={
                "reference_identifiers": {
                    "dois": ["10.5555/3295222.3295349", "10.9999/secret.doi"],
                    "arxiv_ids": ["1706.03762", "hep-th/9901001"],
                }
            },
            created_by=self.user,
        )
        new_mat.current_version = v1
        new_mat.save(update_fields=["current_version"])

        # find_citation_candidates sees existing_pub, NEVER secret_pub
        cands = find_citation_candidates(new_mat, self.user)
        cand_ids = [c["material_id"] for c in cands]
        self.assertIn(self.existing_pub.pk, cand_ids)
        self.assertNotIn(self.secret_pub.pk, cand_ids)

        # Legacy version missing reference_identifiers must be handled gracefully
        legacy_mat = Material.objects.create(
            title="Legacy Pub",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        legacy_mat.groups.add(self.grp)
        v_leg = MaterialVersion.objects.create(
            material=legacy_mat,
            version_number=1,
            original_file=SimpleUploadedFile("leg.pdf", _make_minimal_pdf_bytes()),
            original_name="leg.pdf",
            extension=".pdf",
            file_size=100,
            sha256="f" * 64,
            status=MaterialVersion.Status.READY,
            extraction_meta={},
            created_by=self.user,
        )
        legacy_mat.current_version = v_leg
        legacy_mat.save(update_fields=["current_version"])
        self.assertEqual(find_citation_candidates(legacy_mat, self.user), [])

        # API adopt_metadata duplicate conflict -> 409, then confirm_duplicate=True -> 200
        _, raw_pat = PersonalAccessToken.create_token(
            user=self.user,
            name="adopt-pat",
            scopes=["read", "write"],
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}
        adopt_url = reverse("agent_api:material_adopt_metadata", args=[new_mat.pk])
        r_conflict = self.client.post(
            adopt_url,
            data=json.dumps({"fields": ["doi"], "expected_updated_at": _version_token(new_mat.updated_at)}),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_conflict.status_code, 409)
        self.assertTrue(r_conflict.json()["error"]["details"].get("duplicate_conflict"))

        r_confirm_ok = self.client.post(
            adopt_url,
            data=json.dumps(
                {
                    "fields": ["doi"],
                    "confirm_duplicate": True,
                    "expected_updated_at": _version_token(new_mat.updated_at),
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_confirm_ok.status_code, 200)

        # Adopting secret_pub's DOI triggers NO duplicate conflict (not leaked!)
        v1.suggested_metadata = {"doi": "10.9999/secret.doi"}
        v1.save(update_fields=["suggested_metadata"])
        new_mat.refresh_from_db()
        r_no_leak = self.client.post(
            adopt_url,
            data=json.dumps(
                {
                    "fields": ["doi"],
                    "overwrite": True,
                    "expected_updated_at": _version_token(new_mat.updated_at),
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_no_leak.status_code, 200)

        # Re-upload duplicate detection on Web /upload/: secret DOI is NOT blocked, accessible DOI prompts & confirm_duplicate=1 succeeds
        self.client.force_login(self.user)
        r_dup_prompt = self.client.post(
            reverse("upload"),
            {
                "record_type": Material.RecordType.PUBLICATION,
                "title": "Attention Is All You Need",
                "doi": "10.5555/3295222.3295349",
                "groups": [self.grp.pk],
                "folder": self.folder.pk,
                "files": SimpleUploadedFile("dup.txt", b"unique payload text 1", content_type="text/plain"),
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_dup_prompt.status_code, 409)
        self.assertTrue(r_dup_prompt.json().get("publication_duplicate_required"))

        r_dup_ok = self.client.post(
            reverse("upload"),
            {
                "record_type": Material.RecordType.PUBLICATION,
                "title": "Attention Is All You Need",
                "doi": "10.5555/3295222.3295349",
                "confirm_duplicate": "1",
                "groups": [self.grp.pk],
                "folder": self.folder.pk,
                "files": SimpleUploadedFile("dup2.txt", b"unique payload text 2", content_type="text/plain"),
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_dup_ok.status_code, 200)
        self.assertTrue(r_dup_ok.json().get("ok"))

    def test_match_pdfs_wizard_api_and_security_error_matrix(self):
        # Candidate has_file=0 publication matching old-style arXiv ID hep-th/9901001
        cand_arxiv = Material.objects.create(
            title="String Dualities Note",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        cand_arxiv.groups.add(self.grp)
        PublicationMetadata.objects.create(
            material=cand_arxiv,
            authors="Ed Witten",
            publication_year=1999,
            url="https://arxiv.org/abs/hep-th/9901001v2",
        )

        # Locked folder candidate
        locked_cand = Material.objects.create(
            title="Locked Dir Paper",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.locked_folder,
            uploaded_by=self.user,
        )
        locked_cand.groups.add(self.grp)
        PublicationMetadata.objects.create(material=locked_cand, publication_year=2023, doi="10.1000/locked")

        # Invalid staging token traversal -> 400
        with self.assertRaises(PdfMatchBatchError) as ctx:
            validate_match_pdf_staging_token("../etc/passwd")
        self.assertEqual(ctx.exception.status, 400)

        pdf_bytes = _make_minimal_pdf_bytes()
        # API dry_run=true -> staging_token -> dry_run=false commit
        _, raw_pat = PersonalAccessToken.create_token(
            user=self.user,
            name="match-pat",
            scopes=["read", "write"],
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}
        api_url = reverse("agent_api:publications_match_pdfs")

        with patch(
            "library.services.bib_import.extract_pdf_metadata",
            return_value={"doi": "", "arxiv_id": "hep-th/9901001", "title": "String Dualities Note"},
        ):
            r_dry = self.client.post(
                api_url,
                {
                    "dry_run": "true",
                    "files": [SimpleUploadedFile("hep-th_9901001v2.pdf", pdf_bytes, content_type="application/pdf")],
                },
                **auth,
            )
        self.assertEqual(r_dry.status_code, 200)
        dry_data = r_dry.json()
        self.assertTrue(dry_data["dry_run"])
        self.assertEqual(dry_data["matches"][0]["material_id"], cand_arxiv.pk)
        staging_token = dry_data["staging_token"]

        # Duplicate material_id in matches override -> 400
        r_dup_mid = self.client.post(
            api_url,
            data=json.dumps(
                {
                    "staging_token": staging_token,
                    "matches": [
                        {"pdf_index": 0, "material_id": cand_arxiv.pk},
                        {"pdf_index": 1, "material_id": cand_arxiv.pk},
                    ],
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_dup_mid.status_code, 400)

        # Commit using staging_token
        r_commit = self.client.post(
            api_url,
            data=json.dumps({"staging_token": staging_token, "dry_run": False}),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_commit.status_code, 200)
        cand_arxiv.refresh_from_db()
        self.assertIsNotNone(cand_arxiv.current_version_id)

        # Re-using consumed/missing staging_token -> 400
        r_expired = self.client.post(
            api_url,
            data=json.dumps({"staging_token": staging_token, "dry_run": False}),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_expired.status_code, 400)

        # Direct attach conflict when current_version already exists -> 409
        res_conflict = attach_matched_pdfs(
            self.user,
            assignments=[{"pdf_index": 0, "material_id": cand_arxiv.pk}],
            uploaded_files_by_idx={0: SimpleUploadedFile("again.pdf", pdf_bytes, content_type="application/pdf")},
        )
        self.assertEqual(len(res_conflict["conflicts"]), 1)

        # Secret/inaccessible material -> 404 concealment; locked folder -> 403
        with self.assertRaises(PdfMatchBatchError) as e_404:
            attach_matched_pdfs(
                self.user,
                assignments=[{"pdf_index": 0, "material_id": self.secret_pub.pk}],
                uploaded_files_by_idx={0: SimpleUploadedFile("s.pdf", pdf_bytes, content_type="application/pdf")},
            )
        self.assertEqual(e_404.exception.status, 404)

        with self.assertRaises(PdfMatchBatchError) as e_403:
            attach_matched_pdfs(
                self.user,
                assignments=[{"pdf_index": 0, "material_id": locked_cand.pk}],
                uploaded_files_by_idx={0: SimpleUploadedFile("l.pdf", pdf_bytes, content_type="application/pdf")},
            )
        self.assertEqual(e_403.exception.status, 403)

        # Restricted role (OPS_ADMIN) -> 403 on Web & API
        self.client.force_login(self.ops)
        r_ops_web = self.client.post(reverse("publications_match_pdfs"), {"step": "preview"})
        self.assertEqual(r_ops_web.status_code, 403)
        self.client.logout()
        _, ops_pat = PersonalAccessToken.create_token(
            user=self.ops,
            name="ops-m",
            scopes=["read", "write"],
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        r_ops_api = self.client.post(
            api_url,
            data=json.dumps({"staging_token": "abcdefghijklmnop"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {ops_pat}",
        )
        self.assertEqual(r_ops_api.status_code, 403)

        # Web 2-step preview -> confirm flow for a second candidate
        cand_title = Material.objects.create(
            title="Web Wizard Match Paper",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        cand_title.groups.add(self.grp)
        PublicationMetadata.objects.create(material=cand_title, publication_year=2024, doi="10.1000/webwizard")

        self.client.force_login(self.user)
        with patch(
            "library.services.bib_import.extract_pdf_metadata",
            return_value={"doi": "10.1000/webwizard", "arxiv_id": "", "title": "Web Wizard Match Paper"},
        ):
            r_prev = self.client.post(
                reverse("publications_match_pdfs"),
                {
                    "step": "preview",
                    "pdf_files": SimpleUploadedFile("webwiz.pdf", pdf_bytes, content_type="application/pdf"),
                },
            )
        self.assertEqual(r_prev.status_code, 200)
        tok = r_prev.context["staging_token"]
        self.assertTrue(tok)
        r_conf = self.client.post(
            reverse("publications_match_pdfs"),
            {
                "step": "confirm",
                "staging_token": tok,
                "match_pdf_0": str(cand_title.pk),
            },
        )
        self.assertEqual(r_conf.status_code, 302)
        self.assertEqual(r_conf.url, reverse("publications"))
        cand_title.refresh_from_db()
        self.assertIsNotNone(cand_title.current_version_id)

        # Web confirm invalid token -> 400, bad match_pdf_0 -> 400, and 1-step direct API attach
        self.assertEqual(
            self.client.post(
                reverse("publications_match_pdfs"), {"step": "confirm", "staging_token": "bad!"}
            ).status_code,
            400,
        )
        cand_direct = Material.objects.create(
            title="Direct API Match Paper",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        cand_direct.groups.add(self.grp)
        PublicationMetadata.objects.create(material=cand_direct, publication_year=2025, doi="10.1000/directapi")

        with patch(
            "library.services.bib_import.extract_pdf_metadata",
            return_value={"doi": "10.1000/directapi", "arxiv_id": "", "title": "Direct API Match Paper"},
        ):
            r_prev2 = self.client.post(
                reverse("publications_match_pdfs"),
                {
                    "step": "preview",
                    "pdf_files": SimpleUploadedFile("direct.pdf", pdf_bytes, content_type="application/pdf"),
                },
            )
            tok2 = r_prev2.context["staging_token"]
            self.assertEqual(
                self.client.post(
                    reverse("publications_match_pdfs"),
                    {"step": "confirm", "staging_token": tok2, "match_pdf_0": "not-an-int"},
                ).status_code,
                400,
            )
            # Conflict when pointing to already-attached cand_title on Web
            self.assertEqual(
                self.client.post(
                    reverse("publications_match_pdfs"),
                    {"step": "confirm", "staging_token": tok2, "match_pdf_0": str(cand_title.pk)},
                ).status_code,
                409,
            )

            # API direct 1-step (dry_run=false) attach + error matrix
            r_direct = self.client.post(
                api_url,
                {
                    "dry_run": "false",
                    "files": [SimpleUploadedFile("direct.pdf", pdf_bytes, content_type="application/pdf")],
                },
                **auth,
            )
            self.assertEqual(r_direct.status_code, 200)
            self.assertEqual(r_direct.json()["attached_count"], 1)

            # Direct 1-step conflict when already attached -> 409
            r_direct_409 = self.client.post(
                api_url,
                {
                    "dry_run": "false",
                    "files": [SimpleUploadedFile("direct.pdf", pdf_bytes, content_type="application/pdf")],
                    "matches": json.dumps([{"pdf_index": 0, "material_id": cand_direct.pk}]),
                },
                **auth,
            )
            self.assertEqual(r_direct_409.status_code, 409)

        # API bad request matrix: empty payload, both files & token, bad matches JSON, unmatched
        self.assertEqual(
            self.client.post(api_url, data=json.dumps({}), content_type="application/json", **auth).status_code, 400
        )
        self.assertEqual(
            self.client.post(
                api_url,
                {
                    "staging_token": "abcdefghijklmnop",
                    "files": [SimpleUploadedFile("x.pdf", pdf_bytes, content_type="application/pdf")],
                },
                **auth,
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                api_url,
                data=json.dumps({"staging_token": "abcdefghijklmnop", "matches": "bad-type"}),
                content_type="application/json",
                **auth,
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                api_url,
                {
                    "dry_run": "false",
                    "files": [SimpleUploadedFile("nomatch.pdf", pdf_bytes, content_type="application/pdf")],
                },
                **auth,
            ).status_code,
            400,
        )

    def test_ooxml_crossref_arxiv_live_parse_merge_and_url_edge_cases(self):
        # _parse_date_string & _extract_first_pages_text
        self.assertEqual(_parse_date_string("D:20240501120000"), ("2024-05-01", 2024))
        self.assertEqual(_parse_date_string("2023-11-09T10:00:00Z"), ("2023-11-09", 2023))
        self.assertEqual(_parse_date_string("2022"), ("", 2022))
        self.assertEqual(_parse_date_string("bad"), ("", None))
        reader = PdfReader(io.BytesIO(_make_minimal_pdf_bytes()))
        self.assertEqual(_extract_first_pages_text(reader), "")

        # Markdown multi-line YAML list + heading fallback; ipynb error & list cells
        md_multi = "---\ntags:\n  - vision\n  - graph\n---\n# Fallback Heading\nBody"
        md_res = extract_markdown_metadata(md_multi)
        self.assertEqual(md_res["title"], "Fallback Heading")
        self.assertIn("vision", md_res["keywords"])
        self.assertEqual(extract_markdown_metadata(""), {})
        self.assertEqual(extract_ipynb_metadata("not json"), {})
        self.assertEqual(extract_ipynb_metadata('{"cells": []}', max_bytes=4), {})
        self.assertEqual(extract_ipynb_metadata("[1, 2, 3]"), {})

        # OOXML docProps/core.xml extraction + malformed/XXE/missing rejection
        with tempfile.TemporaryDirectory() as tmpd:
            ok_docx = f"{tmpd}/ok.docx"
            with zipfile.ZipFile(ok_docx, "w") as zf:
                zf.writestr(
                    "docProps/core.xml",
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                    'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/">'
                    "<dc:title>OOXML Study Title</dc:title><dc:creator>Ada</dc:creator>"
                    "<dc:subject>OOXML abstract</dc:subject><cp:keywords>ooxml, test</cp:keywords>"
                    "<dcterms:created>2024-06-15T00:00:00Z</dcterms:created></cp:coreProperties>",
                )
            ooxml_res = extract_ooxml_metadata(ok_docx)
            self.assertEqual(ooxml_res["title"], "OOXML Study Title")
            self.assertEqual(ooxml_res["publication_year"], 2024)

            xxe_docx = f"{tmpd}/xxe.docx"
            with zipfile.ZipFile(xxe_docx, "w") as zf:
                zf.writestr("docProps/core.xml", "<!DOCTYPE foo><coreProperties/>")
            self.assertEqual(extract_ooxml_metadata(xxe_docx), {})

            empty_docx = f"{tmpd}/empty.docx"
            with zipfile.ZipFile(empty_docx, "w") as zf:
                zf.writestr("word/document.xml", "<w:document/>")
            self.assertEqual(extract_ooxml_metadata(empty_docx), {})
            self.assertEqual(extract_ooxml_metadata(f"{tmpd}/missing.docx"), {})

        # Crossref JSON & arXiv Atom XML valid parsers + merge_suggested_metadata
        cr_bytes = json.dumps(
            {
                "message": {
                    "title": ["Crossref Paper Title"],
                    "author": [{"given": "Alan", "family": "Turing"}, {"name": "Consortium"}],
                    "published-print": {"date-parts": [[2023, 4]]},
                    "abstract": "<jats:p>Structured abstract text.</jats:p>",
                    "container-title": ["Journal of AI"],
                    "DOI": "10.1000/cr.2023",
                }
            }
        ).encode("utf-8")
        cr_meta = _parse_crossref_json(cr_bytes, doi="10.1000/cr.2023")
        self.assertEqual(cr_meta["title"], "Crossref Paper Title")
        self.assertEqual(cr_meta["source"], "crossref")
        self.assertEqual(_parse_crossref_json(b"{}", doi="10.1"), {})

        arxiv_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
            b"<entry><id>http://arxiv.org/abs/2402.00001v1</id><title>arXiv XML Title</title>"
            b"<summary>arXiv XML summary.</summary><author><name>Grace Hopper</name></author>"
            b"<published>2024-02-01T00:00:00Z</published><arxiv:doi>10.1000/arx.1</arxiv:doi></entry></feed>"
        )
        ax_meta = _parse_arxiv_atom_xml(arxiv_xml, arxiv_id="2402.00001")
        self.assertEqual(ax_meta["title"], "arXiv XML Title")
        self.assertEqual(ax_meta["source"], "arxiv")

        merged = merge_suggested_metadata({"title": "Existing Title"}, cr_meta)
        self.assertEqual(merged["title"], "Existing Title")
        self.assertEqual(merged["authors"], "Alan Turing, Consortium")
        self.assertEqual(merged["enriched_source"], "crossref")

        # URL pin edge cases & enabled Crossref/arXiv enrich_metadata_from_external + detail POST
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
            for bad_url in (
                "",
                "https://user:pass@api.crossref.org/works/1",
                "https://api.crossref.org:99999/works/1",
                "https://localhost/works/1",
                "https://127.0.0.1/works/1",
            ):
                with self.assertRaises(ExternalEnricherSSRFError):
                    _resolve_and_pin_enricher_url(bad_url)

            with (
                patch(
                    "library.services.metadata_extract.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
                ),
                patch(
                    "library.services.metadata_extract.requests.get",
                    side_effect=[
                        MagicMock(
                            status_code=200, iter_content=lambda chunk_size=16384: [cr_bytes], close=lambda: None
                        ),
                        MagicMock(
                            status_code=200, iter_content=lambda chunk_size=16384: [arxiv_xml], close=lambda: None
                        ),
                    ],
                ),
            ):
                e_doi = enrich_metadata_from_external(doi="10.1000/cr.2023")
                self.assertEqual(e_doi["title"], "Crossref Paper Title")
                e_ax = enrich_metadata_from_external(arxiv_id="2402.00001")
                self.assertEqual(e_ax["title"], "arXiv XML Title")

            # detail POST action="enrich_metadata" enabled paths (missing DOI 400, empty 200, success w/o & with current_version)
            self.client.force_login(self.user)
            mat_no_ver = Material.objects.create(
                title="Enrich No Ver",
                record_type=Material.RecordType.PUBLICATION,
                folder=self.folder,
                uploaded_by=self.user,
            )
            mat_no_ver.groups.add(self.grp)
            PublicationMetadata.objects.create(material=mat_no_ver, doi="")
            d_url = reverse("material_detail", args=[mat_no_ver.pk])
            self.assertEqual(
                self.client.post(
                    d_url, {"action": "enrich_metadata"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
                ).status_code,
                400,
            )
            with patch("library.views.materials.enrich_metadata_from_external", return_value={}):
                r_empty = self.client.post(
                    d_url,
                    {"action": "enrich_metadata", "doi": "10.1000/cr.2023"},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(r_empty.status_code, 200)
                self.assertFalse(r_empty.json()["ok"])

            with patch("library.views.materials.enrich_metadata_from_external", return_value=cr_meta):
                r_ok_nv = self.client.post(
                    d_url,
                    {"action": "enrich_metadata", "doi": "10.1000/cr.2023"},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(r_ok_nv.status_code, 200)
                self.assertTrue(r_ok_nv.json()["ok"])
            mat_no_ver.refresh_from_db()
            self.assertIn("Structured abstract", mat_no_ver.description)

            # With current_version
            mat_w_ver = Material.objects.create(
                title="Enrich With Ver",
                record_type=Material.RecordType.PUBLICATION,
                folder=self.folder,
                uploaded_by=self.user,
            )
            mat_w_ver.groups.add(self.grp)
            v_enr = MaterialVersion.objects.create(
                material=mat_w_ver,
                version_number=1,
                original_file=SimpleUploadedFile("enr.pdf", _make_minimal_pdf_bytes()),
                original_name="enr.pdf",
                extension=".pdf",
                file_size=100,
                sha256="9" * 64,
                status=MaterialVersion.Status.READY,
                created_by=self.user,
            )
            mat_w_ver.current_version = v_enr
            mat_w_ver.save(update_fields=["current_version"])
            with patch("library.views.materials.enrich_metadata_from_external", return_value=cr_meta):
                r_ok_v = self.client.post(
                    reverse("material_detail", args=[mat_w_ver.pk]),
                    {"action": "enrich_metadata", "doi": "10.1000/cr.2023"},
                )
                self.assertEqual(r_ok_v.status_code, 302)
            v_enr.refresh_from_db()
            self.assertEqual(v_enr.suggested_metadata.get("enriched_source"), "crossref")

        # bib_import validate_pdf_upload_batch & headroom error matrix
        from library.services.bib_import import _check_match_storage_headroom, validate_pdf_upload_batch

        for bad_files, expected_status in (
            ([], 400),
            ([SimpleUploadedFile("empty.pdf", b"")], 400),
            ([SimpleUploadedFile("notpdf.txt", b"hello")], 400),
            ([SimpleUploadedFile("badmagic.pdf", b"NOTAPDF")], 400),
        ):
            with self.assertRaises(PdfMatchBatchError) as ctx_b:
                validate_pdf_upload_batch(bad_files)
            self.assertEqual(ctx_b.exception.status, expected_status)

        with override_settings(MAX_UPLOAD_SIZE=5), self.assertRaises(PdfMatchBatchError) as ctx_big:
            validate_pdf_upload_batch([SimpleUploadedFile("big.pdf", b"%PDF-1.4 payload")])
        self.assertEqual(ctx_big.exception.status, 413)

        with override_settings(MAX_BATCH_UPLOAD_SIZE=10), self.assertRaises(PdfMatchBatchError) as ctx_batch:
            _check_match_storage_headroom(100)
        self.assertEqual(ctx_batch.exception.status, 413)

        with (
            override_settings(MEDIA_MIN_FREE_BYTES=10**15),
            self.assertRaises(PdfMatchBatchError) as ctx_disk,
        ):
            _check_match_storage_headroom(100)
        self.assertEqual(ctx_disk.exception.status, 507)

    def test_bib_import_overrides_staged_manifest_edges_and_web_adopt_confirm(self):
        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage

        from library.services.bib_import import (
            _match_pdf_staging_dir,
            cleanup_staged_match_pdfs,
            extract_extra_bib_tags,
            load_staged_match_pdfs,
            stage_match_pdfs_and_preview,
            validate_bib_entry_overrides,
        )

        tags = extract_extra_bib_tags("@article{k, author_role={first}, corresponding={Ada}, shortjournal={TPAMI}}")
        self.assertEqual(tags["author_role"], "first")
        self.assertEqual(tags["corresponding_authors"], "Ada")
        self.assertEqual(tags["journal_abbreviation"], "TPAMI")
        self.assertEqual(extract_extra_bib_tags("")["author_role"], "")

        ok_ov, err_ov = validate_bib_entry_overrides(
            {"0": {"author_role": "first", "journal_abbreviation": "JMLR"}}, entry_count=1
        )
        self.assertIsNone(err_ov)
        self.assertEqual(ok_ov[0]["author_role"], "first")
        for bad_ov in (
            "bad-type",
            {"-1": {}},
            {"5": {}},
            {True: {}},
            {"0": ["not-dict"]},
            {"0": {"unknown_key": "x"}},
            {"0": {"author_role": "bad_role"}},
        ):
            _, err = validate_bib_entry_overrides(bad_ov, entry_count=1)
            self.assertIsNotNone(err, f"bad_ov={bad_ov}")

        # Staged manifest edges: wrong user / expired / corrupt / deleted staged PDF
        pdf_bytes = _make_minimal_pdf_bytes()
        with patch("library.services.bib_import.extract_pdf_metadata", return_value={}):
            prev = stage_match_pdfs_and_preview(
                self.user, [SimpleUploadedFile("edge.pdf", pdf_bytes, content_type="application/pdf")]
            )
        tok = prev["staging_token"]
        with self.assertRaises(PdfMatchBatchError):
            load_staged_match_pdfs(self.outsider, tok)

        sdir = _match_pdf_staging_dir(self.user.pk, tok)
        # Missing staged PDF
        default_storage.delete(prev["staged_items"][0]["staged_path"])
        with self.assertRaises(PdfMatchBatchError):
            load_staged_match_pdfs(self.user, tok)
        # Expired manifest
        default_storage.delete(f"{sdir}/manifest.json")
        default_storage.save(
            f"{sdir}/manifest.json",
            ContentFile(
                json.dumps({"user_id": self.user.pk, "created_at": 1.0, "items": prev["staged_items"]}).encode()
            ),
        )
        with self.assertRaises(PdfMatchBatchError):
            load_staged_match_pdfs(self.user, tok)
        # Corrupt manifest JSON
        default_storage.delete(f"{sdir}/manifest.json")
        default_storage.save(f"{sdir}/manifest.json", ContentFile(b"{corrupt"))
        with self.assertRaises(PdfMatchBatchError):
            load_staged_match_pdfs(self.user, tok)
        cleanup_staged_match_pdfs(self.user.pk, tok)

        # Web adopt_metadata 409 duplicate prompt -> confirm_duplicate=1 302
        mat_dup_target = Material.objects.create(
            title="Web Adopt Target",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        mat_dup_target.groups.add(self.grp)
        ver_dup = MaterialVersion.objects.create(
            material=mat_dup_target,
            version_number=1,
            original_file=SimpleUploadedFile("wa.pdf", pdf_bytes),
            original_name="wa.pdf",
            extension=".pdf",
            file_size=len(pdf_bytes),
            sha256="8" * 64,
            suggested_metadata={"doi": "10.5555/3295222.3295349"},
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        mat_dup_target.current_version = ver_dup
        mat_dup_target.save(update_fields=["current_version"])
        self.client.force_login(self.user)
        r_web_409 = self.client.post(
            reverse("material_adopt_metadata", args=[mat_dup_target.pk]),
            {"fields": ["doi"]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_web_409.status_code, 409)
        self.assertTrue(r_web_409.json().get("duplicate_conflict"))
        r_web_ok = self.client.post(
            reverse("material_adopt_metadata", args=[mat_dup_target.pk]),
            {"fields": ["doi"], "confirm_duplicate": "1"},
        )
        self.assertEqual(r_web_ok.status_code, 302)

    def test_pdf_docinfo_ooxml_session_and_bib_preview_helpers(self):
        from library.services.metadata_extract import _fetch_external_bytes

        # Real PyPDF metadata docinfo extraction
        buf = io.BytesIO()
        w = PdfWriter()
        w.add_blank_page(width=200, height=200)
        w.add_metadata(
            {
                "/Title": "DocInfo Paper Title",
                "/Author": "DocInfo Author",
                "/Subject": "DocInfo Abstract Subject",
                "/Keywords": "docinfo, pdf",
                "/CreationDate": "D:20240710093000Z",
            }
        )
        w.write(buf)
        reader = PdfReader(io.BytesIO(buf.getvalue()))
        pdf_res = extract_pdf_metadata(reader)
        self.assertEqual(pdf_res["title"], "DocInfo Paper Title")
        self.assertEqual(pdf_res["authors"], "DocInfo Author")
        self.assertEqual(pdf_res["description"], "DocInfo Abstract Subject")
        self.assertEqual(pdf_res["keywords"], "docinfo, pdf")
        self.assertEqual(pdf_res["publication_year"], 2024)

        # Multiline title + running arXiv header + multi-paragraph abstract
        lead_text = (
            "arXiv:2401.99999v1 [cs.CV] 12 Jan 2024\n"
            "\n"
            "Hierarchical Graph Attention\n"
            "for Scientific Knowledge Bases\n"
            "Alice Smith, Bob Brown, Carol White\n"
            "Abstract\n"
            "First sentence of abstract.\n"
            "Second sentence of abstract.\n"
            "\n"
            "1. Introduction\n"
            "Intro paragraph.\n"
        )
        ml_meta = extract_pdf_metadata(text=lead_text)
        self.assertIn("Hierarchical Graph Attention for Scientific Knowledge Bases", ml_meta.get("title", ""))
        self.assertIn("First sentence of abstract.", ml_meta.get("description", ""))

        # _fetch_external_bytes Session path & redirect rejection
        with (
            patch(
                "library.services.metadata_extract.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
            ),
            patch("library.services.metadata_extract.requests.Session.get") as mock_sget,
        ):
            mock_resp = MagicMock(
                status_code=200,
                iter_content=lambda chunk_size=16384: [b'{"message":{}}'],
                raise_for_status=lambda: None,
            )
            mock_sget.return_value.__enter__.return_value = mock_resp
            raw = _fetch_external_bytes("https://api.crossref.org/works/10.1000/test")
            self.assertEqual(raw, b'{"message":{}}')

            mock_redir = MagicMock(status_code=301)
            mock_sget.return_value.__enter__.return_value = mock_redir
            with self.assertRaises(ExternalEnricherSSRFError):
                _fetch_external_bytes("https://api.crossref.org/works/10.1000/redir")

        # prepare_bibtex_preview_entries & format_bib_preview_entries with overrides
        bib = "@article{k1, title={Sample Bib Study}, author={Ada}, year={2024}, doi={10.1000/bib.1}}"
        batch = prepare_bibtex_preview_entries(
            bib,
            user=self.user,
            entry_overrides={0: {"author_role": "first", "corresponding_authors": "Ada"}},
        )
        formatted = format_bib_preview_entries(batch["entries"])
        self.assertEqual(formatted[0]["author_role"], "first")
        self.assertEqual(formatted[0]["corresponding_authors"], "Ada")

    def test_bib_import_row_validation_pdf_matching_and_creation_flow(self):
        # 1. validate_bib_import_rows: skips duplicate, handles invalid index & validation errors
        entries = [
            {
                "index": 0,
                "title": "Paper Zero",
                "doi": "10.1000/z0",
                "arxiv_id": "2401.00010",
                "has_duplicate": True,
                "duplicate_matches": [{"id": 99}],
            },
            {
                "index": 1,
                "title": "Transformer Graph Learning",
                "authors": "Alice, Bob",
                "publication_year": 2024,
                "doi": "10.1000/tgl.2024",
                "arxiv_id": "2402.00020",
                "keywords": "graph, ml",
                "has_duplicate": False,
                "duplicate_matches": [],
            },
            {
                "index": 2,
                "title": "Quantum Lattice Routing",
                "authors": "Carol",
                "publication_year": 2023,
                "doi": "",
                "arxiv_id": "2403.00030",
                "has_duplicate": False,
                "duplicate_matches": [],
            },
            {
                "index": 3,
                "title": "Adaptive Sparse Solvers for PDE Systems",
                "authors": "Dave",
                "publication_year": 2022,
                "doi": "",
                "arxiv_id": "",
                "has_duplicate": False,
                "duplicate_matches": [],
            },
        ]
        rows, skipped, err = validate_bib_import_rows(entries, selected_indices={0, 1}, skip_duplicates=True)
        self.assertIsNone(err)
        self.assertEqual(len(skipped), 3)
        self.assertEqual([r["index"] for r in rows], [1])

        rows_all, skipped_none, err_none = validate_bib_import_rows(
            entries, selected_indices=None, skip_duplicates=False
        )
        self.assertIsNone(err_none)
        self.assertEqual(skipped_none, [])
        self.assertEqual(len(rows_all), 4)

        _, _, err_bad_title = validate_bib_import_rows(
            [{"index": 0, "title": "", "has_duplicate": False}], selected_indices=None, skip_duplicates=True
        )
        self.assertIsNotNone(err_bad_title)
        _, _, err_bad_yr = validate_bib_import_rows(
            [{"index": 0, "title": "Valid", "publication_year": 999, "has_duplicate": False}],
            selected_indices=None,
            skip_duplicates=True,
        )
        self.assertIsNotNone(err_bad_yr)
        _, _, err_bad_url = validate_bib_import_rows(
            [{"index": 0, "title": "Valid", "url": "http://exa mple.com", "has_duplicate": False}],
            selected_indices=None,
            skip_duplicates=True,
        )
        self.assertIsNotNone(err_bad_url)

        # 2. match_pdfs_to_bib_entries across Pass 1 (DOI), Pass 1.5 (arXiv), Pass 2 (Title), unmatched
        pdf_signals = [
            {
                "original_name": "p1.pdf",
                "doi": "10.1000/tgl.2024",
                "arxiv_id": "",
                "norm_title": "",
                "filename_title": "",
            },
            {"original_name": "p2.pdf", "doi": "", "arxiv_id": "2403.00030v2", "norm_title": "", "filename_title": ""},
            {
                "original_name": "p3.pdf",
                "doi": "",
                "arxiv_id": "",
                "norm_title": "adaptive sparse solvers for pde systems",
                "filename_title": "",
            },
            {
                "original_name": "extra.pdf",
                "doi": "",
                "arxiv_id": "",
                "norm_title": "completely unrelated document",
                "filename_title": "",
            },
        ]
        matched = match_pdfs_to_bib_entries(entries, pdf_signals, title_threshold=0.8)
        self.assertEqual(matched["matched_count"], 3)
        self.assertEqual(matched["entry_matches"][1]["method"], "doi")
        self.assertEqual(matched["entry_matches"][2]["method"], "arxiv_id")
        self.assertEqual(matched["entry_matches"][3]["method"], "title")
        self.assertEqual(len(matched["unmatched_pdfs"]), 1)
        self.assertEqual(matched["unmatched_pdfs"][0]["original_name"], "extra.pdf")

        # 3. create_imported_publications with matched PDF + callbacks
        created_calls = []
        ver_calls = []
        pdf_upload = SimpleUploadedFile("p1.pdf", b"%PDF-1.4\n%%EOF\n", content_type="application/pdf")
        created = create_imported_publications(
            [entries[1], entries[2]],
            user=self.user,
            locked_groups=[self.grp],
            matched_pdf_files={1: pdf_upload},
            save_publication_fn=save_publication,
            orig_save_publication_fn=save_publication,
            on_created=lambda row, mat: created_calls.append(mat.pk),
            on_version_created=lambda ver, row, mat: ver_calls.append((ver.pk, mat.pk)),
        )
        self.assertEqual(len(created), 2)
        self.assertEqual(len(created_calls), 2)
        self.assertEqual(len(ver_calls), 1)
        self.assertIsNotNone(created[0].current_version)
        self.assertIsNone(created[1].current_version)

        # 4. check_bib_public_confirmation for non-public vs public group
        self.assertFalse(check_bib_public_confirmation(self.user, [self.grp]))
        pub_grp = ArchiveGroup.objects.create(name="PublicBibGrp", is_public=True)
        self.assertTrue(check_bib_public_confirmation(self.user, [pub_grp]))

    def test_metadata_extract_ipynb_ooxml_multiline_and_web_match_error_paths(self):
        # _strip_running_header_noise & _extract_multiline_title
        cleaned_hdr = _strip_running_header_noise(
            [
                "arXiv:2401.12345v1 [cs.LG] 10 Jan 2024",
                "Graph Neural Networks for Scientific Discovery",
            ]
        )
        self.assertEqual(cleaned_hdr, ["Graph Neural Networks for Scientific Discovery"])
        title = _extract_multiline_title(
            [
                "arXiv:2401.12345v1 [cs.LG] 10 Jan 2024",
                "Deep Equivariant Architectures for",
                "Multi-Scale Molecular Simulation",
                "Alice Smith, Bob Jones",
                "Department of Computer Science",
            ]
        )
        self.assertIn("Deep Equivariant Architectures for", title)
        self.assertIn("Multi-Scale Molecular Simulation", title)

        # extract_ipynb_metadata dict, list-of-dicts authors, list source, oversize bytes
        nb_dict = {
            "metadata": {
                "title": "Notebook Title",
                "authors": [{"name": "Ada Lovelace"}, {"name": "Alan Turing"}],
                "tags": ["ml", "notebook"],
            },
            "cells": [
                {"cell_type": "markdown", "source": ["# Heading\n", "Line two."]},
                {"cell_type": "code", "source": ["x = 1\n", "print(x)"]},
            ],
        }
        nb_meta = extract_ipynb_metadata(nb_dict)
        self.assertEqual(nb_meta["title"], "Notebook Title")
        self.assertIn("Ada Lovelace", nb_meta["authors"])
        self.assertEqual(extract_ipynb_metadata(b"{}" * 50, max_bytes=10), {})

        # extract_ooxml_metadata encrypted / invalid XML / missing core.xml
        with tempfile.NamedTemporaryFile(suffix=".docx") as tmp_enc:
            with zipfile.ZipFile(tmp_enc.name, "w") as zf:
                zi = zipfile.ZipInfo("docProps/core.xml")
                zi.flag_bits |= 0x1
                zf.writestr(zi, b"encrypted")
            self.assertEqual(extract_ooxml_metadata(tmp_enc.name), {})

        with tempfile.NamedTemporaryFile(suffix=".docx") as tmp_bad:
            with zipfile.ZipFile(tmp_bad.name, "w") as zf:
                zf.writestr("docProps/core.xml", b"<broken")
            self.assertEqual(extract_ooxml_metadata(tmp_bad.name), {})

        # enrich_metadata_from_external arXiv Atom + XXE blocked + invalid DOI/network error
        atom_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<feed xmlns="http://www.w3.org/2005/Atom">'
            b"<entry><title>Atom Title\nLine</title>"
            b"<summary>Atom Summary</summary>"
            b"<published>2024-03-15T00:00:00Z</published>"
            b"<author><name>Jane Doe</name></author></entry></feed>"
        )
        with (
            override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True),
            patch("library.services.metadata_extract._fetch_external_bytes", return_value=atom_xml),
        ):
            res_arxiv = enrich_metadata_from_external(arxiv_id="2403.00001")
            self.assertEqual(res_arxiv["source"], "arxiv")
            self.assertEqual(res_arxiv["title"], "Atom Title Line")

        with (
            override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True),
            patch(
                "library.services.metadata_extract._fetch_external_bytes", side_effect=ExternalEnricherSSRFError("ssrf")
            ),
        ):
            res_err = enrich_metadata_from_external(doi="10.1000/bad")
            self.assertEqual(res_err, {})

        # Web publications_match preview PdfMatchBatchError + partial confirm + conflict/error/parse paths
        self.client.force_login(self.user)
        with patch(
            "library.views.publications_match.stage_match_pdfs_and_preview",
            side_effect=PdfMatchBatchError("Too many files", code="TOO_MANY", status=400),
        ):
            r_prev_err = self.client.post(
                reverse("publications_match_pdfs"),
                {"step": "preview"},
            )
            self.assertEqual(r_prev_err.status_code, 400)

        staged_stub = {
            "token": "tok_1234567890abcdef",
            "items": [{"pdf_index": 0, "original_name": "a.pdf", "file_size": 10}],
        }
        with patch("library.views.publications_match.load_staged_match_pdfs", return_value=staged_stub):
            r_bad_mid = self.client.post(
                reverse("publications_match_pdfs"),
                {"step": "confirm", "staging_token": "tok_1234567890abcdef", "match_pdf_0": "not-an-int"},
            )
            self.assertEqual(r_bad_mid.status_code, 400)

        target_pub = Material.objects.create(
            title="Match Stub Target",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        target_pub.groups.add(self.grp)
        with (
            patch("library.views.publications_match.load_staged_match_pdfs", return_value=staged_stub),
            patch(
                "library.views.publications_match.attach_matched_pdfs",
                return_value={
                    "attached_count": 1,
                    "conflict_count": 1,
                    "error_count": 0,
                    "attached": [{"material_id": target_pub.pk, "title": target_pub.title}],
                    "conflicts": [{"material_id": 999, "title": "Other", "error": "conflict"}],
                    "errors": [],
                },
            ),
            patch("library.views.publications_match.cleanup_staged_match_pdfs"),
        ):
            r_partial = self.client.post(
                reverse("publications_match_pdfs"),
                {
                    "step": "confirm",
                    "staging_token": "tok_1234567890abcdef",
                    "match_pdf_0": str(target_pub.pk),
                },
            )
            self.assertEqual(r_partial.status_code, 200)

        with (
            patch("library.views.publications_match.load_staged_match_pdfs", return_value=staged_stub),
            patch(
                "library.views.publications_match.attach_matched_pdfs",
                return_value={
                    "attached_count": 0,
                    "conflict_count": 1,
                    "error_count": 0,
                    "attached": [],
                    "conflicts": [{"material_id": target_pub.pk, "title": "Conf", "error": "already has file"}],
                    "errors": [],
                },
            ),
        ):
            r_conf = self.client.post(
                reverse("publications_match_pdfs"),
                {
                    "step": "confirm",
                    "staging_token": "tok_1234567890abcdef",
                    "match_pdf_0": str(target_pub.pk),
                },
            )
            self.assertEqual(r_conf.status_code, 409)

        with (
            patch("library.views.publications_match.load_staged_match_pdfs", return_value=staged_stub),
            patch(
                "library.views.publications_match.attach_matched_pdfs",
                return_value={
                    "attached_count": 0,
                    "conflict_count": 0,
                    "error_count": 1,
                    "attached": [],
                    "conflicts": [],
                    "errors": [{"material_id": 999, "status": 404, "error": "not found"}],
                },
            ),
        ):
            r_fail = self.client.post(
                reverse("publications_match_pdfs"),
                {
                    "step": "confirm",
                    "staging_token": "tok_1234567890abcdef",
                    "match_pdf_0": "999",
                },
            )
            self.assertEqual(r_fail.status_code, 404)

    def test_pdf_batch_validation_match_signals_crossref_markdown_and_merge(self):
        # validate_pdf_upload_batch edge matrix
        with self.assertRaises(PdfMatchBatchError):
            validate_pdf_upload_batch([])
        with self.assertRaises(PdfMatchBatchError):
            validate_pdf_upload_batch([SimpleUploadedFile("empty.pdf", b"")])
        with override_settings(MAX_UPLOAD_SIZE=10):
            with self.assertRaises(PdfMatchBatchError) as ctx_big:
                validate_pdf_upload_batch([SimpleUploadedFile("big.pdf", b"%PDF-1.4\n" + b"x" * 20)])
            self.assertEqual(ctx_big.exception.status, 413)
        with self.assertRaises(PdfMatchBatchError):
            validate_pdf_upload_batch([SimpleUploadedFile("not_pdf.txt", b"hello")])
        with self.assertRaises(PdfMatchBatchError):
            validate_pdf_upload_batch([SimpleUploadedFile("badmagic.pdf", b"NOTPDF")])

        # extract_pdf_match_signals on minimal valid PDF + invalid bytes fallback
        buf = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.add_metadata({"/Title": "Neural Scaling Laws Study", "/Author": "Jane Researcher"})
        writer.write(buf)
        buf.seek(0)
        sig = extract_pdf_match_signals(buf, filename="2401.12345.pdf")
        self.assertEqual(sig["arxiv_id"], "2401.12345")
        self.assertEqual(sig["norm_title"], "neural scaling laws study")
        fallback_sig = extract_pdf_match_signals(SimpleUploadedFile("my-fallback-name.pdf", b"corrupt"))
        self.assertEqual(fallback_sig["filename_title"], "my fallback name")

        # stage_match_pdfs_and_preview ContentSecurityBlockedError path
        from library.services import uploads as uploads_svc

        with patch(
            "library.services.uploads.scan_upload_content_security",
            side_effect=uploads_svc.ContentSecurityBlockedError(
                flags={"js_action": True},
                message="Blocked PDF script",
            ),
        ):
            with self.assertRaises(PdfMatchBatchError) as ctx_sec:
                stage_match_pdfs_and_preview(
                    self.user,
                    [SimpleUploadedFile("sec.pdf", b"%PDF-1.4\n%%EOF\n", content_type="application/pdf")],
                )
            self.assertEqual(ctx_sec.exception.code, "CONTENT_SECURITY_BLOCKED")

        # _parse_crossref_json + extract_markdown_metadata (fenced code block skipped) + merge_suggested_metadata
        cr_raw = json.dumps(
            {
                "message": {
                    "title": ["Equivariant Graph Transformers"],
                    "author": [{"given": "Ada", "family": "Lovelace"}, {"name": "Grace Hopper"}],
                    "published-print": {"date-parts": [[2024, 5, 1]]},
                    "abstract": "<jats:p>Unified graph learning benchmark.</jats:p>",
                    "container-title": ["Journal of ML"],
                    "DOI": "https://doi.org/10.1000/eq.2024",
                }
            }
        ).encode("utf-8")
        parsed_cr = _parse_crossref_json(cr_raw, doi="10.1000/eq.2024")
        self.assertEqual(parsed_cr["source"], "crossref")
        self.assertEqual(parsed_cr["publication_year"], 2024)
        self.assertEqual(parsed_cr["description"], "Unified graph learning benchmark.")

        md_text = (
            "```python\n# Not Title Inside Fence\n```\n"
            "# Actual Markdown Heading Title\n\n"
            "DOI: 10.1000/md.99 arXiv:2405.00011 (2024)\n"
        )
        md_meta = extract_markdown_metadata(md_text)
        self.assertEqual(md_meta["title"], "Actual Markdown Heading Title")
        self.assertEqual(md_meta["doi"], "10.1000/md.99")

        merged = merge_suggested_metadata({"title": "Keep Existing", "source": "pdf"}, parsed_cr)
        self.assertEqual(merged["title"], "Keep Existing")
        self.assertEqual(merged["journal_name"], "Journal of ML")
        self.assertEqual(merged["enriched_source"], "crossref")
