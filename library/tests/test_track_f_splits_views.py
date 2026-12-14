import importlib
from pathlib import Path
import re
import tempfile
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from library.models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialRelation,
    MaterialVersion,
    PublicationMetadata,
    RecentMaterialAccess,
    UserAccountState,
)
from library.views import _helpers as view_helpers
from library.views import materials as material_views
from library.views import uploads as upload_views

User = get_user_model()
BASE_DIR = Path(settings.BASE_DIR)


def _create_user(username: str, *, is_staff: bool = False):
    user = User.objects.create_user(username=username, password="Password123!", is_staff=is_staff)
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


class TrackFWebViewsAndDetailSplitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.media_override = override_settings(
            MEDIA_ROOT=self.tmp_dir.name,
            MEILI_ENABLED=False,
            DEV_SYNC_FILE_PROCESSING=True,
        )
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.user = _create_user("f5_user")
        self.staff_user = _create_user("f5_staff", is_staff=True)
        self.staff_user.is_superuser = True
        self.staff_user.save(update_fields=["is_superuser"])
        self.group = ArchiveGroup.objects.create(name="F5 Group", is_public=False)
        GroupMembership.objects.create(user=self.user, group=self.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.staff_user, group=self.group, role=GroupMembership.Role.MANAGER)
        self.folder = Folder.objects.create(group=self.group, name="F5 Folder")
        self.category = MaterialCategory.objects.create(name="F5 Cat", is_active=True)

    def _make_material(
        self,
        title: str,
        *,
        filename: str = "paper.txt",
        content: bytes = b"hello world\nline two\n",
        ext: str = ".txt",
        content_type: str = "text/plain",
        record_type: str = Material.RecordType.MATERIAL,
    ) -> Material:
        mat = Material.objects.create(
            title=title,
            uploaded_by=self.user,
            folder=self.folder,
            category=self.category,
            record_type=record_type,
            tags="alpha, beta",
        )
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile(filename, content, content_type=content_type),
            original_name=filename,
            extension=ext,
            content_type=content_type,
            file_size=len(content),
            extracted_text=content.decode("utf-8", errors="ignore"),
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat

    def test_package_layout_and_reexports_complete(self):
        views_dir = BASE_DIR / "library" / "views"
        self.assertFalse((views_dir / "materials.py").exists())
        self.assertTrue((views_dir / "materials" / "__init__.py").is_file())
        self.assertFalse((views_dir / "uploads.py").exists())
        self.assertTrue((views_dir / "uploads" / "__init__.py").is_file())

        for submod in (
            "library.views.materials._helpers",
            "library.views.materials.detail",
            "library.views.materials.mutations",
            "library.views.materials.recycle_bin",
            "library.views.materials.collab",
            "library.views.materials.metadata",
            "library.views.uploads._helpers",
            "library.views.uploads.standard",
            "library.views.uploads.batches",
            "library.views.uploads.bibtex",
            "library.views.uploads.chunked",
        ):
            self.assertIsNotNone(importlib.import_module(submod))

        for attr in (
            "RecentMaterialAccess",
            "_ORIG_BUILD_GRAPH",
            "_ORIG_CAN_RETRY_VERSION",
            "_ORIG_FIND_SIMILAR",
            "_ORIG_RECENT_RECORD",
            "_append_unique_note",
            "_build_1hop_relation_graph_from_pairs",
            "_build_material_detail_context",
            "_build_suggested_metadata_card",
            "_call_can_retry_version",
            "_call_delete_index_materials",
            "_call_enqueue_index_materials",
            "_call_enqueue_processing",
            "_can_retry_version",
            "_extract_suggested_field_values",
            "_material_audit_snapshot",
            "adopt_metadata",
            "build_material_relation_graph",
            "convert_to_zip",
            "delete_material",
            "edit_material",
            "enrich_metadata_from_external",
            "extract_material_zip",
            "find_citation_candidates",
            "find_similar_materials",
            "get_reading_progress_preview_attrs",
            "material_add_to_collection",
            "material_annotation_create",
            "material_annotation_delete",
            "material_annotation_edit",
            "material_annotation_resolve",
            "material_detail",
            "material_lifecycle_transition",
            "material_lock_toggle",
            "material_processing_status",
            "material_relation_add",
            "material_relation_delete",
            "material_relation_search",
            "preview_diagram_frame",
            "recycle_bin",
            "recycle_bin_batch",
            "replace_material",
            "restore_material",
            "retry_processing",
        ):
            self.assertTrue(hasattr(material_views, attr), f"materials missing {attr}")
            self.assertIn(attr, material_views.__all__, f"materials.__all__ missing {attr}")

        for attr in (
            "UploadMetadataForm",
            "_ORIG_SAVE_PUBLICATION",
            "_StagedUploadedFile",
            "_annotate_bib_duplicates",
            "_build_publication_duplicate_maps",
            "_call_enqueue_index_materials",
            "_call_enqueue_processing",
            "_decode_bib_bytes",
            "_save_publication",
            "chunked_upload_abort",
            "chunked_upload_complete",
            "chunked_upload_init",
            "chunked_upload_part",
            "chunked_upload_status",
            "my_upload_batches",
            "parse_bibtex",
            "publications_import_bib",
            "rollback_blob_cleanup",
            "upload",
            "upload_batch_detail",
            "upload_batch_status",
            "upload_check_hash",
        ):
            self.assertTrue(hasattr(upload_views, attr), f"uploads missing {attr}")
            self.assertIn(attr, upload_views.__all__, f"uploads.__all__ missing {attr}")

        # Verify _helpers._call_save_publication seam parity against uploads._ORIG_SAVE_PUBLICATION
        pub_mat = self._make_material("Pub Parity", record_type=Material.RecordType.PUBLICATION)
        with patch("library.views.uploads._save_publication") as mock_save_pub:
            view_helpers._call_save_publication(pub_mat, {"authors": "Alice"})
        mock_save_pub.assert_called_once_with(pub_mat, {"authors": "Alice"})
        self.assertIs(upload_views._save_publication, upload_views._ORIG_SAVE_PUBLICATION)

    def test_materials_pkg_attr_patch_propagation(self):
        mat = self._make_material("Patch Target")
        target_mat = self._make_material("Patch Related")
        MaterialRelation.link(
            mat, target_mat, relation_type=MaterialRelation.RelationType.RELATED, created_by=self.user
        )
        self.client.force_login(self.user)

        custom_graph = {
            "center_id": mat.pk,
            "hops": 1,
            "nodes": [],
            "edges": [],
            "has_relations": False,
            "node_count": 0,
            "edge_count": 0,
            "truncated": False,
            "svg": {"width": 860, "height": 560, "view_box": "0 0 860 560"},
        }
        with (
            patch("library.views.materials.build_material_relation_graph", return_value=custom_graph) as mock_graph,
            patch("library.views.materials.find_similar_materials", return_value=[target_mat]) as mock_sim,
        ):
            resp = self.client.get(reverse("material_detail", args=[mat.pk]))
        self.assertEqual(resp.status_code, 200)
        mock_graph.assert_called_once()
        mock_sim.assert_called_once()

        # Enrich patch propagation
        pub_mat = self._make_material("Enrich Pub", record_type=Material.RecordType.PUBLICATION)
        PublicationMetadata.objects.create(material=pub_mat, doi="10.1234/f5-test")
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=True):
            with patch(
                "library.views.materials.enrich_metadata_from_external",
                return_value={"source": "crossref", "authors": "Ada Lovelace"},
            ) as mock_enrich:
                enrich_resp = self.client.post(
                    reverse("material_detail", args=[pub_mat.pk]),
                    {"action": "enrich_metadata"},
                    HTTP_ACCEPT="application/json",
                )
        self.assertEqual(enrich_resp.status_code, 200)
        mock_enrich.assert_called_once()

        # Retry processing patch propagation
        ver = mat.current_version
        ver.status = MaterialVersion.Status.FAILED
        ver.save(update_fields=["status"])
        with self.captureOnCommitCallbacks(execute=True):
            with patch("library.views.materials._call_enqueue_processing") as mock_enq:
                retry_resp = self.client.post(reverse("retry_processing", args=[mat.pk, ver.pk]))
        self.assertEqual(retry_resp.status_code, 302)
        mock_enq.assert_called_once_with(ver.pk)

        # Recycle bin purge patch propagation (requires unrestricted staff)
        self.client.force_login(self.staff_user)
        with self.captureOnCommitCallbacks(execute=True):
            with patch("library.views.materials._call_delete_index_materials") as mock_del_idx:
                self.client.post(reverse("delete_material", args=[mat.pk]))
                purge_resp = self.client.post(
                    reverse("recycle_bin_batch"),
                    {"operation": "purge_materials", "materials": [str(mat.pk)], "confirmed": "yes"},
                )
        self.assertEqual(purge_resp.status_code, 302)
        mock_del_idx.assert_called_once_with([mat.pk])

    def test_uploads_pkg_attr_patch_propagation(self):
        self.client.force_login(self.user)
        sample = SimpleUploadedFile("sample_upload.txt", b"f5 upload content", content_type="text/plain")
        with self.captureOnCommitCallbacks(execute=True):
            with (
                patch("library.views.uploads._call_enqueue_processing") as mock_proc,
                patch(
                    "library.views.uploads.rollback_blob_cleanup", wraps=upload_views.rollback_blob_cleanup
                ) as mock_rb,
            ):
                resp = self.client.post(
                    reverse("upload"),
                    {
                        "title": "F5 Upload Test",
                        "groups": [str(self.group.pk)],
                        "record_type": Material.RecordType.MATERIAL,
                        "files": [sample],
                    },
                )
        self.assertEqual(resp.status_code, 302)
        self.assertGreaterEqual(mock_proc.call_count, 1)
        self.assertGreaterEqual(mock_rb.call_count, 1)

        # BibTeX import _save_publication + _call_enqueue_index_materials patch propagation
        bib_content = (
            "@article{f5test2026,\n"
            "  title={Modular Splits in Django},\n"
            "  author={Lovelace, Ada},\n"
            "  journal={Journal of Software},\n"
            "  year={2026}\n"
            "}\n"
        )
        with self.captureOnCommitCallbacks(execute=True):
            with (
                patch("library.views.uploads._save_publication") as mock_save_pub,
                patch("library.views.uploads._call_enqueue_index_materials") as mock_idx,
            ):
                import_resp = self.client.post(
                    reverse("publications_import_bib"),
                    {
                        "step": "confirm",
                        "groups": [str(self.group.pk)],
                        "entry_indices": ["0"],
                        "selected_entries": ["0"],
                        "entry_0_title": "Modular Splits in Django",
                        "entry_0_authors": "Ada Lovelace",
                        "entry_0_journal_name": "Journal of Software",
                        "entry_0_publication_year": "2026",
                        "entry_0_bibtex_raw": bib_content,
                    },
                )
        self.assertEqual(import_resp.status_code, 302)
        mock_save_pub.assert_called_once()
        mock_idx.assert_called_once()

    def test_material_detail_sql_budget_and_1hop_zero_extra_sql(self):
        mat = self._make_material("Main Material")
        for idx in range(4):
            other = self._make_material(f"Related {idx}", filename=f"rel_{idx}.txt")
            MaterialRelation.link(
                mat,
                other,
                relation_type=MaterialRelation.RelationType.PAPER_DATASET,
                created_by=self.staff_user,
            )
        self.client.force_login(self.staff_user)
        url = reverse("material_detail", args=[mat.pk])
        warm = self.client.get(url)
        self.assertEqual(warm.status_code, 200)

        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(
            len(ctx),
            20,
            f"material_detail exceeded 20 SQL queries ({len(ctx)}): {[q['sql'] for q in ctx]}",
        )
        self.assertTrue(RecentMaterialAccess.objects.filter(user=self.staff_user, material=mat).exists())

        from library.permissions import accessible_materials
        from library.services.graph import build_material_relation_graph

        raw_pairs = MaterialRelation.relation_pairs_for(mat, accessible_materials(self.staff_user))
        with CaptureQueriesContext(connection) as graph_ctx:
            graph = build_material_relation_graph(mat, self.staff_user, hops=1, preloaded_pairs=raw_pairs)
        self.assertEqual(len(graph_ctx), 0)
        self.assertEqual(graph["edge_count"], 4)

    def test_detail_html_partials_parity_and_strict_csp(self):
        partials_dir = BASE_DIR / "templates" / "library" / "partials"
        expected_partials = (
            "detail_preview_workspace.html",
            "detail_bibliography.html",
            "detail_versions_diff.html",
            "detail_annotations_relations.html",
            "detail_inspector_sidebar.html",
            "detail_notes_export_action.html",
        )
        for name in expected_partials:
            self.assertTrue((partials_dir / name).is_file(), f"Missing partial {name}")

        detail_tpl = (BASE_DIR / "templates" / "library" / "detail.html").read_text(encoding="utf-8")
        for name in expected_partials:
            self.assertIn(f"library/partials/{name}", detail_tpl)

        mat = self._make_material(
            "Publication With Diff",
            filename="notes.md",
            content=b"## Section\n\nVersion 1 text.\n",
            ext=".md",
            content_type="text/markdown",
            record_type=Material.RecordType.PUBLICATION,
        )
        PublicationMetadata.objects.create(
            material=mat,
            authors="Ada Lovelace, Grace Hopper",
            journal_name="IEEE Software",
            publication_year=2026,
            doi="10.1109/F5.2026.001",
        )
        v2 = MaterialVersion.objects.create(
            material=mat,
            version_number=2,
            original_file=SimpleUploadedFile(
                "notes_v2.md", b"## Section\n\nVersion 2 text.\n", content_type="text/markdown"
            ),
            original_name="notes_v2.md",
            extension=".md",
            content_type="text/markdown",
            file_size=28,
            extracted_text="## Section\n\nVersion 2 text.\n",
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        v1_pk = mat.current_version_id
        mat.current_version = v2
        mat.save(update_fields=["current_version"])
        MaterialAnnotation.objects.create(
            material=mat,
            version=v2,
            version_number=2,
            author=self.user,
            location_hint="第 1 段",
            body="F5 partial rendering check annotation.",
        )
        rel_mat = self._make_material("Linked Dataset")
        MaterialRelation.link(
            mat, rel_mat, relation_type=MaterialRelation.RelationType.PAPER_DATASET, created_by=self.user
        )

        self.client.force_login(self.user)
        resp = self.client.get(f"{reverse('material_detail', args=[mat.pk])}?v1={v1_pk}&v2={v2.pk}")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        for dom_id in (
            'id="preview-section"',
            'id="bibliography-section"',
            'id="version-diff-section"',
            'id="annotations-section"',
            'id="relations-section"',
            'id="similar-materials-section"',
            'id="audit-history-section"',
            'class="detail-inspector"',
            'class="versions-card"',
            'id="detail-move-dialog"',
            'id="delete-material-dialog"',
        ):
            self.assertIn(dom_id, html)

        self.assertIn("导出阅读笔记 (.md)", html)
        self.assertIn("F5 partial rendering check annotation.", html)
        self.assertIn("Linked Dataset", html)
        self.assertIn("10.1109/F5.2026.001", html)

        # Single top-level <h1> outside <dialog> and at most one aria-current="page"
        html_without_dialogs = re.sub(r"<dialog\b[\s\S]*?</dialog>", "", html)
        self.assertEqual(len(re.findall(r"<h1\b", html_without_dialogs)), 1)
        self.assertLessEqual(len(re.findall(r'aria-current="page"', html)), 1)

        # Strict CSP hygiene on rendered HTML: zero inline style= or on*=
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE))
        self.assertIsNone(re.search(r"\sstyle\s*=", html, re.IGNORECASE))

    def test_pending_upload_token_unbound_form_error_paths(self):
        import time as time_mod

        from library.services.uploads import PENDING_UPLOAD_PREFIX

        self.client.force_login(self.user)
        upload_url = reverse("upload")

        # 1. Expired / missing pending_upload_token (L224)
        resp_expired = self.client.post(upload_url, {"pending_upload_token": "nonexistent-token"})
        self.assertEqual(resp_expired.status_code, 200)
        self.assertIn("待确认的上传会话已过期或无效", resp_expired.content.decode("utf-8"))

        # Seed a staged session entry with a hash match and publication duplicate match
        existing_pub = self._make_material(
            "Duplicate Pub Title",
            filename="dup_pub.pdf",
            content=b"%PDF-1.4\n%f5-dup-pub\n",
            ext=".pdf",
            content_type="application/pdf",
            record_type=Material.RecordType.PUBLICATION,
        )
        PublicationMetadata.objects.create(material=existing_pub, doi="10.1234/f5-dup-pub")

        token = "f5_test_pending_token"
        session = self.client.session
        session[f"{PENDING_UPLOAD_PREFIX}{token}"] = {
            "user_id": self.user.pk,
            "created_at": time_mod.time(),
            "folder_id": self.folder.pk,
            "group_ids": [self.group.pk],
            "collection_ids": [],
            "confirm_public": False,
            "record_type": Material.RecordType.PUBLICATION,
            "lifecycle_status": "",
            "extra_metadata": {},
            "batch_id": None,
            "items": [
                {
                    "index": 0,
                    "original_name": "dup_pub.pdf",
                    "file_size": 21,
                    "content_type": "application/pdf",
                    "sha256": existing_pub.current_version.sha256 or ("a" * 64),
                    "staged_path": "",
                    "matches": [
                        {
                            "material_id": existing_pub.pk,
                            "title": existing_pub.title,
                            "version_number": 1,
                            "can_manage": True,
                        }
                    ],
                    "relative_parts": [],
                    "change_note": "",
                    "version_label": "",
                    "item_values": {
                        "title": "Duplicate Pub Title",
                        "description": "",
                        "category_id": None,
                        "tags": "",
                        "record_type": Material.RecordType.PUBLICATION,
                        "document_date": "",
                        "journal_id": None,
                        "journal_name": "",
                        "authors": "",
                        "author_role": "",
                        "corresponding_authors": "",
                        "publication_date": "",
                        "publication_year": None,
                        "publication_month": None,
                        "bibtex_raw": "",
                        "volume": "",
                        "issue": "",
                        "pages": "",
                        "doi": "10.1234/f5-dup-pub",
                        "url": "",
                    },
                }
            ],
        }
        session.save()

        # 2. Invalid duplicate_resolution (L265)
        resp_bad_res = self.client.post(
            upload_url,
            {"pending_upload_token": token, "file_0_duplicate_resolution": "invalid_mode"},
        )
        self.assertEqual(resp_bad_res.status_code, 200)
        self.assertIn("重复文件处理方式参数无效", resp_bad_res.content.decode("utf-8"))

        # 3. Unresolved duplicates (L312)
        resp_unresolved = self.client.post(upload_url, {"pending_upload_token": token})
        self.assertEqual(resp_unresolved.status_code, 200)
        self.assertIn("请为以下内容重复的文件选择处理方式后继续", resp_unresolved.content.decode("utf-8"))

        # 4. Publication duplicate match when resolved as separate without confirm_duplicate (L325)
        resp_pub_dup = self.client.post(
            upload_url,
            {"pending_upload_token": token, "file_0_duplicate_resolution": "separate"},
        )
        self.assertEqual(resp_pub_dup.status_code, 200)
        self.assertIn("检测到已有相同的学术成果记录", resp_pub_dup.content.decode("utf-8"))
