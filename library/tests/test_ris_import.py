from datetime import date
import re

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Journal,
    Material,
    PublicationMetadata,
    UserAccountState,
)
from library.services.bib_import import prepare_bibtex_preview_entries
from library.services.bibliography import (
    detect_bibliography_format,
    is_ris_text,
    parse_author_list,
    parse_bibliography_batch,
    parse_bibliography_entry,
    parse_ris_entries,
    parse_ris_text,
)

User = get_user_model()


class RisParserUnitTests(TestCase):
    def test_is_ris_text_and_detect_format(self):
        ris_sample = "TY  - JOUR\nTI  - Sample Title\nAU  - Zhang, Ming\nPY  - 2024\nER  - \n"
        self.assertTrue(is_ris_text(ris_sample))
        self.assertEqual(detect_bibliography_format(ris_sample), "ris")

        bom_crlf_ris = "\ufeffTY  - CONF\r\nTI  - Conf Paper\r\nER  -\r\n"
        self.assertTrue(is_ris_text(bom_crlf_ris))
        self.assertEqual(detect_bibliography_format(bom_crlf_ris), "ris")

        header_ris = "# Exported from DB\nProvider: Academic\n\nTY  - JOUR\nTI  - With Header\nER  - "
        self.assertTrue(is_ris_text(header_ris))

        bib_with_ris_like_abstract = (
            "@article{k1,\n  title={Demo},\n  abstract={Contains TY  - JOUR inside text},\n  year={2024}\n}"
        )
        self.assertFalse(is_ris_text(bib_with_ris_like_abstract))
        self.assertEqual(detect_bibliography_format(bib_with_ris_like_abstract, filename="refs.ris"), "bibtex")

        self.assertFalse(is_ris_text("not-bibtex-or-ris"))
        self.assertFalse(is_ris_text(""))
        self.assertEqual(detect_bibliography_format("TI  - Partial", filename="sample.ris"), "ris")

    def test_parse_ris_single_and_type_mappings(self):
        type_cases = [
            ("JOUR", "article"),
            ("CONF", "inproceedings"),
            ("CPAPER", "inproceedings"),
            ("BOOK", "book"),
            ("CHAP", "incollection"),
            ("THES", "phdthesis"),
            ("RPRT", "techreport"),
            ("PAT", "patent"),
            ("ELEC", "online"),
            ("UNKN", "misc"),
        ]
        for ris_ty, expected_type in type_cases:
            raw = f"TY  - {ris_ty}\nTI  - Type Test {ris_ty}\nAU  - Doe, Jane\nPY  - 2025\nER  -\n"
            parsed = parse_ris_text(raw)
            self.assertEqual(parsed["entry_type"], expected_type, f"Failed for {ris_ty}")

    def test_parse_ris_tags_dates_pages_multiline_and_authors(self):
        raw = (
            "\ufeffTY  - JOUR\r\n"
            "T1  - Deep Learning for Autonomous\r\n"
            "  UAV Path Planning\r\n"
            "A1  - Peng, Chao\r\n"
            "A1  - Liu,\r\n"
            "  Hai-Lin\r\n"
            "A1  - Goodman, Erik D.\r\n"
            "JF  - IEEE Transactions on Evolutionary Computation\r\n"
            "JA  - IEEE TEVC\r\n"
            "Y1  - 2024/01/15/\r\n"
            "VL  - 28\r\n"
            "IS  - 3\r\n"
            "SP  - 101\r\n"
            "EP  - 115\r\n"
            "SN  - 1089-778X (Print)\r\n"
            "DO  - 10.1109/TEVC.2024.0001\r\n"
            "UR  - https://ieeexplore.ieee.org/document/10001\r\n"
            "PB  - IEEE\r\n"
            "ID  - peng2024uav\r\n"
            "AB  - First line of abstract.\r\n"
            "  Second line continues cleanly.\r\n"
            "KW  - UAV\r\n"
            "KW  - Path Planning\r\n"
            "ER  - \r\n"
        )
        parsed = parse_ris_text(raw)
        self.assertEqual(parsed["entry_type"], "article")
        self.assertEqual(parsed["title"], "Deep Learning for Autonomous UAV Path Planning")
        self.assertEqual(parsed["authors"], "Peng, Chao and Liu, Hai-Lin and Goodman, Erik D.")
        self.assertEqual(parse_author_list(parsed["authors"]), ["Peng, Chao", "Liu, Hai-Lin", "Goodman, Erik D."])
        self.assertEqual(parsed["journal_name"], "IEEE Transactions on Evolutionary Computation")
        self.assertEqual(parsed["journal_abbreviation"], "IEEE TEVC")
        self.assertEqual(parsed["publication_year"], 2024)
        self.assertEqual(parsed["publication_month"], 1)
        self.assertEqual(parsed["publication_day"], 15)
        self.assertEqual(parsed["publication_date"], date(2024, 1, 15))
        self.assertEqual(parsed["volume"], "28")
        self.assertEqual(parsed["issue"], "3")
        self.assertEqual(parsed["pages"], "101-115")
        self.assertEqual(parsed["issn"], "1089-778X")
        self.assertEqual(parsed["doi"], "10.1109/TEVC.2024.0001")
        self.assertEqual(parsed["url"], "https://ieeexplore.ieee.org/document/10001")
        self.assertEqual(parsed["publisher"], "IEEE")
        self.assertEqual(parsed["citation_key"], "peng2024uav")
        self.assertEqual(parsed["abstract"], "First line of abstract. Second line continues cleanly.")
        self.assertEqual(parsed["keywords"], "UAV, Path Planning")
        self.assertEqual(parsed["warnings"], [])

    def test_parse_ris_date_and_page_edge_cases(self):
        # Month-only, named month, invalid day fallback, single page, equal SP/EP, L2 fallback, N2 fallback
        raw = (
            "TY  - CONF\n"
            "TI  - Edge Case Conference Paper\n"
            "AU  - Alice Chen\n"
            "T2  - Proceedings of ICRA 2024\n"
            "PY  - 2024///\n"
            "DA  - 2024/Sep/31\n"
            "SP  - 42\n"
            "EP  - 42\n"
            "L2  - https://example.org/icra42\n"
            "N2  - Fallback abstract via N2.\n"
            "ER  -\n"
            "\n"
            "TY  - RPRT\n"
            "TI  - Report Without ER\n"
            "AU  - Bob Li\n"
            "Y1  - Spring 2023\n"
            "SP  - 77\n"
            "PB  - National Lab\n"
        )
        batch = parse_ris_entries(raw)
        self.assertEqual(batch["failed_count"], 0)
        self.assertEqual(len(batch["entries"]), 2)

        first = batch["entries"][0]
        self.assertEqual(first["entry_type"], "inproceedings")
        self.assertEqual(first["booktitle"], "Proceedings of ICRA 2024")
        self.assertEqual(first["journal_name"], "Proceedings of ICRA 2024")
        self.assertEqual(first["publication_year"], 2024)
        self.assertEqual(first["publication_month"], 9)
        self.assertIsNone(first["publication_date"])
        self.assertEqual(first["pages"], "42")
        self.assertEqual(first["url"], "https://example.org/icra42")
        self.assertEqual(first["abstract"], "Fallback abstract via N2.")

        second = batch["entries"][1]
        self.assertEqual(second["entry_type"], "techreport")
        self.assertEqual(second["publication_year"], 2023)
        self.assertEqual(second["institution"], "National Lab")
        self.assertEqual(second["pages"], "77")
        self.assertIn("TY  - RPRT", second["bibtex_raw"])

    def test_parse_ris_batch_errors_and_consecutive_ty(self):
        with self.assertRaises(ValueError):
            parse_ris_text("")
        with self.assertRaises(ValueError):
            parse_ris_entries("Just some random text without RIS tags.")

        # Two consecutive TY records without ER between them, plus an orphan block
        multi = (
            "orphan line 1\n"
            "orphan line 2\n\n"
            "TY  - JOUR\nTI  - First\nAU  - A\nJO  - J1\nPY  - 2024\n"
            "TY  - JOUR\nTI  - Second\nAU  - B\nJO  - J2\nPY  - 2025\nER  -\n"
        )
        batch = parse_ris_entries(multi)
        self.assertEqual(batch["failed_count"], 1)
        self.assertEqual(len(batch["entries"]), 2)
        self.assertEqual(batch["entries"][0]["title"], "First")
        self.assertEqual(batch["entries"][1]["title"], "Second")

        single = parse_ris_text(multi)
        self.assertTrue(any("2 条 RIS" in w for w in single["warnings"]))

        with self.assertRaises(ValueError):
            parse_ris_entries(multi, max_entries=1)

        # Unified auto-dispatch helpers
        bib_res = parse_bibliography_batch("@article{k, title={Bib}, year={2024}}")
        self.assertEqual(bib_res["entries"][0]["title"], "Bib")
        ris_res = parse_bibliography_entry("TY  - JOUR\nTI  - Ris\nPY  - 2024\nER  -")
        self.assertEqual(ris_res["title"], "Ris")


class RisImportWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(username="ris_mgr", password="Password123!")
        UserAccountState.objects.create(user=cls.manager, must_change_password=False)
        cls.group = ArchiveGroup.objects.create(
            name="RIS Import Group",
            is_public=False,
            publication_author_rules={"first_authors": ["Alice Chen"], "corresponding_authors": ["Bob Li"]},
        )
        cls.group.members.add(cls.manager)
        cls.group.managers.add(cls.manager)
        cls.folder = Folder.objects.create(name="RIS Folder", group=cls.group, created_by=cls.manager)
        cls.journal = Journal.objects.create(
            name="IEEE Transactions on Evolutionary Computation",
            abbreviation="IEEE TEVC",
            issn="1089-778X",
        )
        cls.existing_pub = Material.objects.create(
            title="Already Imported Paper",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=cls.manager,
        )
        cls.existing_pub.groups.add(cls.group)
        PublicationMetadata.objects.create(
            material=cls.existing_pub,
            authors="Zhang, Ming",
            publication_year=2023,
            doi="10.1109/EXISTING.2023",
        )

    def test_prepare_preview_matches_journal_by_issn_and_detects_duplicates(self):
        ris_text = (
            "TY  - JOUR\n"
            "TI  - Duplicate DOI Entry\n"
            "AU  - Zhang, Ming\n"
            "JO  - Unknown Journal Name\n"
            "SN  - 1089-778X\n"
            "PY  - 2023/06/01/\n"
            "DO  - https://doi.org/10.1109/existing.2023\n"
            "ER  -\n"
            "TY  - JOUR\n"
            "TI  - Fresh RIS Paper\n"
            "AU  - Alice Chen\n"
            "AU  - Bob Li\n"
            "JO  - Some Alias Journal\n"
            "SN  - 1089-778X\n"
            "PY  - 2025/04/12/\n"
            "ER  -\n"
        )
        batch = prepare_bibtex_preview_entries(ris_text, user=self.manager, filename="refs.ris")
        self.assertEqual(len(batch["entries"]), 2)
        self.assertTrue(batch["entries"][0]["has_duplicate"])
        self.assertFalse(batch["entries"][1]["has_duplicate"])
        self.assertTrue(batch["entries"][1]["journal_matched"])
        self.assertEqual(batch["entries"][1]["journal_id"], self.journal.pk)
        self.assertEqual(batch["entries"][1]["journal_name"], "Some Alias Journal")

    def test_web_upload_ris_file_and_paste_confirm_flow_and_csp(self):
        self.client.force_login(self.manager)
        imp_url = reverse("publications_import_bib")

        # 1. GET upload page: verify accept=".bib,.ris..." and Strict CSP
        get_resp = self.client.get(imp_url)
        self.assertEqual(get_resp.status_code, 200)
        get_html = get_resp.content.decode("utf-8")
        self.assertIn(".ris", get_html)
        self.assertIn('accept=".bib,.ris,text/plain"', get_html)
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", get_html, re.IGNORECASE))
        self.assertIsNone(re.search(r"\sstyle\s*=", get_html, re.IGNORECASE))

        # 2. Preview via uploaded .ris file (with duplicate + fresh entry)
        ris_bytes = (
            b"\xef\xbb\xbfTY  - JOUR\r\n"
            b"TI  - Already Imported Paper\r\n"
            b"AU  - Zhang, Ming\r\n"
            b"PY  - 2023\r\n"
            b"DO  - 10.1109/EXISTING.2023\r\n"
            b"ER  - \r\n"
            b"TY  - CONF\r\n"
            b"TI  - RIS Multi-Robot Coordination\r\n"
            b"AU  - Alice Chen\r\n"
            b"AU  - Bob Li\r\n"
            b"T2  - IEEE International Conference on Robotics and Automation\r\n"
            b"Y1  - 2025/05/19/\r\n"
            b"VL  - 12\r\n"
            b"IS  - 2\r\n"
            b"SP  - 200\r\n"
            b"EP  - 215\r\n"
            b"SN  - 1089-778X\r\n"
            b"DO  - 10.1109/ICRA.2025.12345\r\n"
            b"UR  - https://example.org/icra2025\r\n"
            b"PB  - IEEE\r\n"
            b"ID  - chen2025multi\r\n"
            b"AB  - RIS abstract line 1.\r\n"
            b"  RIS abstract line 2.\r\n"
            b"KW  - Multi-Robot\r\n"
            b"KW  - Coordination\r\n"
            b"ER  - \r\n"
        )
        prev_resp = self.client.post(
            imp_url,
            {
                "step": "preview",
                "groups": [str(self.group.pk)],
                "bib_file": SimpleUploadedFile(
                    "references.ris", ris_bytes, content_type="application/x-research-info-systems"
                ),
            },
        )
        self.assertEqual(prev_resp.status_code, 200)
        prev_html = prev_resp.content.decode("utf-8")
        self.assertIn("DOI 与已有成果重复", prev_html)
        self.assertIn("RIS Multi-Robot Coordination", prev_html)
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", prev_html, re.IGNORECASE))
        self.assertIsNone(re.search(r"\sstyle\s*=", prev_html, re.IGNORECASE))

        entries = prev_resp.context["entries"]
        self.assertEqual(len(entries), 2)
        self.assertTrue(entries[0]["has_duplicate"])
        self.assertFalse(entries[1]["has_duplicate"])
        self.assertEqual(entries[1]["author_role"], "first_corresponding")

        # 3. Confirm entry #1 via standard HTML form POST (no JS required)
        e1 = entries[1]
        confirm_resp = self.client.post(
            imp_url,
            {
                "step": "confirm",
                "groups": [str(self.group.pk)],
                "folder_id": str(self.folder.pk),
                "entry_indices": ["0", "1"],
                "selected_entries": ["1"],
                "entry_0_title": entries[0]["title"],
                "entry_0_bibtex_raw": entries[0]["bibtex_raw"],
                "entry_1_title": e1["title"],
                "entry_1_authors": e1["authors"],
                "entry_1_author_role": e1["author_role"],
                "entry_1_journal_name": e1["journal_name"],
                "entry_1_publication_year": str(e1["publication_year"]),
                "entry_1_publication_month": str(e1["publication_month"]),
                "entry_1_publication_date": e1["publication_date"],
                "entry_1_volume": e1["volume"],
                "entry_1_issue": e1["issue"],
                "entry_1_pages": e1["pages"],
                "entry_1_doi": e1["doi"],
                "entry_1_url": e1["url"],
                "entry_1_citation_key": e1["citation_key"],
                "entry_1_bibtex_raw": e1["bibtex_raw"],
            },
        )
        self.assertEqual(confirm_resp.status_code, 302)
        created = Material.objects.get(title="RIS Multi-Robot Coordination")
        self.assertEqual(created.folder_id, self.folder.pk)
        self.assertEqual(created.description, "RIS abstract line 1. RIS abstract line 2.")
        self.assertIn("Multi-Robot", created.tags)
        self.assertIn("Coordination", created.tags)

        pub = created.publication
        self.assertEqual(pub.entry_type, "inproceedings")
        self.assertEqual(pub.authors, "Alice Chen and Bob Li")
        self.assertEqual(pub.author_role, "first_corresponding")
        self.assertEqual(pub.journal_id, self.journal.pk)
        self.assertEqual(pub.booktitle, "IEEE International Conference on Robotics and Automation")
        self.assertEqual(pub.publisher, "IEEE")
        self.assertEqual(pub.publication_year, 2025)
        self.assertEqual(pub.publication_month, 5)
        self.assertEqual(pub.publication_date, date(2025, 5, 19))
        self.assertEqual(pub.volume, "12")
        self.assertEqual(pub.issue, "2")
        self.assertEqual(pub.pages, "200-215")
        self.assertEqual(pub.doi, "10.1109/ICRA.2025.12345")
        self.assertEqual(pub.citation_key, "chen2025multi")
        self.assertIn("TY  - CONF", pub.bibtex_raw)
        self.assertTrue(AuditLog.objects.filter(action="publication.import_bib", object_id=str(created.pk)).exists())

    def test_web_paste_ris_text_oversized_file_and_parse_endpoint(self):
        self.client.force_login(self.manager)
        imp_url = reverse("publications_import_bib")

        # Paste RIS directly into bibtex_text
        pasted_ris = (
            "TY  - JOUR\n"
            "TI  - Pasted RIS Article\n"
            "AU  - Wang, Lin\n"
            "JO  - IEEE TEVC\n"
            "PY  - 2024/11/03/\n"
            "DO  - 10.1000/pasted-ris\n"
            "ER  - \n"
        )
        r_paste = self.client.post(
            imp_url,
            {"step": "preview", "groups": [str(self.group.pk)], "bibtex_text": pasted_ris},
        )
        self.assertEqual(r_paste.status_code, 200)
        self.assertEqual(len(r_paste.context["entries"]), 1)
        self.assertEqual(r_paste.context["entries"][0]["title"], "Pasted RIS Article")
        self.assertEqual(r_paste.context["entries"][0]["journal_id"], self.journal.pk)

        # Oversized .ris upload rejected cleanly
        oversized = SimpleUploadedFile("big.ris", b"TY  - JOUR\n" + b"A" * (2 * 1024 * 1024 + 10))
        r_big = self.client.post(imp_url, {"step": "preview", "bib_file": oversized})
        self.assertEqual(r_big.status_code, 200)
        self.assertTrue(any("2 MB" in err for err in r_big.context["errors"]))

        # /bibliography/parse/ supports RIS and still rejects invalid text
        parse_url = reverse("parse_bibtex")
        r_api = self.client.post(parse_url, {"bibtex": pasted_ris})
        self.assertEqual(r_api.status_code, 200)
        data = r_api.json()
        self.assertEqual(data["title"], "Pasted RIS Article")
        self.assertEqual(data["publication_date"], "2024-11-03")
        self.assertEqual(data["journal_id"], self.journal.pk)

        r_bad = self.client.post(parse_url, {"bibtex": "not-bibtex-and-not-ris"})
        self.assertEqual(r_bad.status_code, 400)
