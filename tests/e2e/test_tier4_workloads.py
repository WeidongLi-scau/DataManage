"""Opaque-box E2E tests for Tier 4: Real-World Multi-Step Application Scenarios (6 scenarios)."""

from __future__ import annotations

import base64
import csv
import hashlib
import html
import io
from pathlib import Path
import re
import unittest
import xml.etree.ElementTree as ET
import zipfile

import bibtexparser

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_bibtex_str,
    make_docx_bytes,
    make_pdf_bytes,
    make_png_bytes,
    make_text_bytes,
)
from tests.e2e.test_f8_ui_playwright import _run_chromium_scenario

ensure_e2e_django()


def _extract_home_titles(html_text: str) -> list[str]:
    return [
        html.unescape(re.sub(r"</?mark[^>]*>", "", t))
        for t in re.findall(
            r'<a class="material-title" href="/materials/\d+/">(.*?)</a>',
            html_text,
            flags=re.DOTALL,
        )
    ]


def _extract_pub_titles(html_text: str) -> list[str]:
    return [html.unescape(t) for t in re.findall(r'<li><div><a href="/materials/\d+/">([^<]+)</a>', html_text)]


class Tier4WorkloadsTests(unittest.TestCase):
    """Tier 4 full end-to-end real-world user journeys across F1–F8."""

    def _make_client(self, server: LiveE2EServer):
        client = server.make_client()
        self.addCleanup(client.close)
        return client

    def test_t4_s1_new_researcher_onboarding_to_first_publication_archive(self) -> None:
        from django.contrib.auth import get_user_model

        from library.models import ArchiveGroup, AuditLog, Journal, MaterialCategory, UserAccountState

        user_model = get_user_model()
        with LiveE2EServer(isolated=True) as srv:
            admin = SeedFactory.create_user("t4_s1_admin", is_staff=True, must_change_password=False)
            admin_client = self._make_client(srv)
            researcher_client = self._make_client(srv)

            admin_client.login(admin.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # 1) Admin provisions group, category, journal, and new researcher account
            self.assertEqual(
                admin_client.post(
                    "/manage/groups/",
                    data={"name": "T4_S1 智能系统组", "description": "Lab A", "is_active": "on"},
                    allow_redirects=False,
                    csrf_from="/manage/groups/",
                ).status_code,
                302,
            )
            group = ArchiveGroup.objects.get(name="T4_S1 智能系统组")

            self.assertEqual(
                admin_client.post(
                    "/manage/categories/",
                    data={"name": "T4_S1 论文归档", "is_active": "on"},
                    allow_redirects=False,
                    csrf_from="/manage/categories/",
                ).status_code,
                302,
            )
            category = MaterialCategory.objects.get(name="T4_S1 论文归档")

            self.assertEqual(
                admin_client.post(
                    "/manage/journals/",
                    data={
                        "name": "IEEE Internet of Things Journal",
                        "abbreviation": "IEEE IoT J",
                        "is_active": "on",
                    },
                    allow_redirects=False,
                    csrf_from="/manage/journals/",
                ).status_code,
                302,
            )
            journal = Journal.objects.get(name="IEEE Internet of Things Journal")

            user_create = admin_client.post(
                "/manage/users/",
                data={"username": "t4_s1_zhang", "archive_groups": [str(group.pk)]},
                allow_redirects=False,
                csrf_from="/manage/users/",
            )
            self.assertEqual(user_create.status_code, 200)
            self.assertIn("no-store", user_create.headers.get("Cache-Control", "").lower())
            pw_match = re.search(
                r'<textarea id="initial-credentials"[^>]*>.*?初始密码：([^\r\n<]+)',
                user_create.text,
                re.DOTALL,
            )
            self.assertIsNotNone(pw_match)
            initial_pw = html.unescape(pw_match.group(1).strip())
            self.assertGreaterEqual(len(initial_pw), 24)

            researcher = user_model.objects.get(username="t4_s1_zhang")
            audit = AuditLog.objects.get(action="account.create", object_id=str(researcher.pk))
            self.assertNotIn(initial_pw, repr(audit.details))
            self.assertNotIn(initial_pw, admin_client.get("/manage/users/").text)

            # 2) Researcher first login -> forced password change -> CJK profile update
            login_resp = researcher_client.login("t4_s1_zhang", initial_pw, allow_redirects=False)
            self.assertEqual(login_resp.status_code, 302)
            self.assertEqual(login_resp.headers.get("Location"), "/password/change/")
            self.assertEqual(
                researcher_client.get("/", allow_redirects=False).headers.get("Location"),
                "/password/change/",
            )
            pw_page = researcher_client.get("/password/change/", allow_redirects=False)
            self.assertEqual(pw_page.status_code, 200)
            self.assertNotIn('class="main-nav"', pw_page.text)

            new_pw = "T4-S1-Researcher!2026"
            self.assertEqual(
                researcher_client.change_initial_password(initial_pw, new_pw, allow_redirects=False).status_code,
                302,
            )
            self.assertFalse(UserAccountState.objects.get(user=researcher).must_change_password)

            prof = researcher_client.post(
                "/account/",
                data={
                    "section": "profile",
                    "last_name": "张",
                    "first_name": "研究员",
                    "email": "zhang.y@example.org",
                },
                allow_redirects=False,
                csrf_from="/account/",
            )
            self.assertEqual(prof.status_code, 302)
            home_profile = researcher_client.get("/", allow_redirects=False)
            self.assertEqual(home_profile.status_code, 200)
            self.assertIn("张研究员", home_profile.text)
            self.assertNotIn("研究员 张", home_profile.text)

            # 3) Parse BibTeX + upload first publication PDF
            bibtex = make_bibtex_str(
                key="zhang2025iot",
                title="Edge Intelligence for Scientific Archives",
                author="Zhang, Yanjiuyuan and Li, Hua",
                year="2025",
                month="oct",
                journal="IEEE IoT J",
                volume="12",
                number="3",
                pages="401--415",
                doi="10.1109/t4s1.iot.2025",
                url="https://example.org/t4s1",
            )
            parsed = researcher_client.post(
                "/bibliography/parse/",
                data={"bibtex": bibtex},
                ajax=True,
                csrf_from="/upload/",
                allow_redirects=False,
            )
            self.assertEqual(parsed.status_code, 200)
            p_json = parsed.json()
            self.assertEqual(p_json["journal_id"], journal.pk)
            self.assertEqual(p_json["journal_name"], "IEEE Internet of Things Journal")

            pdf_bytes = make_pdf_bytes("T4_S1_EdgeArchiveToken")
            up = researcher_client.upload_files(
                files=[("files", ("edge_archive.pdf", pdf_bytes, "application/pdf"))],
                data={
                    "record_type": "publication",
                    "groups": [str(group.pk)],
                    "category": str(category.pk),
                    "title": p_json["title"],
                    "bibtex_raw": bibtex,
                    "authors": p_json["authors"],
                    "publication_year": "2025",
                    "publication_month": "10",
                    "journal_name": p_json["journal_name"],
                    "volume": "12",
                    "issue": "3",
                    "pages": "401--415",
                    "doi": "10.1109/t4s1.iot.2025",
                    "url": "https://example.org/t4s1",
                },
                allow_redirects=False,
            )
            self.assertEqual(up.status_code, 302)
            batch_page = researcher_client.get(up.headers["Location"], allow_redirects=False)
            self.assertEqual(batch_page.status_code, 200)
            self.assertIn("已完成", batch_page.text)

            # 4) Verify detail page, search, /publications/, and exports (CSV/XLSX/BibTeX)
            home_found = researcher_client.get("/", params={"q": "T4_S1_EdgeArchiveToken"})
            self.assertEqual(
                _extract_home_titles(home_found.text),
                ["Edge Intelligence for Scientific Archives"],
            )
            self.assertIn("张研究员", home_found.text)

            pubs_html = researcher_client.get(
                "/publications/",
                params={"journal": "IEEE Internet of Things Journal", "year": "2025"},
            ).text
            self.assertEqual(_extract_pub_titles(pubs_html), ["Edge Intelligence for Scientific Archives"])
            self.assertIn("张研究员", pubs_html)

            csv_resp = researcher_client.get("/publications/", params={"format": "csv"}, allow_redirects=False)
            self.assertEqual(csv_resp.status_code, 200)
            rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
            self.assertEqual(len(rows), 2)
            self.assertIn("10.1109/t4s1.iot.2025", rows[1])

            xlsx_resp = researcher_client.get("/publications/", params={"format": "xlsx"}, allow_redirects=False)
            self.assertEqual(xlsx_resp.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(xlsx_resp.content)) as zf:
                xml_root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml").decode("utf-8"))
            self.assertIn(
                "Edge Intelligence for Scientific Archives",
                [el.text for el in xml_root.iter() if el.text],
            )

            bib_resp = researcher_client.get("/publications/", params={"format": "bib"}, allow_redirects=False)
            self.assertEqual(bib_resp.status_code, 200)
            parsed_bib = bibtexparser.parse_string(bib_resp.text)
            self.assertEqual(len(parsed_bib.entries), 1)
            self.assertEqual(parsed_bib.entries[0]["doi"], "10.1109/t4s1.iot.2025")

    def test_t4_s2_project_folder_lifecycle_dedup_and_zip_collaboration(self) -> None:
        from library.models import Folder, Material, StoredFile

        with LiveE2EServer(isolated=True) as srv:
            manager = SeedFactory.create_user("t4_s2_mgr", must_change_password=False)
            collaborator = SeedFactory.create_user("t4_s2_collab", must_change_password=False)
            staff = SeedFactory.create_user("t4_s2_staff", is_staff=True, must_change_password=False)
            group = SeedFactory.create_group(
                "T4_S2 Collab Group",
                members=[manager, collaborator, staff],
                managers=[manager],
            )

            mgr_client = self._make_client(srv)
            collab_client = self._make_client(srv)
            staff_client = self._make_client(srv)

            mgr_client.login(manager.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            collab_client.login(collaborator.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            staff_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # 1) Manager creates Workspace -> RawData hierarchy
            self.assertEqual(
                mgr_client.post(
                    f"/projects/{group.pk}/folders/new/",
                    data={"name": "T4_S2_Workspace", "description": "Root"},
                    allow_redirects=False,
                    csrf_from=f"/projects/{group.pk}/files/",
                ).status_code,
                302,
            )
            root = Folder.objects.get(group=group, name="T4_S2_Workspace", parent__isnull=True)
            self.assertEqual(
                mgr_client.post(
                    f"/projects/{group.pk}/folders/{root.pk}/new/",
                    data={"name": "RawData", "description": "Raw"},
                    allow_redirects=False,
                    csrf_from=f"/projects/{group.pk}/files/{root.pk}/",
                ).status_code,
                302,
            )
            raw_dir = Folder.objects.get(group=group, name="RawData", parent=root)

            # 2) Directory uploads across two users with identical PDF bytes -> single StoredFile
            shared_pdf = make_pdf_bytes("T4_S2 Shared Dedup PDF")
            png_bytes = make_png_bytes(8, 8, (40, 180, 90, 255))
            txt_bytes = make_text_bytes("T4_S2 notes")
            shared_sha = hashlib.sha256(shared_pdf).hexdigest()

            self.assertEqual(
                mgr_client.upload_files(
                    files=[
                        ("directory_files", ("spec.pdf", shared_pdf, "application/pdf")),
                        ("directory_files", ("thumb.png", png_bytes, "image/png")),
                        ("directory_files", ("notes.txt", txt_bytes, "text/plain")),
                    ],
                    folder_id=raw_dir.pk,
                    relative_paths=["batch1/spec.pdf", "batch1/sub/thumb.png", "batch1/notes.txt"],
                    data={"folder": str(raw_dir.pk), "record_type": "material", "groups": [str(group.pk)]},
                    allow_redirects=False,
                ).status_code,
                302,
            )
            self.assertEqual(
                collab_client.upload_files(
                    files=[
                        ("directory_files", ("spec.pdf", shared_pdf, "application/pdf")),
                        ("directory_files", ("Spec.PDF", shared_pdf, "application/pdf")),
                    ],
                    folder_id=raw_dir.pk,
                    relative_paths=["batch2/spec.pdf", "batch2/Spec.PDF"],
                    data={"folder": str(raw_dir.pk), "record_type": "material", "groups": [str(group.pk)]},
                    allow_redirects=False,
                ).status_code,
                302,
            )

            self.assertEqual(StoredFile.objects.filter(sha256=shared_sha).count(), 1)
            sf = StoredFile.objects.get(sha256=shared_sha)
            blob_path = Path(srv.media_root) / sf.file.name
            self.assertTrue(blob_path.is_file())
            self.assertEqual(Material.objects.filter(folder__group=group, deleted_at__isnull=True).count(), 5)

            # 3) Rename batch1 -> batch1_final (manager), move batch2 under batch1_final (collaborator who owns batch2)
            b1 = Folder.objects.get(group=group, parent=raw_dir, name="batch1")
            b2 = Folder.objects.get(group=group, parent=raw_dir, name="batch2")
            ren_b1 = mgr_client.post(
                f"/projects/{group.pk}/folders/{b1.pk}/rename/",
                data={"name": "batch1_final", "description": "renamed"},
                allow_redirects=False,
                csrf_from=f"/projects/{group.pk}/files/{b1.pk}/",
            )
            self.assertEqual(ren_b1.status_code, 302)
            self.assertEqual(ren_b1.headers.get("Location"), f"/projects/{group.pk}/files/{b1.pk}/")

            move_b2 = collab_client.post(
                f"/projects/{group.pk}/folders/{b2.pk}/move/",
                data={"name": "batch2", "parent": str(b1.pk)},
                allow_redirects=False,
                csrf_from=f"/projects/{group.pk}/files/{b2.pk}/",
            )
            self.assertEqual(move_b2.status_code, 302)
            self.assertEqual(move_b2.headers.get("Location"), f"/projects/{group.pk}/files/{b2.pk}/")
            b2.refresh_from_db()
            self.assertEqual(b2.parent_id, b1.pk)

            # 4) Collaborator downloads subtree ZIP and checks layout + disambiguation
            zip_resp = collab_client.get(f"/folders/{root.pk}/download/", allow_redirects=False)
            self.assertEqual(zip_resp.status_code, 200)
            self.assertEqual(zip_resp.headers.get("Content-Type"), "application/zip")
            with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
                names = zf.namelist()
                self.assertIn("T4_S2_Workspace/RawData/batch1_final/sub/thumb.png", names)
                self.assertIn("T4_S2_Workspace/RawData/batch1_final/notes.txt", names)
                b2_files = [
                    n
                    for n in names
                    if n.startswith("T4_S2_Workspace/RawData/batch1_final/batch2/") and not n.endswith("/")
                ]
                self.assertEqual(len(b2_files), 2)
                self.assertEqual(len({n.casefold() for n in b2_files}), 2)
                for entry in b2_files:
                    self.assertEqual(zf.read(entry), shared_pdf)
                self.assertEqual(zf.read("T4_S2_Workspace/RawData/batch1_final/sub/thumb.png"), png_bytes)
                self.assertEqual(zf.read("T4_S2_Workspace/RawData/batch1_final/notes.txt"), txt_bytes)

            # 5) Collaborator (non-manager) is blocked from deleting RawData (404),
            #    while group manager CAN soft-delete RawData containing same-group collaborator materials
            self.assertEqual(
                collab_client.post(
                    f"/projects/{group.pk}/folders/{raw_dir.pk}/delete/",
                    data={},
                    allow_redirects=False,
                    csrf_from=f"/projects/{group.pk}/files/{raw_dir.pk}/",
                ).status_code,
                404,
            )

            mgr_del = mgr_client.post(
                f"/projects/{group.pk}/folders/{raw_dir.pk}/delete/",
                data={},
                allow_redirects=False,
                csrf_from=f"/projects/{group.pk}/files/{raw_dir.pk}/",
            )
            self.assertEqual(mgr_del.status_code, 302)
            self.assertEqual(
                mgr_del.headers.get("Location"),
                f"/projects/{group.pk}/files/",
            )
            self.assertTrue(blob_path.is_file())
            self.assertEqual(_extract_home_titles(collab_client.get("/").text), [])

            sample_mat = Material.objects.filter(folder=b2).first()
            self.assertEqual(
                collab_client.get(f"/materials/{sample_mat.pk}/", allow_redirects=False).status_code,
                404,
            )

            # Group manager (and staff) sees RawData in recycle bin and manager can restore it -> collaborator regains full access
            self.assertIn("RawData", mgr_client.get("/recycle-bin/").text)
            self.assertIn("RawData", staff_client.get("/recycle-bin/").text)
            self.assertEqual(
                mgr_client.post(
                    f"/folders/{raw_dir.pk}/restore/",
                    data={"name": "RawData", "parent": str(root.pk)},
                    allow_redirects=False,
                    csrf_from=f"/folders/{raw_dir.pk}/restore/",
                ).status_code,
                302,
            )
            self.assertEqual(
                collab_client.get(f"/materials/{sample_mat.pk}/", allow_redirects=False).status_code,
                200,
            )
            self.assertEqual(
                collab_client.get(f"/materials/{sample_mat.pk}/download/", allow_redirects=False).content,
                shared_pdf,
            )

    def test_t4_s3_document_revision_libreoffice_rollback_and_deactivated_taxonomy(self) -> None:
        from library.models import Material, PublicationMetadata

        with LiveE2EServer(isolated=True) as srv:
            uploader = SeedFactory.create_user("t4_s3_uploader", must_change_password=False)
            staff = SeedFactory.create_user("t4_s3_staff", is_staff=True, must_change_password=False)
            group = SeedFactory.create_group("T4_S3 Group", members=[uploader, staff], managers=[uploader])
            cat = SeedFactory.create_category("T4_S3 Active Cat", is_active=True)
            journal = SeedFactory.create_journal("T4_S3 Journal", abbreviation="T4S3J", is_active=True)

            up_client = self._make_client(srv)
            staff_client = self._make_client(srv)
            up_client.login(uploader.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            staff_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # 1) Upload DOCX v1 (LibreOffice converts to PDF preview + extracts text)
            docx_v1 = make_docx_bytes(("T4S3_Docx_AlphaToken",))
            up = up_client.upload_files(
                files=[
                    (
                        "files",
                        (
                            "manuscript_v1.docx",
                            docx_v1,
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        ),
                    )
                ],
                data={
                    "record_type": "publication",
                    "groups": [str(group.pk)],
                    "category": str(cat.pk),
                    "title": "T4_S3 Manuscript v1",
                    "authors": "T4S3Author",
                    "publication_year": "2024",
                    "journal": str(journal.pk),
                    "journal_name": journal.name,
                    "doi": "10.1000/t4s3.2024",
                },
                allow_redirects=False,
            )
            self.assertEqual(up.status_code, 302)
            mat = Material.objects.get(title="T4_S3 Manuscript v1")
            v1 = mat.current_version
            self.assertEqual(v1.version_number, 1)
            self.assertTrue(bool(v1.preview_file))

            detail_v1 = up_client.get(f"/materials/{mat.pk}/", allow_redirects=False)
            self.assertEqual(detail_v1.status_code, 200)
            self.assertIn("在线预览", detail_v1.text)
            prev_v1 = up_client.get(f"/materials/{mat.pk}/preview/content/", allow_redirects=False)
            self.assertEqual(prev_v1.status_code, 200)
            self.assertEqual(prev_v1.headers.get("Content-Type"), "application/pdf")
            self.assertTrue(prev_v1.content.startswith(b"%PDF-"))
            self.assertEqual(prev_v1.headers.get("X-Frame-Options"), "SAMEORIGIN")
            self.assertEqual(prev_v1.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(prev_v1.headers.get("Cache-Control"), "private, no-store")
            self.assertIn("frame-ancestors 'self'", prev_v1.headers.get("Content-Security-Policy", ""))

            # 2) Admin deactivates category & journal
            self.assertEqual(
                staff_client.post(
                    f"/manage/categories/{cat.pk}/",
                    data={"name": cat.name},
                    allow_redirects=False,
                    csrf_from=f"/manage/categories/{cat.pk}/",
                ).status_code,
                302,
            )
            self.assertEqual(
                staff_client.post(
                    f"/manage/journals/{journal.pk}/",
                    data={"name": journal.name, "abbreviation": journal.abbreviation},
                    allow_redirects=False,
                    csrf_from=f"/manage/journals/{journal.pk}/",
                ).status_code,
                302,
            )
            cat.refresh_from_db()
            journal.refresh_from_db()
            self.assertFalse(cat.is_active)
            self.assertFalse(journal.is_active)

            # 3) Edit metadata while preserving deactivated category & journal (BE-03)
            self.assertEqual(
                up_client.post(
                    f"/materials/{mat.pk}/edit/",
                    data={
                        "record_type": "publication",
                        "title": "T4_S3 Revised Pub",
                        "description": "Preserves deactivated taxonomy",
                        "category": str(cat.pk),
                        "groups": [str(group.pk)],
                        "authors": "T4S3Author",
                        "publication_year": "2024",
                        "journal": str(journal.pk),
                        "journal_name": journal.name,
                        "doi": "10.1000/t4s3.2024",
                    },
                    allow_redirects=False,
                    csrf_from=f"/materials/{mat.pk}/edit/",
                ).status_code,
                302,
            )
            mat.refresh_from_db()
            self.assertEqual(mat.category_id, cat.pk)
            self.assertEqual(mat.publication.journal_id, journal.pk)

            # 4) Replace with PDF v2 -> search switches to v2, historical v1 remains previewable
            pdf_v2 = make_pdf_bytes("T4S3_PDF_BetaToken")
            self.assertEqual(
                up_client.post_multipart(
                    f"/materials/{mat.pk}/replace/",
                    files={"file": ("manuscript_v2.pdf", pdf_v2, "application/pdf")},
                    allow_redirects=False,
                    csrf_from=f"/materials/{mat.pk}/",
                ).status_code,
                302,
            )
            self.assertEqual(
                _extract_home_titles(up_client.get("/", params={"q": "T4S3_PDF_BetaToken"}).text),
                ["T4_S3 Revised Pub"],
            )
            self.assertEqual(
                _extract_home_titles(up_client.get("/", params={"q": "T4S3_Docx_AlphaToken"}).text),
                [],
            )
            hist_prev = up_client.get(f"/materials/{mat.pk}/versions/{v1.pk}/preview/content/", allow_redirects=False)
            self.assertEqual(hist_prev.status_code, 200)
            self.assertEqual(hist_prev.headers.get("Content-Type"), "application/pdf")
            self.assertEqual(hist_prev.headers.get("X-Frame-Options"), "SAMEORIGIN")

            # 5) Restore v1 as v3 -> LibreOffice preview & AlphaToken restored
            self.assertEqual(
                up_client.post(
                    f"/materials/{mat.pk}/versions/{v1.pk}/restore/",
                    data={},
                    allow_redirects=False,
                    csrf_from=f"/materials/{mat.pk}/versions/{v1.pk}/restore/",
                ).status_code,
                302,
            )
            mat.refresh_from_db()
            self.assertEqual(mat.current_version.version_number, 3)
            self.assertEqual(mat.versions.count(), 3)
            self.assertTrue(bool(mat.current_version.preview_file))
            prev_v3_page = up_client.get(f"/materials/{mat.pk}/preview/", allow_redirects=False)
            self.assertEqual(prev_v3_page.status_code, 200)
            prev_v3 = up_client.get(f"/materials/{mat.pk}/preview/content/", allow_redirects=False)
            self.assertEqual(prev_v3.status_code, 200)
            self.assertEqual(prev_v3.headers.get("Content-Type"), "application/pdf")
            self.assertTrue(prev_v3.content.startswith(b"%PDF-"))
            self.assertEqual(prev_v3.headers.get("X-Frame-Options"), "SAMEORIGIN")
            self.assertEqual(prev_v3.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(prev_v3.headers.get("Cache-Control"), "private, no-store")
            self.assertIn("frame-ancestors 'self'", prev_v3.headers.get("Content-Security-Policy", ""))
            self.assertEqual(
                _extract_home_titles(up_client.get("/", params={"q": "T4S3_Docx_AlphaToken"}).text),
                ["T4_S3 Revised Pub"],
            )

            # 6) Toggle publication -> material -> publication; verify PublicationMetadata & gating
            self.assertEqual(
                up_client.post(
                    f"/materials/{mat.pk}/edit/",
                    data={
                        "record_type": "material",
                        "title": "T4_S3 Temporary Material",
                        "category": str(cat.pk),
                        "document_date": "2025-04-01",
                        "groups": [str(group.pk)],
                    },
                    allow_redirects=False,
                    csrf_from=f"/materials/{mat.pk}/edit/",
                ).status_code,
                302,
            )
            self.assertTrue(PublicationMetadata.objects.filter(material=mat).exists())
            self.assertEqual(_extract_pub_titles(up_client.get("/publications/").text), [])
            self.assertEqual(_extract_home_titles(up_client.get("/", params={"author": "T4S3Author"}).text), [])

            self.assertEqual(
                up_client.post(
                    f"/materials/{mat.pk}/edit/",
                    data={
                        "record_type": "publication",
                        "title": "T4_S3 Final Publication",
                        "category": str(cat.pk),
                        "document_date": "2025-04-01",
                        "groups": [str(group.pk)],
                        "authors": "T4S3Author",
                        "publication_year": "2025",
                        "journal": str(journal.pk),
                        "journal_name": journal.name,
                        "doi": "10.1000/t4s3.2025",
                    },
                    allow_redirects=False,
                    csrf_from=f"/materials/{mat.pk}/edit/",
                ).status_code,
                302,
            )
            mat.refresh_from_db()
            self.assertIsNone(mat.document_date)
            self.assertEqual(_extract_pub_titles(up_client.get("/publications/").text), ["T4_S3 Final Publication"])

    def test_t4_s4_multi_team_confidentiality_privilege_audit_and_throttle_recovery(self) -> None:
        from library.models import MaterialCollection, UserAccountState

        with LiveE2EServer(isolated=True, trusted_proxy_cidrs=["127.0.0.1/32"]) as srv:
            superuser = SeedFactory.create_user("t4_s4_super", is_superuser=True, must_change_password=False)
            staff = SeedFactory.create_user("t4_s4_staff", is_staff=True, must_change_password=False)
            mgr_a = SeedFactory.create_user("t4_s4_mgr_a", must_change_password=False)
            member_a = SeedFactory.create_user("t4_s4_member_a", must_change_password=False)
            mgr_b = SeedFactory.create_user("t4_s4_mgr_b", must_change_password=False)
            member_b = SeedFactory.create_user("t4_s4_member_b", must_change_password=False)

            group_a = SeedFactory.create_group("T4_S4 Team A", members=[mgr_a, member_a], managers=[mgr_a])
            group_b = SeedFactory.create_group("T4_S4 Team B", members=[mgr_b, member_b], managers=[mgr_b])
            folder_a = SeedFactory.create_folder(group_a, "TeamA_Vault", created_by=mgr_a)
            col_a = SeedFactory.create_collection("TeamA Col", groups=[group_a], created_by=mgr_a)
            col_ab = SeedFactory.create_collection("Shared AB Col", groups=[group_a, group_b], created_by=superuser)
            mat_a, _ = SeedFactory.create_material_with_version(
                title="TeamA Confidential Spec",
                uploaded_by=member_a,
                groups=[group_a],
                folder=folder_a,
                collections=[col_a],
                file_name="secret_a.pdf",
                file_bytes=make_pdf_bytes("TeamA Top Secret"),
            )

            b_client = self._make_client(srv)
            staff_client = self._make_client(srv)
            mgr_b_client = self._make_client(srv)
            a_client = self._make_client(srv)
            a_clean_client = self._make_client(srv)

            # 1) Cross-team isolation probes by Member B -> all 404
            b_client.login(member_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            for path in (
                f"/projects/{group_a.pk}/",
                f"/projects/{group_a.pk}/files/{folder_a.pk}/",
                f"/folders/{folder_a.pk}/download/",
                f"/materials/{mat_a.pk}/",
                f"/materials/{mat_a.pk}/preview/",
                f"/materials/{mat_a.pk}/preview/content/",
                f"/materials/{mat_a.pk}/download/",
                "/recycle-bin/",
                "/system/",
                "/manage/",
            ):
                self.assertEqual(
                    b_client.get(path, allow_redirects=False).status_code,
                    404,
                    f"Expected 404 for Member B on {path}",
                )
            self.assertEqual(
                b_client.post(
                    f"/materials/{mat_a.pk}/delete/",
                    data={},
                    allow_redirects=False,
                    csrf_from="/",
                ).status_code,
                404,
            )

            # 2) Non-superuser staff privilege audit (BE-02 & BE-01)
            staff_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(
                staff_client.get(f"/manage/users/{superuser.pk}/", allow_redirects=False).status_code,
                404,
            )
            self.assertEqual(
                staff_client.post(
                    f"/manage/users/{superuser.pk}/reset-password/",
                    data={},
                    allow_redirects=False,
                    csrf_from="/manage/users/",
                ).status_code,
                404,
            )
            staff_client.post(
                f"/manage/users/{member_a.pk}/",
                data={
                    "username": member_a.username,
                    "is_active": "on",
                    "is_staff": "on",
                    "archive_groups": [str(group_a.pk)],
                },
                allow_redirects=False,
                csrf_from=f"/manage/users/{member_a.pk}/",
            )
            member_a.refresh_from_db()
            self.assertFalse(member_a.is_staff)
            self.assertIn(group_a, member_a.archive_groups.all())

            self_deact = staff_client.post(
                f"/manage/users/{staff.pk}/",
                data={"username": staff.username},
                allow_redirects=False,
                csrf_from=f"/manage/users/{staff.pk}/",
            )
            self.assertEqual(self_deact.status_code, 200)
            self.assertIn("不能停用当前登录账户。", self_deact.text)

            # BE-01: non-staff mgr_b preserves group_a on col_ab, whereas staff can remove group_a
            mgr_b_client.login(mgr_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(
                mgr_b_client.post(
                    f"/manage/collections/{col_ab.pk}/",
                    data={"name": col_ab.name, "description": "mgr_b", "groups": [str(group_b.pk)]},
                    allow_redirects=False,
                    csrf_from=f"/manage/collections/{col_ab.pk}/",
                ).status_code,
                302,
            )
            self.assertEqual(set(col_ab.groups.values_list("pk", flat=True)), {group_a.pk, group_b.pk})

            self.assertEqual(
                staff_client.post(
                    f"/manage/collections/{col_ab.pk}/",
                    data={"name": col_ab.name, "description": "staff", "groups": [str(group_b.pk)]},
                    allow_redirects=False,
                    csrf_from=f"/manage/collections/{col_ab.pk}/",
                ).status_code,
                302,
            )
            col_ab = MaterialCollection.objects.get(pk=col_ab.pk)
            self.assertEqual(list(col_ab.groups.values_list("pk", flat=True)), [group_b.pk])

            # 3) Login throttling (429) from IP1 -> staff password reset -> recovery from clean IP2
            ip1 = {"X-Forwarded-For": "198.51.100.42"}
            ip2 = {"X-Forwarded-For": "198.51.100.43"}
            for i in range(5):
                a_client.get("/login/", headers=ip1)
                bad = a_client.post(
                    "/login/",
                    data={"username": member_a.username, "password": f"wrong-{i}"},
                    headers=ip1,
                    allow_redirects=False,
                    csrf_from=None,
                )
                self.assertEqual(bad.status_code, 200)

            a_client.get("/login/", headers=ip1)
            throttled = a_client.post(
                "/login/",
                data={"username": member_a.username, "password": DEFAULT_E2E_PASSWORD},
                headers=ip1,
                allow_redirects=False,
                csrf_from=None,
            )
            self.assertEqual(throttled.status_code, 429)

            reset_resp = staff_client.post(
                f"/manage/users/{member_a.pk}/reset-password/",
                data={},
                allow_redirects=False,
                csrf_from=f"/manage/users/{member_a.pk}/reset-password/",
            )
            self.assertEqual(reset_resp.status_code, 200)
            self.assertIn("no-store", reset_resp.headers.get("Cache-Control", "").lower())
            reset_pw = html.unescape(re.search(r"初始密码：([^\r\n<]+)", reset_resp.text).group(1).strip())
            self.assertGreaterEqual(len(reset_pw), 24)
            self.assertTrue(UserAccountState.objects.get(user=member_a).must_change_password)

            a_clean_client.get("/login/", headers=ip2)
            rec_login = a_clean_client.post(
                "/login/",
                data={"username": member_a.username, "password": reset_pw},
                headers=ip2,
                allow_redirects=False,
                csrf_from=None,
            )
            self.assertEqual(rec_login.status_code, 302)
            self.assertEqual(rec_login.headers.get("Location"), "/password/change/")
            self.assertEqual(
                a_clean_client.change_initial_password(
                    reset_pw, "T4-S4-Recovered!2026", allow_redirects=False
                ).status_code,
                302,
            )
            self.assertEqual(
                a_clean_client.get(f"/materials/{mat_a.pk}/", allow_redirects=False).status_code,
                200,
            )
            self.assertEqual(
                a_clean_client.get(f"/projects/{group_b.pk}/", allow_redirects=False).status_code,
                404,
            )

    def test_t4_s5_bulk_operations_cross_project_move_system_health_and_recycle_bin(self) -> None:
        from library.models import Material

        with LiveE2EServer(isolated=True) as srv:
            staff = SeedFactory.create_user("t4_s5_staff", is_staff=True, must_change_password=False)
            member_a = SeedFactory.create_user("t4_s5_member_a", must_change_password=False)
            member_b = SeedFactory.create_user("t4_s5_member_b", must_change_password=False)

            grp_a = SeedFactory.create_group("T4_S5 Group A", members=[staff, member_a])
            grp_extra = SeedFactory.create_group("T4_S5 Extra", members=[staff, member_a])
            grp_b = SeedFactory.create_group("T4_S5 Group B", members=[staff, member_b])

            fld_a1 = SeedFactory.create_folder(grp_a, "T4_S5_A1", created_by=staff)
            fld_a2 = SeedFactory.create_folder(grp_a, "T4_S5_A2", created_by=staff)
            fld_b = SeedFactory.create_folder(grp_b, "T4_S5_B", created_by=staff)

            cat_1 = SeedFactory.create_category("T4_S5 Cat 1")
            cat_2 = SeedFactory.create_category("T4_S5 Cat 2")
            col_a = SeedFactory.create_collection("T4_S5 Col A", groups=[grp_a], created_by=staff)

            p1 = make_pdf_bytes("T4_S5 Payload One")
            p2 = make_text_bytes("T4_S5 Payload Two")
            m1, _ = SeedFactory.create_material_with_version(
                title="T4_S5_Bulk_One",
                uploaded_by=staff,
                groups=[grp_a, grp_extra],
                folder=fld_a1,
                category=cat_1,
                file_name="bulk_one.pdf",
                file_bytes=p1,
            )
            m2, _ = SeedFactory.create_material_with_version(
                title="T4_S5_Bulk_Two",
                uploaded_by=staff,
                groups=[grp_a, grp_extra],
                folder=fld_a2,
                category=cat_1,
                file_name="bulk_two.txt",
                file_bytes=p2,
            )

            anon_client = self._make_client(srv)
            staff_client = self._make_client(srv)
            a_client = self._make_client(srv)
            b_client = self._make_client(srv)

            staff_client.login(staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            a_client.login(member_a.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            b_client.login(member_b.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # 1) bulk_materials: category, add_collection, download, remove_group
            mat_ids = [str(m1.pk), str(m2.pk)]
            for action, target in (
                ("category", str(cat_2.pk)),
                ("add_collection", str(col_a.pk)),
                ("remove_group", str(grp_extra.pk)),
            ):
                preview = staff_client.post(
                    "/materials/bulk/",
                    data={"materials": mat_ids, "action": action, "target": target},
                    allow_redirects=False,
                    csrf_from="/",
                )
                self.assertEqual(preview.status_code, 200)
                confirm = staff_client.post(
                    "/materials/bulk/",
                    data={
                        "materials": mat_ids,
                        "action": action,
                        "target": target,
                        "confirmed": "yes",
                    },
                    allow_redirects=False,
                    csrf_from="/",
                )
                self.assertEqual(confirm.status_code, 302)

            m1.refresh_from_db()
            m2.refresh_from_db()
            self.assertEqual(m1.category_id, cat_2.pk)
            self.assertEqual(m2.category_id, cat_2.pk)
            self.assertIn(col_a, m1.collections.all())
            self.assertEqual(list(m1.groups.values_list("pk", flat=True)), [grp_a.pk])
            self.assertEqual(list(m2.groups.values_list("pk", flat=True)), [grp_a.pk])

            bulk_zip = staff_client.post(
                "/materials/bulk/",
                data={"materials": mat_ids, "action": "download"},
                allow_redirects=False,
                csrf_from="/",
            )
            self.assertEqual(bulk_zip.status_code, 200)
            self.assertEqual(bulk_zip.headers.get("Content-Type"), "application/zip")
            self.assertIn("no-store", bulk_zip.headers.get("Cache-Control", "").lower())
            with zipfile.ZipFile(io.BytesIO(bulk_zip.content)) as zf:
                self.assertEqual(zf.read(f"{m1.pk}/bulk_one.pdf"), p1)
                self.assertEqual(zf.read(f"{m2.pk}/bulk_two.txt"), p2)

            # 2) Confirmed cross-project move of m1 -> grp_b
            self.assertEqual(
                staff_client.post(
                    "/materials/move/",
                    data={
                        "materials": [str(m1.pk)],
                        "folder": str(fld_b.pk),
                        "confirmed": "yes",
                        "authorization_confirmed": "yes",
                    },
                    allow_redirects=False,
                    csrf_from=f"/projects/{grp_a.pk}/files/{fld_a1.pk}/",
                ).status_code,
                302,
            )
            m1.refresh_from_db()
            self.assertEqual(list(m1.groups.values_list("pk", flat=True)), [grp_b.pk])
            self.assertEqual(m1.collections.count(), 0)
            self.assertEqual(a_client.get(f"/materials/{m1.pk}/", allow_redirects=False).status_code, 404)
            self.assertEqual(b_client.get(f"/materials/{m1.pk}/", allow_redirects=False).status_code, 200)

            # 3) /health/ and /system/ verification
            health = anon_client.get("/health/", allow_redirects=False)
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json(), {"status": "ok", "database": "ok"})

            sys_staff = staff_client.get("/system/", allow_redirects=False)
            self.assertEqual(sys_staff.status_code, 200)
            self.assertIn("同步处理模式", sys_staff.text)
            self.assertIn("已关闭（数据库回退模式）", sys_staff.text)
            self.assertEqual(a_client.get("/system/", allow_redirects=False).status_code, 404)

            # 4) Bulk delete & recycle-bin restore recovery
            self.assertEqual(
                staff_client.post(
                    "/materials/bulk/",
                    data={"materials": mat_ids, "action": "delete", "confirmed": "yes"},
                    allow_redirects=False,
                    csrf_from="/",
                ).status_code,
                302,
            )
            self.assertEqual(_extract_home_titles(staff_client.get("/").text), [])
            rb = staff_client.get("/recycle-bin/", allow_redirects=False)
            self.assertEqual(rb.status_code, 200)
            self.assertIn("T4_S5_Bulk_One", rb.text)
            self.assertIn("T4_S5_Bulk_Two", rb.text)

            for m_id in (m1.pk, m2.pk):
                self.assertEqual(
                    staff_client.post(
                        f"/materials/{m_id}/restore/",
                        data={},
                        allow_redirects=False,
                        csrf_from="/recycle-bin/",
                    ).status_code,
                    302,
                )
            self.assertEqual(Material.objects.filter(deleted_at__isnull=True).count(), 2)
            home_restored = _extract_home_titles(staff_client.get("/").text)
            self.assertIn("T4_S5_Bulk_One", home_restored)
            self.assertIn("T4_S5_Bulk_Two", home_restored)

    def test_t4_s6_chromium_playwright_multi_step_user_journey(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            staff = SeedFactory.create_user(
                "t4_s6_staff",
                is_staff=True,
                first_name="明",
                last_name="张",
                must_change_password=False,
            )
            group = SeedFactory.create_group(
                "T4_S6 Browser Group",
                members=[staff],
                managers=[staff],
                with_default_folder=True,
                created_by=staff,
            )
            SeedFactory.create_journal("T4_S6 Browser Journal", abbreviation="T4S6J", is_active=True)

            pdf_b64 = base64.b64encode(make_pdf_bytes("T4_S6 Browser Journey PDF")).decode("ascii")
            bibtex = make_bibtex_str(
                key="s6journey2025",
                title="T4S6 Journey Publication",
                author="Zhang, Ming",
                year="2025",
                journal="T4S6J",
                doi="10.1000/t4s6.2025",
            )

            scenario_js = r"""
function parseRgb(str) {
  const m = str && str.match(/rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([\d.]+))?\s*\)/);
  if (!m) throw new Error(`Cannot parse color: ${str}`);
  return [Number(m[1]), Number(m[2]), Number(m[3])];
}
function relLum([r, g, b]) {
  const norm = [r, g, b].map((c) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * norm[0] + 0.7152 * norm[1] + 0.0722 * norm[2];
}
function contrastRatio(c1, c2) {
  const l1 = relLum(parseRgb(c1));
  const l2 = relLum(parseRgb(c2));
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

const errors = [];

// 1) Desktop 1280x800 Light Mode User Journey
const lightCtx = await browser.newContext({ colorScheme: "light", viewport: { width: 1280, height: 800 } });
const page = await lightCtx.newPage();
const cdp = await lightCtx.newCDPSession(page);
page.on("pageerror", (e) => errors.push(`light pageerror: ${e.message}`));
page.on("console", (m) => { if (m.type() === "error") errors.push(`light console: ${m.text()}`); });

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

// Skip-link keyboard focus transfer
await page.keyboard.press("Tab");
await page.keyboard.press("Enter");
const focusedId = await page.evaluate(() => document.activeElement?.id);
if (focusedId !== "main-content") {
  throw new Error(`Skip-link failed: activeElement.id=${focusedId}`);
}
const lightBg = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);

// Navigate to /upload/, test IME guard on #id_tags, select PDF, parse BibTeX, submit XHR upload
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
let uploadPrematureSubmit = false;
await page.exposeFunction("__t4s6UploadSubmit", () => { uploadPrematureSubmit = true; });
await page.evaluate(() => {
  document.querySelector(".material-fields-form")?.addEventListener("submit", (ev) => {
    if (!document.querySelector("#id_files")?.files?.length) {
      window.__t4s6UploadSubmit();
    }
  });
});
await page.focus("#id_tags");
await cdp.send("Input.imeSetComposition", { text: "biaoqian", selectionStart: 8, selectionEnd: 8 });
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyDown", key: "Enter", code: "Enter", windowsVirtualKeyCode: 229, nativeVirtualKeyCode: 229,
});
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyUp", key: "Enter", code: "Enter", windowsVirtualKeyCode: 229, nativeVirtualKeyCode: 229,
});
await cdp.send("Input.insertText", { text: "浏览器测试" });
await page.keyboard.press("Enter");
await page.waitForTimeout(100);
if (uploadPrematureSubmit || new URL(page.url()).pathname !== "/upload/") {
  throw new Error("IME Enter prematurely submitted /upload/");
}

await page.setInputFiles("#id_files", {
  name: "t4s6_journey.pdf",
  mimeType: "application/pdf",
  buffer: Buffer.from(payload.pdfBase64, "base64"),
});
await page.selectOption("#id_record_type", "publication");
await page.fill("#id_bibtex_raw", payload.bibtex);
await page.click("[data-parse-bibtex]");
await page.waitForFunction(() => {
  const s = document.querySelector("[data-bibtex-status]")?.textContent || "";
  return s.includes("已读取") || s.includes("字段已读取");
});
const groupSelector = `input[name="groups"][value="${payload.groupId}"]`;
if (!(await page.isChecked(groupSelector))) {
  await page.check(groupSelector);
}
await Promise.all([
  page.waitForURL(/\/batches\/\d+\/?$/, { timeout: 20000 }),
  page.click('.material-fields-form button[type="submit"]'),
]);
const batchBody = await page.textContent("main");
if (!batchBody.includes("已完成")) {
  throw new Error(`Upload batch not ready: ${batchBody}`);
}

// Search on / with IME guard before committing search query
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await page.focus("#search-query");
await cdp.send("Input.imeSetComposition", { text: "T4S6", selectionStart: 4, selectionEnd: 4 });
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyDown", key: "Enter", code: "Enter", windowsVirtualKeyCode: 229, nativeVirtualKeyCode: 229,
});
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyUp", key: "Enter", code: "Enter", windowsVirtualKeyCode: 229, nativeVirtualKeyCode: 229,
});
await page.waitForTimeout(100);
if (new URL(page.url()).search.includes("q=T4S6")) {
  throw new Error("Search navigated during IME composition");
}
await cdp.send("Input.insertText", { text: "T4S6 Journey Publication" });
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.keyboard.press("Enter"),
]);
const matLink = page.locator('a.material-title', { hasText: "T4S6 Journey Publication" }).first();
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  matLink.click(),
]);
const detailText = await page.textContent("main");
if (!detailText.includes("在线预览") || !detailText.includes("张明")) {
  throw new Error(`Detail page missing preview or CJK display_name: ${detailText}`);
}
await page.click("[data-open-delete-dialog]");
const dialogOpen = await page.evaluate(() => document.querySelector("#delete-material-dialog")?.open === true);
if (!dialogOpen) throw new Error("Native delete dialog did not open");
await page.click('#delete-material-dialog button[value="cancel"]');
await lightCtx.close();

// 2) Desktop 1280x800 Dark Mode Contrast & Theme Shift
const darkCtx = await browser.newContext({ colorScheme: "dark", viewport: { width: 1280, height: 800 } });
const darkPage = await darkCtx.newPage();
darkPage.on("pageerror", (e) => errors.push(`dark pageerror: ${e.message}`));
darkPage.on("console", (m) => { if (m.type() === "error") errors.push(`dark console: ${m.text()}`); });
await darkPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await darkPage.fill('input[name="username"]', payload.username);
await darkPage.fill('input[name="password"]', payload.password);
await Promise.all([
  darkPage.waitForNavigation({ waitUntil: "networkidle" }),
  darkPage.click('button[type="submit"]'),
]);
await darkPage.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
const darkStyles = await darkPage.evaluate(() => {
  const resolveBg = (el) => {
    let cur = el;
    while (cur) {
      const bg = getComputedStyle(cur).backgroundColor;
      const m = bg && bg.match(/rgba?\(\s*\d+\s*,\s*\d+\s*,\s*\d+(?:\s*,\s*([\d.]+))?\s*\)/);
      if (m && (m[1] === undefined ? 1 : Number(m[1])) > 0) return bg;
      cur = cur.parentElement;
    }
    return "";
  };
  const h1 = document.querySelector("h1");
  const desc = document.querySelector(".material-title");
  return {
    bodyBg: getComputedStyle(document.body).backgroundColor,
    h1Fg: getComputedStyle(h1).color,
    h1Bg: resolveBg(h1),
    titleFg: getComputedStyle(desc).color,
    titleBg: resolveBg(desc),
  };
});
await darkCtx.close();
if (darkStyles.bodyBg === lightBg) {
  throw new Error(`Dark mode did not change body background: ${lightBg}`);
}
const darkH1Ratio = contrastRatio(darkStyles.h1Fg, darkStyles.h1Bg);
const darkTitleRatio = contrastRatio(darkStyles.titleFg, darkStyles.titleBg);
if (darkH1Ratio < 4.5 || darkTitleRatio < 4.5) {
  throw new Error(`Dark mode contrast too low: h1=${darkH1Ratio}, title=${darkTitleRatio}`);
}

// 3) Mobile 390x844 Overflow & Stacked .manage-table
const mobCtx = await browser.newContext({ viewport: { width: 390, height: 844 } });
const mobPage = await mobCtx.newPage();
mobPage.on("pageerror", (e) => errors.push(`mobile pageerror: ${e.message}`));
mobPage.on("console", (m) => { if (m.type() === "error") errors.push(`mobile console: ${m.text()}`); });
await mobPage.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await mobPage.fill('input[name="username"]', payload.username);
await mobPage.fill('input[name="password"]', payload.password);
await Promise.all([
  mobPage.waitForNavigation({ waitUntil: "networkidle" }),
  mobPage.click('button[type="submit"]'),
]);
for (const route of ["/", "/upload/", "/manage/users/"]) {
  await mobPage.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const layout = await mobPage.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  if (layout.scrollWidth > layout.innerWidth) {
    throw new Error(`Mobile horizontal overflow on ${route}: ${JSON.stringify(layout)}`);
  }
}
const tableCheck = await mobPage.evaluate(() => {
  const thead = document.querySelector(".manage-table thead");
  const cells = Array.from(document.querySelectorAll(".manage-table tbody td[data-label]"));
  return {
    theadDisplay: thead ? getComputedStyle(thead).display : null,
    cellCount: cells.length,
    maxRight: cells.reduce((m, el) => Math.max(m, el.getBoundingClientRect().right), 0),
    innerWidth: window.innerWidth,
  };
});
await mobCtx.close();
if (tableCheck.theadDisplay !== "none" || tableCheck.cellCount === 0 || tableCheck.maxRight > tableCheck.innerWidth + 1) {
  throw new Error(`Mobile .manage-table layout check failed: ${JSON.stringify(tableCheck)}`);
}
if (errors.length) {
  throw new Error(`Browser errors encountered: ${errors.join("; ")}`);
}
return { lightBg, darkBg: darkStyles.bodyBg, darkH1Ratio, darkTitleRatio, tableCheck };
"""

            data = _run_chromium_scenario(
                self,
                scenario_js,
                {
                    "baseUrl": srv.base_url,
                    "username": staff.username,
                    "password": DEFAULT_E2E_PASSWORD,
                    "groupId": str(group.pk),
                    "pdfBase64": pdf_b64,
                    "bibtex": bibtex,
                },
                timeout=120.0,
            )
            self.assertNotEqual(data["lightBg"], data["darkBg"])
            self.assertGreaterEqual(data["darkH1Ratio"], 4.5)
            self.assertGreaterEqual(data["darkTitleRatio"], 4.5)
            self.assertEqual(data["tableCheck"]["theadDisplay"], "none")


if __name__ == "__main__":
    unittest.main()
