"""Bounded selections, upload recovery and visible export scopes."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from ..models import (
    ArchiveGroup,
    CollectionItem,
    Folder,
    FolderTemplate,
    GroupMembership,
    Journal,
    Material,
    MaterialCollection,
    MaterialVersion,
    PublicationMetadata,
    UploadBatch,
    UploadBatchItem,
)
from ..services.bib_import import match_pdfs_to_bib_entries


@override_settings(MEILI_ENABLED=False)
class FilingRecoveryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("filing")
        cls.group = ArchiveGroup.objects.create(name="复核")
        cls.membership = GroupMembership.objects.create(
            group=cls.group, user=cls.user, role=GroupMembership.Role.MANAGER
        )
        cls.folder = Folder.objects.create(group=cls.group, name="归档")
        cls.url = reverse("folder_root", args=[cls.group.pk])

    def setUp(self):
        self.client.force_login(self.user)

    def test_template_gap_is_visible_but_configuration_waits_for_intent(self):
        template = FolderTemplate.objects.create(
            name="归档要求",
            group=self.group,
            structure_json=[{"name": "归档", "required": True}, {"name": "原始记录", "required": True}],
        )
        Folder.objects.filter(pk=self.folder.pk).update(template=template)
        response = self.client.get(self.url)
        self.assertContains(response, "缺失 1 项必交目录")
        self.assertNotContains(response, 'template-governance-disclosure" open')
        preview = self.client.get(self.url, {"preview_template_id": template.pk})
        self.assertContains(preview, 'template-governance-disclosure" open')
        error = self.client.post(reverse("apply_group_folder_template", args=[self.group.pk]), {}, follow=True)
        self.assertContains(error, "请选择有效的目录模板")
        self.assertContains(error, 'template-governance-disclosure" open')
        self.assertEqual(Folder.objects.filter(group=self.group).count(), 1)

    def test_select_all_counts_only_current_page(self):
        for i in range(30):
            Folder.objects.create(group=self.group, name=f"目录 {i:02d}")
        for i in range(31):
            material = Material.objects.create(title=f"原始资料 {i:02d}", folder=self.folder, uploaded_by=self.user)
            material.groups.add(self.group)
        self.assertContains(self.client.get(self.url, {"folder_page": 2}), "全选本页文件夹（1）")
        page = self.client.get(reverse("folder_browse", args=[self.group.pk, self.folder.pk]), {"page": 2})
        self.assertContains(page, "全选本页文件（1）")

    def add_failed(self, batch, folder):
        material = Material.objects.create(title=folder.name, folder=folder, uploaded_by=self.user)
        material.groups.add(self.group)
        version = MaterialVersion.objects.create(
            material=material,
            version_number=2,
            original_name="run.txt",
            created_by=self.user,
            status=MaterialVersion.Status.FAILED,
            original_file="test/run.txt",
        )
        Material.objects.filter(pk=material.pk).update(current_version=version)
        UploadBatchItem.objects.create(batch=batch, material=material, original_name="old.txt")
        return material, version

    def test_mixed_folders_no_guessed_destination_and_only_missing_items_need_upload(self):
        batch = UploadBatch.objects.create(created_by=self.user)
        self.add_failed(batch, self.folder)
        self.add_failed(batch, Folder.objects.create(group=self.group, name="修订"))
        UploadBatchItem.objects.create(batch=batch, original_name="missing.csv", status="failed")
        response = self.client.get(reverse("upload_batch_detail", args=[batch.pk]), {"status": "failed"})
        self.assertEqual(response.context["reupload_url"], reverse("upload"))
        self.assertContains(response, "补传文件", count=1)
        self.assertContains(response, "重试解析</button>", count=2)
        self.assertContains(response, "当前版本 v2", count=2)
        self.assertContains(response, "run.txt", count=2)
        results = self.client.get(reverse("upload_batch_status", args=[batch.pk])).json()["items"]
        missing = next(item for item in results if not item["material_id"])
        self.assertEqual(missing["status_label"], "入库失败")

    def test_batch_actions_follow_current_permissions(self):
        batch = UploadBatch.objects.create(created_by=self.user)
        _, version = self.add_failed(batch, self.folder)
        self.membership.role = GroupMembership.Role.VIEWER
        self.membership.save(update_fields=["role"])
        path = reverse("upload_batch_detail", args=[batch.pk])
        status = reverse("upload_batch_status", args=[batch.pk])
        self.assertFalse(self.client.get(status).json()["items"][0]["can_retry"])
        response = self.client.get(path)
        self.assertNotContains(response, reverse("retry_processing", args=[version.material_id, version.pk]))
        self.assertNotContains(response, "补传文件")
        self.membership.delete()
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.get(status).status_code, 404)

    @override_settings(MAX_BATCH_UPLOAD_SIZE=12345678)
    def test_preflight_uses_configured_size(self):
        response = self.client.get(reverse("upload"), {"folder": self.folder.pk})
        self.assertContains(response, 'data-max-batch-bytes="12345678"')
        self.assertContains(response, "关闭脚本")

    def test_title_match_requires_a_unique_non_conflicting_candidate(self):
        papers = [
            {"index": 0, "title": "Tactile", "doi": "10.1000/a"},
            {"index": 1, "title": "Tactile", "doi": "10.1000/b"},
        ]
        pdf = {"original_name": "tactile.pdf", "filename_title": "tactile"}
        self.assertEqual(match_pdfs_to_bib_entries(papers, [pdf])["matched_count"], 0)
        self.assertEqual(match_pdfs_to_bib_entries(papers[:1], [dict(pdf, doi="10.1000/b")])["matched_count"], 0)
        exact = match_pdfs_to_bib_entries(papers, [dict(pdf, doi="10.1000/b")])
        self.assertEqual(exact["entry_matches"][1]["method"], "doi")
        title = match_pdfs_to_bib_entries(papers[:1], [pdf])["entry_matches"][0]
        self.assertEqual(title["title_source"], "filename")
        self.assertEqual(match_pdfs_to_bib_entries(papers[:1], [pdf, pdf])["matched_count"], 0)

    def test_pdf_conflicting_identifiers_require_manual_confirmation(self):
        entry = {"index": 0, "title": "Tactile", "doi": "10.1000/a", "arxiv_id": "2403.00030"}
        pdf = {"original_name": "tactile.pdf", "filename_title": "tactile", "arxiv_id": "2403.00030v2"}
        self.assertEqual(match_pdfs_to_bib_entries([entry], [dict(pdf, doi="10.1000/b")])["matched_count"], 0)
        self.assertEqual(match_pdfs_to_bib_entries([entry], [dict(pdf, arxiv_id="2403.00032")])["matched_count"], 0)
        self.assertEqual(match_pdfs_to_bib_entries([entry], [pdf])["entry_matches"][0]["method"], "arxiv_id")

    def test_notes_export_never_silently_truncates_the_selection(self):
        record = Material.objects.create(title="已选", record_type="publication", uploaded_by=self.user)
        record.groups.add(self.group)
        PublicationMetadata.objects.create(material=record, publication_year=2025)
        url = reverse("publications")
        selection = [record.pk, *range(record.pk + 1, record.pk + 201)]
        response = self.client.post(url, {"action": "bulk_export_notes", "material_ids": selection}, follow=True)
        self.assertContains(response, "每批最多选择 200 篇")
        self.assertNotIn("Content-Disposition", response)
        self.assertContains(response, "只导出已选成果的笔记")
        json = self.client.post(
            url, {"action": "bulk_export_notes", "material_ids": selection}, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(json.status_code, 400)
        self.assertFalse(json.json()["ok"])

    def test_collection_scope_counts_only_visible_items(self):
        collection = MaterialCollection.objects.create(name="选读", created_by=self.user)
        for group in (self.group, ArchiveGroup.objects.create(name="未授权项目")):
            record = Material.objects.create(title=group.name, uploaded_by=self.user)
            record.groups.add(group)
            CollectionItem.objects.create(collection=collection, material=record)
        response = self.client.get(reverse("collection_detail", args=[collection.pk]))
        self.assertContains(response, "清单中可见的 1 份资料")
        self.assertContains(response, "档案包最多 200 份")
        self.assertNotContains(response, "未授权项目")

    def test_compile_preview_does_not_hydrate_materials(self):
        from unittest.mock import patch

        from ..services.publication_compile import estimate_compilation_summary

        journal = Journal.objects.create(name="分级期刊", cas_partition="一区", ccf_rank="A")
        records = []
        for year in (None, 2026):
            paper = Material.objects.create(title=str(year), record_type="publication", uploaded_by=self.user)
            paper.groups.add(self.group)
            PublicationMetadata.objects.create(material=paper, publication_year=year, journal=journal if year else None)
            records.append(paper)
        paper.current_version = MaterialVersion.objects.create(
            material=paper, version_number=1, created_by=self.user, original_file="test/demo.pdf", file_size=48
        )
        paper.save()
        expected = estimate_compilation_summary(records)
        with patch.object(Material, "from_db", side_effect=AssertionError("material hydration")):
            response = self.client.get(reverse("publications_compile"), {"ids": [p.pk for p in records]})
        self.assertEqual(response.context["summary"], expected)
        self.assertEqual(expected["year_counts"], {"未标注年份": 1, "2026": 1})
        self.assertEqual(expected["attachment_bytes"], 48)

    def test_compile_and_citations_reject_overlong_selection(self):
        ids = ",".join(str(i) for i in range(1, 202))
        for route in ("publications_compile", "publications_citations"):
            with self.subTest(route=route):
                response = self.client.get(reverse(route), {"ids": ids})
                self.assertEqual(response.status_code, 400)
                self.assertContains(response, "200", status_code=400)
                valid = self.client.get(reverse(route), {"ids": "1," * 201})
                self.assertEqual(valid.status_code, 200)

    @override_settings(PUBLICATION_EXPORT_MAX_ROWS=1)
    def test_export_scope_and_limit_before_downloading(self):
        for year in (2023, 2024):
            record = Material.objects.create(title=str(year), record_type="publication", uploaded_by=self.user)
            record.groups.add(self.group)
            PublicationMetadata.objects.create(material=record, publication_year=year)
        url = reverse("publications")
        response = self.client.get(url)
        self.assertContains(response, "当前筛选共 2 篇")
        self.assertContains(response, "单次最多 1 篇")
        self.assertContains(self.client.get(url, {"year": 2023}), "当前筛选共 1 篇")
        self.assertRedirects(self.client.get(url, {"format": "csv"}), url)
        csv = self.client.get(url, {"year": 2023, "format": "csv"})
        self.assertContains(csv, "2023")
        self.assertNotContains(csv, "2024")
