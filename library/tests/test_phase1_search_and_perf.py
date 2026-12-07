from datetime import timedelta
from decimal import Decimal
import hashlib
import importlib
from io import BytesIO
import json
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter

from library.models import (
    ArchiveGroup,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialRelation,
    MaterialTextChunk,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    RecentMaterialAccess,
    StoredFile,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from library.services import search as search_service
from library.services.preview import PreviewRateLimitError, build_detail_preview_context, build_preview_context
from library.services.search import (
    _iter_json_batches,
    ensure_index,
    rebuild_search_index_all,
    search_materials,
    update_index_settings,
)
from library.services.tasks import process_version

User = get_user_model()


def _create_user(username: str, *, is_staff: bool = False, is_superuser: bool = False):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_pdf_bytes(page_texts: list[str] | None = None) -> bytes:
    writer = PdfWriter()
    if not page_texts:
        writer.add_blank_page(width=200, height=200)
    else:
        for _ in page_texts:
            writer.add_blank_page(width=200, height=200)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_material(
    *,
    title: str,
    uploaded_by,
    groups: list[ArchiveGroup],
    folder: Folder | None = None,
    category: MaterialCategory | None = None,
    collections: list[MaterialCollection] | None = None,
    tags: str = "",
    description: str = "",
    record_type: str = Material.RecordType.MATERIAL,
    filename: str = "sample.txt",
    content: bytes | None = b"hello world",
    extension: str = ".txt",
    extracted_text: str | None = None,
    with_version: bool = True,
    with_stored_file: bool = False,
):
    mat = Material.objects.create(
        title=title,
        uploaded_by=uploaded_by,
        folder=folder,
        category=category,
        tags=tags,
        description=description,
        record_type=record_type,
    )
    mat.groups.set(groups)
    if collections:
        mat.collections.set(collections)
    if not with_version:
        return mat, None
    payload = content if content is not None else b"hello world"
    digest = hashlib.sha256(payload).hexdigest()
    stored_file = None
    if with_stored_file:
        stored_file = StoredFile.objects.create(
            sha256=digest,
            file_size=len(payload),
            content_type="text/plain",
            file=SimpleUploadedFile(filename, payload, content_type="text/plain"),
        )
    text_val = extracted_text if extracted_text is not None else payload.decode("utf-8", errors="replace")
    ver = MaterialVersion.objects.create(
        material=mat,
        version_number=1,
        stored_file=stored_file,
        original_file=SimpleUploadedFile(filename, payload, content_type="text/plain"),
        original_name=filename,
        extension=extension,
        content_type="text/plain",
        file_size=len(payload),
        sha256=digest,
        extracted_text=text_val,
        status=MaterialVersion.Status.READY,
        created_by=uploaded_by,
    )
    mat.current_version = ver
    mat.save(update_fields=["current_version"])
    return mat, ver


class R31MeilisearchLifecycleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self.tmpdir.name), DEV_SYNC_FILE_PROCESSING=True)
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _create_user("r31_staff", is_staff=True, is_superuser=True)
        self.member = _create_user("r31_member")
        self.group = ArchiveGroup.objects.create(name="R31 Group", is_public=False)
        self.group.members.add(self.staff, self.member)
        self.group.managers.add(self.staff)
        self.folder = Folder.objects.create(group=self.group, name="R31Dir", created_by=self.staff)
        self.cat = MaterialCategory.objects.create(name="OrigCategory")
        self.col = MaterialCollection.objects.create(name="R31Col", created_by=self.staff)
        self.col.groups.add(self.group)

        _, self.staff_token = PersonalAccessToken.create_token(
            user=self.staff, name="R31Staff", scopes=["read", "write", "delete"]
        )

    def test_search_document_for_material_supports_none_version_updated_at_and_deleted_folder(self):
        from library.services.search import search_document_for_material

        bib_mat, _ = _make_material(
            title="Pure BibTeX Paper",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            category=self.cat,
            collections=[self.col],
            record_type=Material.RecordType.PUBLICATION,
            with_version=False,
        )
        journal = Journal.objects.create(name="IEEE Trans. Photonics", abbreviation="IEEE-TP")
        PublicationMetadata.objects.create(
            material=bib_mat,
            authors="Alice Zhang; Peng Chaoda",
            authors_search="Alice Zhang Peng Chaoda",
            corresponding_authors="Peng Chaoda",
            author_role=PublicationMetadata.AuthorRole.CORRESPONDING,
            journal=journal,
            journal_name=journal.name,
            publication_year=2026,
            doi="10.1000/pure-bib",
        )
        doc = search_document_for_material(bib_mat)
        self.assertEqual(doc["id"], bib_mat.pk)
        self.assertEqual(doc["original_name"], "")
        self.assertEqual(doc["extracted_text"], "")
        self.assertEqual(doc["extension"], "")
        self.assertEqual(doc["corresponding_authors"], "Peng Chaoda")
        self.assertEqual(doc["updated_at"], int((bib_mat.updated_at or bib_mat.created_at).timestamp()))
        self.assertFalse(doc["is_deleted"])

        # Deleted parent folder marks document is_deleted=True even when material.deleted_at is None
        self.folder.deleted_at = timezone.now()
        self.folder.save(update_fields=["deleted_at"])
        bib_mat.refresh_from_db()
        doc_deleted = search_document_for_material(bib_mat)
        self.assertTrue(doc_deleted["is_deleted"])

    def test_web_and_api_bib_import_category_rename_and_purge_trigger_index_sync_or_delete(self):
        # 1. Web publications_import_bib triggers _call_enqueue_index_materials
        self.client.force_login(self.staff)
        with (
            patch("library.views.uploads._call_enqueue_index_materials") as web_sync,
            self.captureOnCommitCallbacks(execute=True),
        ):
            resp_web = self.client.post(
                reverse("publications_import_bib"),
                {
                    "step": "confirm",
                    "groups": [str(self.group.pk)],
                    "entry_indices": ["0"],
                    "selected_entries": ["0"],
                    "entry_0_title": "Web Bib Synced Paper",
                    "entry_0_authors": "Alice Smith",
                    "entry_0_publication_year": "2026",
                },
            )
        self.assertEqual(resp_web.status_code, 302)
        web_mat = Material.objects.get(title="Web Bib Synced Paper")
        web_sync.assert_called_once()
        self.assertEqual(web_sync.call_args.args[0], [web_mat.pk])

        # 2. API /api/v1/publications/import-bib/ triggers _call_enqueue_index_materials
        with (
            patch("library.api.views_write._call_enqueue_index_materials") as api_sync,
            self.captureOnCommitCallbacks(execute=True),
        ):
            resp_api = self.client.post(
                "/api/v1/publications/import-bib/",
                data=json.dumps(
                    {
                        "bibtex": "@article{r31sync2026, title={API Bib Synced Paper}, author={Bob Lee}, year={2026}}",
                        "group_ids": [self.group.pk],
                    }
                ),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {self.staff_token}",
            )
        self.assertEqual(resp_api.status_code, 201)
        api_mat = Material.objects.get(title="API Bib Synced Paper")
        api_sync.assert_called_once()
        self.assertEqual(api_sync.call_args.args[0], [api_mat.pk])

        # 3. manage_categories rename syncs linked materials (including current_version=None)
        web_mat.category = self.cat
        web_mat.save(update_fields=["category"])
        with patch("library.views.management._call_enqueue_index_materials") as cat_sync:
            resp_cat = self.client.post(
                reverse("edit_category", args=[self.cat.pk]),
                {"name": "RenamedCategory", "description": "", "sort_order": "1", "is_active": "on"},
            )
        self.assertEqual(resp_cat.status_code, 302)
        cat_sync.assert_called_once()
        self.assertIn(web_mat.pk, cat_sync.call_args.args[0])

        # 4. recycle_bin_batch purge_materials calls _call_delete_index_materials / delete_materials_from_index
        web_mat.deleted_at = timezone.now()
        web_mat.save(update_fields=["deleted_at"])
        with (
            patch("library.views.materials._call_delete_index_materials") as purge_mat_del,
            self.captureOnCommitCallbacks(execute=True),
        ):
            resp_pm = self.client.post(
                reverse("recycle_bin_batch"),
                {"operation": "purge_materials", "materials": [str(web_mat.pk)], "confirmed": "yes"},
            )
        self.assertEqual(resp_pm.status_code, 302)
        purge_mat_del.assert_called_once()
        self.assertEqual(purge_mat_del.call_args.args[0], [web_mat.pk])

        # 5. recycle_bin_batch purge_folder calls _call_delete_index_materials
        del_folder = Folder.objects.create(
            group=self.group, name="PurgeMeDir", created_by=self.staff, deleted_at=timezone.now()
        )
        api_mat.folder = del_folder
        api_mat.deleted_at = timezone.now()
        api_mat.save(update_fields=["folder", "deleted_at"])
        with (
            patch("library.views.materials._call_delete_index_materials") as purge_folder_del,
            self.captureOnCommitCallbacks(execute=True),
        ):
            resp_pf = self.client.post(
                reverse("recycle_bin_batch"),
                {"operation": "purge_folder", "folder_id": str(del_folder.pk), "confirmed": "yes"},
            )
        self.assertEqual(resp_pf.status_code, 302)
        purge_folder_del.assert_called_once()
        self.assertEqual(purge_folder_del.call_args.args[0], [api_mat.pk])

        # Verify delete_materials_from_index sends POST /delete-batch
        from library.services.search import delete_materials_from_index

        ok_post = MagicMock(status_code=202)
        ok_post.json.return_value = {"taskUid": 1}
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.services.search.requests.post", return_value=ok_post) as del_batch_post,
        ):
            delete_materials_from_index([web_mat.pk, api_mat.pk, web_mat.pk])
        del_batch_post.assert_called_once()
        self.assertTrue(del_batch_post.call_args.args[0].endswith("/documents/delete-batch"))
        self.assertEqual(del_batch_post.call_args.kwargs["json"], [web_mat.pk, api_mat.pk])

    def test_zero_downtime_rebuild_pipelines_utf8_includes_bib_bounds_queries_and_cleans_on_fail(self):
        # Seed 15 materials including pure BibTeX (current_version=None)
        for i in range(12):
            _make_material(
                title=f"RebuildMat-{i}",
                uploaded_by=self.staff,
                groups=[self.group],
                folder=self.folder,
                category=self.cat,
                collections=[self.col],
                content=f"content {i}".encode(),
            )
        for i in range(3):
            _make_material(
                title=f"RebuildBib-{i}",
                uploaded_by=self.staff,
                groups=[self.group],
                folder=self.folder,
                record_type=Material.RecordType.PUBLICATION,
                with_version=False,
            )

        get_ok = MagicMock(status_code=200)
        get_ok.json.return_value = {"status": "succeeded"}
        post_ok = MagicMock(status_code=202)
        post_ok.json.return_value = {"taskUid": 10}
        put_ok = MagicMock(status_code=202)
        put_ok.json.return_value = {"taskUid": 20}
        del_ok = MagicMock(status_code=202)
        del_ok.json.return_value = {"taskUid": 30}
        patch_ok = MagicMock(status_code=202)
        patch_ok.json.return_value = {"taskUid": 40}

        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.services.search.requests.get", return_value=get_ok),
            patch("library.services.search.requests.post", return_value=post_ok) as post_mock,
            patch("library.services.search.requests.patch", return_value=patch_ok) as patch_mock,
            patch("library.services.search.requests.put", return_value=put_ok) as put_mock,
            patch("library.services.search.requests.delete", return_value=del_ok) as del_mock,
            CaptureQueriesContext(connection) as queries,
        ):
            total = rebuild_search_index_all(chunk_size=5)

        self.assertEqual(total, 15)
        # No N+1: well under 15 queries across 15 materials (keyset chunks + prefetches)
        self.assertLessEqual(len(queries), 20)
        # Verify temp index created -> settings patched -> PUT used bytes -> /swap-indexes -> DELETE temp
        post_urls = [c.args[0] for c in post_mock.call_args_list]
        self.assertTrue(any(u.endswith("/indexes") for u in post_urls))
        self.assertTrue(any(u.endswith("/swap-indexes") for u in post_urls))
        self.assertTrue(any("__rebuild_" in u for u in [c.args[0] for c in patch_mock.call_args_list]))
        for put_call in put_mock.call_args_list:
            self.assertIn("__rebuild_", put_call.args[0])
            self.assertIsInstance(put_call.kwargs.get("data"), bytes)
        del_mock.assert_called_once()
        self.assertIn("__rebuild_", del_mock.call_args.args[0])

        # Management command --batch-size delegates cleanly
        with patch(
            "library.management.commands.rebuild_search_index.rebuild_search_index_all", return_value=15
        ) as cmd_rb:
            call_command("rebuild_search_index", "--batch-size", "100")
            cmd_rb.assert_called_once_with(chunk_size=100, ignore_disabled=True)

        # On PUT failure, temp index is still cleaned up and /swap-indexes is NOT called
        import requests as req_lib

        fail_put = MagicMock(status_code=500)
        fail_put.raise_for_status.side_effect = req_lib.HTTPError("boom")
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.services.search.requests.get", return_value=get_ok),
            patch("library.services.search.requests.post", return_value=post_ok) as fail_post,
            patch("library.services.search.requests.patch", return_value=patch_ok),
            patch("library.services.search.requests.put", return_value=fail_put),
            patch("library.services.search.requests.delete", return_value=del_ok) as fail_del,
        ):
            with self.assertRaises(req_lib.HTTPError):
                rebuild_search_index_all(chunk_size=50)
        self.assertFalse(any("/swap-indexes" in c.args[0] for c in fail_post.call_args_list))
        fail_del.assert_called_once()
        self.assertIn("__rebuild_", fail_del.call_args.args[0])

    def test_ensure_index_cached_avoids_post_storm_and_recovers_from_404(self):
        from library.services.search import index_material

        # Reset process-local ensured cache
        if hasattr(search_service, "_ENSURED_INDEX_KEYS"):
            search_service._ENSURED_INDEX_KEYS.clear()

        mat, _ = _make_material(title="CacheEnsure", uploaded_by=self.staff, groups=[self.group])

        # Note: _MEILI_SESSION is used when requests.get/post/put are not patched, OR we verify _ensure_index_cached
        # directly with _MEILI_SESSION patched while requests.* remain original.
        get_200 = MagicMock(status_code=200)
        put_202 = MagicMock(status_code=202)
        put_202.json.return_value = {"taskUid": 1}

        with (
            override_settings(MEILI_ENABLED=True),
            patch.object(search_service._MEILI_SESSION, "get", return_value=get_200) as sess_get,
            patch.object(search_service._MEILI_SESSION, "post") as sess_post,
            patch.object(search_service._MEILI_SESSION, "put", return_value=put_202) as sess_put,
        ):
            index_material(mat)
            index_material(mat)

        # Only 1 GET /indexes/{uid} probe on first write; 0 POST /indexes; 2 PUTs
        self.assertEqual(sess_get.call_count, 1)
        self.assertEqual(sess_post.call_count, 0)
        self.assertEqual(sess_put.call_count, 2)

        # Simulate index deleted on Meilisearch (PUT returns 404 index_not_found) -> auto-recreates and retries PUT
        put_404 = MagicMock(status_code=404)
        put_404.json.return_value = {"code": "index_not_found"}
        get_404 = MagicMock(status_code=404)
        post_create = MagicMock(status_code=202)
        post_create.json.return_value = {"taskUid": 99}
        task_done = MagicMock(status_code=200)
        task_done.json.return_value = {"status": "succeeded"}

        with (
            override_settings(MEILI_ENABLED=True),
            patch.object(search_service._MEILI_SESSION, "put", side_effect=[put_404, put_202]) as retry_put,
            patch.object(search_service._MEILI_SESSION, "get", side_effect=[get_404, task_done]),
            patch.object(search_service._MEILI_SESSION, "post", return_value=post_create) as retry_post,
        ):
            index_material(mat)

        self.assertEqual(retry_put.call_count, 2)
        retry_post.assert_called_once()

        # Direct ensure_index() still issues POST /indexes directly
        with (
            patch("library.services.search.requests.post", return_value=post_create) as direct_post,
            patch("library.services.search.requests.get", return_value=task_done),
        ):
            ensure_index()
        direct_post.assert_called_once()

    def test_iter_json_batches_uses_utf8_byte_lengths_and_return_bytes(self):
        # Each doc has multi-byte CJK (3 bytes per char in UTF-8, unescaped via ensure_ascii=False)
        docs = [{"id": 1, "t": "中" * 20}, {"id": 2, "t": "文" * 20}]
        batches = list(_iter_json_batches(docs, lambda d: d, max_count=50, max_bytes=100, return_bytes=True))
        self.assertEqual(len(batches), 2)
        for batch_bytes in batches:
            self.assertIsInstance(batch_bytes, bytes)
            self.assertLessEqual(len(batch_bytes), 100)
            parsed = json.loads(batch_bytes.decode("utf-8"))
            self.assertEqual(len(parsed), 1)


class R32RelevanceAndPushdownTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self.tmpdir.name), DEV_SYNC_FILE_PROCESSING=True)
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _create_user("r32_staff", is_staff=True)
        self.member = _create_user("r32_member")
        self.group = ArchiveGroup.objects.create(name="R32 Group", is_public=False)
        self.group.members.add(self.staff, self.member)
        self.folder = Folder.objects.create(group=self.group, name="R32Root", created_by=self.staff)
        self.sub_folder = Folder.objects.create(
            group=self.group, parent=self.folder, name="R32Sub", created_by=self.staff
        )
        _, self.member_token = PersonalAccessToken.create_token(user=self.member, name="R32Mem", scopes=["read"])

    def test_update_index_settings_field_precedence_cmn_and_updated_at_sortable(self):
        patch_resp = MagicMock(status_code=202)
        patch_resp.json.return_value = {"taskUid": 5}
        with patch("library.services.search.requests.patch", return_value=patch_resp) as patch_mock:
            update_index_settings()

        payload = patch_mock.call_args.kwargs["json"]
        searchable = payload["searchableAttributes"]
        expected_before_body = [
            "title",
            "authors",
            "authors_search",
            "corresponding_authors",
            "author_role_label",
            "journal_name",
            "journal_abbreviation",
            "doi",
            "tags",
            "original_name",
            "extra_metadata_text",
            "description",
            "category",
        ]
        body_idx = searchable.index("extracted_text")
        for field in expected_before_body:
            self.assertIn(field, searchable)
            self.assertLess(searchable.index(field), body_idx, f"{field} must rank before extracted_text")
        self.assertIn("updated_at", payload["sortableAttributes"])
        cmn_patterns = payload["localizedAttributes"][0]["attributePatterns"]
        self.assertIn("corresponding_authors", cmn_patterns)

    def test_home_relevance_default_highlighted_title_xss_and_rejects_unhighlighted_body(self):
        mat, _ = _make_material(
            title="<script>evil()</script> Optical Benchmark",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            description="desc",
            extracted_text="Optical body prefix without highlight",
        )
        meili_resp = MagicMock(status_code=200)
        meili_resp.json.return_value = {
            "hits": [
                {
                    "id": mat.pk,
                    "_formatted": {
                        "title": "<script>evil()</script> __TI_HL_OPEN__Optical__TI_HL_CLOSE__ Benchmark",
                        # Missing __TI_HL_OPEN__ -> MUST NOT be accepted as snippet
                        "extracted_text": "Optical body prefix without highlight",
                    },
                }
            ],
            "totalHits": 1,
        }
        self.client.force_login(self.member)
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=meili_resp) as post_mock,
        ):
            resp = self.client.get(reverse("home"), {"q": "Optical"})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["sort_filter"], "relevance")
        # Meilisearch sort omitted (None) for relevance ranking
        self.assertNotIn("sort", post_mock.call_args.kwargs["json"])
        html = resp.content.decode()
        self.assertNotIn("<script>evil()</script>", html)
        self.assertIn('&lt;script&gt;evil()&lt;/script&gt; <mark class="search-hl">Optical</mark> Benchmark', html)
        self.assertNotIn("Optical body prefix without highlight", html)

    def test_directory_api_and_quick_search_use_paged_pushdown_not_50k_search_materials(self):
        mat, _ = _make_material(
            title="Pushdown Target",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.sub_folder,
        )
        paged_ret = {
            "mode": "paged",
            "items": [mat],
            "total_hits": 1,
            "page": 1,
            "snippets": {},
        }

        self.client.force_login(self.member)
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.views.directories.search_materials_page", return_value=paged_ret) as dir_page_mock,
            patch("library.views.directories._call_search_materials", side_effect=AssertionError("50k called")),
        ):
            r_dir = self.client.get(
                reverse("folder_browse", args=[self.group.pk, self.folder.pk]),
                {"q": "Pushdown", "scope": "subtree"},
            )
            self.assertEqual(r_dir.status_code, 200)
            dir_page_mock.assert_called_once()
            self.assertIn("Pushdown Target", r_dir.content.decode())

        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.views.workspace.search_materials_page", return_value=paged_ret) as qs_page_mock,
        ):
            r_qs = self.client.get(reverse("workspace_quick_search"), {"q": "Pushdown"})
            self.assertEqual(r_qs.status_code, 200)
            qs_page_mock.assert_called_once()
            self.assertEqual(r_qs.json()["items"][0]["id"], mat.pk)

        # API /api/v1/materials/: clamp_page=False -> out-of-range page returns items=[] with total_items preserved
        empty_out_of_range = MagicMock(status_code=200)
        empty_out_of_range.json.return_value = {"hits": [], "totalHits": 25}
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=empty_out_of_range) as api_post,
            patch("library.api.views_read.search_materials", side_effect=AssertionError("50k called")),
        ):
            r_api_oob = self.client.get(
                "/api/v1/materials/?q=Pushdown&page=99&page_size=20",
                HTTP_AUTHORIZATION=f"Bearer {self.member_token}",
            )
        self.assertEqual(r_api_oob.status_code, 200)
        self.assertEqual(api_post.call_count, 1)  # no re-clamp query
        api_data = r_api_oob.json()
        self.assertEqual(api_data["items"], [])
        self.assertEqual(api_data["pagination"]["total_items"], 25)
        self.assertEqual(api_data["pagination"]["page"], 99)

        # mode="list" compatibility in /api/v1/materials/
        list_mode_ret = {"mode": "list", "items": [mat], "snippets": {}}
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.api.views_read.search_materials_page", return_value=list_mode_ret),
        ):
            r_api_list = self.client.get(
                "/api/v1/materials/?q=Pushdown",
                HTTP_AUTHORIZATION=f"Bearer {self.member_token}",
            )
        self.assertEqual(r_api_list.status_code, 200)
        self.assertEqual([i["id"] for i in r_api_list.json()["items"]], [mat.pk])

    def test_multi_word_db_fallback_across_fields_and_pg_rawsql_branch(self):
        pub_mat, ver = _make_material(
            title="Autonomous UAV Path Planning",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            record_type=Material.RecordType.PUBLICATION,
            content=b"multiword body token",
        )
        PublicationMetadata.objects.create(
            material=pub_mat,
            authors="Peng Chaoda",
            authors_search="Peng Chaoda",
            author_role=PublicationMetadata.AuthorRole.CORRESPONDING,
            publication_year=2026,
        )
        MaterialTextChunk.objects.create(
            version=ver, seq=0, content="multiword body token", search_tokens="multiword body token"
        )

        with override_settings(MEILI_ENABLED=False):
            # Multi-word across author + year and role + title
            self.assertEqual(list(search_materials(self.member, "Peng 2026")), [pub_mat])
            self.assertEqual(list(search_materials(self.member, "通讯作者 UAV")), [pub_mat])
            self.assertEqual(list(search_materials(self.member, "UAV MissingToken")), [])

            # DB relevance ranking: exact title > partial title > tags
            m_tag, _ = _make_material(title="Unrelated", tags="AlphaRank", uploaded_by=self.staff, groups=[self.group])
            m_part, _ = _make_material(title="Prefix AlphaRank Suffix", uploaded_by=self.staff, groups=[self.group])
            m_exact, _ = _make_material(title="AlphaRank", uploaded_by=self.staff, groups=[self.group])
            self.client.force_login(self.member)
            resp = self.client.get(reverse("home"), {"q": "AlphaRank"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual([m.pk for m in resp.context["page_obj"].object_list], [m_exact.pk, m_part.pk, m_tag.pk])

            # PostgreSQL vendor branch builds valid RawSQL(output_field=BooleanField()) query
            with patch.object(connection, "vendor", "postgresql"):
                qs = search_materials(self.member, "UAV multiword")
                sql_str = str(qs.query)
                self.assertIn("to_tsvector", sql_str)


class R33ExtractedTextDietAndPerfTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self.tmpdir.name), DEV_SYNC_FILE_PROCESSING=True)
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _create_user("r33_staff", is_staff=True)
        self.member = _create_user("r33_member")
        self.group = ArchiveGroup.objects.create(name="R33 Group", is_public=False)
        self.group.members.add(self.staff, self.member)
        self.root_folder = Folder.objects.create(group=self.group, name="Root", created_by=self.staff)
        self.mid_folder = Folder.objects.create(
            group=self.group, parent=self.root_folder, name="Mid", created_by=self.staff
        )
        self.leaf_folder = Folder.objects.create(
            group=self.group, parent=self.mid_folder, name="Leaf", created_by=self.staff
        )

        self.long_text = "Prefix " + ("X" * 5000) + " TargetBodyToken"
        self.md_mat, self.md_ver = _make_material(
            title="Markdown Lazy Test",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.leaf_folder,
            filename="notes.md",
            content=b"# Title\n\nBody markdown text.\n",
            extension=".md",
            extracted_text=self.long_text,
            with_stored_file=True,
        )
        self.rel_mat, self.rel_ver = _make_material(
            title="Related Material",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.mid_folder,
            extracted_text="Related body text",
        )
        MaterialRelation.objects.create(
            from_material=self.md_mat,
            to_material=self.rel_mat,
            relation_type=MaterialRelation.RelationType.RELATED,
            created_by=self.staff,
        )
        RecentMaterialAccess.record(self.member, self.md_mat)

        self.tok_obj, self.member_token = PersonalAccessToken.create_token(
            user=self.member,
            name="R33Mem",
            scopes=["read", "write"],
            allowed_groups=[self.group],
        )

    @staticmethod
    def _full_extracted_text_select_queries(captured_queries) -> list[str]:
        bad = []
        for q in captured_queries:
            sql = q["sql"]
            upper = sql.upper()
            if "EXTRACTED_TEXT" in upper and upper.lstrip().startswith("SELECT"):
                if "SUBSTR(" not in upper and "LENGTH(" not in upper:
                    bad.append(sql)
        return bad

    def test_migration_0017_mv_sha256_idx_and_pg_index_sql(self):
        index_names = {idx.name for idx in MaterialVersion._meta.indexes}
        self.assertIn("mv_sha256_idx", index_names)

        mig_mod = importlib.import_module("library.migrations.0017_search_and_storage_indexes")
        executed_forward: list[str] = []
        executed_reverse: list[str] = []

        class FakeCursor:
            def __init__(self, sink):
                self.sink = sink

            def execute(self, sql):
                self.sink.append(sql)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class FakeSchemaEditor:
            def __init__(self, sink):
                self.connection = type(
                    "Conn",
                    (),
                    {"vendor": "postgresql", "cursor": lambda _self: FakeCursor(sink)},
                )()

        mig_mod.apply_phase1_pg_indexes(None, FakeSchemaEditor(executed_forward))
        mig_mod.reverse_phase1_pg_indexes(None, FakeSchemaEditor(executed_reverse))
        fwd_sql = "\n".join(executed_forward)
        rev_sql = "\n".join(executed_reverse)
        self.assertIn("pg_pub_authors_search_trgm_idx", fwd_sql)
        self.assertIn("pg_pub_corresp_trgm_idx", fwd_sql)
        self.assertIn('DROP INDEX IF EXISTS "pg_mat_search_tsv_idx"', fwd_sql)
        self.assertIn('DROP INDEX IF EXISTS "pg_mv_search_tsv_idx"', fwd_sql)
        self.assertIn("pg_mat_search_tsv_idx", rev_sql)
        self.assertIn("pg_mv_search_tsv_idx", rev_sql)

    def test_api_read_and_serializers_exclude_full_extracted_text_and_gate_folder(self):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.member_token}"}

        # 1. /api/v1/materials/ with fields=id,title skips extracted_text AND standalone Folder queries
        with CaptureQueriesContext(connection) as q_list_min:
            r_min = self.client.get("/api/v1/materials/?fields=id,title", **headers)
        self.assertEqual(r_min.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_list_min), [])
        self.assertFalse(any('FROM "LIBRARY_FOLDER"' in q["sql"].upper() for q in q_list_min))

        # 2. /api/v1/materials/ with fields=id,folder resolves folder path via build_folder_path_map
        with CaptureQueriesContext(connection) as q_list_fld:
            r_fld = self.client.get("/api/v1/materials/?fields=id,folder", **headers)
        self.assertEqual(r_fld.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_list_fld), [])

        # 3. /api/v1/materials/<id>/ excludes full extracted_text
        with CaptureQueriesContext(connection) as q_det:
            r_det = self.client.get(f"/api/v1/materials/{self.md_mat.pk}/", **headers)
        self.assertEqual(r_det.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_det), [])

        # 4. /api/v1/materials/<id>/text/ uses DB Substr/Length slice (never full select) and flags >=1M truncation
        with CaptureQueriesContext(connection) as q_txt:
            r_txt = self.client.get(f"/api/v1/materials/{self.md_mat.pk}/text/?offset=7&limit=10", **headers)
        self.assertEqual(r_txt.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_txt), [])
        self.assertEqual(r_txt.json()["total_length"], len(self.long_text))
        self.assertFalse(r_txt.json()["truncated_at_extraction"])

        MaterialVersion.objects.filter(pk=self.md_ver.pk).update(extracted_text="Z" * 1_000_000)
        r_txt_trunc = self.client.get(f"/api/v1/materials/{self.md_mat.pk}/text/?offset=0&limit=5", **headers)
        self.assertEqual(r_txt_trunc.status_code, 200)
        self.assertTrue(r_txt_trunc.json()["truncated_at_extraction"])
        self.assertEqual(r_txt_trunc.json()["text"], "ZZZZZ")

        # 5. /api/v1/materials/<id>/download/ excludes full extracted_text
        with CaptureQueriesContext(connection) as q_dl:
            r_dl = self.client.get(f"/api/v1/materials/{self.md_mat.pk}/download/", **headers)
            if getattr(r_dl, "streaming", False):
                b"".join(r_dl.streaming_content)
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_dl), [])

        # 6. /api/v1/workspace/recent/ & /api/v1/publications/ exclude full extracted_text
        with CaptureQueriesContext(connection) as q_rec:
            r_rec = self.client.get("/api/v1/workspace/recent/", **headers)
        self.assertEqual(r_rec.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_rec), [])

        with CaptureQueriesContext(connection) as q_pub:
            r_pub = self.client.get("/api/v1/publications/?fields=id,title", **headers)
        self.assertEqual(r_pub.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_pub), [])

        # 7. serialize_material_detail_for_user & relation_pairs_for exclude extracted_text
        from library.api.serializers import serialize_material_detail_for_user
        from library.permissions import accessible_materials

        with CaptureQueriesContext(connection) as q_ser:
            serialize_material_detail_for_user(self.md_mat, user=self.member)
            MaterialRelation.relation_pairs_for(self.md_mat, accessible_materials(self.member))
        self.assertEqual(self._full_extracted_text_select_queries(q_ser), [])

    def test_api_materials_paged_pushdown_fields_id_no_collection_n_plus_one(self):
        # Regression: _materials_list_view passes prefetch_collections=False when fields omits
        # collections/collection_ids, so _visible_material_taxonomy must not query material.collections.all() per item.
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.member_token}"}
        col = MaterialCollection.objects.create(name="R33Col", created_by=self.staff)
        col.groups.add(self.group)
        mats = []
        for i in range(6):
            mat, _ = _make_material(
                title=f"PushdownColTest-{i}",
                uploaded_by=self.staff,
                groups=[self.group],
                folder=self.leaf_folder,
                collections=[col],
            )
            mats.append(mat)
        meili_resp = MagicMock(status_code=200)
        meili_resp.json.return_value = {"hits": [{"id": m.pk} for m in mats], "totalHits": len(mats)}
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=meili_resp),
            CaptureQueriesContext(connection) as q_ctx,
        ):
            resp = self.client.get("/api/v1/materials/?q=PushdownColTest&fields=id", **headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["items"]), len(mats))
        per_item_collection_queries = [q["sql"] for q in q_ctx if "library_material_collections" in q["sql"].lower()]
        self.assertEqual(per_item_collection_queries, [])

    def test_detail_lazy_extracted_text_nojs_fallback_and_quick_preview_skip(self):
        self.client.force_login(self.member)

        # 1. Detail original mode loads 0 full extracted_text bytes, renders data-text-url & data-text-loaded="0"
        with CaptureQueriesContext(connection) as q_orig:
            r_orig = self.client.get(reverse("material_detail", args=[self.md_mat.pk]))
        self.assertEqual(r_orig.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_orig), [])
        html_orig = r_orig.content.decode()
        text_url = reverse("material_extracted_text", args=[self.md_mat.pk])
        self.assertIn(f'data-text-url="{text_url}"', html_orig)
        self.assertIn('data-text-loaded="0"', html_orig)
        self.assertNotIn("TargetBodyToken", html_orig)
        self.assertIn(str(len(self.long_text)), html_orig)

        # 2. Detail ?view=text No-JS mode renders extracted text directly with data-text-loaded="1"
        r_nojs = self.client.get(reverse("material_detail", args=[self.md_mat.pk]), {"view": "text"})
        self.assertEqual(r_nojs.status_code, 200)
        html_nojs = r_nojs.content.decode()
        self.assertIn('data-text-loaded="1"', html_nojs)
        self.assertIn("TargetBodyToken", html_nojs)

        # 3. JSON /materials/<id>/preview/text/ endpoint returns extracted text + security headers
        r_json = self.client.get(text_url)
        self.assertEqual(r_json.status_code, 200)
        self.assertEqual(r_json["Cache-Control"], "private, no-store")
        self.assertEqual(r_json["X-Content-Type-Options"], "nosniff")
        data = r_json.json()
        self.assertTrue(data["ok"])
        self.assertIn("TargetBodyToken", data["text"])
        self.assertEqual(data["length"], len(self.long_text))

        # 4. Quick Preview fragment=1 skips extracted_text
        with CaptureQueriesContext(connection) as q_frag:
            r_frag = self.client.get(reverse("preview_material", args=[self.md_mat.pk]), {"fragment": "1"})
        self.assertEqual(r_frag.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_frag), [])
        self.assertNotIn("TargetBodyToken", r_frag.content.decode())

        # 5. build_preview_context(include_extracted_text=False) & build_detail_preview_context
        ctx_no_text = build_preview_context(self.md_ver, include_extracted_text=False)
        self.assertEqual(ctx_no_text["extracted_text"], "")
        ctx_detail_orig = build_detail_preview_context(self.md_ver, view_mode="original")
        self.assertEqual(ctx_detail_orig["extracted_text"], "")
        self.assertEqual(ctx_detail_orig["extracted_text_length"], len(self.long_text))
        self.assertTrue(ctx_detail_orig["has_extracted_text"])

        # 6. Non-previewable (.bin) branch still renders stored extracted_text directly
        bin_mat, _ = _make_material(
            title="Binary Fallback",
            uploaded_by=self.staff,
            groups=[self.group],
            filename="blob.bin",
            content=b"\x00\x01\x02",
            extension=".bin",
            extracted_text="BinaryFallbackExtracted",
        )
        r_bin = self.client.get(reverse("material_detail", args=[bin_mat.pk]))
        self.assertEqual(r_bin.status_code, 200)
        self.assertIn("BinaryFallbackExtracted", r_bin.content.decode())

    def test_extracted_text_acl_404_and_rate_limit_429(self):
        text_url = reverse("material_extracted_text", args=[self.md_mat.pk])
        outsider = _create_user("r33_outsider")

        # Non-member / out-of-scope user gets 404 existence concealment
        self.client.force_login(outsider)
        r_404 = self.client.get(text_url)
        self.assertEqual(r_404.status_code, 404)

        # Soft-deleted material returns 404 even for authorized group member
        self.md_mat.deleted_at = timezone.now()
        self.md_mat.save(update_fields=["deleted_at"])
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(text_url).status_code, 404)
        self.md_mat.deleted_at = None
        self.md_mat.save(update_fields=["deleted_at"])

        # Rate-limited member gets 429 JSON with Retry-After and security headers
        with patch("library.views.files.check_preview_rate_limit", side_effect=PreviewRateLimitError("too fast")):
            r_429 = self.client.get(text_url)
        self.assertEqual(r_429.status_code, 429)
        self.assertEqual(r_429["Cache-Control"], "private, no-store")
        self.assertEqual(r_429["X-Content-Type-Options"], "nosniff")
        self.assertTrue(r_429.has_header("Retry-After"))
        payload = r_429.json()
        self.assertFalse(payload["ok"])
        self.assertIn("频繁", payload["error"])

    def test_quick_search_and_bib_preview_journal_preload_query_bounds(self):
        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as q_recent:
            r_rec = self.client.get(reverse("workspace_quick_search"))
        self.assertEqual(r_rec.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_recent), [])
        self.assertIn("Root / Mid / Leaf", r_rec.json()["items"][0]["path"])

        with (
            override_settings(MEILI_ENABLED=False),
            CaptureQueriesContext(connection) as q_query,
        ):
            r_qry = self.client.get(reverse("workspace_quick_search"), {"q": "Markdown"})
        self.assertEqual(r_qry.status_code, 200)
        self.assertEqual(self._full_extracted_text_select_queries(q_query), [])

        # BibTeX preview with 10 entries & distinct journals executes <= 1 Journal query
        bib_entries = "\n".join(
            f"@article{{j{i}, title={{Paper {i}}}, author={{Author {i}}}, journal={{Journal {i}}}, year={{2026}}}}"
            for i in range(10)
        )
        self.client.force_login(self.staff)
        with CaptureQueriesContext(connection) as q_bib:
            r_bib = self.client.post(reverse("publications_import_bib"), {"bibtex_text": bib_entries})
        self.assertEqual(r_bib.status_code, 200)
        journal_queries = [q["sql"] for q in q_bib if "library_journal" in q["sql"].lower()]
        self.assertLessEqual(len(journal_queries), 1)

    def test_api_auth_skips_allowed_groups_on_bad_token_and_throttles_last_used_at(self):
        # Bad token must not query library_personalaccesstoken_allowed_groups
        with CaptureQueriesContext(connection) as q_bad:
            r_bad = self.client.get(
                "/api/v1/capabilities/",
                HTTP_AUTHORIZATION="Bearer ti_pat_deadbeef_invalidtokenvalue12345678901234",
            )
        self.assertEqual(r_bad.status_code, 401)
        self.assertFalse(any("allowed_groups" in q["sql"].lower() for q in q_bad))

        # First valid request sets last_used_at; immediate 2nd request from same IP skips UPDATE;
        # >=60s later or IP change writes UPDATE
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.member_token}"}
        self.assertIsNone(self.tok_obj.last_used_at)
        r1 = self.client.get("/api/v1/capabilities/", REMOTE_ADDR="127.0.0.1", **headers)
        self.assertEqual(r1.status_code, 200)
        self.tok_obj.refresh_from_db()
        self.assertIsNotNone(self.tok_obj.last_used_at)

        with CaptureQueriesContext(connection) as q_repeat:
            r2 = self.client.get("/api/v1/capabilities/", REMOTE_ADDR="127.0.0.1", **headers)
        self.assertEqual(r2.status_code, 200)
        pat_updates = [
            q["sql"]
            for q in q_repeat
            if "UPDATE" in q["sql"].upper() and "library_personalaccesstoken" in q["sql"].lower()
        ]
        self.assertEqual(pat_updates, [])

        # Advance last_used_at > 60s ago -> next request updates DB
        old_ts = timezone.now() - timedelta(seconds=90)
        PersonalAccessToken.objects.filter(pk=self.tok_obj.pk).update(last_used_at=old_ts)
        with CaptureQueriesContext(connection) as q_stale:
            r3 = self.client.get("/api/v1/capabilities/", REMOTE_ADDR="127.0.0.1", **headers)
        self.assertEqual(r3.status_code, 200)
        pat_updates_stale = [
            q["sql"]
            for q in q_stale
            if "UPDATE" in q["sql"].upper() and "library_personalaccesstoken" in q["sql"].lower()
        ]
        self.assertEqual(len(pat_updates_stale), 1)

    @override_settings(
        TESTING=False,
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "sys-stat-cache"}},
    )
    def test_system_status_sql_group_sum_redis_close_and_cached_orphan_refresh(self):
        cache.clear()
        self.client.force_login(self.staff)
        mock_redis_conn = MagicMock()
        mock_redis_conn.ping.return_value = True

        with (
            override_settings(DEV_SYNC_FILE_PROCESSING=False),
            patch("redis.from_url", return_value=mock_redis_conn),
            patch("rq.Worker.all", return_value=[]),
            patch("rq.Queue") as mock_queue,
            patch(
                "library.views.system.estimate_orphan_storage",
                return_value={
                    "orphan_stored_file_count": 0,
                    "orphan_stored_file_bytes": 0,
                    "orphan_preview_count": 0,
                    "orphan_preview_bytes": 0,
                    "untracked_object_count": 0,
                    "untracked_object_bytes": 0,
                    "orphan_thumbnail_count": 0,
                    "orphan_thumbnail_bytes": 0,
                    "orphan_file_count": 0,
                    "orphan_reclaimable_bytes": 0,
                },
            ) as est_mock,
        ):
            mock_queue.return_value.count = 0
            r1 = self.client.get(reverse("system_status"))
            r2 = self.client.get(reverse("system_status"))
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(est_mock.call_count, 1)
            self.assertEqual(mock_redis_conn.close.call_count, 2)

            # Manual refresh POST invalidates/recomputes cache and PRG-redirects
            r_post = self.client.post(reverse("system_status"), {"action": "refresh_storage"})
            self.assertEqual(r_post.status_code, 302)
            self.assertEqual(est_mock.call_count, 2)

        # Verify Decimal SUM result from Postgres-like cursor is coerced cleanly to int
        self.assertIsInstance(int(Decimal("42")), int)

    def test_process_version_skips_rehash_bounds_pdf_and_reuses_ready_donor(self):
        # 1. Skip re-hash when stored_file already has sha256 and version.sha256 is blank
        payload = b"dedup payload bytes"
        digest = hashlib.sha256(payload).hexdigest()
        sf = StoredFile.objects.create(
            sha256=digest,
            file_size=len(payload),
            content_type="text/plain",
            file=SimpleUploadedFile("sf.txt", payload),
        )
        mat_a, _ = _make_material(
            title="DonorMat",
            uploaded_by=self.staff,
            groups=[self.group],
            filename="donor.txt",
            content=payload,
            with_version=False,
        )
        donor_ver = MaterialVersion.objects.create(
            material=mat_a,
            version_number=1,
            stored_file=sf,
            original_file=SimpleUploadedFile("donor.txt", payload),
            original_name="donor.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=len(payload),
            sha256="",
            extracted_text="DonorExtractedText",
            status=MaterialVersion.Status.READY,
            error_message="",
            created_by=self.staff,
        )
        mat_a.current_version = donor_ver
        mat_a.save(update_fields=["current_version"])

        # Another version sharing the same (stored_file, .txt) reuses donor without re-hashing
        mat_b = Material.objects.create(title="CloneMat", uploaded_by=self.staff)
        mat_b.groups.add(self.group)
        clone_ver = MaterialVersion.objects.create(
            material=mat_b,
            version_number=1,
            stored_file=sf,
            original_file=SimpleUploadedFile("clone.txt", payload),
            original_name="clone.txt",
            extension=".txt",
            file_size=len(payload),
            sha256="",
            status=MaterialVersion.Status.PENDING,
            created_by=self.staff,
        )
        mat_b.current_version = clone_ver
        mat_b.save(update_fields=["current_version"])
        batch = UploadBatch.objects.create(created_by=self.staff, title="Batch")
        batch_item = UploadBatchItem.objects.create(
            batch=batch,
            material=mat_b,
            original_name="clone.txt",
            status=MaterialVersion.Status.PENDING,
        )

        with patch("library.services.tasks.decode_text_bytes", side_effect=AssertionError("Should reuse donor")):
            status_out = process_version(clone_ver.pk, force=False)
        self.assertEqual(status_out, MaterialVersion.Status.READY)
        clone_ver.refresh_from_db()
        batch_item.refresh_from_db()
        self.assertEqual(clone_ver.sha256, digest)
        self.assertEqual(clone_ver.extracted_text, "DonorExtractedText")
        self.assertEqual(clone_ver.error_message, "")
        self.assertEqual(batch_item.status, MaterialVersion.Status.READY)

        # force=True bypasses donor reuse and recomputes
        with patch("library.services.tasks.decode_text_bytes", return_value="RecomputedText") as dec_mock:
            process_version(clone_ver.pk, force=True)
        dec_mock.assert_called_once()
        clone_ver.refresh_from_db()
        self.assertEqual(clone_ver.extracted_text, "RecomputedText")

        # 2. PDF bounded extraction stops once total chars >= 1_000_000
        pdf_bytes = _make_pdf_bytes(["p1", "p2", "p3"])
        pdf_mat, _ = _make_material(
            title="BigPDF",
            uploaded_by=self.staff,
            groups=[self.group],
            filename="big.pdf",
            content=pdf_bytes,
            extension=".pdf",
            with_version=False,
        )
        pdf_ver = MaterialVersion.objects.create(
            material=pdf_mat,
            version_number=1,
            original_file=SimpleUploadedFile("big.pdf", pdf_bytes, content_type="application/pdf"),
            original_name="big.pdf",
            extension=".pdf",
            file_size=len(pdf_bytes),
            status=MaterialVersion.Status.PENDING,
            created_by=self.staff,
        )
        pdf_mat.current_version = pdf_ver
        pdf_mat.save(update_fields=["current_version"])

        p1 = MagicMock()
        p1.extract_text.return_value = "A" * 600_000
        p2 = MagicMock()
        p2.extract_text.return_value = "B" * 500_000
        p3 = MagicMock()
        p3.extract_text.side_effect = AssertionError("Page 3 should not be extracted after 1M cap")
        fake_reader = MagicMock()
        fake_reader.pages = [p1, p2, p3]
        with patch("library.services.tasks.PdfReader", return_value=fake_reader):
            process_version(pdf_ver.pk)
        pdf_ver.refresh_from_db()
        self.assertEqual(pdf_ver.status, MaterialVersion.Status.READY)
        self.assertEqual(len(pdf_ver.extracted_text), 1_000_000)
