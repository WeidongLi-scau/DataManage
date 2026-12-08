from datetime import date
import json
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from ..models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    Journal,
    Material,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    SavedFilter,
    UserAccountState,
)
from ..services.search import search_document, update_index_settings
from .test_phase3_scale import _assert_no_inline_csp_violations


class PublicationSearchAndRolesTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="pub_researcher",
            password="test-password-!2026",
            is_staff=True,
        )
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="智能优化组", is_public=True)
        self.group.members.add(self.user)
        self.folder = Folder.objects.create(group=self.group, name="论文", created_by=self.user)

        self.j_tevc = Journal.objects.create(
            name="IEEE Transactions on Evolutionary Computation",
            abbreviation="TEVC",
        )
        self.j_twc = Journal.objects.create(
            name="IEEE Transactions on Wireless Communications",
            abbreviation="TWC",
        )
        self.j_swevo = Journal.objects.create(
            name="Swarm and Evolutionary Computation",
            abbreviation="SWEVO",
        )
        self.j_jgis = Journal.objects.create(
            name="地球信息科学学报",
            abbreviation="JGIS",
        )

        # Paper 1: Last, First format, TEVC, First Author, 4 tags (tests no badge truncation!)
        self.m_tevc_first = self._make_pub(
            title="Strategy Selection in Dynamic CMOEA",
            tags="动态约束多目标优化,深度强化学习,策略选择,进化算法",
            authors="Peng, Chaoda and Liu, Hai-Lin and Huang, Han",
            journal=self.j_tevc,
            journal_name=self.j_tevc.name,
            year=2026,
            doi="10.1109/2026.0001",
            author_role="first",
            corresponding_authors="Han Huang",
        )

        # Paper 2: Last, First format, TWC, Corresponding Author
        self.m_twc_corr = self._make_pub(
            title="UAV-Enabled Multi-Source Data Fusion",
            tags="无人机,车联网",
            authors="Xie, Qiqi and Wu, Zexiong and Peng, Chaoda and Huang, Xumin",
            journal=self.j_twc,
            journal_name=self.j_twc.name,
            year=2026,
            doi="10.1109/2026.0002",
            author_role="corresponding",
            corresponding_authors="Chaoda Peng; Yuan Wu",
        )

        # Paper 3: First Last format (ScienceDirect), SWEVO, co-author only, journal_id=None fallback test
        self.m_swevo_co = self._make_pub(
            title="Prediction-Based Dynamic Optimization",
            tags="预测机制",
            authors="Yuanjun Chen and Chaoda Peng and Sheng-Hao Wu and Kay Chen Tan",
            journal=None,
            journal_name="Swarm and Evolutionary Computation",
            year=2025,
            doi="10.1016/j.example.2025.001",
            author_role="",
            corresponding_authors="Sheng-Hao Wu",
        )

        # Paper 4: First + Corresponding Author, TEVC
        self.m_tevc_both = self._make_pub(
            title="Unified Constraint Handling Framework",
            tags="约束处理",
            authors="Peng, Chaoda and Goodman, Erik D.",
            journal=self.j_tevc,
            journal_name=self.j_tevc.name,
            year=2024,
            doi="10.1109/2024.0004",
            author_role="first_corresponding",
            corresponding_authors="Chaoda Peng",
        )

        # Paper 5: Chinese authors, JGIS, Co-first author
        self.m_jgis_zh = self._make_pub(
            title="面向多无人机路径规划的多源启发式进化算法",
            tags="多无人机路径规划",
            authors="张文晖 and 程诗奋 and 彭超达 and 陆锋",
            journal=self.j_jgis,
            journal_name=self.j_jgis.name,
            year=2025,
            doi="10.12082/dqxxkx.2025.250350",
            author_role="co_first",
            corresponding_authors="程诗奋",
        )

        self.token_obj, self.raw_token = PersonalAccessToken.create_token(
            user=self.user,
            name="pub-test-token",
            scopes=["read", "write"],
        )

    def _make_pub(
        self,
        *,
        title,
        tags,
        authors,
        journal,
        journal_name,
        year,
        doi="",
        author_role="",
        corresponding_authors="",
    ):
        mat = Material.objects.create(
            title=title,
            tags=tags,
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.user,
            folder=self.folder,
        )
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name=f"paper_{mat.pk}.pdf",
            extension=".pdf",
            content_type="application/pdf",
            file_size=1024,
            sha256=f"{mat.pk:064x}",
            created_by=self.user,
            status=MaterialVersion.Status.READY,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        PublicationMetadata.objects.create(
            material=mat,
            authors=authors,
            journal=journal,
            journal_name=journal_name,
            publication_year=year,
            publication_date=date(year, 6, 1),
            doi=doi,
            author_role=author_role,
            corresponding_authors=corresponding_authors,
        )
        return mat

    def _auth_headers(self):
        return {"HTTP_AUTHORIZATION": f"Bearer {self.raw_token}"}

    # ------------------------------------------------------------------
    # 1. Journal Abbreviation Search & Display
    # ------------------------------------------------------------------

    def test_publications_page_filters_by_journal_abbreviation_and_fallback_name(self):
        self.client.force_login(self.user)

        resp_tevc = self.client.get(reverse("publications"), {"journal": "TEVC"})
        self.assertEqual(resp_tevc.status_code, 200)
        self.assertCountEqual(
            [m.pk for m in resp_tevc.context["page_obj"]],
            [self.m_tevc_first.pk, self.m_tevc_both.pk],
        )

        resp_twc = self.client.get(reverse("publications"), {"journal": "twc"})
        self.assertEqual(resp_twc.status_code, 200)
        self.assertEqual([m.pk for m in resp_twc.context["page_obj"]], [self.m_twc_corr.pk])

        # Even when publication.journal_id is None, matching via active Journal catalog finds SWEVO
        resp_swevo = self.client.get(reverse("publications"), {"journal": "SWEVO"})
        self.assertEqual(resp_swevo.status_code, 200)
        self.assertEqual([m.pk for m in resp_swevo.context["page_obj"]], [self.m_swevo_co.pk])

    def test_home_search_filters_by_journal_abbreviation_in_db_and_meili_paths(self):
        self.client.force_login(self.user)

        # DB filter path (exact screenshot repro: record_type=publication & journal=TEVC)
        resp_db = self.client.get(reverse("home"), {"record_type": "publication", "journal": "TEVC"})
        self.assertEqual(resp_db.status_code, 200)
        self.assertCountEqual(
            [m.pk for m in resp_db.context["page_obj"]],
            [self.m_tevc_first.pk, self.m_tevc_both.pk],
        )

        # DB full-text q=JGIS (not in title/filename/tags/doi — only in journal.abbreviation)
        with override_settings(MEILI_ENABLED=False):
            resp_q = self.client.get(reverse("home"), {"q": "JGIS"})
            self.assertEqual(resp_q.status_code, 200)
            self.assertEqual([m.pk for m in resp_q.context["page_obj"]], [self.m_jgis_zh.pk])

        # Meilisearch list post-filter path (q + journal=TWC)
        mock_post_resp = MagicMock()
        mock_post_resp.json.return_value = {
            "hits": [{"id": self.m_tevc_first.pk}, {"id": self.m_twc_corr.pk}, {"id": self.m_swevo_co.pk}]
        }
        mock_post_resp.raise_for_status.return_value = None
        with override_settings(MEILI_ENABLED=True), patch("library.search.requests.post", return_value=mock_post_resp):
            resp_meili = self.client.get(reverse("home"), {"q": "UAV", "journal": "TWC"})
            self.assertEqual(resp_meili.status_code, 200)
            self.assertEqual([m.pk for m in resp_meili.context["page_obj"]], [self.m_twc_corr.pk])

    def test_meilisearch_document_and_settings_include_journal_abbr_authors_search_and_role(self):
        doc = search_document(self.m_tevc_first.current_version)
        self.assertEqual(doc["journal_abbreviation"], "TEVC")
        self.assertIn("peng chaoda", doc["authors_search"])
        self.assertIn("chaoda peng", doc["authors_search"])
        self.assertEqual(doc["author_role"], "first")
        self.assertIn("第一作者", doc["author_role_label"])

        mock_patch_resp = MagicMock()
        mock_patch_resp.json.return_value = {"taskUid": 1}
        mock_patch_resp.raise_for_status.return_value = None
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.patch", return_value=mock_patch_resp) as patch_mock,
        ):
            update_index_settings()
            settings_payload = patch_mock.call_args.kwargs["json"]
            self.assertIn("journal_abbreviation", settings_payload["searchableAttributes"])
            self.assertIn("authors_search", settings_payload["searchableAttributes"])
            self.assertIn("author_role_label", settings_payload["searchableAttributes"])
            self.assertIn("author_role", settings_payload["filterableAttributes"])

    # ------------------------------------------------------------------
    # 2. Format-Agnostic Author Name Search
    # ------------------------------------------------------------------

    def test_author_search_handles_all_name_formats_and_avoids_cross_author_false_positives(self):
        self.client.force_login(self.user)
        expected_peng_en = [
            self.m_tevc_first.pk,
            self.m_twc_corr.pk,
            self.m_swevo_co.pk,
            self.m_tevc_both.pk,
        ]

        # All 3 variants must match BOTH "Peng, Chaoda" AND "Chaoda Peng" papers
        for query_variant in ("Peng, Chaoda", "Peng Chaoda", "Chaoda Peng", "peng chaoda", "CHAODA PENG"):
            r_pub = self.client.get(reverse("publications"), {"author": query_variant})
            self.assertEqual(r_pub.status_code, 200)
            self.assertCountEqual(
                [m.pk for m in r_pub.context["page_obj"]],
                expected_peng_en,
                msg=f"/publications/?author={query_variant!r} missed papers",
            )
            r_home = self.client.get(reverse("home"), {"author": query_variant})
            self.assertEqual(r_home.status_code, 200)
            self.assertCountEqual(
                [m.pk for m in r_home.context["page_obj"]],
                expected_peng_en,
                msg=f"/?author={query_variant!r} missed papers",
            )

        # Hyphenated / middle-initial names work flexibly
        for liu_variant in ("Liu, Hai-Lin", "Hai-Lin Liu", "Liu Hai-Lin", "Liu Hailin", "Hailin Liu"):
            r_liu = self.client.get(reverse("publications"), {"author": liu_variant})
            self.assertEqual(
                [m.pk for m in r_liu.context["page_obj"]],
                [self.m_tevc_first.pk],
                msg=f"Failed to match Hai-Lin Liu with {liu_variant!r}",
            )

        for goodman_variant in ("Erik D. Goodman", "Erik Goodman", "Goodman, Erik D.", "Goodman Erik"):
            r_good = self.client.get(reverse("publications"), {"author": goodman_variant})
            self.assertEqual(
                [m.pk for m in r_good.context["page_obj"]],
                [self.m_tevc_both.pk],
                msg=f"Failed to match Erik D. Goodman with {goodman_variant!r}",
            )

        # Cross-author non-existent name ("Peng Xumin" from "Peng, Chaoda" + "Huang, Xumin") must NOT match
        r_cross = self.client.get(reverse("publications"), {"author": "Peng Xumin"})
        self.assertEqual(list(r_cross.context["page_obj"]), [])

        # Chinese author search
        r_zh = self.client.get(reverse("publications"), {"author": "彭超达"})
        self.assertEqual([m.pk for m in r_zh.context["page_obj"]], [self.m_jgis_zh.pk])

        # Meilisearch list post-filter path on home
        mock_post_resp = MagicMock()
        mock_post_resp.json.return_value = {
            "hits": [{"id": self.m_tevc_first.pk}, {"id": self.m_swevo_co.pk}, {"id": self.m_jgis_zh.pk}]
        }
        mock_post_resp.raise_for_status.return_value = None
        with override_settings(MEILI_ENABLED=True), patch("library.search.requests.post", return_value=mock_post_resp):
            r_meili_author = self.client.get(reverse("home"), {"q": "Dynamic", "author": "Peng Chaoda"})
            self.assertEqual(r_meili_author.status_code, 200)
            self.assertCountEqual(
                [m.pk for m in r_meili_author.context["page_obj"]],
                [self.m_tevc_first.pk, self.m_swevo_co.pk],
            )

    # ------------------------------------------------------------------
    # 3. Author Role Badges, Filters, Forms, Saved Filters & API
    # ------------------------------------------------------------------

    def test_author_role_filtering_and_prominent_badges_across_views(self):
        self.client.force_login(self.user)

        cases = [
            ("first", [self.m_tevc_first.pk, self.m_tevc_both.pk]),
            ("corresponding", [self.m_twc_corr.pk, self.m_tevc_both.pk]),
            ("first_corresponding", [self.m_tevc_both.pk]),
            ("co_first", [self.m_jgis_zh.pk]),
            (
                "first_or_corresponding",
                [self.m_tevc_first.pk, self.m_twc_corr.pk, self.m_tevc_both.pk, self.m_jgis_zh.pk],
            ),
        ]
        for role_param, expected_ids in cases:
            r_pub = self.client.get(reverse("publications"), {"author_role": role_param})
            self.assertEqual(r_pub.status_code, 200)
            self.assertCountEqual(
                [m.pk for m in r_pub.context["page_obj"]],
                expected_ids,
                msg=f"/publications/?author_role={role_param}",
            )
            r_home = self.client.get(reverse("home"), {"author_role": role_param})
            self.assertEqual(r_home.status_code, 200)
            self.assertCountEqual(
                [m.pk for m in r_home.context["page_obj"]],
                expected_ids,
                msg=f"/?author_role={role_param}",
            )

        # Badges must render prominently and satisfy Strict CSP across publications, home, detail, directory
        for label, url in (
            ("publications.html", reverse("publications")),
            ("home.html", reverse("home") + "?record_type=publication"),
            ("detail.html", reverse("material_detail", args=[self.m_tevc_first.pk])),
            ("directory.html", reverse("folder_browse", args=[self.group.pk, self.folder.pk])),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            _assert_no_inline_csp_violations(self, html, label=label)
            self.assertIn("author-role-badge", html, msg=f"Missing role badge in {label}")
            self.assertIn("第一作者", html, msg=f"Missing 第一作者 label in {label}")

        # Journal abbreviation displayed in publications and home
        pub_html = self.client.get(reverse("publications")).content.decode()
        self.assertIn("TEVC", pub_html)
        self.assertIn("TWC", pub_html)
        home_html = self.client.get(reverse("home"), {"record_type": "publication"}).content.decode()
        self.assertIn("TEVC", home_html)
        self.assertIn("通讯作者", home_html)

        # Saved filter preserves author_role parameter
        r_save = self.client.post(
            reverse("saved_filters"),
            {"name": "彭老师一作", "query_string": "record_type=publication&author_role=first"},
            HTTP_ACCEPT="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_save.status_code, 201)
        sf = SavedFilter.objects.get(user=self.user, name="彭老师一作")
        self.assertEqual(sf.query_params.get("author_role"), "first")

        # Main search box keyword q=通讯作者 works in DB fallback
        with override_settings(MEILI_ENABLED=False):
            r_kw = self.client.get(reverse("home"), {"q": "通讯作者"})
            self.assertEqual(r_kw.status_code, 200)
            self.assertCountEqual(
                [m.pk for m in r_kw.context["page_obj"]],
                [self.m_twc_corr.pk, self.m_tevc_both.pk],
            )

    def test_edit_and_upload_forms_save_author_role_and_corresponding_authors(self):
        self.client.force_login(self.user)
        resp = self.client.post(
            reverse("edit_material", args=[self.m_swevo_co.pk]),
            {
                "record_type": Material.RecordType.PUBLICATION,
                "title": self.m_swevo_co.title,
                "description": "",
                "tags": self.m_swevo_co.tags,
                "groups": [self.group.pk],
                "authors": self.m_swevo_co.publication.authors,
                "publication_year": "2025",
                "journal_name": self.m_swevo_co.publication.journal_name,
                "author_role": PublicationMetadata.AuthorRole.CORRESPONDING,
                "corresponding_authors": "Chaoda Peng",
                "doi": self.m_swevo_co.publication.doi,
                "confirm_public": "yes",
            },
        )
        self.assertRedirects(resp, reverse("material_detail", args=[self.m_swevo_co.pk]))
        self.m_swevo_co.publication.refresh_from_db()
        self.assertEqual(self.m_swevo_co.publication.author_role, PublicationMetadata.AuthorRole.CORRESPONDING)
        self.assertEqual(self.m_swevo_co.publication.corresponding_authors, "Chaoda Peng")
        log = AuditLog.objects.filter(action="material.update", object_id=str(self.m_swevo_co.pk)).first()
        self.assertIsNotNone(log)

        # Upload form also persists author_role and corresponding_authors
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(MEDIA_ROOT=Path(tmpdir), DEV_SYNC_FILE_PROCESSING=True),
        ):
            r_up = self.client.post(
                reverse("upload"),
                {
                    "files": [SimpleUploadedFile("new_pub.pdf", b"%PDF-1.4\n%%EOF", content_type="application/pdf")],
                    "relative_paths": json.dumps(["new_pub.pdf"]),
                    "record_type": Material.RecordType.PUBLICATION,
                    "title": "Uploaded First Author Paper",
                    "groups": [self.group.pk],
                    "authors": "Peng, Chaoda and Wang, Test",
                    "publication_year": "2026",
                    "journal_name": "TEVC",
                    "author_role": PublicationMetadata.AuthorRole.FIRST,
                    "corresponding_authors": "Test Wang",
                },
            )
            self.assertEqual(r_up.status_code, 302)
            created = Material.objects.get(title="Uploaded First Author Paper")
            self.assertEqual(created.publication.journal_id, self.j_tevc.pk)
            self.assertEqual(created.publication.author_role, PublicationMetadata.AuthorRole.FIRST)
            self.assertEqual(created.publication.corresponding_authors, "Test Wang")

    def test_agent_api_supports_journal_abbr_normalized_author_and_author_role(self):
        # /api/v1/materials/
        r_mat_j = self.client.get("/api/v1/materials/", {"journal": "TEVC"}, **self._auth_headers())
        self.assertEqual(r_mat_j.status_code, 200)
        self.assertCountEqual(
            [item["id"] for item in r_mat_j.json()["items"]],
            [self.m_tevc_first.pk, self.m_tevc_both.pk],
        )

        r_mat_a = self.client.get("/api/v1/materials/", {"author": "Peng Chaoda"}, **self._auth_headers())
        self.assertEqual(r_mat_a.status_code, 200)
        self.assertCountEqual(
            [item["id"] for item in r_mat_a.json()["items"]],
            [self.m_tevc_first.pk, self.m_twc_corr.pk, self.m_swevo_co.pk, self.m_tevc_both.pk],
        )

        r_mat_role = self.client.get("/api/v1/materials/", {"author_role": "corresponding"}, **self._auth_headers())
        self.assertEqual(r_mat_role.status_code, 200)
        self.assertCountEqual(
            [item["id"] for item in r_mat_role.json()["items"]],
            [self.m_twc_corr.pk, self.m_tevc_both.pk],
        )
        first_pub_payload = r_mat_role.json()["items"][0]["publication"]
        self.assertIn("journal_abbreviation", first_pub_payload)
        self.assertIn("author_role", first_pub_payload)
        self.assertIn("author_role_label", first_pub_payload)
        self.assertIn("corresponding_authors", first_pub_payload)

        # /api/v1/publications/
        r_pub_j = self.client.get(
            "/api/v1/publications/",
            {"journal": "TWC", "author": "Chaoda Peng", "author_role": "corresponding"},
            **self._auth_headers(),
        )
        self.assertEqual(r_pub_j.status_code, 200)
        self.assertEqual([item["id"] for item in r_pub_j.json()["items"]], [self.m_twc_corr.pk])

        # Invalid author_role returns 400 VALIDATION_ERROR
        r_bad = self.client.get("/api/v1/publications/", {"author_role": "invalid_role"}, **self._auth_headers())
        self.assertEqual(r_bad.status_code, 400)
        self.assertEqual(r_bad.json()["error"]["code"], "VALIDATION_ERROR")

        # PATCH /api/v1/materials/<id>/ updates author_role & corresponding_authors
        r_det = self.client.get(f"/api/v1/materials/{self.m_swevo_co.pk}/", **self._auth_headers())
        version_token = r_det.json()["version_token"]
        r_patch = self.client.patch(
            f"/api/v1/materials/{self.m_swevo_co.pk}/",
            data=json.dumps(
                {
                    "expected_updated_at": version_token,
                    "publication": {
                        "author_role": "first",
                        "corresponding_authors": "Yuanjun Chen",
                    },
                }
            ),
            content_type="application/json",
            **self._auth_headers(),
        )
        self.assertEqual(r_patch.status_code, 200)
        self.assertEqual(r_patch.json()["publication"]["author_role"], "first")
        self.assertEqual(r_patch.json()["publication"]["author_role_label"], "第一作者")
        self.assertEqual(r_patch.json()["publication"]["corresponding_authors"], "Yuanjun Chen")

    def test_manage_journals_update_reindexes_linked_publications(self):
        # Also include a pure BibTeX publication (current_version=None) linked to self.j_tevc
        bib_only = Material.objects.create(
            title="BibOnly TEVC Paper",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.user,
            folder=self.folder,
        )
        bib_only.groups.add(self.group)
        PublicationMetadata.objects.create(
            material=bib_only,
            authors="Peng Chaoda",
            journal=self.j_tevc,
            journal_name=self.j_tevc.name,
            publication_year=2026,
        )

        self.client.force_login(self.user)
        with (
            patch("library.views.management._call_enqueue_index_materials") as mock_reindex,
            self.captureOnCommitCallbacks(execute=True),
        ):
            resp = self.client.post(
                reverse("edit_journal", args=[self.j_tevc.pk]),
                {
                    "name": self.j_tevc.name,
                    "abbreviation": "IEEE-TEVC",
                    "is_active": "on",
                },
            )
        self.assertRedirects(resp, reverse("manage_journals"))
        self.assertTrue(mock_reindex.called)
        reindexed_ids = mock_reindex.call_args.args[0]
        self.assertCountEqual(
            reindexed_ids,
            [self.m_tevc_first.pk, self.m_tevc_both.pk, bib_only.pk],
        )

    def test_quick_search_and_bibtex_batch_import_support_abbr_author_and_role(self):
        self.client.force_login(self.user)
        # Quick search matches journal abbreviation, normalized author name, and author role keyword
        r_abbr = self.client.get(reverse("workspace_quick_search"), {"q": "JGIS"})
        self.assertEqual(r_abbr.status_code, 200)
        self.assertEqual([item["id"] for item in r_abbr.json()["items"]], [self.m_jgis_zh.pk])

        r_author = self.client.get(reverse("workspace_quick_search"), {"q": "Peng Chaoda"})
        self.assertEqual(r_author.status_code, 200)
        self.assertCountEqual(
            [item["id"] for item in r_author.json()["items"]],
            [self.m_tevc_first.pk, self.m_twc_corr.pk, self.m_swevo_co.pk, self.m_tevc_both.pk],
        )

        r_role = self.client.get(reverse("workspace_quick_search"), {"q": "通讯作者"})
        self.assertEqual(r_role.status_code, 200)
        self.assertCountEqual(
            [item["id"] for item in r_role.json()["items"]],
            [self.m_twc_corr.pk, self.m_tevc_both.pk],
        )

        # BibTeX batch import persists author_role & corresponding_authors
        r_bib = self.client.post(
            reverse("publications_import_bib"),
            {
                "step": "confirm",
                "groups": [str(self.group.pk)],
                "confirm_public": "yes",
                "entry_indices": ["0"],
                "selected_entries": ["0"],
                "entry_0_title": "Imported Corresponding Paper",
                "entry_0_authors": "Lin, Test and Peng, Chaoda",
                "entry_0_author_role": PublicationMetadata.AuthorRole.CORRESPONDING,
                "entry_0_corresponding_authors": "Chaoda Peng",
                "entry_0_journal_name": "TWC",
                "entry_0_publication_year": "2026",
            },
        )
        self.assertRedirects(r_bib, reverse("publications"))
        imported = Material.objects.get(title="Imported Corresponding Paper")
        self.assertEqual(imported.publication.journal_id, self.j_twc.pk)
        self.assertEqual(imported.publication.journal_name, self.j_twc.name)
        self.assertEqual(imported.publication.author_role, PublicationMetadata.AuthorRole.CORRESPONDING)
        self.assertEqual(imported.publication.corresponding_authors, "Chaoda Peng")
