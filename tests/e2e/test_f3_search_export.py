"""Opaque-box E2E tests for Feature F3: Search, Filter, Sort, Pagination & Publication Export."""

from __future__ import annotations

import csv
from datetime import date, timedelta
import html
import io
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
    make_pdf_bytes,
    make_text_bytes,
)

ensure_e2e_django()

from django.utils import timezone  # noqa: E402

from library.models import Material, PublicationMetadata  # noqa: E402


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
    return re.findall(r'<li><div><a href="/materials/\d+/">([^<]+)</a>', html_text)


class F3SearchAndExportTests(unittest.TestCase):
    """Tier 1 & Tier 2 opaque-box tests for search, filters, sorting, pagination, and exports."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.member = SeedFactory.create_user(
            "f3_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="Search",
            last_name="Member",
            must_change_password=False,
        )
        cls.uploader_two = SeedFactory.create_user(
            "f3_uploader2",
            password=DEFAULT_E2E_PASSWORD,
            first_name="Two",
            last_name="Uploader",
            must_change_password=False,
        )
        cls.hidden_user = SeedFactory.create_user(
            "f3_hidden_user",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        cls.group_a = SeedFactory.create_group(
            "F3 Group Alpha",
            members=[cls.member, cls.uploader_two],
            managers=[cls.member],
        )
        cls.group_b = SeedFactory.create_group(
            "F3 Group Beta",
            members=[cls.member],
            managers=[cls.member],
        )
        cls.hidden_group = SeedFactory.create_group(
            "F3 Hidden Group",
            members=[cls.hidden_user],
            managers=[cls.hidden_user],
        )
        cls.cat_ai = SeedFactory.create_category("F3 Cat AI")
        cls.cat_hw = SeedFactory.create_category("F3 Cat Hardware")
        cls.journal_nature = SeedFactory.create_journal("Nature Communications", abbreviation="Nat Commun")
        cls.folder_parent = SeedFactory.create_folder(cls.group_a, "F3_Parent", created_by=cls.member)
        cls.folder_child = SeedFactory.create_folder(
            cls.group_a, "F3_Child", parent=cls.folder_parent, created_by=cls.member
        )
        cls.hidden_folder = SeedFactory.create_folder(cls.hidden_group, "F3_Secret_Dir", created_by=cls.hidden_user)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1: Category-Partition Tests (5)
    # ------------------------------------------------------------------

    def test_f3_t1_keyword_search_across_fields_and_group_isolation(self) -> None:
        SeedFactory.create_material_with_version(
            title="KwTitleToken_Zeta Paper",
            uploaded_by=self.member,
            groups=[self.group_a],
            file_name="plain_a.txt",
            file_bytes=make_text_bytes("a"),
        )
        SeedFactory.create_material_with_version(
            title="Desc Host Material",
            description="Contains KwDescToken_Zeta detail",
            uploaded_by=self.member,
            groups=[self.group_a],
            file_name="plain_b.txt",
            file_bytes=make_text_bytes("b"),
        )
        SeedFactory.create_material_with_version(
            title="Tag Host Material",
            tags="alpha, KwTagToken_Zeta, beta",
            uploaded_by=self.member,
            groups=[self.group_a],
            file_name="plain_c.txt",
            file_bytes=make_text_bytes("c"),
        )
        SeedFactory.create_material_with_version(
            title="Filename Host Material",
            uploaded_by=self.member,
            groups=[self.group_a],
            file_name="KwFileToken_Zeta.txt",
            file_bytes=make_text_bytes("d"),
        )
        SeedFactory.create_material_with_version(
            title="BodyText Host Material",
            uploaded_by=self.member,
            groups=[self.group_a],
            file_name="plain_e.txt",
            file_bytes=make_text_bytes("body text"),
            extracted_text="This PDF extracted text holds KwBodyToken_Zeta inside.",
        )
        SeedFactory.create_material_with_version(
            title="Pub Kw Host Material",
            uploaded_by=self.member,
            groups=[self.group_a],
            record_type="publication",
            file_name="pub_kw.pdf",
            file_bytes=make_pdf_bytes("pub"),
            pub_kwargs={
                "authors": "KwAuthorToken_Zeta, Lin",
                "doi": "10.1000/kwdoi-zeta",
                "publication_year": 2025,
            },
        )
        SeedFactory.create_material_with_version(
            title="Secret Hidden KwTitleToken_Zeta",
            uploaded_by=self.hidden_user,
            groups=[self.hidden_group],
            file_name="secret.txt",
            file_bytes=make_text_bytes("secret"),
        )

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            cases = [
                ("KwTitleToken_Zeta", "KwTitleToken_Zeta Paper"),
                ("KwDescToken_Zeta", "Desc Host Material"),
                ("KwTagToken_Zeta", "Tag Host Material"),
                ("KwFileToken_Zeta", "Filename Host Material"),
                ("KwBodyToken_Zeta", "BodyText Host Material"),
                ("KwAuthorToken_Zeta", "Pub Kw Host Material"),
                ("10.1000/kwdoi-zeta", "Pub Kw Host Material"),
            ]
            for query, expected_title in cases:
                resp = client.get("/", params={"q": query}, allow_redirects=False)
                self.assertEqual(resp.status_code, 200)
                titles = _extract_home_titles(resp.text)
                self.assertIn(expected_title, titles, f"Query {query!r} missed {expected_title!r}")
                self.assertNotIn("Secret Hidden KwTitleToken_Zeta", titles)
        finally:
            client.close()

    def test_f3_t1_multi_facet_filters_on_home(self) -> None:
        m_parent_pdf, _ = SeedFactory.create_material_with_version(
            title="Facet_Parent_PDF",
            uploaded_by=self.member,
            groups=[self.group_a],
            folder=self.folder_parent,
            category=self.cat_ai,
            record_type="material",
            file_name="facet1.pdf",
            file_bytes=make_pdf_bytes("facet1"),
            document_date=date(2024, 3, 15),
        )
        m_child_txt, _ = SeedFactory.create_material_with_version(
            title="Facet_Child_TXT",
            uploaded_by=self.uploader_two,
            groups=[self.group_a],
            folder=self.folder_child,
            category=self.cat_hw,
            record_type="material",
            file_name="facet2.txt",
            file_bytes=make_text_bytes("facet2"),
            document_date=date(2024, 6, 15),
        )
        m_group_b_pub, _ = SeedFactory.create_material_with_version(
            title="Facet_GroupB_Pub",
            uploaded_by=self.member,
            groups=[self.group_b],
            category=self.cat_ai,
            record_type="publication",
            file_name="facet3.pdf",
            file_bytes=make_pdf_bytes("facet3"),
            pub_kwargs={"publication_year": 2024, "authors": "FacetAuthor"},
        )

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Parent folder includes direct + descendant child folder
            by_parent_folder = _extract_home_titles(client.get("/", params={"folder": self.folder_parent.pk}).text)
            self.assertIn(m_parent_pdf.title, by_parent_folder)
            self.assertIn(m_child_txt.title, by_parent_folder)
            self.assertNotIn(m_group_b_pub.title, by_parent_folder)

            # Group + category + type=pdf (with and without leading dot) + record_type + uploader
            by_type_pdf = _extract_home_titles(client.get("/", params={"group": self.group_a.pk, "type": "pdf"}).text)
            self.assertIn(m_parent_pdf.title, by_type_pdf)
            self.assertNotIn(m_child_txt.title, by_type_pdf)

            by_dot_pdf = _extract_home_titles(client.get("/", params={"group": self.group_a.pk, "type": ".pdf"}).text)
            self.assertIn(m_parent_pdf.title, by_dot_pdf)
            self.assertNotIn(m_child_txt.title, by_dot_pdf)

            by_uploader = _extract_home_titles(
                client.get("/", params={"group": self.group_a.pk, "uploader": self.uploader_two.pk}).text
            )
            self.assertIn(m_child_txt.title, by_uploader)
            self.assertNotIn(m_parent_pdf.title, by_uploader)

            by_pub_type = _extract_home_titles(
                client.get("/", params={"group": self.group_b.pk, "record_type": "publication"}).text
            )
            self.assertIn(m_group_b_pub.title, by_pub_type)
            self.assertNotIn(m_parent_pdf.title, by_pub_type)

            by_category = _extract_home_titles(
                client.get("/", params={"group": self.group_b.pk, "category": self.cat_ai.pk}).text
            )
            self.assertIn(m_group_b_pub.title, by_category)
        finally:
            client.close()

    def test_f3_t1_publication_filters_on_home_and_publications(self) -> None:
        SeedFactory.create_material_with_version(
            title="Pub_Linked_Journal",
            uploaded_by=self.member,
            groups=[self.group_a],
            record_type="publication",
            file_name="linked.pdf",
            file_bytes=make_pdf_bytes("linked"),
            pub_kwargs={
                "authors": "Alice Researcher",
                "journal": self.journal_nature,
                "journal_name": "",
                "publication_year": 2024,
                "volume": "42",
                "issue": "7",
                "doi": "10.1038/linked-2024",
            },
        )
        SeedFactory.create_material_with_version(
            title="Pub_DateOnly_2023",
            uploaded_by=self.member,
            groups=[self.group_b],
            record_type="publication",
            file_name="dateonly.pdf",
            file_bytes=make_pdf_bytes("dateonly"),
            pub_kwargs={
                "authors": "Bob Scholar",
                "journal_name": "FreeText Journal of Systems",
                "publication_year": None,
                "publication_date": date(2023, 5, 1),
                "volume": "8",
                "issue": "2",
                "doi": "10.5555/dateonly-2023",
            },
        )

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Home publication filters
            self.assertEqual(
                _extract_home_titles(client.get("/", params={"author": "Alice Researcher"}).text),
                ["Pub_Linked_Journal"],
            )
            self.assertEqual(
                _extract_home_titles(client.get("/", params={"journal": "Nature Communications"}).text),
                ["Pub_Linked_Journal"],
            )
            self.assertEqual(
                _extract_home_titles(client.get("/", params={"journal": "FreeText Journal"}).text),
                ["Pub_DateOnly_2023"],
            )
            self.assertEqual(
                _extract_home_titles(client.get("/", params={"year": "2023"}).text),
                ["Pub_DateOnly_2023"],
            )
            self.assertEqual(
                _extract_home_titles(client.get("/", params={"volume": "42", "issue": "7"}).text),
                ["Pub_Linked_Journal"],
            )
            self.assertEqual(
                _extract_home_titles(client.get("/", params={"doi": "10.5555/dateonly-2023"}).text),
                ["Pub_DateOnly_2023"],
            )

            # /publications/ filters + accessible vs inaccessible group
            pubs_year = _extract_pub_titles(client.get("/publications/", params={"year": "2023"}).text)
            self.assertEqual(pubs_year, ["Pub_DateOnly_2023"])

            pubs_grp_a = _extract_pub_titles(client.get("/publications/", params={"group": self.group_a.pk}).text)
            self.assertIn("Pub_Linked_Journal", pubs_grp_a)
            self.assertNotIn("Pub_DateOnly_2023", pubs_grp_a)

            pubs_hidden = client.get(
                "/publications/",
                params={"group": self.hidden_group.pk},
                allow_redirects=False,
            )
            self.assertEqual(pubs_hidden.status_code, 404)
        finally:
            client.close()

    def test_f3_t1_sorting_options_on_home(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            u = SeedFactory.create_user("f3_sort_user", must_change_password=False)
            g = SeedFactory.create_group("F3 Sort Group", members=[u], managers=[u])
            base_time = timezone.now() - timedelta(days=10)

            m_old_created_new_doc, _ = SeedFactory.create_material_with_version(
                title="Sort_OldCreated_NewDoc",
                uploaded_by=u,
                groups=[g],
                document_date=date(2025, 12, 1),
            )
            m_mid_created_mid_doc, _ = SeedFactory.create_material_with_version(
                title="Sort_MidCreated_MidDoc",
                uploaded_by=u,
                groups=[g],
                record_type="publication",
                pub_kwargs={"publication_date": date(2024, 6, 1), "publication_year": 2024},
            )
            m_new_created_old_doc, _ = SeedFactory.create_material_with_version(
                title="Sort_NewCreated_OldDoc",
                uploaded_by=u,
                groups=[g],
                document_date=date(2023, 1, 1),
            )

            Material.objects.filter(pk=m_old_created_new_doc.pk).update(created_at=base_time)
            Material.objects.filter(pk=m_mid_created_mid_doc.pk).update(created_at=base_time + timedelta(days=2))
            Material.objects.filter(pk=m_new_created_old_doc.pk).update(created_at=base_time + timedelta(days=5))

            client = srv.make_client()
            try:
                client.login(u.username, DEFAULT_E2E_PASSWORD, expect_success=True)
                self.assertEqual(
                    _extract_home_titles(client.get("/", params={"sort": "-created_at"}).text),
                    ["Sort_NewCreated_OldDoc", "Sort_MidCreated_MidDoc", "Sort_OldCreated_NewDoc"],
                )
                self.assertEqual(
                    _extract_home_titles(client.get("/", params={"sort": "created_at"}).text),
                    ["Sort_OldCreated_NewDoc", "Sort_MidCreated_MidDoc", "Sort_NewCreated_OldDoc"],
                )
                self.assertEqual(
                    _extract_home_titles(client.get("/", params={"sort": "-document_date"}).text),
                    ["Sort_OldCreated_NewDoc", "Sort_MidCreated_MidDoc", "Sort_NewCreated_OldDoc"],
                )
                self.assertEqual(
                    _extract_home_titles(client.get("/", params={"sort": "document_date"}).text),
                    ["Sort_NewCreated_OldDoc", "Sort_MidCreated_MidDoc", "Sort_OldCreated_NewDoc"],
                )
            finally:
                client.close()

    def test_f3_t1_publications_export_csv_xlsx_bib(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            u = SeedFactory.create_user("f3_exp_user", must_change_password=False)
            hu = SeedFactory.create_user("f3_exp_hidden", must_change_password=False)
            g = SeedFactory.create_group("F3 Export Group", members=[u], managers=[u])
            hg = SeedFactory.create_group("F3 Hidden Export Group", members=[hu], managers=[hu])
            j = SeedFactory.create_journal("IEEE Transactions on Test", abbreviation="IEEE Trans Test")

            SeedFactory.create_material_with_version(
                title="Visible Export Paper One",
                uploaded_by=u,
                groups=[g],
                record_type="publication",
                file_name="p1.pdf",
                file_bytes=make_pdf_bytes("p1"),
                pub_kwargs={
                    "authors": "Zhang, Wei",
                    "journal": j,
                    "publication_year": 2025,
                    "publication_month": 8,
                    "volume": "10",
                    "issue": "2",
                    "pages": "1-12",
                    "doi": "10.1109/exp.1",
                    "url": "https://example.org/p1",
                },
            )
            SeedFactory.create_material_with_version(
                title="Visible Export Paper Two",
                uploaded_by=u,
                groups=[g],
                record_type="publication",
                file_name="p2.pdf",
                file_bytes=make_pdf_bytes("p2"),
                pub_kwargs={
                    "authors": "Li, Hua",
                    "journal_name": "Open Systems Letters",
                    "publication_year": 2025,
                    "doi": "10.1109/exp.2",
                },
            )
            SeedFactory.create_material_with_version(
                title="Secret Hidden Export Paper",
                uploaded_by=hu,
                groups=[hg],
                record_type="publication",
                file_name="p3.pdf",
                file_bytes=make_pdf_bytes("p3"),
                pub_kwargs={"authors": "Secret", "publication_year": 2025, "doi": "10.1109/secret"},
            )

            client = srv.make_client()
            try:
                client.login(u.username, DEFAULT_E2E_PASSWORD, expect_success=True)

                # CSV export
                csv_resp = client.get("/publications/", params={"year": "2025", "format": "csv"}, allow_redirects=False)
                self.assertEqual(csv_resp.status_code, 200)
                self.assertTrue(csv_resp.headers.get("Content-Type", "").startswith("text/csv"))
                self.assertIn("no-store", csv_resp.headers.get("Cache-Control", "").lower())
                self.assertEqual(csv_resp.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertIn("publications.csv", csv_resp.headers.get("Content-Disposition", ""))
                raw_csv = csv_resp.content.decode("utf-8")
                self.assertTrue(raw_csv.startswith("\ufeff"))
                rows = list(csv.reader(io.StringIO(raw_csv.lstrip("\ufeff"))))
                self.assertEqual(
                    rows[0],
                    [
                        "标题",
                        "作者",
                        "署名角色",
                        "通讯作者",
                        "发表年份",
                        "发表月份",
                        "发表日期",
                        "期刊/来源",
                        "期刊缩写",
                        "卷",
                        "期",
                        "页码",
                        "DOI",
                        "链接",
                        "项目组",
                    ],
                )
                titles_csv = [r[0] for r in rows[1:]]
                self.assertEqual(sorted(titles_csv), ["Visible Export Paper One", "Visible Export Paper Two"])

                # XLSX export
                xlsx_resp = client.get(
                    "/publications/", params={"year": "2025", "format": "xlsx"}, allow_redirects=False
                )
                self.assertEqual(xlsx_resp.status_code, 200)
                self.assertEqual(
                    xlsx_resp.headers.get("Content-Type"),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
                with zipfile.ZipFile(io.BytesIO(xlsx_resp.content)) as zf:
                    names = set(zf.namelist())
                    self.assertIn("xl/workbook.xml", names)
                    self.assertIn("xl/worksheets/sheet1.xml", names)
                    sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                    self.assertIn('t="inlineStr"', sheet_xml)
                    self.assertNotIn("<f>", sheet_xml)
                    self.assertIn("Visible Export Paper One", sheet_xml)
                    self.assertIn("Visible Export Paper Two", sheet_xml)
                    self.assertNotIn("Secret Hidden Export Paper", sheet_xml)
                    ET.fromstring(sheet_xml)

                # BibTeX export
                bib_resp = client.get("/publications/", params={"year": "2025", "format": "bib"}, allow_redirects=False)
                self.assertEqual(bib_resp.status_code, 200)
                self.assertTrue(bib_resp.headers.get("Content-Type", "").startswith("application/x-bibtex"))
                bib_lib = bibtexparser.parse_string(bib_resp.content.decode("utf-8"))
                self.assertEqual(len(bib_lib.entries), 2)
                bib_titles = sorted(e.fields_dict["title"].value for e in bib_lib.entries)
                self.assertEqual(bib_titles, ["Visible Export Paper One", "Visible Export Paper Two"])
            finally:
                client.close()

    # ------------------------------------------------------------------
    # Tier 2: Boundary Value Analysis & Error Paths (5)
    # ------------------------------------------------------------------

    def test_f3_t2_document_date_nulls_last_parity(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            u = SeedFactory.create_user("f3_nulls_user", must_change_password=False)
            g = SeedFactory.create_group("F3 Nulls Group", members=[u], managers=[u])
            base_time = timezone.now() - timedelta(days=5)

            m_dated, _ = SeedFactory.create_material_with_version(
                title="Dated_Material_2024",
                uploaded_by=u,
                groups=[g],
                document_date=date(2024, 6, 1),
            )
            p_dated, _ = SeedFactory.create_material_with_version(
                title="Dated_Pub_2023",
                uploaded_by=u,
                groups=[g],
                record_type="publication",
                pub_kwargs={"publication_date": date(2023, 8, 15), "publication_year": 2023},
            )
            m_undated, _ = SeedFactory.create_material_with_version(
                title="Undated_Material_Older",
                uploaded_by=u,
                groups=[g],
                document_date=None,
            )
            p_undated, _ = SeedFactory.create_material_with_version(
                title="Undated_Pub_Newer",
                uploaded_by=u,
                groups=[g],
                record_type="publication",
                pub_kwargs={"publication_date": None, "publication_year": 2025},
            )

            Material.objects.filter(pk=m_undated.pk).update(created_at=base_time + timedelta(hours=1))
            Material.objects.filter(pk=p_undated.pk).update(created_at=base_time + timedelta(hours=3))

            client = srv.make_client()
            try:
                client.login(u.username, DEFAULT_E2E_PASSWORD, expect_success=True)
                desc_titles = _extract_home_titles(client.get("/", params={"sort": "-document_date"}).text)
                self.assertEqual(
                    desc_titles,
                    ["Dated_Material_2024", "Dated_Pub_2023", "Undated_Pub_Newer", "Undated_Material_Older"],
                )
                asc_titles = _extract_home_titles(client.get("/", params={"sort": "document_date"}).text)
                self.assertEqual(
                    asc_titles,
                    ["Dated_Pub_2023", "Dated_Material_2024", "Undated_Pub_Newer", "Undated_Material_Older"],
                )
            finally:
                client.close()

    def test_f3_t2_record_type_gating_on_preserved_publication_metadata(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            u = SeedFactory.create_user("f3_gate_user", must_change_password=False)
            g = SeedFactory.create_group("F3 Gate Group", members=[u], managers=[u])

            dated_mat, _ = SeedFactory.create_material_with_version(
                title="Reference_Dated_Material",
                uploaded_by=u,
                groups=[g],
                document_date=date(2020, 1, 1),
            )
            toggled, _ = SeedFactory.create_material_with_version(
                title="Toggled_Ghost_Record",
                uploaded_by=u,
                groups=[g],
                record_type="publication",
                file_name="ghost.pdf",
                file_bytes=make_pdf_bytes("ghost"),
                pub_kwargs={
                    "authors": "GhostAuthorToken",
                    "journal_name": "GhostJournalToken",
                    "publication_year": 2022,
                    "publication_date": date(2022, 5, 1),
                    "volume": "99",
                    "issue": "8",
                    "doi": "10.9999/ghost-token",
                },
            )

            client = srv.make_client()
            try:
                client.login(u.username, DEFAULT_E2E_PASSWORD, expect_success=True)

                # Toggle record_type from publication -> material via /materials/<id>/edit/
                client.get(f"/materials/{toggled.pk}/edit/")
                edit_resp = client.post(
                    f"/materials/{toggled.pk}/edit/",
                    data={
                        "record_type": "material",
                        "title": "Toggled_Ghost_Record",
                        "description": "",
                        "tags": "",
                        "document_date": "",
                        "groups": [str(g.pk)],
                    },
                    allow_redirects=False,
                )
                self.assertEqual(edit_resp.status_code, 302)

                # PublicationMetadata row is preserved in DB, while record_type is now material
                toggled.refresh_from_db()
                self.assertEqual(toggled.record_type, Material.RecordType.MATERIAL)
                self.assertTrue(PublicationMetadata.objects.filter(material=toggled).exists())

                # Every publication filter and keyword search for ghost metadata must exclude it
                for params in (
                    {"author": "GhostAuthorToken"},
                    {"journal": "GhostJournalToken"},
                    {"year": "2022"},
                    {"volume": "99"},
                    {"issue": "8"},
                    {"doi": "10.9999/ghost-token"},
                    {"q": "GhostAuthorToken"},
                    {"document_after": "2022-01-01", "document_before": "2022-12-31"},
                ):
                    resp = client.get("/", params=params, allow_redirects=False)
                    self.assertEqual(resp.status_code, 200)
                    self.assertIn("资料检索", resp.text)
                    titles = _extract_home_titles(resp.text)
                    self.assertNotIn("Toggled_Ghost_Record", titles, f"Leaked preserved pub metadata for {params!r}")

                pubs_resp = client.get("/publications/", allow_redirects=False)
                self.assertEqual(pubs_resp.status_code, 200)
                self.assertNotIn("/login/", pubs_resp.url)
                self.assertNotIn("Toggled_Ghost_Record", _extract_pub_titles(pubs_resp.text))

                # Sorting by -document_date must treat toggled material as undated (after dated_mat)
                sorted_resp = client.get("/", params={"sort": "-document_date"}, allow_redirects=False)
                self.assertEqual(sorted_resp.status_code, 200)
                sorted_titles = _extract_home_titles(sorted_resp.text)
                self.assertEqual(sorted_titles, ["Reference_Dated_Material", "Toggled_Ghost_Record"])
            finally:
                client.close()

    def test_f3_t2_invalid_non_ascii_int64_overflow_query_params(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            bad_home_queries = [
                {"year": "99999"},
                {"year": "0"},
                {"year": "-2024"},
                {"year": "\u0663"},
                {"uploader": "99999999999999999999"},
                {"uploader": "2147483648"},
                {"category": "99999999999999999999"},
                {"group": "99999999999999999999"},
                {"collection": "99999999999999999999"},
                {"after": "2024-02-30", "before": "not-a-date"},
                {"document_after": "0000-00-00", "document_before": "2025-13-01"},
                {"sort": "invalid_col"},
                {"page": "0"},
                {"page": "abc"},
                {"page": "999"},
            ]
            for params in bad_home_queries:
                resp = client.get("/", params=params, allow_redirects=False)
                self.assertEqual(resp.status_code, 200, f"Unexpected status for {params!r}")
                self.assertIn("资料检索", resp.text)

            for bad_folder in ("abc", "\u00b2", str(self.hidden_folder.pk)):
                resp = client.get("/", params={"folder": bad_folder}, allow_redirects=False)
                self.assertEqual(resp.status_code, 200)
                self.assertIn("请重新选择", resp.text)
                self.assertEqual(_extract_home_titles(resp.text), [])
                self.assertNotIn("F3_Secret_Dir", resp.text)

            for params in (
                {"year": "99999"},
                {"year": "\u0663"},
                {"group": "99999999999999999999"},
                {"page": "abc"},
            ):
                resp = client.get("/publications/", params=params, allow_redirects=False)
                self.assertEqual(resp.status_code, 200)
                self.assertNotIn("/login/", resp.url)

            self.assertEqual(
                client.get(
                    "/publications/",
                    params={"group": str(self.hidden_group.pk)},
                    allow_redirects=False,
                ).status_code,
                404,
            )
        finally:
            client.close()

    def test_f3_t2_csv_formula_injection_escaping_and_xlsx_control_chars(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            u = SeedFactory.create_user("f3_csv_sec_user", must_change_password=False)
            g = SeedFactory.create_group("F3 Sec Export", members=[u], managers=[u])
            SeedFactory.create_material_with_version(
                title='=HYPERLINK("https://evil","click")\x01',
                uploaded_by=u,
                groups=[g],
                record_type="publication",
                file_name="formula.pdf",
                file_bytes=make_pdf_bytes("formula"),
                pub_kwargs={
                    "authors": "+cmd|'/C calc'!A0",
                    "journal_name": "-1+1 \\{Journal\\}",
                    "publication_year": 2025,
                    "volume": "@SUM(A1)",
                    "issue": "\t=1",
                    "pages": "1--10\r\n} @evil{x",
                    "doi": " =2",
                },
            )

            client = srv.make_client()
            try:
                client.login(u.username, DEFAULT_E2E_PASSWORD, expect_success=True)

                # CSV formula injection escaping
                csv_resp = client.get("/publications/", params={"format": "csv"}, allow_redirects=False)
                self.assertEqual(csv_resp.status_code, 200)
                rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8").lstrip("\ufeff"))))
                col_idx = {col: i for i, col in enumerate(rows[0])}
                data_row = rows[1]
                self.assertTrue(data_row[col_idx["标题"]].startswith("'="))
                self.assertTrue(data_row[col_idx["作者"]].startswith("'+"))
                self.assertTrue(data_row[col_idx["期刊/来源"]].startswith("'-"))
                self.assertTrue(data_row[col_idx["卷"]].startswith("'@"))
                self.assertTrue(data_row[col_idx["期"]].startswith("'\t"))
                self.assertTrue(data_row[col_idx["DOI"]].startswith("' =2"))

                # XLSX valid inlineStr XML with control chars stripped and no <f> formula nodes
                xlsx_resp = client.get("/publications/", params={"format": "xlsx"}, allow_redirects=False)
                self.assertEqual(xlsx_resp.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(xlsx_resp.content)) as zf:
                    sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                    self.assertNotIn("\x01", sheet_xml)
                    self.assertNotIn("<f>", sheet_xml)
                    root = ET.fromstring(sheet_xml)
                    self.assertTrue(root.tag.endswith("worksheet"))

                # BibTeX backslash, brace, and newline escaping
                bib_resp = client.get("/publications/", params={"format": "bib"}, allow_redirects=False)
                self.assertEqual(bib_resp.status_code, 200)
                bib_text = bib_resp.content.decode("utf-8")
                self.assertIn(r"\textbackslash{}", bib_text)
                self.assertIn(r"\{", bib_text)
                self.assertIn(r"\}", bib_text)
                self.assertIn(r"journal = {-1+1 \textbackslash{}\{Journal\textbackslash{}\}}", bib_text)
                self.assertIn("  pages = {1--10  \\} @evil\\{x},", bib_text.splitlines())
                bib_lib = bibtexparser.parse_string(bib_text)
                self.assertEqual(len(bib_lib.entries), 1)
                self.assertEqual(len(bib_lib.failed_blocks), 0)
            finally:
                client.close()

    def test_f3_t2_pagination_boundary_21_items(self) -> None:
        with LiveE2EServer(isolated=True) as srv:
            u = SeedFactory.create_user("f3_page_user", must_change_password=False)
            g = SeedFactory.create_group("F3 Page Group", members=[u], managers=[u])
            for i in range(21):
                SeedFactory.create_material_with_version(
                    title=f"PagePub_{i:02d}",
                    uploaded_by=u,
                    groups=[g],
                    record_type="publication",
                    file_name=f"page_{i:02d}.pdf",
                    file_bytes=make_pdf_bytes(f"p{i}"),
                    pub_kwargs={"authors": f"Author {i}", "publication_year": 2025},
                )

            client = srv.make_client()
            try:
                client.login(u.username, DEFAULT_E2E_PASSWORD, expect_success=True)

                # Home pagination (20 per page)
                h_p1 = client.get("/", params={"page": "1"}, allow_redirects=False)
                self.assertEqual(h_p1.status_code, 200)
                self.assertEqual(len(_extract_home_titles(h_p1.text)), 20)
                self.assertIn("第 1 / 2 页", h_p1.text)
                self.assertIn("下一页", h_p1.text)

                h_p2 = client.get("/", params={"page": "2"}, allow_redirects=False)
                self.assertEqual(h_p2.status_code, 200)
                self.assertEqual(len(_extract_home_titles(h_p2.text)), 1)
                self.assertIn("第 2 / 2 页", h_p2.text)
                self.assertIn("上一页", h_p2.text)

                for page_param, expected_count in (("abc", 20), ("0", 1), ("999", 1)):
                    resp = client.get("/", params={"page": page_param}, allow_redirects=False)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(len(_extract_home_titles(resp.text)), expected_count)

                # /publications/ pagination (20 per page)
                p_p1 = client.get("/publications/", params={"page": "1"}, allow_redirects=False)
                self.assertEqual(p_p1.status_code, 200)
                self.assertEqual(len(_extract_pub_titles(p_p1.text)), 20)
                self.assertIn("第 1 / 2 页", p_p1.text)

                p_p2 = client.get("/publications/", params={"page": "2"}, allow_redirects=False)
                self.assertEqual(p_p2.status_code, 200)
                self.assertEqual(len(_extract_pub_titles(p_p2.text)), 1)
                self.assertIn("第 2 / 2 页", p_p2.text)

                for page_param, expected_count in (("abc", 20), ("999", 1)):
                    resp = client.get("/publications/", params={"page": page_param}, allow_redirects=False)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(len(_extract_pub_titles(resp.text)), expected_count)
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
