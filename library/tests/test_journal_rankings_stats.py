from __future__ import annotations

import csv
from decimal import Decimal
import io
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from library.api.openapi import build_openapi_schema
from library.forms import JournalForm
from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    FolderTemplate,
    Journal,
    Material,
    MaterialCategory,
    PersonalAccessToken,
    PublicationMetadata,
    UserAccountState,
)
from library.services.bib_import import prepare_bibtex_preview_entries
from library.services.journal_rankings import (
    detect_duplicate_journals,
    load_builtin_rankings,
    match_builtin_ranking,
    merge_journals,
    normalize_conference_series_name,
)
from library.services.material_query import (
    PublicationFilterValidationError,
    apply_material_list_filters,
    apply_material_queryset_filters,
    build_meili_material_filters,
    cas_partition_bucket,
    normalize_cas_partition,
    normalize_ccf_rank,
    parse_cas_partition_input,
)
from library.services.search.meili import search_document_for_material, update_index_settings
from library.views.search import get_facet_catalog_version

User = get_user_model()


def _make_user(
    username: str,
    *,
    is_staff: bool = False,
    is_superuser: bool = False,
    security_role: str = UserAccountState.SecurityRole.STANDARD,
):
    user = User.objects.create_user(
        username=username,
        password="TrackP1-Safe-Pass!2026",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(
        user=user,
        must_change_password=False,
        security_role=security_role,
    )
    return user


def _make_pat(user, *, name: str = "pat", scopes: list[str] | None = None) -> str:
    _, raw_token = PersonalAccessToken.create_token(
        user=user,
        name=name,
        scopes=scopes or ["read", "write"],
    )
    return raw_token


def _make_publication(
    *,
    title: str,
    group: ArchiveGroup,
    uploaded_by,
    journal: Journal | None = None,
    journal_name: str = "",
    year: int | None = 2025,
    author_role: str = "",
    authors: str = "Alice, Bob",
    doi: str = "",
):
    mat = Material.objects.create(
        title=title,
        record_type=Material.RecordType.PUBLICATION,
        uploaded_by=uploaded_by,
    )
    mat.groups.add(group)
    pub = PublicationMetadata.objects.create(
        material=mat,
        authors=authors,
        author_role=author_role,
        journal=journal,
        journal_name=journal_name or (journal.name if journal else ""),
        publication_year=year,
        doi=doi,
    )
    return mat, pub


class FacetAndStatsCacheInvalidationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = _make_user("p1_cache_staff", is_staff=True)
        cls.group = ArchiveGroup.objects.create(name="P1 缓存测试课题组", is_active=True)
        cls.group.members.add(cls.staff)
        cls.group.managers.add(cls.staff)
        cls.journal = Journal.objects.create(
            name="Cache Test Journal",
            cas_partition="2区",
            ccf_rank="B",
            is_active=True,
        )
        cls.mat, cls.pub = _make_publication(
            title="Cache Invalidation Paper",
            group=cls.group,
            uploaded_by=cls.staff,
            journal=cls.journal,
            year=2025,
        )

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.client.force_login(self.staff)

    @override_settings(TESTING=False, RESEARCH_STATS_CACHE_TTL=900)
    def test_journal_publication_and_template_mutations_immediately_invalidate_stats_cache(self):
        stats_url = reverse("research_stats")

        # 1) Warm stats cache and verify initial state
        resp1 = self.client.get(stats_url)
        self.assertEqual(resp1.status_code, 200)
        cas_counts1 = {r["key"]: r["count"] for r in resp1.context["stats"]["cas_distribution"]}
        self.assertEqual(cas_counts1["2区"], 1)
        self.assertEqual(cas_counts1["1区"], 0)
        v0 = get_facet_catalog_version()

        # 2) Saving Journal bumps facet version and immediately updates /publications/stats/
        self.journal.cas_partition = "1区"
        self.journal.is_top = True
        self.journal.save()
        v1 = get_facet_catalog_version()
        self.assertGreater(v1, v0)
        resp2 = self.client.get(stats_url)
        cas_counts2 = {r["key"]: r["count"] for r in resp2.context["stats"]["cas_distribution"]}
        self.assertEqual(cas_counts2["1区"], 1)
        self.assertEqual(cas_counts2["2区"], 0)

        # 3) Saving and deleting PublicationMetadata immediately invalidates stats cache
        mat2, pub2 = _make_publication(
            title="Second Cache Paper",
            group=self.group,
            uploaded_by=self.staff,
            journal=self.journal,
            year=2024,
        )
        v2 = get_facet_catalog_version()
        self.assertGreater(v2, v1)
        resp3 = self.client.get(stats_url)
        self.assertContains(resp3, "共 2 篇")

        pub2.delete()
        v3 = get_facet_catalog_version()
        self.assertGreater(v3, v2)
        resp4 = self.client.get(stats_url)
        self.assertContains(resp4, "共 1 篇")
        mat2.delete()

        # 4) Saving and deleting FolderTemplate bumps facet version and updates checklist rate
        tpl = FolderTemplate.objects.create(
            name="P1 必交模板",
            group=self.group,
            structure_json=[{"name": "01_必交材料", "required": True, "children": []}],
            created_by=self.staff,
            is_active=True,
        )
        Folder.objects.create(
            group=self.group,
            name="01_必交材料",
            template=tpl,
            created_by=self.staff,
        )
        v4 = get_facet_catalog_version()
        self.assertGreater(v4, v3)
        resp5 = self.client.get(stats_url)
        self.assertContains(resp5, "已完成 0 / 1 项")

        tpl.structure_json = [
            {"name": "01_必交材料", "required": True, "children": []},
            {"name": "02_结题报告", "required": True, "children": []},
        ]
        tpl.save()
        v5 = get_facet_catalog_version()
        self.assertGreater(v5, v4)
        resp6 = self.client.get(stats_url)
        self.assertContains(resp6, "已完成 0 / 2 项")

        tpl.delete()
        v6 = get_facet_catalog_version()
        self.assertGreater(v6, v5)
        resp7 = self.client.get(stats_url)
        self.assertContains(resp7, "暂无必交模板")

        # 5) Deleting Journal immediately invalidates stats cache
        j_temp = Journal.objects.create(name="Disposable Cache Journal", cas_partition="3区", is_active=True)
        v7 = get_facet_catalog_version()
        self.assertGreater(v7, v6)
        j_temp.delete()
        v8 = get_facet_catalog_version()
        self.assertGreater(v8, v7)


class CasAndCcfNormalizationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = _make_user("p1_norm_staff", is_staff=True)
        cls.group = ArchiveGroup.objects.create(name="P1 分区归一测试组", is_active=True)
        cls.group.members.add(cls.staff)
        cls.group.managers.add(cls.staff)

    def test_parse_cas_partition_input_and_bucket_table(self):
        valid_cases = [
            ("1区", ("1区", False), "1区"),
            ("1区 Top", ("1区", True), "1区"),
            ("1区Top", ("1区", True), "1区"),
            ("1区-TOP", ("1区", True), "1区"),
            ("1区/TOP", ("1区", True), "1区"),
            ("Q1", ("1区", False), "1区"),
            ("Q1 TOP", ("1区", True), "1区"),
            ("中科院1区", ("1区", False), "1区"),
            ("中科院1区 Top", ("1区", True), "1区"),
            ("一区", ("1区", False), "1区"),
            ("一区Top", ("1区", True), "1区"),
            ("CAS 1", ("1区", False), "1区"),
            ("T1", ("1区", True), "1区"),
            ("2区", ("2区", False), "2区"),
            ("Q2", ("2区", False), "2区"),
            ("二区", ("2区", False), "2区"),
            ("3区", ("3区", False), "3区"),
            ("三区", ("3区", False), "3区"),
            ("4区", ("4区", False), "4区"),
            ("Q4", ("4区", False), "4区"),
            ("", ("", False), ""),
            (None, ("", False), ""),
        ]
        for raw, expected_parse, expected_bucket in valid_cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_cas_partition_input(raw, allow_bare_top=False), expected_parse)
                self.assertEqual(cas_partition_bucket(raw), expected_bucket)

        for bare_top in ("Top", "TOP", "中科院Top", "CASTOP"):
            with self.subTest(bare_top=bare_top):
                with self.assertRaises(ValueError):
                    parse_cas_partition_input(bare_top, allow_bare_top=False)
                self.assertEqual(parse_cas_partition_input(bare_top, allow_bare_top=True), ("1区", True))
                self.assertEqual(cas_partition_bucket(bare_top), "1区")

    def test_normalize_cas_partition_and_ccf_rank_contracts(self):
        for variant in ("1区", "1区 Top", "1区Top", "Q1", "中科院1区", "一区"):
            canon, aliases = normalize_cas_partition(variant)
            self.assertEqual(canon, "1区")
            self.assertIn("1区", aliases)
            self.assertIn("1区 Top", aliases)
            self.assertIn("Q1", aliases)

        self.assertEqual(
            normalize_cas_partition("unclassified", allow_unclassified=True), ("unclassified", ("unclassified",))
        )
        self.assertEqual(
            normalize_cas_partition("未分区", allow_unclassified=True), ("unclassified", ("unclassified",))
        )
        with self.assertRaises(PublicationFilterValidationError):
            normalize_cas_partition("unclassified", allow_unclassified=False)
        with self.assertRaises(PublicationFilterValidationError):
            normalize_cas_partition("5区")

        self.assertEqual(normalize_ccf_rank("ccf-a"), "A")
        self.assertEqual(normalize_ccf_rank("CCF B"), "B")
        self.assertEqual(normalize_ccf_rank("unclassified", allow_unclassified=True), "unclassified")
        with self.assertRaises(PublicationFilterValidationError):
            normalize_ccf_rank("unclassified", allow_unclassified=False)

    def test_journal_form_normalizes_variants_and_rejects_bare_top(self):
        form_top = JournalForm(
            data={
                "name": "Norm Form Journal Top",
                "cas_partition": "1区 Top",
                "ccf_rank": "A",
                "is_active": "on",
            }
        )
        self.assertTrue(form_top.is_valid(), form_top.errors)
        saved = form_top.save()
        self.assertEqual(saved.cas_partition, "1区")
        self.assertTrue(saved.is_top)

        form_q1 = JournalForm(
            data={
                "name": "Norm Form Journal Q1",
                "cas_partition": "中科院一区",
                "is_active": "on",
            }
        )
        self.assertTrue(form_q1.is_valid(), form_q1.errors)
        saved_q1 = form_q1.save()
        self.assertEqual(saved_q1.cas_partition, "1区")
        self.assertFalse(saved_q1.is_top)

        form_bare_top = JournalForm(
            data={
                "name": "Bare Top Journal",
                "cas_partition": "Top",
                "is_active": "on",
            }
        )
        self.assertFalse(form_bare_top.is_valid())
        self.assertIn("cas_partition", form_bare_top.errors)

    def test_stats_aggregates_all_tier1_variants_without_splitting(self):
        variants = ["1区", "1区 Top", "1区Top", "Q1", "中科院1区", "一区", "Top"]
        for idx, raw_cas in enumerate(variants):
            j = Journal.objects.create(name=f"Tier1 Variant {idx}", cas_partition=raw_cas, ccf_rank="A", is_active=True)
            _make_publication(
                title=f"Tier1 Paper {idx}",
                group=self.group,
                uploaded_by=self.staff,
                journal=j,
                year=2025,
            )

        client = Client()
        client.force_login(self.staff)
        resp = client.get(reverse("research_stats"), {"group": self.group.pk})
        self.assertEqual(resp.status_code, 200)
        cas_dist = resp.context["stats"]["cas_distribution"]
        by_key = {row["key"]: row["count"] for row in cas_dist}
        self.assertEqual(by_key.get("1区"), len(variants))
        self.assertEqual({k: v for k, v in by_key.items() if v > 0}, {"1区": len(variants)})
        self.assertEqual(set(by_key.keys()), {"1区", "2区", "3区", "4区"})


class UnclassifiedAndUnspecifiedFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = _make_user("p1_filter_staff", is_staff=True)
        cls.pat = _make_pat(cls.staff, scopes=["read"])
        cls.group = ArchiveGroup.objects.create(name="P1 未分类筛选组", is_active=True)
        cls.group.members.add(cls.staff)
        cls.group.managers.add(cls.staff)

        cls.j_full = Journal.objects.create(
            name="Classified Journal",
            cas_partition="1区",
            is_top=True,
            ccf_rank="A",
            is_active=True,
        )
        cls.j_blank = Journal.objects.create(
            name="Blank Ranking Journal",
            cas_partition="",
            ccf_rank="",
            is_active=True,
        )
        cls.mat_classified, _ = _make_publication(
            title="Classified First Author Paper",
            group=cls.group,
            uploaded_by=cls.staff,
            journal=cls.j_full,
            author_role=PublicationMetadata.AuthorRole.FIRST,
            year=2025,
        )
        cls.mat_blank_journal, _ = _make_publication(
            title="Blank Journal Ranking Unspecified Role",
            group=cls.group,
            uploaded_by=cls.staff,
            journal=cls.j_blank,
            author_role="",
            year=2025,
        )
        cls.mat_no_journal, _ = _make_publication(
            title="No Journal Linked Unspecified Role",
            group=cls.group,
            uploaded_by=cls.staff,
            journal=None,
            journal_name="Adhoc Workshop",
            author_role="",
            year=2025,
        )
        cls.mat_non_pub = Material.objects.create(
            title="Non-Publication Technical Report",
            record_type=Material.RecordType.MATERIAL,
            uploaded_by=cls.staff,
        )
        cls.mat_non_pub.groups.add(cls.group)

    def test_orm_and_list_filters_for_unclassified_and_unspecified(self):
        base_qs = Material.objects.filter(deleted_at__isnull=True, groups=self.group)
        expected_unclassified_ids = {self.mat_blank_journal.pk, self.mat_no_journal.pk}

        qs_cas = set(
            apply_material_queryset_filters(base_qs, cas_partition="unclassified").values_list("pk", flat=True)
        )
        qs_ccf = set(apply_material_queryset_filters(base_qs, ccf_rank="unclassified").values_list("pk", flat=True))
        qs_role = set(
            apply_material_queryset_filters(base_qs, author_role_filter="unspecified").values_list("pk", flat=True)
        )
        self.assertEqual(qs_cas, expected_unclassified_ids)
        self.assertEqual(qs_ccf, expected_unclassified_ids)
        self.assertEqual(qs_role, expected_unclassified_ids)

        all_items = list(base_qs.select_related("publication", "publication__journal"))
        self.assertEqual(
            {m.pk for m in apply_material_list_filters(all_items, cas_partition="unclassified")},
            expected_unclassified_ids,
        )
        self.assertEqual(
            {m.pk for m in apply_material_list_filters(all_items, ccf_rank="unclassified")},
            expected_unclassified_ids,
        )
        self.assertEqual(
            {m.pk for m in apply_material_list_filters(all_items, author_role_filter="unspecified")},
            expected_unclassified_ids,
        )

    def test_meili_filters_and_document_preserve_schema_keys(self):
        f_cas = build_meili_material_filters(cas_partition="unclassified")
        self.assertEqual(f_cas, ['record_type = "publication"', 'cas_partition = ""'])
        f_ccf = build_meili_material_filters(ccf_rank="unclassified")
        self.assertEqual(f_ccf, ['record_type = "publication"', 'ccf_rank = ""'])
        f_role = build_meili_material_filters(author_role_filter="unspecified")
        self.assertEqual(f_role, ['record_type = "publication"', 'author_role = ""'])

        doc_classified = search_document_for_material(self.mat_classified)
        self.assertEqual(doc_classified["record_type"], "publication")
        self.assertEqual(doc_classified["cas_partition"], "1区")
        self.assertEqual(doc_classified["ccf_rank"], "A")
        self.assertEqual(doc_classified["author_role"], "first")

        doc_unclassified = search_document_for_material(self.mat_no_journal)
        self.assertEqual(doc_unclassified["record_type"], "publication")
        self.assertEqual(doc_unclassified["cas_partition"], "")
        self.assertEqual(doc_unclassified["ccf_rank"], "")
        self.assertEqual(doc_unclassified["author_role"], "")

        with override_settings(MEILI_ENABLED=True, MEILI_URL="http://127.0.0.1:7700"):
            with patch("library.services.search.meili.requests.patch") as mock_patch:
                mock_patch.return_value.raise_for_status.return_value = None
                update_index_settings()
                sent_payload = mock_patch.call_args.kwargs["json"]
        for required_attr in ("cas_partition", "ccf_rank", "author_role", "record_type"):
            self.assertIn(required_attr, sent_payload["filterableAttributes"])

    def test_web_views_and_api_filter_unclassified_and_unspecified(self):
        client = Client()
        client.force_login(self.staff)
        for route_name in ("publications", "home"):
            for param, val in (
                ("cas_partition", "unclassified"),
                ("ccf_rank", "unclassified"),
                ("author_role", "unspecified"),
            ):
                with self.subTest(route=route_name, param=param):
                    resp = client.get(reverse(route_name), {param: val})
                    self.assertEqual(resp.status_code, 200)
                    self.assertContains(resp, self.mat_blank_journal.title)
                    self.assertContains(resp, self.mat_no_journal.title)
                    self.assertNotContains(resp, self.mat_classified.title)
                    self.assertNotContains(resp, self.mat_non_pub.title)

        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.pat}"}
        for param, val in (
            ("cas_partition", "unclassified"),
            ("ccf_rank", "unclassified"),
            ("author_role", "unspecified"),
        ):
            with self.subTest(api_param=param):
                api_resp = client.get(reverse("agent_api:publications_list"), {param: val}, **headers)
                self.assertEqual(api_resp.status_code, 200)
                ids = {item["id"] for item in api_resp.json()["items"]}
                self.assertEqual(ids, {self.mat_blank_journal.pk, self.mat_no_journal.pk})


class JournalRankingsCatalogAndSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = _make_user("p1_sync_staff", is_staff=True)
        cls.group = ArchiveGroup.objects.create(name="P1 同步与会议归并组", is_active=True)
        cls.group.members.add(cls.staff)
        cls.group.managers.add(cls.staff)
        cls.category = MaterialCategory.objects.create(name="学术论文")

    def test_offline_catalog_covers_required_curated_venues(self):
        catalog = load_builtin_rankings()
        self.assertGreaterEqual(len(catalog["entries"]), 100)
        self.assertTrue(catalog["source"])
        self.assertTrue(catalog["updated_at"])

        required_venues = [
            ("IEEE TEVC", "1区", "A"),
            ("TMC", None, "A"),
            ("TCYB", "1区", "B"),
            ("TITS", "1区", "B"),
            ("TWC", None, "B"),
            ("TVT", None, None),
            ("IEEE Transactions on Robotics", "1区", "A"),
            ("TETCI", None, None),
            ("IoTJ", "1区", "C"),
            ("WCL", None, None),
            ("Swarm and Evolutionary Computation", "1区", None),
            ("Applied Soft Computing", "1区", None),
            ("ESWA", "1区", "C"),
            ("KBS", "1区", "C"),
            ("EAAI", None, None),
            ("Neural Networks", None, "B"),
            ("Soft Computing", None, "C"),
            ("CEC", None, "C"),
            ("IJCNN", None, "C"),
            ("CCDC", None, None),
            ("2024 20th International Conference on Computational Intelligence and Security (CIS)", None, None),
            ("2023 IEEE Symposium Series on Computational Intelligence (SSCI)", None, None),
            ("ICCC", None, None),
        ]
        for query, expected_cas, expected_ccf in required_venues:
            with self.subTest(venue=query):
                hit = match_builtin_ranking(query)
                self.assertIsNotNone(hit, f"Missing builtin catalog match for {query!r}")
                if expected_cas is not None:
                    self.assertEqual(hit["cas_partition"], expected_cas)
                if expected_ccf is not None:
                    self.assertEqual(hit["ccf_rank"], expected_ccf)

    def test_short_acronym_collision_guards_prevent_false_matches(self):
        Journal.objects.create(
            name="IEEE Symposium Series on Computational Intelligence",
            abbreviation="SSCI",
            ccf_rank="",
            is_active=True,
        )
        Journal.objects.create(
            name="IEEE Transactions on Reliability",
            abbreviation="TR",
            cas_partition="2区",
            is_active=True,
        )
        for non_conf in ("SSCI", "Journal indexed in SSCI", "TR", "Technical Report TR-2025"):
            with self.subTest(non_conf=non_conf):
                self.assertIsNone(match_builtin_ranking(non_conf))
                preview = prepare_bibtex_preview_entries(
                    f"@article{{k1, title={{Sample}}, author={{Alice}}, year={{2025}}, journal={{{non_conf}}}}}",
                    user=self.staff,
                )
                self.assertFalse(preview["entries"][0]["journal_matched"])

        # Legitimate conference edition string with cue + acronym still matches
        self.assertIsNotNone(match_builtin_ranking("2023 IEEE Symposium Series on Computational Intelligence (SSCI)"))
        self.assertIsNotNone(match_builtin_ranking("IEEE TR"))

    def test_conference_edition_normalization_and_bibtex_import_preserve_verbatim_name(self):
        cec_journal = Journal.objects.create(
            name="IEEE Congress on Evolutionary Computation",
            abbreviation="CEC",
            ccf_rank="C",
            is_active=True,
        )
        cis_journal = Journal.objects.create(
            name="International Conference on Computational Intelligence and Security",
            abbreviation="CIS",
            is_active=True,
        )

        self.assertEqual(
            normalize_conference_series_name("2015 IEEE Congress on Evolutionary Computation (CEC)"),
            ("IEEE Congress on Evolutionary Computation", "CEC"),
        )
        self.assertEqual(
            normalize_conference_series_name(
                "2024 20th International Conference on Computational Intelligence and Security (CIS)"
            ),
            ("International Conference on Computational Intelligence and Security", "CIS"),
        )

        bibtex = (
            "@inproceedings{cec2015,\n"
            "  title={Evolutionary Multi-Objective Study},\n"
            "  author={Zhang, San},\n"
            "  booktitle={2015 IEEE Congress on Evolutionary Computation (CEC)},\n"
            "  year={2015}\n"
            "}\n"
            "@inproceedings{cis2024,\n"
            "  title={Secure Learning Study},\n"
            "  author={Li, Si},\n"
            "  booktitle={2024 20th International Conference on Computational Intelligence and Security (CIS)},\n"
            "  year={2024}\n"
            "}\n"
        )
        pat = _make_pat(self.staff, scopes=["read", "write"])
        client = Client()
        resp = client.post(
            reverse("agent_api:publications_import_bib"),
            data=json.dumps(
                {
                    "bibtex": bibtex,
                    "dry_run": False,
                    "group_ids": [self.group.pk],
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {pat}",
        )
        self.assertEqual(resp.status_code, 201, resp.content)

        pub_cec = PublicationMetadata.objects.get(material__title="Evolutionary Multi-Objective Study")
        self.assertEqual(pub_cec.journal_id, cec_journal.pk)
        self.assertEqual(pub_cec.journal_name, "2015 IEEE Congress on Evolutionary Computation (CEC)")

        pub_cis = PublicationMetadata.objects.get(material__title="Secure Learning Study")
        self.assertEqual(pub_cis.journal_id, cis_journal.pk)
        self.assertEqual(
            pub_cis.journal_name,
            "2024 20th International Conference on Computational Intelligence and Security (CIS)",
        )

    def test_sync_journal_rankings_dry_run_non_overwrite_idempotency_and_merge_with_inactive(self):
        # Pre-seed:
        # 1) Manual TEVC with custom CAS "2区" (non-overwrite must preserve) and missing CCF/IF
        tevc = Journal.objects.create(
            name="IEEE Transactions on Evolutionary Computation",
            cas_partition="2区",
            ccf_rank="",
            impact_factor=None,
            is_active=True,
        )
        # 2) Existing Q1 / 1区 Top rows that must stay unchanged on sync without overwrite
        q1_journal = Journal.objects.create(
            name="IEEE Transactions on Cybernetics",
            abbreviation="IEEE TCYB",
            cas_partition="Q1",
            is_top=True,
            ccf_rank="B",
            impact_factor=Decimal("9.400"),
            issn="2168-2267",
            ranking_source="Manual",
            is_active=True,
        )
        # 3) Legacy bare "Top" row -> normalized to "1区" + is_top=True
        bare_top = Journal.objects.create(
            name="Information Sciences",
            cas_partition="Top",
            is_top=False,
            is_active=True,
        )
        # 4) Inactive duplicate normalized_name collision test for a catalog entry
        Journal.objects.create(
            name="Applied Soft Computing",
            cas_partition="",
            is_active=False,
        )
        # 5) Split conference editions + inactive duplicate of the same conference
        cec_2015 = Journal.objects.create(
            name="2015 IEEE Congress on Evolutionary Computation (CEC)",
            is_active=True,
        )
        cec_2022 = Journal.objects.create(
            name="2022 IEEE Congress on Evolutionary Computation (CEC)",
            is_active=True,
        )
        _, pub_2015 = _make_publication(
            title="CEC 2015 Paper",
            group=self.group,
            uploaded_by=self.staff,
            journal=cec_2015,
            journal_name=cec_2015.name,
            year=2015,
        )
        _, pub_2022 = _make_publication(
            title="CEC 2022 Paper",
            group=self.group,
            uploaded_by=self.staff,
            journal=cec_2022,
            journal_name=cec_2022.name,
            year=2022,
        )

        # Step A: --dry-run modifies nothing
        count_before = Journal.objects.count()
        out_dry = io.StringIO()
        call_command("sync_journal_rankings", "--dry-run", "--merge-conferences", stdout=out_dry)
        self.assertIn("[DRY-RUN]", out_dry.getvalue())
        self.assertEqual(Journal.objects.count(), count_before)
        tevc.refresh_from_db()
        self.assertEqual(tevc.ccf_rank, "")

        # Step B: Real run with --merge-conferences
        out_run1 = io.StringIO()
        call_command("sync_journal_rankings", "--merge-conferences", stdout=out_run1)
        out1 = out_run1.getvalue()
        self.assertIn("merged=1", out1)

        tevc.refresh_from_db()
        self.assertEqual(tevc.cas_partition, "2区")  # manual CAS preserved without --overwrite
        self.assertEqual(tevc.ccf_rank, "A")  # blank CCF backfilled
        self.assertIsNotNone(tevc.impact_factor)

        q1_journal.refresh_from_db()
        self.assertEqual(q1_journal.cas_partition, "Q1")  # not rewritten without --overwrite
        self.assertEqual(q1_journal.ranking_source, "Manual")

        bare_top.refresh_from_db()
        self.assertEqual(bare_top.cas_partition, "1区")
        self.assertTrue(bare_top.is_top)

        # Conference publications repointed and verbatim journal_name preserved
        pub_2015.refresh_from_db()
        pub_2022.refresh_from_db()
        self.assertEqual(pub_2015.journal_id, pub_2022.journal_id)
        self.assertEqual(pub_2015.journal_name, "2015 IEEE Congress on Evolutionary Computation (CEC)")
        self.assertEqual(pub_2022.journal_name, "2022 IEEE Congress on Evolutionary Computation (CEC)")
        self.assertTrue(AuditLog.objects.filter(action="journal.sync").exists())
        self.assertTrue(AuditLog.objects.filter(action="journal.merge").exists())

        # Step C: Second run must be completely idempotent (0 created, 0 updated, 0 merged)
        out_run2 = io.StringIO()
        call_command("sync_journal_rankings", "--merge-conferences", stdout=out_run2)
        out2 = out_run2.getvalue()
        self.assertIn("created=0, updated=0", out2)
        self.assertIn("merged=0", out2)

        # Step D: --overwrite updates manual TEVC CAS & Q1 normalization to catalog canonical values
        out_ow = io.StringIO()
        call_command("sync_journal_rankings", "--overwrite", stdout=out_ow)
        tevc.refresh_from_db()
        self.assertEqual(tevc.cas_partition, "1区")
        self.assertTrue(tevc.is_top)
        q1_journal.refresh_from_db()
        self.assertEqual(q1_journal.cas_partition, "1区")

    def test_merge_journals_handles_inactive_duplicate_and_preserves_data(self):
        active_main = Journal.objects.create(name="Custom Conf Series", is_active=True)
        dup_2020 = Journal.objects.create(name="2020 Custom Conf Series", cas_partition="3区", is_active=True)
        dup_inactive = Journal.objects.create(name="2019 Custom Conf Series", ccf_rank="C", is_active=False)
        _, pub = _make_publication(
            title="Custom Conf Paper",
            group=self.group,
            uploaded_by=self.staff,
            journal=dup_2020,
            journal_name=dup_2020.name,
            year=2020,
        )

        clusters = detect_duplicate_journals()
        self.assertTrue(any(len(c["journals"]) >= 2 for c in clusters))

        res = merge_journals(active_main.pk, [dup_2020.pk, dup_inactive.pk], actor=self.staff)
        self.assertEqual(res["repointed_publications"], 1)
        active_main.refresh_from_db()
        self.assertEqual(active_main.cas_partition, "3区")
        self.assertEqual(active_main.ccf_rank, "C")
        self.assertIn("2020 Custom Conf Series", active_main.aliases)
        self.assertIn("2019 Custom Conf Series", active_main.aliases)
        pub.refresh_from_db()
        self.assertEqual(pub.journal_id, active_main.pk)
        self.assertEqual(pub.journal_name, "2020 Custom Conf Series")


class JournalUIStatsDetailAndApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = _make_user("p1_ui_staff", is_staff=True)
        cls.member_a = _make_user("p1_ui_member_a")
        cls.member_b = _make_user("p1_ui_member_b")
        cls.auditor = _make_user(
            "p1_ui_auditor",
            is_staff=True,
            security_role=UserAccountState.SecurityRole.AUDITOR,
        )
        cls.ops_admin = _make_user(
            "p1_ui_ops",
            is_staff=True,
            security_role=UserAccountState.SecurityRole.OPS_ADMIN,
        )

        cls.group_a = ArchiveGroup.objects.create(name="P1 课题组 A", is_active=True)
        cls.group_a.members.add(cls.staff, cls.member_a)
        cls.group_a.managers.add(cls.staff)

        cls.group_b = ArchiveGroup.objects.create(name="P1 课题组 B", is_active=True)
        cls.group_b.members.add(cls.staff, cls.member_b)
        cls.group_b.managers.add(cls.staff)

        cls.journal_classified = Journal.objects.create(
            name="IEEE Transactions on Mobile Computing",
            abbreviation="IEEE TMC",
            aliases=["TMC"],
            cas_partition="1区",
            is_top=True,
            ccf_rank="A",
            impact_factor=Decimal("7.700"),
            issn="1536-1233",
            ranking_source="CAS-2025",
            is_active=True,
        )
        cls.journal_unclassified = Journal.objects.create(
            name="=CMD|'/C calc'!A0 Formula Journal",
            abbreviation="FCJ",
            cas_partition="",
            ccf_rank="",
            is_active=True,
        )

        cls.mat_a1, _ = _make_publication(
            title="Group A Classified Paper",
            group=cls.group_a,
            uploaded_by=cls.member_a,
            journal=cls.journal_classified,
            author_role=PublicationMetadata.AuthorRole.FIRST,
            year=2025,
        )
        cls.mat_a2, _ = _make_publication(
            title="Group A Unclassified Paper",
            group=cls.group_a,
            uploaded_by=cls.member_a,
            journal=cls.journal_unclassified,
            author_role="",
            year=2024,
        )
        cls.mat_b1, _ = _make_publication(
            title="Group B Secret Paper Title XYZ",
            group=cls.group_b,
            uploaded_by=cls.member_b,
            journal=cls.journal_classified,
            author_role=PublicationMetadata.AuthorRole.CORRESPONDING,
            year=2025,
        )

    def test_manage_journals_permissions_and_sod(self):
        url = reverse("manage_journals")
        for blocked_user in (self.member_a, self.auditor, self.ops_admin):
            client = Client()
            client.force_login(blocked_user)
            self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(client.post(url, {"action": "sync_apply"}).status_code, 404)

    def test_manage_journals_filter_sync_io_merge_and_inline_edit(self):
        client = Client()
        client.force_login(self.staff)
        url = reverse("manage_journals")

        # 1) filter=unclassified
        resp_uncl = client.get(url, {"filter": "unclassified"})
        self.assertEqual(resp_uncl.status_code, 200)
        self.assertContains(resp_uncl, "FCJ")
        self.assertNotContains(resp_uncl, "IEEE TMC")

        # 2) CSV / XLSX export with formula-injection neutralization
        resp_csv = client.get(url, {"export": "csv"})
        self.assertEqual(resp_csv.status_code, 200)
        csv_text = resp_csv.content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(csv_text)))
        formula_row = next(r for r in rows if "FCJ" in r)
        self.assertTrue(formula_row[0].startswith("'=CMD"), formula_row[0])

        resp_xlsx = client.get(url, {"export": "xlsx"})
        self.assertEqual(resp_xlsx.status_code, 200)
        wb = load_workbook(io.BytesIO(resp_xlsx.content), read_only=True)
        self.assertGreaterEqual(sum(1 for _ in wb.active.iter_rows()), 3)
        wb.close()

        resp_tpl = client.get(url, {"export": "template"})
        self.assertEqual(resp_tpl.status_code, 200)
        self.assertIn("journal-rankings-template.xlsx", resp_tpl["Content-Disposition"])

        # 3) Import preview & apply (valid CSV + bare Top error check)
        bad_csv = SimpleUploadedFile(
            "bad.csv",
            "期刊名称,中科院分区\nBad Top Journal,Top\n".encode(),
            content_type="text/csv",
        )
        resp_bad = client.post(url, {"action": "import_preview", "journal_file": bad_csv})
        self.assertEqual(resp_bad.status_code, 200)
        self.assertContains(resp_bad, "不能仅填写 Top")

        good_csv = SimpleUploadedFile(
            "good.csv",
            "期刊名称,缩写,中科院分区,是否Top,CCF等级,影响因子,ISSN,分级来源\n"
            "Imported P1 Journal,IPJ,1区 Top,,B,6.500,1234-5678,自定义导入\n".encode(),
            content_type="text/csv",
        )
        resp_prev = client.post(url, {"action": "import_preview", "journal_file": good_csv})
        self.assertEqual(resp_prev.status_code, 200)
        token = resp_prev.context["import_token"]
        self.assertTrue(token)

        resp_apply = client.post(url, {"action": "import_apply", "import_token": token})
        self.assertEqual(resp_apply.status_code, 302)
        imported = Journal.objects.get(name="Imported P1 Journal")
        self.assertEqual(imported.cas_partition, "1区")
        self.assertTrue(imported.is_top)
        self.assertEqual(imported.ccf_rank, "B")
        self.assertTrue(AuditLog.objects.filter(action="journal.import").exists())

        # 4) sync_preview & sync_apply
        resp_sync_prev = client.post(url, {"action": "sync_preview"})
        self.assertEqual(resp_sync_prev.status_code, 200)
        self.assertIsNotNone(resp_sync_prev.context["sync_preview"])
        resp_sync_apply = client.post(url, {"action": "sync_apply"})
        self.assertEqual(resp_sync_apply.status_code, 302)

        # 5) Inline quick_edit & full edit_journal (aliases, is_top, ranking_source)
        resp_quick = client.post(
            url,
            {
                "action": "quick_edit",
                "journal_id": self.journal_unclassified.pk,
                "cas_partition": "Q2",
                "ccf_rank": "C",
                "impact_factor": "3.250",
            },
        )
        self.assertEqual(resp_quick.status_code, 302)
        self.journal_unclassified.refresh_from_db()
        self.assertEqual(self.journal_unclassified.cas_partition, "2区")
        self.assertEqual(self.journal_unclassified.ccf_rank, "C")

        resp_edit = client.post(
            reverse("edit_journal", args=[imported.pk]),
            {
                "name": imported.name,
                "abbreviation": "IPJ",
                "aliases": "IPJ-Alias-1, IPJ-Alias-2",
                "cas_partition": "1区",
                "is_top": "on",
                "ccf_rank": "A",
                "impact_factor": "8.100",
                "issn": "1234-5678",
                "ranking_source": "人工复核 2026",
                "is_active": "on",
            },
        )
        self.assertEqual(resp_edit.status_code, 302)
        imported.refresh_from_db()
        self.assertEqual(imported.aliases, ["IPJ-Alias-1", "IPJ-Alias-2"])
        self.assertEqual(imported.ranking_source, "人工复核 2026")

        # 6) merge_apply
        dup_a = Journal.objects.create(name="Merge Target Journal", is_active=True)
        dup_b = Journal.objects.create(name="2021 Merge Target Journal", cas_partition="3区", is_active=True)
        resp_merge = client.post(
            url,
            {"action": "merge_apply", "target_id": dup_a.pk, "source_ids": [dup_b.pk]},
        )
        self.assertEqual(resp_merge.status_code, 302)
        self.assertFalse(Journal.objects.filter(pk=dup_b.pk).exists())
        dup_a.refresh_from_db()
        self.assertIn("2021 Merge Target Journal", dup_a.aliases)

    def test_stats_dashboard_drilldowns_disclosure_prompts_and_acl_isolation(self):
        # Staff with group + year filters sees admin unclassified link and drilldowns
        staff_client = Client()
        staff_client.force_login(self.staff)
        resp_staff = staff_client.get(
            reverse("research_stats"),
            {"group": self.group_a.pk, "year_from": "2024", "year_to": "2025"},
        )
        self.assertEqual(resp_staff.status_code, 200)
        html_staff = resp_staff.content.decode("utf-8")
        self.assertIn('<details class="stats-table-disclosure">', html_staff)
        self.assertIn("group=" + str(self.group_a.pk), html_staff)
        self.assertIn("year_from=2024", html_staff)
        self.assertIn("year_to=2025", html_staff)
        self.assertIn("cas_partition=unclassified", html_staff)
        self.assertIn("ccf_rank=unclassified", html_staff)
        self.assertIn("author_role=unspecified", html_staff)
        self.assertIn(reverse("manage_journals") + "?filter=unclassified", html_staff)

        # Member A sees only Group A counts, gets member drilldown prompt (no manage_journals link),
        # and gets 404 when probing Group B
        mem_client = Client()
        mem_client.force_login(self.member_a)
        resp_mem = mem_client.get(reverse("research_stats"))
        self.assertEqual(resp_mem.status_code, 200)
        self.assertEqual(resp_mem.context["stats"]["overview"]["total_publications"], 2)
        self.assertNotContains(resp_mem, self.group_b.name)
        self.assertNotContains(resp_mem, reverse("manage_journals"))
        self.assertContains(resp_mem, "cas_partition=unclassified")

        self.assertEqual(mem_client.get(reverse("research_stats"), {"group": self.group_b.pk}).status_code, 404)

    def test_detail_and_bibliography_display_journal_rankings_and_admin_edit_link(self):
        detail_url = reverse("material_detail", args=[self.mat_a1.pk])
        edit_journal_url = reverse("edit_journal", args=[self.journal_classified.pk])

        staff_client = Client()
        staff_client.force_login(self.staff)
        resp_staff = staff_client.get(detail_url)
        self.assertEqual(resp_staff.status_code, 200)
        self.assertContains(resp_staff, "中科院分区：1区")
        self.assertContains(resp_staff, ">Top<")
        self.assertContains(resp_staff, "CCF A")
        self.assertContains(resp_staff, "IF 7.700")
        self.assertContains(resp_staff, edit_journal_url)

        mem_client = Client()
        mem_client.force_login(self.member_a)
        resp_mem = mem_client.get(detail_url)
        self.assertEqual(resp_mem.status_code, 200)
        self.assertContains(resp_mem, "中科院分区：1区")
        self.assertContains(resp_mem, "CCF A")
        self.assertNotContains(resp_mem, edit_journal_url)

    def test_api_v1_journals_crud_sync_merge_io_sod_and_openapi_parity(self):
        client = Client()
        staff_rw_pat = _make_pat(self.staff, name="staff-rw", scopes=["read", "write"])
        staff_ro_pat = _make_pat(self.staff, name="staff-ro", scopes=["read"])
        member_rw_pat = _make_pat(self.member_a, name="member-rw", scopes=["read", "write"])
        auditor_rw_pat = _make_pat(self.auditor, name="auditor-rw", scopes=["read", "write"])
        ops_rw_pat = _make_pat(self.ops_admin, name="ops-rw", scopes=["read", "write"])

        # 1) Unauthenticated -> 401
        self.assertEqual(client.get(reverse("agent_api:journals_list_create")).status_code, 401)

        # 2) Read-only access works for member & read PAT
        list_resp = client.get(
            reverse("agent_api:journals_list_create"),
            {"cas_partition": "1区"},
            HTTP_AUTHORIZATION=f"Bearer {member_rw_pat}",
        )
        self.assertEqual(list_resp.status_code, 200)
        self.assertTrue(any(j["id"] == self.journal_classified.pk for j in list_resp.json()["items"]))

        uncl_resp = client.get(
            reverse("agent_api:journals_list_create"),
            {"filter": "unclassified"},
            HTTP_AUTHORIZATION=f"Bearer {staff_ro_pat}",
        )
        self.assertEqual(uncl_resp.status_code, 200)
        self.assertTrue(any(j["id"] == self.journal_unclassified.pk for j in uncl_resp.json()["items"]))

        # 3) Write endpoints enforce scope (read-only PAT -> 403), staff (member -> 403), and SoD (auditor/ops_admin -> 403)
        create_url = reverse("agent_api:journals_list_create")
        for bad_pat in (staff_ro_pat, member_rw_pat, auditor_rw_pat, ops_rw_pat):
            r = client.post(
                create_url,
                data=json.dumps({"name": "Blocked API Journal"}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {bad_pat}",
            )
            self.assertEqual(r.status_code, 403)
        for bad_pat in (member_rw_pat, auditor_rw_pat, ops_rw_pat):
            self.assertEqual(
                client.post(
                    reverse("agent_api:journal_sync"),
                    data=json.dumps({"dry_run": True}),
                    content_type="application/json",
                    HTTP_AUTHORIZATION=f"Bearer {bad_pat}",
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    reverse("agent_api:journal_merge"),
                    data=json.dumps(
                        {"target_id": self.journal_classified.pk, "source_ids": [self.journal_unclassified.pk]}
                    ),
                    content_type="application/json",
                    HTTP_AUTHORIZATION=f"Bearer {bad_pat}",
                ).status_code,
                403,
            )

        # 4) CRUD lifecycle with unrestricted staff write PAT
        auth_rw = {"HTTP_AUTHORIZATION": f"Bearer {staff_rw_pat}"}
        bad_top_resp = client.post(
            create_url,
            data=json.dumps({"name": "Bare Top API Journal", "cas_partition": "Top"}),
            content_type="application/json",
            **auth_rw,
        )
        self.assertEqual(bad_top_resp.status_code, 400)

        created_resp = client.post(
            create_url,
            data=json.dumps(
                {
                    "name": "API Created Journal",
                    "abbreviation": "ACJ",
                    "aliases": ["ACJ-Alias"],
                    "cas_partition": "1区 Top",
                    "ccf_rank": "A",
                    "impact_factor": "12.345",
                    "issn": "99998888",
                    "ranking_source": "API Test",
                }
            ),
            content_type="application/json",
            **auth_rw,
        )
        self.assertEqual(created_resp.status_code, 201, created_resp.content)
        j_data = created_resp.json()["journal"]
        j_id = j_data["id"]
        self.assertEqual(j_data["cas_partition"], "1区")
        self.assertTrue(j_data["is_top"])
        self.assertEqual(j_data["issn"], "9999-8888")

        detail_url = reverse("agent_api:journal_detail", args=[j_id])
        self.assertEqual(client.get(detail_url, **auth_rw).status_code, 200)

        patch_resp = client.patch(
            detail_url,
            data=json.dumps({"cas_partition": "2区", "is_top": False, "aliases": ["ACJ-Updated"]}),
            content_type="application/json",
            **auth_rw,
        )
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.json()["journal"]["cas_partition"], "2区")
        self.assertFalse(patch_resp.json()["journal"]["is_top"])
        self.assertEqual(patch_resp.json()["journal"]["aliases"], ["ACJ-Updated"])

        # 5) Sync, Merge, and IO endpoints
        sync_dry = client.post(
            reverse("agent_api:journal_sync"),
            data=json.dumps({"dry_run": True}),
            content_type="application/json",
            **auth_rw,
        )
        self.assertEqual(sync_dry.status_code, 200)
        self.assertTrue(sync_dry.json()["dry_run"])

        dup_for_merge = Journal.objects.create(name="API Merge Source", is_active=True)
        merge_resp = client.post(
            reverse("agent_api:journal_merge"),
            data=json.dumps({"target_id": j_id, "source_ids": [dup_for_merge.pk]}),
            content_type="application/json",
            **auth_rw,
        )
        self.assertEqual(merge_resp.status_code, 200)
        self.assertEqual(merge_resp.json()["target_id"], j_id)

        io_export = client.get(reverse("agent_api:journal_io"), {"format": "csv"}, **auth_rw)
        self.assertEqual(io_export.status_code, 200)
        self.assertIn("text/csv", io_export["Content-Type"])

        csv_upload = SimpleUploadedFile(
            "api_journals.csv",
            "期刊名称,中科院分区,CCF等级\nAPI CSV Imported Journal,1区 Top,B\n".encode(),
            content_type="text/csv",
        )
        io_import_dry = client.post(
            reverse("agent_api:journal_io"),
            data={"file": csv_upload, "dry_run": "true"},
            **auth_rw,
        )
        self.assertEqual(io_import_dry.status_code, 200)
        self.assertEqual(io_import_dry.json()["created_count"], 1)

        # DELETE soft-deactivates journal
        del_resp = client.delete(detail_url, **auth_rw)
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(del_resp.json()["is_active"])
        self.assertTrue(AuditLog.objects.filter(action="journal.deactivate", object_id=str(j_id)).exists())

        # 6) /api/v1/stats/research/ & OpenAPI parity check
        stats_api = client.get(reverse("agent_api:research_stats"), HTTP_AUTHORIZATION=f"Bearer {staff_ro_pat}")
        self.assertEqual(stats_api.status_code, 200)
        self.assertTrue(stats_api.json()["ok"])

        schema = build_openapi_schema()
        paths = schema["paths"]
        for expected_path in (
            "/api/v1/journals/",
            "/api/v1/journals/{journal_id}/",
            "/api/v1/journals/sync/",
            "/api/v1/journals/merge/",
            "/api/v1/journals/io/",
        ):
            self.assertIn(expected_path, paths)

    def test_journal_rankings_service_and_management_extra_branches(self):
        from openpyxl import Workbook

        from library.services.journal_rankings import (
            import_journals_csv_xlsx,
            sync_journals_from_builtin,
        )

        # 1) Service-level import_journals_csv_xlsx (XLSX valid + overwrite + invalid rows + missing header + bad ext)
        wb = Workbook()
        ws = wb.active
        ws.append(["name", "abbreviation", "aliases", "cas_partition", "is_top", "ccf_rank", "impact_factor", "issn"])
        ws.append(["P1 XLSX Journal", "P1XJ", "P1X; P1-X", "1区", "true", "A", "9.5", "2095-1111"])
        ws.append(["P1 Bad Row", "", "", "Top", "false", "Z", "not_num", "bad"])
        ws.append(["", "", "", "", "", "", "", ""])
        buf = io.BytesIO()
        wb.save(buf)
        xlsx_upload = SimpleUploadedFile("journals.xlsx", buf.getvalue(), content_type="application/octet-stream")
        res_dry = import_journals_csv_xlsx(xlsx_upload, dry_run=True, actor=self.staff)
        self.assertEqual(res_dry["created_count"], 1)
        self.assertGreaterEqual(res_dry["error_count"], 1)

        wb_ok = Workbook()
        ws_ok = wb_ok.active
        ws_ok.append(
            ["name", "abbreviation", "aliases", "cas_partition", "is_top", "ccf_rank", "impact_factor", "issn"]
        )
        ws_ok.append(["P1 XLSX Journal", "P1XJ", "P1X; P1-X", "1区", "true", "A", "9.5", "2095-1111"])
        buf_ok = io.BytesIO()
        wb_ok.save(buf_ok)
        res_apply = import_journals_csv_xlsx(
            SimpleUploadedFile("journals_ok.xlsx", buf_ok.getvalue(), content_type="application/octet-stream"),
            dry_run=False,
            overwrite=True,
            actor=self.staff,
        )
        self.assertEqual(res_apply["created_count"], 1)
        created_j = Journal.objects.get(name="P1 XLSX Journal")
        self.assertTrue(created_j.is_top)

        # Overwrite existing via CSV
        csv_bytes = (
            "name,abbreviation,cas_partition,is_top,ccf_rank,impact_factor,issn\n"
            "P1 XLSX Journal,P1XJ-2,2区,false,B,4.25,2095-1111\n"
        ).encode()
        res_ovr = import_journals_csv_xlsx(
            SimpleUploadedFile("upd.csv", csv_bytes, content_type="text/csv"),
            dry_run=False,
            overwrite=True,
            actor=self.staff,
        )
        self.assertGreaterEqual(res_ovr["updated_count"], 1)
        created_j.refresh_from_db()
        self.assertEqual(created_j.cas_partition, "2区")
        self.assertFalse(created_j.is_top)

        # Missing header & unsupported extension raise ValueError
        with self.assertRaises(ValueError):
            import_journals_csv_xlsx(SimpleUploadedFile("bad.csv", b"title,issn\nA,123\n"), dry_run=True)
        with self.assertRaises(ValueError):
            import_journals_csv_xlsx(SimpleUploadedFile("bad.txt", b"hello"), dry_run=True)

        # 2) detect_duplicate_journals & merge_journals error & alias merge branches
        j_dup_a = Journal.objects.create(name="P1 Dup Target", aliases=["Dup A"], issn="1111-2222")
        j_dup_b = Journal.objects.create(name="P1 Dup Source", aliases=["Dup B"], cas_partition="2区", ccf_rank="B")
        with self.assertRaises(ValueError):
            merge_journals(j_dup_a.pk, [j_dup_a.pk], actor=self.staff)
        with self.assertRaises(LookupError):
            merge_journals(9999999, [j_dup_b.pk], actor=self.staff)
        with self.assertRaises(LookupError):
            merge_journals(j_dup_a.pk, [9999999], actor=self.staff)

        m_res = merge_journals(j_dup_a.pk, [j_dup_b.pk], actor=self.staff, source_channel="web")
        self.assertEqual(m_res["target_id"], j_dup_a.pk)
        j_dup_a.refresh_from_db()
        self.assertIn("Dup B", j_dup_a.aliases)

        # sync_journals_from_builtin with create_missing=False + overwrite=True
        sync_res = sync_journals_from_builtin(
            overwrite=True, dry_run=True, merge_conferences=True, create_missing=False, actor=self.staff
        )
        self.assertEqual(sync_res["created_count"], 0)
        self.assertIsInstance(detect_duplicate_journals(), list)

        # 3) /manage/journals/ web UI error, deactivate, merge_preview/merge_apply, and import error branches
        self.client.force_login(self.staff)
        mj_url = reverse("manage_journals")
        # Duplicate create & invalid CAS/CCF
        r_dup = self.client.post(mj_url, {"action": "create", "name": j_dup_a.name, "cas_partition": "Top"})
        self.assertEqual(r_dup.status_code, 200)
        self.assertFalse(r_dup.context["form"].is_valid())

        # Edit invalid CAS/CCF/IF then valid edit
        r_bad_edit = self.client.post(
            reverse("edit_journal", args=[created_j.pk]),
            {
                "action": "update",
                "name": created_j.name,
                "cas_partition": "Top",
                "ccf_rank": "Z",
                "impact_factor": "-5",
            },
        )
        self.assertEqual(r_bad_edit.status_code, 200)

        # Quick edit (invalid IF then valid quick_edit)
        r_qe_bad = self.client.post(
            mj_url,
            {
                "action": "quick_edit",
                "journal_id": str(created_j.pk),
                "cas_partition": "1区",
                "ccf_rank": "A",
                "impact_factor": "-1",
            },
        )
        self.assertEqual(r_qe_bad.status_code, 200)
        r_qe_ok = self.client.post(
            mj_url,
            {
                "action": "quick_edit",
                "journal_id": str(created_j.pk),
                "cas_partition": "1区",
                "is_top": "1",
                "ccf_rank": "A",
                "impact_factor": "12.5",
                "issn": "2095-1111",
            },
        )
        self.assertEqual(r_qe_ok.status_code, 302)
        created_j.refresh_from_db()
        self.assertTrue(created_j.is_top)

        # Merge validation error + merge_apply via web UI
        j_src2 = Journal.objects.create(name="P1 Web Merge Src")
        r_m_err = self.client.post(mj_url, {"action": "merge_apply", "target_id": str(j_dup_a.pk)})
        self.assertEqual(r_m_err.status_code, 200)
        r_m_ok = self.client.post(
            mj_url,
            {"action": "merge_apply", "target_id": str(j_dup_a.pk), "source_ids": [str(j_src2.pk)]},
        )
        self.assertEqual(r_m_ok.status_code, 302)
        self.assertFalse(Journal.objects.filter(pk=j_src2.pk).exists())

        # Import preview missing file & invalid CSV via web UI
        r_imp_empty = self.client.post(mj_url, {"action": "import_preview"})
        self.assertEqual(r_imp_empty.status_code, 200)
        r_imp_bad = self.client.post(
            mj_url,
            {"action": "import_apply", "ranking_file": SimpleUploadedFile("bad.txt", b"noop")},
        )
        self.assertEqual(r_imp_bad.status_code, 200)

        # Export CSV/XLSX/template with formula neutralization
        r_exp_csv = self.client.get(mj_url, {"export": "csv"})
        self.assertEqual(r_exp_csv.status_code, 200)
        self.assertIn(b"'=CMD", r_exp_csv.content)
        self.assertEqual(self.client.get(mj_url, {"export": "xlsx"}).status_code, 200)
        self.assertEqual(self.client.get(mj_url, {"export": "template"}).status_code, 200)

    def test_bibliography_matching_and_bib_import_extra_branches(self):
        from django.contrib.auth import get_user_model

        from library.models import ArchiveGroup, Folder, GroupMembership, Material, PublicationMetadata
        from library.services.bib_import import extract_extra_bib_tags, validate_bib_entry_overrides
        from library.services.bibliography import (
            annotate_bib_duplicates,
            build_author_filter_q,
            build_author_role_filter_q,
            build_journal_filter_q,
            build_publication_duplicate_maps,
            extract_publication_arxiv_id,
            match_active_journal,
            normalize_bib_keywords,
            publication_matches_author,
            publication_matches_author_role,
            publication_matches_journal,
        )

        User = get_user_model()
        u = User.objects.create_user(username="p1_bib_u", password="x")
        g = ArchiveGroup.objects.create(name="P1 Bib Group")
        GroupMembership.objects.create(user=u, group=g, role="manager")
        f = Folder.objects.create(group=g, name="Bib Root", created_by=u)
        j = Journal.objects.create(name="P1 Bib Journal", abbreviation="P1BJ", cas_partition="1区", ccf_rank="A")

        m = Material.objects.create(
            title="P1 Bib Paper One",
            folder=f,
            uploaded_by=u,
            record_type=Material.RecordType.PUBLICATION,
            extra_metadata={"source_note": "arXiv:2402.12345"},
        )
        m.groups.add(g)
        pub = PublicationMetadata.objects.create(
            material=m,
            authors="Zhang, San and Li, Si",
            publication_year=2024,
            journal=j,
            journal_name="P1 Bib Journal",
            author_role=PublicationMetadata.AuthorRole.FIRST,
            doi="10.1000/p1.bib.1",
            bibtex_raw="@article{k1, author_role={first}, corresponding={Li, Si}, shortjournal={P1BJ}, eprint={2402.12345}}",
        )

        self.assertFalse(publication_matches_author(None, "Zhang"))
        self.assertTrue(publication_matches_author(pub, ""))
        self.assertTrue(publication_matches_author(pub, "Zhang"))
        self.assertFalse(publication_matches_author(pub, "Nobody"))
        self.assertEqual(len(build_author_filter_q("")), 0)
        self.assertTrue(Material.objects.filter(build_author_filter_q("San Zhang")).filter(pk=m.pk).exists())

        self.assertFalse(publication_matches_journal(None, "P1BJ"))
        self.assertTrue(publication_matches_journal(pub, ""))
        self.assertTrue(publication_matches_journal(pub, "P1BJ"))
        self.assertEqual(len(build_journal_filter_q("")), 0)
        self.assertTrue(Material.objects.filter(build_journal_filter_q("P1BJ")).filter(pk=m.pk).exists())

        self.assertEqual(len(build_author_role_filter_q("")), 0)
        self.assertFalse(publication_matches_author_role(None, "first"))
        self.assertTrue(publication_matches_author_role(pub, ""))
        self.assertTrue(publication_matches_author_role(pub, "first"))

        lookup_tuple = ({"p1 bib journal": j}, {"p1bj": j})
        self.assertIsNone(match_active_journal(""))
        self.assertEqual(match_active_journal("P1BJ", journal_lookup=lookup_tuple), j)

        kw = normalize_bib_keywords(
            "Alpha, beta, ALPHA, " + ", ".join(f"Tag{i}" for i in range(60)), existing_tags="Beta", max_length=60
        )
        self.assertLessEqual(len(kw), 60)

        self.assertEqual(
            extract_publication_arxiv_id(extra_metadata={"source_note": "https://arxiv.org/abs/2403.54321v2"}),
            "2403.54321",
        )
        self.assertEqual(extract_publication_arxiv_id(bibtex_raw="eprint={2404.11111}"), "2404.11111")
        self.assertEqual(extract_publication_arxiv_id(), "")

        doi_map, title_map, arxiv_map = build_publication_duplicate_maps(u)
        entries = [
            {"index": 0, "title": "P1 Bib Paper One", "doi": "10.1000/p1.bib.1", "arxiv_id": "2402.12345"},
            {"index": 1, "title": "New Batch Paper", "doi": "10.1000/batch.1", "arxiv_id": "2501.99999"},
            {"index": 2, "title": "New Batch Paper", "doi": "10.1000/batch.1", "arxiv_id": "2501.99999"},
        ]
        annotated = annotate_bib_duplicates(entries, doi_map, title_map, arxiv_map)
        self.assertTrue(annotated[0]["has_duplicate"])
        self.assertFalse(annotated[1]["has_duplicate"])
        self.assertTrue(annotated[2]["has_duplicate"])

        extra_tags = extract_extra_bib_tags(pub.bibtex_raw)
        self.assertEqual(extra_tags["author_role"], "first")
        self.assertEqual(extra_tags["journal_abbreviation"], "P1BJ")
        self.assertEqual(
            extract_extra_bib_tags(""), {"author_role": "", "corresponding_authors": "", "journal_abbreviation": ""}
        )
        parsed_ov, err_ov = validate_bib_entry_overrides(
            [{"author_role": "first", "journal_abbreviation": "P1BJ"}],
            entry_count=1,
        )
        self.assertIsNone(err_ov)
        self.assertEqual(parsed_ov[0]["author_role"], "first")
        self.assertIsNotNone(validate_bib_entry_overrides([{"bad_key": 1}], entry_count=1)[1])

        # Exercise import_journals_csv_xlsx update-all-fields + error rows + corrupted xlsx
        from django.core.files.uploadedfile import SimpleUploadedFile

        from library.services.journal_rankings import import_journals_csv_xlsx

        with self.assertRaises(ValueError):
            import_journals_csv_xlsx(SimpleUploadedFile("bad.xlsx", b"not-xlsx"), dry_run=True)
        with self.assertRaises(ValueError):
            import_journals_csv_xlsx(SimpleUploadedFile("empty.csv", b"name\n"), dry_run=True)
        with self.assertRaises(ValueError):
            import_journals_csv_xlsx(SimpleUploadedFile("noname.csv", b"abbreviation\nABC\n"), dry_run=True)

        bad_rows_csv = (
            "name,abbreviation,cas_partition,is_top,ccf_rank,impact_factor,issn,aliases,is_active\n"
            ",E1,1区,yes,A,5.0,1111-2222,A1,true\n"
            "Dup Row,D1,1区,yes,A,5.0,1111-2222,A1,true\n"
            "Dup Row,D2,1区,yes,A,5.0,1111-2222,A2,true\n"
            "Bad Top,BT,1区,notbool,A,5.0,1111-2222,A3,true\n"
            "Bad IF1,BI1,1区,true,A,1500,1111-2222,A4,true\n"
            "Bad IF2,BI2,1区,true,A,NaN,1111-2222,A5,true\n"
            "Bad Act,BA,1区,true,A,5.0,1111-2222,A6,notbool\n"
        ).encode()
        err_res = import_journals_csv_xlsx(SimpleUploadedFile("errs.csv", bad_rows_csv), dry_run=True)
        self.assertGreaterEqual(len(err_res["errors"]), 6)

        # Full update of existing journal `j` (linked to `pub`) across all 8 fields
        j_up = Journal.objects.create(name="P1 Import Update Target", abbreviation="PIU0")
        m_up = Material.objects.create(
            title="Linked For Import Update",
            folder=f,
            uploaded_by=u,
            record_type=Material.RecordType.PUBLICATION,
        )
        m_up.groups.add(g)
        PublicationMetadata.objects.create(material=m_up, journal=j_up, journal_name=j_up.name, publication_year=2025)
        upd_csv = (
            "name,abbreviation,cas_partition,is_top,ccf_rank,impact_factor,issn,aliases,ranking_source\n"
            'P1 Import Update Target,PIU1,1区,true,A,14.250,2095-8888,"Alias One; Alias Two",Manual Sheet\n'
        ).encode()
        res_upd = import_journals_csv_xlsx(
            SimpleUploadedFile("upd.csv", upd_csv),
            dry_run=False,
            overwrite=True,
            actor=u,
        )
        self.assertEqual(res_upd["updated_count"], 1)
        j_up.refresh_from_db()
        self.assertEqual(j_up.abbreviation, "PIU1")
        self.assertTrue(j_up.is_top)
        self.assertEqual(j_up.ccf_rank, "A")
        self.assertEqual(j_up.ranking_source, "Manual Sheet")

        # /api/v1/journals/ validation branches (name, abbreviation, ccf_rank, impact_factor)
        import json

        from library.models import PersonalAccessToken

        staff_u = User.objects.create_user(username="p1_api_staff", password="x", is_staff=True)
        _, p1_tok = PersonalAccessToken.create_token(user=staff_u, name="p1-staff", scopes=["read", "write"])
        p1_auth = {"HTTP_AUTHORIZATION": f"Bearer {p1_tok}"}
        for bad_j in (
            {"name": ""},
            {"name": "P1 Import Update Target"},
            {"name": "P1 API Bad Abbr", "abbreviation": 123},
            {"name": "P1 API Bad CCF1", "ccf_rank": 123},
            {"name": "P1 API Bad CCF2", "ccf_rank": "Z"},
            {"name": "P1 API Bad IF1", "impact_factor": True},
            {"name": "P1 API Bad IF2", "impact_factor": "NaN"},
            {"name": "P1 API Bad IF3", "impact_factor": "1200"},
        ):
            self.assertEqual(
                self.client.post(
                    "/api/v1/journals/",
                    data=json.dumps(bad_j),
                    content_type="application/json",
                    **p1_auth,
                ).status_code,
                400,
            )
        r_j_ok = self.client.post(
            "/api/v1/journals/",
            data=json.dumps({"name": "P1 API Clean J", "ccf_rank": None, "impact_factor": ""}),
            content_type="application/json",
            **p1_auth,
        )
        self.assertEqual(r_j_ok.status_code, 201)

        # /manage/journals/ _filtered_journals_queryset filter branches
        self.client.force_login(staff_u)
        mj_url = reverse("manage_journals")
        for params in (
            {"filter": "bogus"},
            {"cas_partition": "bogus"},
            {"ccf_rank": "bogus"},
            {"cas_partition": "unclassified"},
            {"cas_partition": "1区"},
            {"ccf_rank": "unclassified"},
            {"ccf_rank": "A"},
        ):
            self.assertEqual(self.client.get(mj_url, params).status_code, 200, params)
