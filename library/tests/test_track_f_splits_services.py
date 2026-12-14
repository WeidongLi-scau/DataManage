import importlib
import io
from pathlib import Path
import tarfile
import tempfile
from unittest.mock import MagicMock, patch
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import TestCase, override_settings
from PIL import Image

from library.models import (
    ArchiveGroup,
    GroupMembership,
    Material,
    MaterialRelation,
    MaterialTextChunk,
    MaterialVersion,
    PersonalAccessToken,
    UserAccountState,
)
from library.services import graph as graph_service
from library.services import material_ops, preview

User = get_user_model()
BASE_DIR = Path(settings.BASE_DIR)


def _create_user(username: str, *, is_staff: bool = False):
    user = User.objects.create_user(username=username, password="Password123!", is_staff=is_staff)
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_tgz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class TrackFServiceAndAPIReadSplitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.tmp_dir.name, MEILI_ENABLED=False)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.user = _create_user("f4_user")
        self.group = ArchiveGroup.objects.create(name="F4 Group", is_public=False)
        GroupMembership.objects.create(user=self.user, group=self.group, role=GroupMembership.Role.MANAGER)
        _, self.read_token = PersonalAccessToken.create_token(user=self.user, name="f4-read", scopes=["read"])

    def _auth(self) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {self.read_token}"}

    def _make_material(self, title: str, filename: str, content: bytes, ext: str, content_type: str) -> Material:
        mat = Material.objects.create(title=title, uploaded_by=self.user)
        mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile(filename, content, content_type=content_type),
            original_name=filename,
            extension=ext,
            content_type=content_type,
            file_size=len(content),
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat

    def test_package_layout_and_reexports_are_complete(self):
        services_dir = BASE_DIR / "library" / "services"
        api_dir = BASE_DIR / "library" / "api"

        self.assertFalse((services_dir / "material_ops.py").exists())
        self.assertTrue((services_dir / "material_ops" / "__init__.py").is_file())
        self.assertFalse((services_dir / "preview.py").exists())
        self.assertTrue((services_dir / "preview" / "__init__.py").is_file())
        self.assertFalse((api_dir / "views_read.py").exists())
        self.assertTrue((api_dir / "views_read" / "__init__.py").is_file())

        for submod in (
            "library.services.material_ops._common",
            "library.services.material_ops.lifecycle",
            "library.services.material_ops.organize",
            "library.services.material_ops.governance",
            "library.services.preview.constants",
            "library.services.preview.archives",
            "library.services.preview.media",
            "library.services.preview.markdown_code",
            "library.services.preview.tables_ipynb",
            "library.services.preview.context",
            "library.api.views_read._common",
            "library.api.views_read.materials",
            "library.api.views_read.publications",
            "library.api.views_read.workspace",
            "library.api.views_read.archives_diff",
        ):
            self.assertIsNotNone(importlib.import_module(submod))

        import library.api.views_read as views_read

        for attr in (
            "_UNSET",
            "BulkOrganizeConflictError",
            "BulkOrganizeValidationError",
            "apply_material_star",
            "batch_transfer_material_ownership",
            "bulk_update_lifecycle",
            "can_retry_material_version",
            "create_material_version_with_notes",
            "cross_group_move_material",
            "execute_bulk_organize",
            "manage_group_membership",
            "matches_version_token",
            "normalize_tags_value",
            "notify_annotation_activity",
            "rename_or_merge_tag",
            "replace_material_version",
            "restore_folder_batch",
            "restore_material_version",
            "restore_single_material",
            "set_object_lock",
            "soft_delete_folder_subtree",
            "soft_delete_material",
            "transition_material_lifecycle",
            "update_material_review_metadata",
            "upsert_collection_item",
            "user_access_sets",
            "version_token_for_datetime",
        ):
            self.assertTrue(hasattr(material_ops, attr), f"material_ops missing {attr}")

        for attr in (
            "IMAGE_PREVIEW_FORMATS",
            "Image",
            "PreviewRateLimitError",
            "build_detail_preview_context",
            "build_preview_context",
            "build_zip_member_response",
            "cache",
            "can_preview_version",
            "check_preview_rate_limit",
            "detect_archive_format",
            "extract_version_mermaid_blocks",
            "extract_zip_to_folder",
            "get_extracted_text_summary",
            "highlight_code_lines",
            "inspect_archive",
            "inspect_tiff_pages",
            "inspect_zip_archive",
            "list_zip_entries",
            "parse_bounded_csv",
            "parse_bounded_ipynb",
            "parse_bounded_xlsx",
            "read_bounded_text",
            "read_zip_member_bytes",
            "render_image_thumbnail",
            "render_markdown_preview",
            "render_tiff_page_png",
            "settings",
            "validate_image_stream",
            "validate_media_stream",
        ):
            self.assertTrue(hasattr(preview, attr), f"preview missing {attr}")

        for attr in (
            "MAX_DB_INT32",
            "_batch_status_view",
            "_collection_candidate_materials_view",
            "_collection_export_view",
            "_folder_download_view",
            "_material_detail_view",
            "_material_diff_view",
            "_material_download_view",
            "_material_graph_view",
            "_material_preview_page_matches_view",
            "_material_similar_view",
            "_material_text_view",
            "_material_zip_entries_view",
            "_material_zip_entry_download_view",
            "_materials_deleted_view",
            "_materials_export_view",
            "_materials_list_view",
            "_notifications_list_view",
            "_project_tree_view",
            "_publications_compile_view",
            "_publications_list_view",
            "_saved_filters_list_view",
            "_search_passages_view",
            "_workspace_recent_view",
            "_workspace_starred_view",
            "batch_detail",
            "batch_status",
            "build_archive_member_response",
            "build_zip_member_response",
            "collection_candidate_materials",
            "collection_export",
            "detect_archive_format",
            "folder_download",
            "get_version_matched_pages",
            "inspect_archive",
            "list_zip_entries",
            "material_detail",
            "material_diff",
            "material_download",
            "material_graph",
            "material_preview_page_matches",
            "material_similar",
            "material_text",
            "material_zip_entries",
            "material_zip_entry_download",
            "materials_deleted",
            "materials_export",
            "materials_list",
            "notifications_list",
            "project_tree",
            "publications_compile",
            "publications_list",
            "saved_filters_list",
            "search_materials",
            "search_materials_page",
            "search_passages",
            "workspace_recent",
            "workspace_starred",
        ):
            self.assertTrue(hasattr(views_read, attr), f"views_read missing {attr}")

    def test_preview_package_patch_seams_propagate_across_submodules(self):
        zip_bytes = _make_zip_bytes({"hello.txt": b"hi"})
        mat = self._make_material("Zip Mat", "demo.zip", zip_bytes, ".zip", "application/zip")

        with patch("library.services.preview.inspect_zip_archive", wraps=preview.inspect_zip_archive) as mock_inspect:
            ctx = preview.build_preview_context(mat.current_version)
        self.assertEqual(ctx["preview_kind"], "zip")
        mock_inspect.assert_called_once()

        png_buf = io.BytesIO()
        Image.new("RGB", (4, 4), color="red").save(png_buf, format="PNG")
        png_buf.seek(0)
        with patch("library.services.preview.Image.open", side_effect=Image.DecompressionBombError("too big")):
            with self.assertRaises(ValueError):
                preview.validate_image_stream(png_buf, ".png")

        mock_cache = MagicMock()
        mock_cache.add.return_value = True
        with patch("library.services.preview.cache", mock_cache):
            preview.check_preview_rate_limit(self.user.pk)
        mock_cache.add.assert_called_once()

    def test_material_ops_package_patch_seams_propagate_across_submodules(self):
        mat = Material.objects.create(title="Ops Mat", uploaded_by=self.user)
        mat.groups.add(self.group)
        fake_ver = MagicMock(pk=999, change_note="", version_label="")
        fake_uploads = MagicMock()
        fake_uploads.create_version.return_value = fake_ver
        uploaded = SimpleUploadedFile("note.txt", b"hello", content_type="text/plain")

        with patch("library.services.material_ops.uploads_service", fake_uploads):
            ver = material_ops.create_material_version_with_notes(
                material=mat,
                uploaded_file=uploaded,
                user=self.user,
                set_as_current=False,
            )
        self.assertIs(ver, fake_ver)
        fake_uploads.create_version.assert_called_once()

        dummy_ann = MagicMock()
        dummy_recipient = MagicMock(recipient_id=self.user.pk)
        with patch(
            "library.services.material_ops.notify_annotation_mentions_and_reply",
            return_value=[dummy_recipient],
        ) as mock_notify:
            res = material_ops.notify_annotation_activity(dummy_ann, actor=self.user)
        self.assertEqual(res, [self.user.pk])
        mock_notify.assert_called_once_with(dummy_ann, actor=self.user)

    def test_graph_service_preloaded_pairs_zero_sql_and_aliases(self):
        self.assertEqual(graph_service._truncate_graph_label("  hello   world  ", 10), "hello wor…")
        self.assertIs(
            graph_service._build_1hop_relation_graph_from_pairs,
            graph_service.build_1hop_relation_graph_from_pairs,
        )

        m1 = self._make_material("Center Paper", "c.txt", b"c", ".txt", "text/plain")
        m2 = self._make_material("Cited Paper", "d.txt", b"d", ".txt", "text/plain")
        rel = MaterialRelation.objects.create(
            from_material=m1,
            to_material=m2,
            relation_type=MaterialRelation.RelationType.CITES,
            created_by=self.user,
        )
        # Pre-load relation pairs and related objects just like detail view does
        pairs = list(MaterialRelation.relation_pairs_for(m1, Material.objects.filter(pk__in=[m1.pk, m2.pk])))
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][0].pk, rel.pk)

        expected = graph_service.build_material_relation_graph(m1, self.user, hops=1)
        with self.assertNumQueries(0):
            zero_sql_graph = graph_service.build_material_relation_graph(
                m1,
                self.user,
                hops=1,
                preloaded_pairs=pairs,
            )
        self.assertEqual(zero_sql_graph, expected)

    def test_views_read_patch_seams_and_f2_endpoints(self):
        mat_txt = self._make_material("Match Paper", "paper.pdf", b"%PDF-1.4\n", ".pdf", "application/pdf")
        MaterialTextChunk.objects.create(
            version=mat_txt.current_version,
            seq=0,
            page_number=3,
            content="transformer attention block",
            search_tokens="transformer attention block",
        )

        # F2 preview/page-matches endpoint works via split package & supports patch seam
        r_pm = self.client.get(
            f"/api/v1/materials/{mat_txt.pk}/preview/page-matches/?q=attention",
            **self._auth(),
        )
        self.assertEqual(r_pm.status_code, 200)
        self.assertEqual(r_pm.json()["matches"][0]["page_number"], 3)

        with patch("library.api.views_read.get_version_matched_pages", return_value=[7, 9]) as m_pm:
            r_pm_patched = self.client.get(
                f"/api/v1/materials/{mat_txt.pk}/preview/page-matches/?q=attention",
                **self._auth(),
            )
        self.assertEqual(r_pm_patched.status_code, 200)
        self.assertEqual(r_pm_patched.json()["matches"], [7, 9])
        m_pm.assert_called_once()

        # F2 tar.gz listing & download reuse works via split archives_diff submodule
        tgz_bytes = _make_tgz_bytes({"notes/readme.txt": b"tgz-ok"})
        mat_tgz = self._make_material("TGZ Mat", "bundle.tar.gz", tgz_bytes, ".gz", "application/gzip")
        r_entries = self.client.get(f"/api/v1/materials/{mat_tgz.pk}/zip-entries/", **self._auth())
        self.assertEqual(r_entries.status_code, 200)
        self.assertEqual(r_entries.json()["entries"][0]["path"], "notes/readme.txt")

        r_dl = self.client.get(
            f"/api/v1/materials/{mat_tgz.pk}/zip-entries/download/?path=notes/readme.txt",
            **self._auth(),
        )
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.content, b"tgz-ok")

        # Patch seams on library.api.views_read propagate to submodules
        with patch("library.api.views_read.search_materials", return_value=[mat_txt]) as m_search:
            r_list = self.client.get("/api/v1/materials/", **self._auth())
        self.assertEqual(r_list.status_code, 200)
        m_search.assert_called_once()

        fake_resp = HttpResponse(b"mock-member", content_type="application/octet-stream")
        with patch("library.api.views_read.build_archive_member_response", return_value=fake_resp) as m_arc:
            r_arc = self.client.get(
                f"/api/v1/materials/{mat_tgz.pk}/zip-entries/download/?path=notes/readme.txt",
                **self._auth(),
            )
        self.assertEqual(r_arc.status_code, 200)
        self.assertEqual(r_arc.content, b"mock-member")
        m_arc.assert_called_once()
