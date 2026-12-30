from pathlib import Path
import re
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import (
    ArchiveGroup,
    AuditLog,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialCollection,
    MaterialRelation,
    PublicationMetadata,
    RecentMaterialAccess,
    SavedFilter,
    StarredMaterial,
    UserAccountState,
)
from ..services.bibliography import normalize_doi, normalize_title, parse_bibtex, parse_bibtex_batch
from ..services.folders import create_folder
from ..services.uploads import create_version


class Phase3WorkflowsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.staff = User.objects.create_user(
            username="p3_wf_staff",
            password="SafePassword!2026",
            first_name="明",
            last_name="张",
            is_staff=True,
            is_superuser=True,
        )
        cls.member = User.objects.create_user(
            username="p3_wf_member",
            password="SafePassword!2026",
            first_name="华",
            last_name="李",
        )
        cls.peer = User.objects.create_user(
            username="p3_wf_peer",
            password="SafePassword!2026",
            first_name="敏",
            last_name="王",
        )
        cls.outsider = User.objects.create_user(
            username="p3_wf_outsider",
            password="SafePassword!2026",
        )
        for user in (cls.staff, cls.member, cls.peer, cls.outsider):
            UserAccountState.objects.create(user=user, must_change_password=False)

        cls.group_shared = ArchiveGroup.objects.create(name="协同科研组")
        cls.group_shared.members.add(cls.staff, cls.member, cls.peer)
        cls.group_shared.managers.add(cls.staff)

        cls.group_private = ArchiveGroup.objects.create(name="保密课题组")
        cls.group_private.members.add(cls.staff)
        cls.group_private.managers.add(cls.staff)

        cls.shared_folder = create_folder(cls.group_shared, None, "实验归档", cls.staff)
        cls.private_folder = create_folder(cls.group_private, None, "涉密归档", cls.staff)
        cls.category = MaterialCategory.objects.create(name="论文与数据")
        cls.collection = MaterialCollection.objects.create(name="年度合集", created_by=cls.staff)
        cls.collection.groups.add(cls.group_shared)
        cls.journal = Journal.objects.create(name="Nature Photonics", abbreviation="Nat. Photonics")

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        media_override = override_settings(MEDIA_ROOT=Path(self.temp_dir.name), MEILI_ENABLED=False)
        media_override.enable()
        self.addCleanup(media_override.disable)

    def _create_material(
        self,
        *,
        title="测试资料",
        group=None,
        folder=None,
        uploader=None,
        filename="paper.pdf",
        content=b"%PDF-1.4\n%test\n",
        record_type=Material.RecordType.MATERIAL,
        with_version=True,
    ):
        target_group = group or self.group_shared
        target_folder = (
            folder
            if folder is not None
            else (self.shared_folder if target_group == self.group_shared else self.private_folder)
        )
        owner = uploader or self.member
        material = Material.objects.create(
            title=title,
            description="用于工作流测试的资料",
            category=self.category,
            tags="光谱, 测试",
            record_type=record_type,
            uploaded_by=owner,
            folder=target_folder,
        )
        material.groups.add(target_group)
        if with_version:
            version = create_version(
                material=material,
                uploaded_file=SimpleUploadedFile(filename, content),
                user=owner,
                version_number=1,
            )
            material.current_version = version
            material.save(update_fields=["current_version"])
        return material

    # ------------------------------------------------------------------
    # M1 follow-up fixes
    # ------------------------------------------------------------------
    def test_m1_followup_forms_assume_scheme_and_annotation_save_update_fields(self):
        from ..forms import MaterialMetadataForm, UploadMetadataForm

        self.assertEqual(UploadMetadataForm().fields["url"].assume_scheme, "https")
        self.assertEqual(MaterialMetadataForm().fields["url"].assume_scheme, "https")

        mat = self._create_material(title="批注保存测试")
        v1 = mat.current_version
        v2 = create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile("v2.pdf", b"%PDF-1.4\nv2"),
            user=self.member,
            version_number=2,
        )
        ann = MaterialAnnotation.objects.create(material=mat, version=v1, author=self.member, body="初始批注")
        self.assertEqual(ann.version_number, 1)

        # Updating body via update_fields without version does not touch version
        ann.body = "仅更新正文"
        with self.assertNumQueries(1):
            ann.save(update_fields=["body", "updated_at"])
        ann.refresh_from_db()
        self.assertEqual(ann.body, "仅更新正文")
        self.assertEqual(ann.version_number, 1)

        # Updating via version_id in update_fields syncs version_number
        ann.version_id = v2.pk
        ann.save(update_fields=["version_id"])
        ann.refresh_from_db()
        self.assertEqual(ann.version_number, 2)

    def test_m1_followup_relation_link_and_soft_deleted_folder_exclusion(self):
        m1 = self._create_material(title="主论文")
        soft_folder = create_folder(self.group_shared, None, "待删除目录", self.staff)
        m2 = self._create_material(title="软删目录内资料", folder=soft_folder)
        m3 = self._create_material(title="有效关联资料")

        rel1, created1 = MaterialRelation.link(m1, m2, created_by=self.staff)
        self.assertTrue(created1)
        rel_dup, created_dup = MaterialRelation.link(m2, m1, created_by=self.member)
        self.assertFalse(created_dup)
        self.assertEqual(rel_dup.pk, rel1.pk)

        MaterialRelation.link(m1, m3, created_by=self.staff)

        soft_folder.deleted_at = timezone.now()
        soft_folder.save(update_fields=["deleted_at"])

        # Default accessible_queryset=None also excludes soft-deleted folders
        default_related = set(MaterialRelation.related_materials_for(m1).values_list("pk", flat=True))
        self.assertEqual(default_related, {m3.pk})
        default_pairs = MaterialRelation.relation_pairs_for(m1)
        self.assertEqual([t.pk for _, t in default_pairs], [m3.pk])

    def test_m1_followup_relation_link_recovers_integrity_error(self):
        from unittest.mock import patch

        m1 = self._create_material(title="并发一")
        m2 = self._create_material(title="并发二")
        existing = MaterialRelation.objects.create(from_material=m1, to_material=m2, created_by=self.staff)

        orig_filter = MaterialRelation.objects.filter
        call_count = {"n": 0}

        def fake_filter(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return MaterialRelation.objects.none()
            return orig_filter(*args, **kwargs)

        with (
            patch.object(MaterialRelation.objects, "filter", side_effect=fake_filter),
            patch.object(MaterialRelation.objects, "create", side_effect=IntegrityError("dup")),
        ):
            rel, created = MaterialRelation.link(m1, m2, created_by=self.member)
        self.assertFalse(created)
        self.assertEqual(rel.pk, existing.pk)

    # ------------------------------------------------------------------
    # F5: Personal & Team Workspace Views
    # ------------------------------------------------------------------
    def test_f5_recent_access_recorded_on_detail_preview_download_not_preview_content(self):
        mat = self._create_material(title="访问记录测试", filename="doc.pdf", content=b"%PDF-1.4\n%ok\n")
        self.client.force_login(self.member)

        # preview_content alone does not record RecentMaterialAccess
        resp_content = self.client.get(reverse("preview_content", args=[mat.pk]))
        self.assertEqual(resp_content.status_code, 200)
        self.assertFalse(RecentMaterialAccess.objects.filter(user=self.member, material=mat).exists())

        # detail records it
        self.assertEqual(self.client.get(reverse("material_detail", args=[mat.pk])).status_code, 200)
        self.assertEqual(RecentMaterialAccess.objects.filter(user=self.member, material=mat).count(), 1)
        t1 = RecentMaterialAccess.objects.get(user=self.member, material=mat).accessed_at

        # preview records / updates timestamp
        self.assertEqual(self.client.get(reverse("preview_material", args=[mat.pk])).status_code, 200)
        t2 = RecentMaterialAccess.objects.get(user=self.member, material=mat).accessed_at
        self.assertGreaterEqual(t2, t1)

        # download records / updates timestamp
        resp_dl = self.client.get(reverse("download_material", args=[mat.pk]))
        self.assertEqual(resp_dl.status_code, 200)
        t3 = RecentMaterialAccess.objects.get(user=self.member, material=mat).accessed_at
        self.assertGreaterEqual(t3, t2)

        # Outsider gets 404 and no record
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse("material_detail", args=[mat.pk])).status_code, 404)
        self.assertFalse(RecentMaterialAccess.objects.filter(user=self.outsider, material=mat).exists())

    def test_f5_star_toggle_and_workspace_views_concealment(self):
        mat_shared = self._create_material(title="星标共享资料", uploader=self.staff)
        mat_private = self._create_material(title="保密组资料", group=self.group_private, uploader=self.staff)

        self.client.force_login(self.member)
        # Cannot star inaccessible material
        self.assertEqual(self.client.post(reverse("material_star_toggle", args=[mat_private.pk])).status_code, 404)
        self.assertFalse(StarredMaterial.objects.filter(user=self.member, material=mat_private).exists())

        # HTML POST star + open-redirect protection
        resp_html = self.client.post(
            reverse("material_star_toggle", args=[mat_shared.pk]),
            data={"next": "https://evil.example/phish"},
        )
        self.assertRedirects(resp_html, reverse("material_detail", args=[mat_shared.pk]), fetch_redirect_response=False)
        self.assertTrue(StarredMaterial.objects.filter(user=self.member, material=mat_shared).exists())
        self.assertTrue(
            AuditLog.objects.filter(actor=self.member, action="material.star", object_id=str(mat_shared.pk)).exists()
        )

        # Starred page shows mat_shared
        starred_resp = self.client.get(reverse("workspace_starred"))
        self.assertEqual(starred_resp.status_code, 200)
        self.assertContains(starred_resp, "星标共享资料")

        # JSON unstar + restar
        resp_json = self.client.post(
            reverse("material_star_toggle", args=[mat_shared.pk]),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(resp_json.status_code, 200)
        self.assertEqual(resp_json.json(), {"ok": True, "starred": False, "count": 0})
        self.assertTrue(
            AuditLog.objects.filter(actor=self.member, action="material.unstar", object_id=str(mat_shared.pk)).exists()
        )

        # Re-star & record recent access for peer and member
        self.client.post(reverse("material_star_toggle", args=[mat_shared.pk]))
        RecentMaterialAccess.record(self.member, mat_shared)
        RecentMaterialAccess.record(self.peer, mat_shared)
        RecentMaterialAccess.record(self.staff, mat_private)

        recent_all = self.client.get(reverse("workspace_recent"))
        self.assertEqual(recent_all.status_code, 200)
        self.assertContains(recent_all, "星标共享资料")
        self.assertNotContains(recent_all, "保密组资料")

        recent_personal = self.client.get(reverse("workspace_recent"), {"tab": "personal"})
        self.assertEqual(recent_personal.status_code, 200)
        self.assertContains(recent_personal, "星标共享资料")

        recent_team = self.client.get(reverse("workspace_recent"), {"tab": "team"})
        self.assertEqual(recent_team.status_code, 200)
        self.assertContains(recent_team, "王敏")

        # Revoke group membership -> concealed from both starred and recent!
        self.group_shared.members.remove(self.member)
        self.assertNotContains(self.client.get(reverse("workspace_starred")), "星标共享资料")
        self.assertNotContains(self.client.get(reverse("workspace_recent")), "星标共享资料")
        self.group_shared.members.add(self.member)

        # Soft-delete material -> concealed from both starred and recent!
        mat_shared.deleted_at = timezone.now()
        mat_shared.save(update_fields=["deleted_at"])
        self.assertNotContains(self.client.get(reverse("workspace_starred")), "星标共享资料")
        self.assertNotContains(self.client.get(reverse("workspace_recent")), "星标共享资料")

    def test_f5_workspace_recent_paginated_total_count(self):
        self.client.force_login(self.member)
        for idx in range(22):
            mat = self._create_material(title=f"分页最近资料 {idx}", uploader=self.staff, with_version=False)
            RecentMaterialAccess.record(self.member, mat)

        personal_resp = self.client.get(reverse("workspace_recent"), {"tab": "personal"})
        self.assertEqual(personal_resp.status_code, 200)
        self.assertContains(personal_resp, "22 项")

        team_resp = self.client.get(reverse("workspace_recent"), {"tab": "team"})
        self.assertEqual(team_resp.status_code, 200)
        self.assertContains(team_resp, "22 项")

    def test_f5_aria_current_page_strictly_one_across_all_routes(self):
        mat = self._create_material(title="导航高亮测试")
        self.client.force_login(self.staff)
        route_urls = [
            reverse("home"),
            reverse("workspace_starred"),
            reverse("workspace_recent"),
            reverse("saved_filters"),
            reverse("projects"),
            reverse("project_detail", args=[self.group_shared.pk]),
            reverse("folder_root", args=[self.group_shared.pk]),
            reverse("folder_browse", args=[self.group_shared.pk, self.shared_folder.pk]),
            reverse("publications"),
            reverse("publications_import_bib"),
            reverse("upload"),
            reverse("my_upload_batches"),
            reverse("material_detail", args=[mat.pk]),
            reverse("edit_material", args=[mat.pk]),
            reverse("personal_settings"),
            reverse("manage_collections"),
            reverse("recycle_bin"),
            reverse("system_status"),
            reverse("management_home"),
        ]
        for url in route_urls:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                html = resp.content.decode()
                panel_match = re.search(
                    r'<div class="workspace-nav-panel"[^>]*>(.*?)<main\b',
                    html,
                    re.S,
                )
                self.assertIsNotNone(panel_match)
                nav_blocks = re.findall(r"<nav\b[^>]*>(.*?)</nav>", panel_match.group(1), re.S)
                self.assertGreaterEqual(len(nav_blocks), 1)
                panel_nav_html = "\n".join(nav_blocks)
                self.assertEqual(panel_nav_html.count('aria-current="page"'), 1)
                self.assertEqual(html.count('aria-current="page"'), 1)

    # ------------------------------------------------------------------
    # F6: Server-Synced Saved Filters
    # ------------------------------------------------------------------
    def test_f6_saved_filters_crud_isolation_and_home_ssr(self):
        self._create_material(title="tactile sensor paper")
        self.client.force_login(self.member)

        # Empty query rejected
        empty_resp = self.client.post(
            reverse("saved_filters"),
            data={"name": "空条件", "query_string": "page=2&unknown=1"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(empty_resp.status_code, 400)

        # JSON quick save sanitizes unknown/page params
        quick_resp = self.client.post(
            reverse("saved_filters"),
            data={"mode": "quick", "query_string": "?q=tactile&page=3&evil=drop"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(quick_resp.status_code, 201)
        payload = quick_resp.json()
        self.assertEqual(payload["filter"]["query_string"], "q=tactile")
        sf_id = payload["filter"]["id"]

        # Home SSR renders saved filter and no-JS save form without nested <form>
        home_resp = self.client.get(reverse("home"), {"q": "tactile"})
        self.assertEqual(home_resp.status_code, 200)
        home_html = home_resp.content.decode()
        self.assertIn(f'data-filter-id="{sf_id}"', home_html)
        self.assertIn("data-no-js-only", home_html)
        self.assertNotIn('data-saved-presets data-server-synced="1" data-save-url="/filters/saved/" hidden', home_html)
        # Ensure search-form closes before filter-chips-bar / preset-bar
        self.assertLess(home_html.index("</form>"), home_html.index('class="filter-chips-bar"'))

        # HTML POST create & edit & manage page
        html_create = self.client.post(
            reverse("saved_filters"),
            data={"name": "我的论文筛选", "query_string": "record_type=publication"},
        )
        self.assertEqual(html_create.status_code, 302)
        sf_manual = SavedFilter.objects.get(user=self.member, name="我的论文筛选")

        # Duplicate name blocked for explicit (non-quick) saves
        dup_resp = self.client.post(
            reverse("saved_filters"),
            data={"name": "我的论文筛选", "query_string": "q=other"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(dup_resp.status_code, 400)

        # Quick-save with colliding name + different query auto-suffixes cleanly with 201
        quick_dup_resp = self.client.post(
            reverse("saved_filters"),
            data={"mode": "quick", "name": "我的论文筛选", "query_string": "q=other&group=&page=2"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(quick_dup_resp.status_code, 201)
        self.assertEqual(quick_dup_resp.json()["filter"]["name"], "我的论文筛选 (2)")
        self.assertEqual(quick_dup_resp.json()["filter"]["query_string"], "q=other")

        quick_dup_resp_3 = self.client.post(
            reverse("saved_filters"),
            data={"mode": "quick", "name": "我的论文筛选", "query_string": "q=third"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(quick_dup_resp_3.status_code, 201)
        self.assertEqual(quick_dup_resp_3.json()["filter"]["name"], "我的论文筛选 (3)")

        # Quick-save with same query_string reuses existing record (200)
        quick_same_resp = self.client.post(
            reverse("saved_filters"),
            data={"mode": "quick", "name": "任何名字", "query_string": "q=other"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(quick_same_resp.status_code, 200)
        self.assertEqual(quick_same_resp.json()["filter"]["id"], quick_dup_resp.json()["filter"]["id"])

        # Edit own filter
        edit_resp = self.client.post(
            reverse("saved_filter_edit", args=[sf_manual.pk]),
            data={"name": "已重命名筛选"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(edit_resp.status_code, 200)
        self.assertEqual(edit_resp.json()["filter"]["name"], "已重命名筛选")

        # Other user gets 404 on edit/delete
        self.client.force_login(self.peer)
        self.assertEqual(
            self.client.post(reverse("saved_filter_edit", args=[sf_manual.pk]), data={"name": "越权"}).status_code,
            404,
        )
        self.assertEqual(self.client.post(reverse("saved_filter_delete", args=[sf_manual.pk])).status_code, 404)

        # Owner deletes
        self.client.force_login(self.member)
        del_resp = self.client.post(reverse("saved_filter_delete", args=[sf_manual.pk]), HTTP_ACCEPT="application/json")
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(SavedFilter.objects.filter(pk=sf_manual.pk).exists())

    # ------------------------------------------------------------------
    # F8: Batch BibTeX Import & Bulk Citations
    # ------------------------------------------------------------------
    def test_f8_bibliography_batch_parser_and_normalization(self):
        self.assertEqual(normalize_doi("https://doi.org/10.1000/XYZ "), "10.1000/xyz")
        self.assertEqual(normalize_doi("doi: 10.1000/AbC"), "10.1000/abc")
        self.assertEqual(normalize_title("  Deep   Learning: A Survey! "), "deep learning a survey")

        bib_text = """
        @article{a2024,
          title={First Paper},
          author={Zhang, Ming and Li, Hua},
          journal={Nat. Photonics},
          year={2024},
          doi={10.1038/np-2024-01}
        }
        @inproceedings{b2025,
          title={Second Paper},
          author={Wang, Min},
          booktitle={CVPR},
          year={2025}
        }
        """
        single = parse_bibtex(bib_text)
        self.assertEqual(single["title"], "First Paper")
        self.assertEqual(len(single["warnings"]), 1)

        batch = parse_bibtex_batch(bib_text)
        self.assertEqual(len(batch["entries"]), 2)
        self.assertEqual(batch["entries"][1]["title"], "Second Paper")
        self.assertEqual(batch["entries"][1]["journal_name"], "CVPR")

        with self.assertRaises(ValueError):
            parse_bibtex_batch(bib_text, max_entries=1)

    def test_f8_publications_import_bib_duplicate_concealment_and_current_version_none_guards(self):
        # Create existing accessible publication and private-group publication
        existing_pub = self._create_material(
            title="Existing Accessible Paper",
            record_type=Material.RecordType.PUBLICATION,
            uploader=self.staff,
        )
        PublicationMetadata.objects.create(
            material=existing_pub,
            authors="Zhang, Ming",
            publication_year=2024,
            journal=self.journal,
            journal_name="Nature Photonics",
            doi="10.1000/shared-doi",
        )
        secret_pub = self._create_material(
            title="Secret Private Paper",
            group=self.group_private,
            record_type=Material.RecordType.PUBLICATION,
            uploader=self.staff,
        )
        PublicationMetadata.objects.create(
            material=secret_pub,
            authors="Staff Only",
            publication_year=2025,
            doi="10.1000/secret-doi",
        )

        bib_content = b"""
@article{dup_shared,
  title={Existing Accessible Paper},
  author={Zhang, Ming},
  journal={Nat. Photonics},
  year={2024},
  doi={https://doi.org/10.1000/SHARED-DOI}
}
@article{secret_same_doi,
  title={New Independent Title},
  author={Li, Hua},
  journal={Science},
  year={2025},
  doi={10.1000/secret-doi},
  url={example.org/paper}
}
@article{brand_new,
  title={Quantum Optics Benchmark},
  author={Wang, Min and Li, Hua},
  journal={Optica},
  year={2025},
  volume={12},
  number={3},
  pages={100--115},
  doi={10.1364/optica.2025.001}
}
        """

        self.client.force_login(self.member)
        get_resp = self.client.get(reverse("publications_import_bib"))
        self.assertEqual(get_resp.status_code, 200)

        preview_resp = self.client.post(
            reverse("publications_import_bib"),
            data={
                "step": "preview",
                "bib_file": SimpleUploadedFile("refs.bib", bib_content, content_type="text/plain"),
                "groups": [str(self.group_shared.pk)],
            },
        )
        self.assertEqual(preview_resp.status_code, 200)
        preview_html = preview_resp.content.decode()
        # Shared duplicate detected, private duplicate MUST NOT leak!
        self.assertIn("DOI 与已有成果重复", preview_html)
        self.assertNotIn("Secret Private Paper", preview_html)
        self.assertIn("Quantum Optics Benchmark", preview_html)

        # Confirm importing entries 1 and 2 (skipping duplicate entry 0)
        confirm_resp = self.client.post(
            reverse("publications_import_bib"),
            data={
                "step": "confirm",
                "groups": [str(self.group_shared.pk)],
                "category": str(self.category.pk),
                "collections": [str(self.collection.pk)],
                "entry_indices": ["0", "1", "2"],
                "selected_entries": ["1", "2"],
                "entry_1_title": "New Independent Title",
                "entry_1_authors": "Li, Hua",
                "entry_1_journal_name": "Science",
                "entry_1_publication_year": "2025",
                "entry_1_doi": "10.1000/secret-doi",
                "entry_1_url": "example.org/paper",
                "entry_2_title": "Quantum Optics Benchmark",
                "entry_2_authors": "Wang, Min and Li, Hua",
                "entry_2_journal_name": "Optica",
                "entry_2_publication_year": "2025",
                "entry_2_volume": "12",
                "entry_2_issue": "3",
                "entry_2_pages": "100--115",
                "entry_2_doi": "10.1364/optica.2025.001",
            },
        )
        self.assertRedirects(confirm_resp, reverse("publications"))

        imported = Material.objects.get(title="Quantum Optics Benchmark")
        self.assertIsNone(imported.current_version)
        self.assertEqual(imported.publication.volume, "12")
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.member, action="publication.import_bib", object_id=str(imported.pk)
            ).exists()
        )

        imported_url = Material.objects.get(title="New Independent Title")
        self.assertEqual(imported_url.publication.url, "https://example.org/paper")

        # Render publications, home, and detail cleanly even when current_version is None
        pub_resp = self.client.get(reverse("publications"))
        self.assertEqual(pub_resp.status_code, 200)
        pub_html = pub_resp.content.decode()
        self.assertIn("Quantum Optics Benchmark", pub_html)
        self.assertIn("仅书目记录", pub_html)
        self.assertIn("data-pub-bulk-bar", pub_html)
        self.assertIn("data-pub-select", pub_html)
        self.assertIn("pub-overview-strip", pub_html)
        self.assertIn("2025 · 2 篇", pub_html)
        # Preserve Phase 2 E2E _extract_pub_titles DOM contract
        extracted_titles = re.findall(r'<li><div><a href="/materials/\d+/\?origin=[\w.:-]+">([^<]+)</a>', pub_html)
        self.assertEqual(
            set(extracted_titles),
            {"Quantum Optics Benchmark", "New Independent Title", "Existing Accessible Paper"},
        )

        # Crafted POST with duplicate entry_indices must only create one Material
        dedup_resp = self.client.post(
            reverse("publications_import_bib"),
            data={
                "step": "confirm",
                "groups": [str(self.group_shared.pk)],
                "entry_indices": ["0", "0"],
                "selected_entries": ["0"],
                "entry_0_title": "Deduplicated Bib Entry",
                "entry_0_authors": "Wang, Min",
                "entry_0_journal_name": "Optics Express",
                "entry_0_publication_year": "2025",
            },
        )
        self.assertRedirects(dedup_resp, reverse("publications"))
        self.assertEqual(Material.objects.filter(title="Deduplicated Bib Entry").count(), 1)

        detail_resp = self.client.get(reverse("material_detail", args=[imported.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "暂无附件版本")

        home_resp = self.client.get(reverse("home"), {"q": "Quantum"})
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, "Quantum Optics Benchmark")

    # ------------------------------------------------------------------
    # F9: Version-Bound Annotations & Bidirectional Related Materials
    # ------------------------------------------------------------------
    def test_f9_annotations_version_binding_permissions_concealment_and_audit(self):
        mat = self._create_material(title="批注论文", uploader=self.staff)
        v1 = mat.current_version
        v2 = create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile("v2.pdf", b"%PDF-1.4\nv2"),
            user=self.staff,
            version_number=2,
        )
        mat.current_version = v2
        mat.save(update_fields=["current_version"])

        other_mat = self._create_material(title="其他资料", uploader=self.staff)
        other_ver = other_mat.current_version

        self.client.force_login(self.member)
        # Cross-material version_id fails 404
        self.assertEqual(
            self.client.post(
                reverse("material_annotation_create", args=[mat.pk]),
                data={"version_id": str(other_ver.pk), "body": "非法跨资料版本"},
            ).status_code,
            404,
        )

        # Create annotation bound to v1 explicitly
        create_resp = self.client.post(
            reverse("material_annotation_create", args=[mat.pk]),
            data={"version_id": str(v1.pk), "body": "v1 图表纵坐标缺少单位"},
        )
        self.assertRedirects(
            create_resp,
            f"{reverse('material_detail', args=[mat.pk])}#annotations-section",
            fetch_redirect_response=False,
        )
        ann = MaterialAnnotation.objects.get(material=mat, author=self.member)
        self.assertEqual(ann.version_id, v1.pk)
        self.assertEqual(ann.version_number, 1)
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.member, action="material.annotation.create", object_id=str(mat.pk)
            ).exists()
        )

        # Filter detail by ann_version
        detail_v2 = self.client.get(reverse("material_detail", args=[mat.pk]), {"ann_version": "2"})
        self.assertNotContains(detail_v2, "v1 图表纵坐标缺少单位")
        detail_v1 = self.client.get(reverse("material_detail", args=[mat.pk]), {"ann_version": "1"})
        self.assertContains(detail_v1, "v1 图表纵坐标缺少单位")

        # Peer (has access to mat, not author) gets 403 on edit/delete
        self.client.force_login(self.peer)
        self.assertEqual(
            self.client.post(reverse("material_annotation_edit", args=[ann.pk]), data={"body": "越权修改"}).status_code,
            403,
        )
        self.assertEqual(self.client.post(reverse("material_annotation_delete", args=[ann.pk])).status_code, 403)

        # Outsider (no access to mat) gets 404 (concealment!)
        self.client.force_login(self.outsider)
        self.assertEqual(
            self.client.post(reverse("material_annotation_edit", args=[ann.pk]), data={"body": "无权访问"}).status_code,
            404,
        )
        self.assertEqual(self.client.post(reverse("material_annotation_delete", args=[ann.pk])).status_code, 404)

        # Author can edit
        self.client.force_login(self.member)
        edit_resp = self.client.post(
            reverse("material_annotation_edit", args=[ann.pk]),
            data={"body": "已补充单位，待终审"},
        )
        self.assertRedirects(
            edit_resp, f"{reverse('material_detail', args=[mat.pk])}#annotations-section", fetch_redirect_response=False
        )
        ann.refresh_from_db()
        self.assertEqual(ann.body, "已补充单位，待终审")
        self.assertEqual(ann.edited_by_id, self.member.pk)
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.member, action="material.annotation.edit", object_id=str(mat.pk)
            ).exists()
        )

        # Staff can delete member's annotation
        self.client.force_login(self.staff)
        del_resp = self.client.post(reverse("material_annotation_delete", args=[ann.pk]))
        self.assertRedirects(
            del_resp, f"{reverse('material_detail', args=[mat.pk])}#annotations-section", fetch_redirect_response=False
        )
        self.assertFalse(MaterialAnnotation.objects.filter(pk=ann.pk).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.staff, action="material.annotation.delete", object_id=str(mat.pk)
            ).exists()
        )

    def test_f9_related_materials_bidirectional_search_add_delete_and_concealment(self):
        paper = self._create_material(title="主论文 A", uploader=self.staff)
        dataset = self._create_material(title="实验数据集 B", uploader=self.member)
        secret = self._create_material(title="涉密数据集 C", group=self.group_private, uploader=self.staff)

        # Staff links paper <-> secret
        self.client.force_login(self.staff)
        rel_secret_resp = self.client.post(
            reverse("material_relation_add", args=[paper.pk]),
            data={"target_material_id": str(secret.pk), "relation_type": MaterialRelation.RelationType.PAPER_DATASET},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(rel_secret_resp.status_code, 201)
        secret_rel_id = rel_secret_resp.json()["relation"]["id"]

        # Member searches relation candidates: sees dataset, never secret!
        self.client.force_login(self.member)
        search_resp = self.client.get(
            reverse("material_relation_search", args=[paper.pk]),
            {"q": "数据集"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(search_resp.status_code, 200)
        ids = [row["id"] for row in search_resp.json()["results"]]
        self.assertIn(dataset.pk, ids)
        self.assertNotIn(secret.pk, ids)

        # Member cannot add or delete relation to secret (404 concealment)
        self.assertEqual(
            self.client.post(
                reverse("material_relation_add", args=[paper.pk]),
                data={"target_material_id": str(secret.pk)},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse("material_relation_delete", args=[paper.pk, secret_rel_id])).status_code,
            404,
        )

        # Member links paper <-> dataset
        add_resp = self.client.post(
            reverse("material_relation_add", args=[paper.pk]),
            data={"target_material_id": str(dataset.pk), "relation_type": MaterialRelation.RelationType.PAPER_DATASET},
        )
        self.assertRedirects(
            add_resp, f"{reverse('material_detail', args=[paper.pk])}#relations-section", fetch_redirect_response=False
        )
        rel_pub = MaterialRelation.objects.get(from_material=paper, to_material=dataset)
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.member, action="material.relation.create", object_id=str(paper.pk)
            ).exists()
        )

        # Visible on both paper and dataset detail pages; secret is concealed on paper!
        paper_detail = self.client.get(reverse("material_detail", args=[paper.pk]))
        self.assertContains(paper_detail, "实验数据集 B")
        self.assertNotContains(paper_detail, "涉密数据集 C")

        dataset_detail = self.client.get(reverse("material_detail", args=[dataset.pk]))
        self.assertContains(dataset_detail, "主论文 A")

        # Peer (not creator, cannot manage paper) gets 403 on relation delete
        self.client.force_login(self.peer)
        self.assertEqual(
            self.client.post(reverse("material_relation_delete", args=[paper.pk, rel_pub.pk])).status_code,
            403,
        )

        # Creator deletes relation cleanly
        self.client.force_login(self.member)
        del_resp = self.client.post(reverse("material_relation_delete", args=[paper.pk, rel_pub.pk]))
        self.assertRedirects(
            del_resp, f"{reverse('material_detail', args=[paper.pk])}#relations-section", fetch_redirect_response=False
        )
        self.assertFalse(MaterialRelation.objects.filter(pk=rel_pub.pk).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.member, action="material.relation.delete", object_id=str(paper.pk)
            ).exists()
        )

    def test_m2_templates_have_zero_inline_handlers_styles_or_scripts(self):
        templates_dir = Path(__file__).resolve().parent.parent.parent / "templates" / "library"
        for name in (
            "home.html",
            "detail.html",
            "publications.html",
            "workspace_starred.html",
            "workspace_recent.html",
            "saved_filters.html",
            "publications_import_bib.html",
        ):
            content = (templates_dir / name).read_text(encoding="utf-8")
            with self.subTest(template=name):
                self.assertNotRegex(content, r"\son[a-z]+\s*=")
                self.assertNotRegex(content, r'\sstyle\s*=\s*"')
                # External defer scripts are allowed (home.html search-filters.js), inline executable <script> is not
                for tag in re.findall(r"<script\b[^>]*>", content, flags=re.IGNORECASE):
                    self.assertIn("src=", tag)
