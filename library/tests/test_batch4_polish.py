import hashlib
import importlib
import io
import os
from pathlib import Path
import re
import runpy
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.apps import apps as django_apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ..models import (
    ArchiveGroup,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialTextChunk,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    RecentMaterialAccess,
    SavedFilter,
    StarredMaterial,
    StoredFile,
    UserAccountState,
)
from ..services.search import (
    MEILI_MAX_BATCH_BYTES,
    _build_chunk_tsquery,
    build_search_snippet,
    chunk_search_tokens,
    fetch_extracted_text_windows,
    index_versions,
    iter_text_chunks,
    needs_extracted_text_for_snippet,
    rebuild_search_index_all,
    search_materials,
    search_materials_page,
)

User = get_user_model()


def _create_user(username: str, *, is_staff: bool = False, is_superuser: bool = False, is_active: bool = True):
    user = User.objects.create_user(
        username=username,
        password="Batch4-Password-!2026",
        is_staff=is_staff,
        is_superuser=is_superuser,
        is_active=is_active,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _create_material(
    *,
    title: str,
    uploaded_by,
    groups: list[ArchiveGroup],
    folder: Folder | None = None,
    description: str = "",
    file_name: str = "sample.txt",
    content: bytes = b"sample body text",
    content_type: str = "text/plain",
    extracted_text: str = "",
    record_type: str = Material.RecordType.MATERIAL,
) -> tuple[Material, MaterialVersion]:
    digest = hashlib.sha256(content).hexdigest()
    blob, _ = StoredFile.objects.get_or_create(
        sha256=digest,
        defaults={
            "file": SimpleUploadedFile(file_name, content, content_type=content_type),
            "file_size": len(content),
            "content_type": content_type,
        },
    )
    mat = Material.objects.create(
        title=title,
        description=description,
        uploaded_by=uploaded_by,
        folder=folder,
        record_type=record_type,
    )
    mat.groups.add(*groups)
    ver = MaterialVersion.objects.create(
        material=mat,
        version_number=1,
        original_file=blob.file,
        stored_file=blob,
        original_name=file_name,
        extension=Path(file_name).suffix.lower(),
        content_type=content_type,
        file_size=len(content),
        sha256=digest,
        extracted_text=extracted_text or content.decode("utf-8", errors="ignore").replace("\x00", ""),
        status=MaterialVersion.Status.READY,
        created_by=uploaded_by,
    )
    mat.current_version = ver
    mat.save(update_fields=["current_version"])
    return mat, ver


class Batch4Op1SearchAndSavedFilterTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _create_user("b4_staff", is_staff=True)
        self.member = _create_user("b4_member")
        self.outsider = _create_user("b4_outsider")
        self.public_group = ArchiveGroup.objects.create(name="B4 公共资料", is_public=True, is_active=True)
        self.private_group = ArchiveGroup.objects.create(name="B4 保密课题组", is_public=False, is_active=True)
        self.private_group.members.add(self.member)
        self.folder_pub = Folder.objects.create(group=self.public_group, name="公共目录", created_by=self.staff)
        self.folder_priv = Folder.objects.create(group=self.private_group, name="保密目录", created_by=self.staff)

    def test_search_materials_sets_attributes_to_retrieve_id(self):
        mat, _ = _create_material(title="Meili Retrieve Test", uploaded_by=self.staff, groups=[self.public_group])
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"hits": [{"id": mat.pk}]}
        mock_resp.raise_for_status.return_value = None
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=mock_resp) as post,
        ):
            hits = search_materials(self.member, "Meili")
        self.assertEqual(hits, [mat])
        self.assertEqual(post.call_args.kwargs["json"]["attributesToRetrieve"], ["id"])

    def test_search_materials_page_pushdown_xss_escaping_and_out_of_range_page(self):
        mat_pub, _ = _create_material(
            title="<b>Unsafe Title</b>",
            uploaded_by=self.staff,
            groups=[self.public_group],
            folder=self.folder_pub,
            description="<script>alert(1)</script> optical sensor data",
        )
        mat_priv, _ = _create_material(
            title="Private Secret Doc",
            uploaded_by=self.staff,
            groups=[self.private_group],
            folder=self.folder_priv,
            description="optical private data",
        )
        self.client.force_login(self.outsider)

        empty_page_resp = MagicMock()
        empty_page_resp.json.return_value = {"hits": [], "totalHits": 25}
        empty_page_resp.raise_for_status.return_value = None

        last_page_resp = MagicMock()
        last_page_resp.json.return_value = {
            "hits": [{"id": mat_pub.pk}, {"id": mat_priv.pk}],
            "totalHits": 25,
        }
        last_page_resp.raise_for_status.return_value = None

        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", side_effect=[empty_page_resp, last_page_resp]) as post_mock,
        ):
            res = search_materials_page(self.outsider, "optical", page=99, page_size=20)

        self.assertEqual(res["mode"], "paged")
        self.assertEqual(res["page"], 2)
        self.assertEqual(res["total_hits"], 25)
        self.assertEqual(res["snippets"], {})
        self.assertEqual([item.pk for item in res["items"]], [mat_pub.pk])
        self.assertEqual(post_mock.call_count, 2)
        first_payload = post_mock.call_args_list[0].kwargs["json"]
        self.assertEqual(first_payload["attributesToRetrieve"], ["id"])
        self.assertEqual(first_payload["hitsPerPage"], 20)
        self.assertEqual(first_payload["attributesToCrop"], ["extracted_text", "description"])
        self.assertIn("title", first_payload["attributesToHighlight"])
        self.assertIn("extracted_text", first_payload["attributesToHighlight"])
        self.assertEqual(first_payload["highlightPreTag"], "__TI_HL_OPEN__")
        self.assertEqual(first_payload["highlightPostTag"], "__TI_HL_CLOSE__")

        # 1. Fallback snippet path when _formatted is absent
        home_resp = MagicMock()
        home_resp.json.return_value = {"hits": [{"id": mat_pub.pk}, {"id": mat_priv.pk}], "totalHits": 1}
        home_resp.raise_for_status.return_value = None
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=home_resp),
        ):
            resp = self.client.get(reverse("home"), {"q": "optical"})
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("<b>Unsafe Title</b>", html)
        self.assertNotIn("Private Secret Doc", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("&lt;b&gt;Unsafe Title&lt;/b&gt;", html)
        self.assertIn('<mark class="search-hl">optical</mark>', html)

        # 2. _formatted snippet path escapes XSS while converting sentinel tags to <mark>
        formatted_resp = MagicMock()
        formatted_resp.json.return_value = {
            "hits": [
                {
                    "id": mat_pub.pk,
                    "_formatted": {
                        "title": "<b>Unsafe __TI_HL_OPEN__Title__TI_HL_CLOSE__</b>",
                        "description": "<script>alert(1)</script> __TI_HL_OPEN__optical__TI_HL_CLOSE__ sensor",
                    },
                }
            ],
            "totalHits": 1,
        }
        formatted_resp.raise_for_status.return_value = None
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=formatted_resp),
        ):
            resp_fmt = self.client.get(reverse("home"), {"q": "optical"})
        self.assertEqual(resp_fmt.status_code, 200)
        html_fmt = resp_fmt.content.decode()
        self.assertNotIn("<script>alert(1)</script>", html_fmt)
        self.assertNotIn("<b>Unsafe", html_fmt)
        self.assertIn('&lt;b&gt;Unsafe <mark class="search-hl">Title</mark>&lt;/b&gt;', html_fmt)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt; <mark class="search-hl">optical</mark> sensor', html_fmt)

    def test_home_paged_meili_skips_postgres_extracted_text_query(self):
        mat_desc, _ = _create_material(
            title="Desc Optics Paper",
            uploaded_by=self.staff,
            groups=[self.public_group],
            folder=self.folder_pub,
            description="Matched quantum_token in summary",
            extracted_text="A" * 5000 + " body_unused " + "B" * 5000,
        )
        mat_body, _ = _create_material(
            title="Quantum Paper",
            uploaded_by=self.staff,
            groups=[self.public_group],
            folder=self.folder_pub,
            description="Unrelated summary",
            extracted_text="A" * 5000 + " quantum_token " + "B" * 5000,
        )

        desc_resp = MagicMock()
        desc_resp.json.return_value = {
            "hits": [
                {
                    "id": mat_desc.pk,
                    "_formatted": {"description": "Matched __TI_HL_OPEN__quantum_token__TI_HL_CLOSE__ in summary"},
                }
            ],
            "totalHits": 1,
        }
        desc_resp.raise_for_status.return_value = None

        body_fmt_resp = MagicMock()
        body_fmt_resp.json.return_value = {
            "hits": [
                {
                    "id": mat_body.pk,
                    "_formatted": {
                        "extracted_text": "…AAA __TI_HL_OPEN__quantum_token__TI_HL_CLOSE__ <script>bad()</script> BBB…"
                    },
                }
            ],
            "totalHits": 1,
        }
        body_fmt_resp.raise_for_status.return_value = None

        body_fallback_resp = MagicMock()
        body_fallback_resp.json.return_value = {"hits": [{"id": mat_body.pk}], "totalHits": 1}
        body_fallback_resp.raise_for_status.return_value = None

        cache.clear()
        self.client.force_login(self.member)
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=desc_resp) as post_desc,
            CaptureQueriesContext(connection) as ctx_desc,
        ):
            resp_desc = self.client.get(reverse("home"), {"q": "quantum_token"})
        self.assertEqual(resp_desc.status_code, 200)
        self.assertEqual(resp_desc.context["page_obj"].paginator.count, 1)
        desc_payload = post_desc.call_args.kwargs["json"]
        self.assertEqual(desc_payload["attributesToRetrieve"], ["id"])
        self.assertIn("extracted_text", desc_payload["attributesToHighlight"])
        self.assertIn("extracted_text", desc_payload["attributesToCrop"])
        desc_sql_upper = "\n".join(q["sql"] for q in ctx_desc.captured_queries).upper()
        self.assertNotIn("SUBSTR(", desc_sql_upper)
        self.assertNotIn("SUBSTRING(", desc_sql_upper)
        self.assertLessEqual(len(ctx_desc.captured_queries), 14)
        self.assertIn('<mark class="search-hl">quantum_token</mark>', resp_desc.content.decode())

        # When Meili returns _formatted extracted_text snippet, home uses 0 SUBSTR() SQL queries and escapes XSS
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=body_fmt_resp),
            CaptureQueriesContext(connection) as ctx_fmt,
        ):
            resp_fmt = self.client.get(reverse("home"), {"q": "quantum_token"})
        self.assertEqual(resp_fmt.status_code, 200)
        fmt_sql_upper = "\n".join(q["sql"] for q in ctx_fmt.captured_queries).upper()
        self.assertNotIn("SUBSTR(", fmt_sql_upper)
        self.assertNotIn("SUBSTRING(", fmt_sql_upper)
        self.assertLessEqual(len(ctx_fmt.captured_queries), 13)
        fmt_html = resp_fmt.content.decode()
        self.assertNotIn("<script>bad()</script>", fmt_html)
        self.assertIn("&lt;script&gt;bad()&lt;/script&gt;", fmt_html)
        self.assertIn('<mark class="search-hl">quantum_token</mark>', fmt_html)

        # When _formatted omits snippets, home falls back cleanly to fetch_extracted_text_windows (SUBSTR)
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=body_fallback_resp) as post_body,
            CaptureQueriesContext(connection) as ctx_body,
        ):
            resp_body = self.client.get(reverse("home"), {"q": "quantum_token"})
        self.assertEqual(resp_body.status_code, 200)
        self.assertEqual(resp_body.context["page_obj"].paginator.count, 1)
        body_payload = post_body.call_args.kwargs["json"]
        self.assertEqual(body_payload["attributesToRetrieve"], ["id"])
        self.assertIn("extracted_text", body_payload["attributesToHighlight"])
        self.assertIn("extracted_text", body_payload["attributesToCrop"])
        body_sql_list = [q["sql"] for q in ctx_body.captured_queries]
        self.assertTrue(any("SUBSTR(" in sql.upper() or "SUBSTRING(" in sql.upper() for sql in body_sql_list))
        for sql in body_sql_list:
            if "extracted_text" in sql:
                self.assertTrue("SUBSTR(" in sql.upper() or "SUBSTRING(" in sql.upper())
        self.assertLessEqual(len(ctx_body.captured_queries), 14)
        self.assertIn('<mark class="search-hl">quantum_token</mark>', resp_body.content.decode())

    def test_db_snippet_window_and_skip_when_description_matches(self):
        mat_desc, ver_desc = _create_material(
            title="Desc Hit",
            uploaded_by=self.staff,
            groups=[self.public_group],
            description="Matched keyword AlphaToken inside description",
            extracted_text="No match needed here",
        )
        mat_body, ver_body = _create_material(
            title="Body Hit",
            uploaded_by=self.staff,
            groups=[self.public_group],
            description="Unrelated summary",
            extracted_text=("padding " * 400) + "TargetBetaToken" + (" trailing" * 200),
        )
        self.assertFalse(needs_extracted_text_for_snippet(mat_desc, "AlphaToken"))
        self.assertTrue(needs_extracted_text_for_snippet(mat_body, "TargetBetaToken"))

        windows = fetch_extracted_text_windows([ver_body.pk], "TargetBetaToken")
        self.assertIn("TargetBetaToken", windows[ver_body.pk])
        self.assertLessEqual(len(windows[ver_body.pk]), 800)

        self.client.force_login(self.member)
        with override_settings(MEILI_ENABLED=False):
            resp = self.client.get(reverse("home"), {"q": "TargetBetaToken"})
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('<mark class="search-hl">TargetBetaToken</mark>', html)

    def test_saved_filter_empty_bar_visible_zero_result_save_and_rename_label(self):
        self.client.force_login(self.member)
        resp_empty = self.client.get(reverse("home"))
        html_empty = resp_empty.content.decode()
        self.assertIn('data-saved-presets data-server-synced="1"', html_empty)
        self.assertNotIn('data-saved-presets data-server-synced="1" data-save-url="/filters/saved/" hidden', html_empty)
        self.assertIn("设置筛选条件后可保存为常用视图", html_empty)

        # Zero-result search still renders save-filter disclosure & [data-save-preset]
        resp_zero = self.client.get(reverse("home"), {"q": "nonexistent_watchlist_term"})
        html_zero = resp_zero.content.decode()
        self.assertEqual(resp_zero.context["page_obj"].paginator.count, 0)
        self.assertIn("data-save-preset", html_zero)
        self.assertIn("data-save-filter-disclosure", html_zero)

        # Create saved filter & check unified "重命名" SSR label
        create_resp = self.client.post(
            reverse("saved_filters"),
            data={"name": "零结果守候", "query_string": "q=nonexistent_watchlist_term"},
        )
        self.assertEqual(create_resp.status_code, 302)
        self.assertTrue(SavedFilter.objects.filter(user=self.member, name="零结果守候").exists())

        html_with_filter = self.client.get(reverse("home")).content.decode()
        self.assertIn(">重命名</button>", html_with_filter)
        self.assertNotIn(">编辑</button>", html_with_filter)


class Batch4Op2Op3Op5Op6Op7Op8Tests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.superuser = _create_user("b4_super", is_staff=True, is_superuser=True)
        self.staff = _create_user("b4_admin", is_staff=True)
        self.manager = _create_user("b4_manager")
        self.member = _create_user("b4_user")
        self.inactive = _create_user("b4_inactive", is_active=False)

        self.pub_group = ArchiveGroup.objects.create(name="B4 公开组", is_public=True, is_active=True)
        self.priv_group = ArchiveGroup.objects.create(name="B4 私有组", is_public=False, is_active=True)
        self.secret_group = ArchiveGroup.objects.create(name="B4 绝密组", is_public=False, is_active=True)
        self.priv_group.members.add(self.member)
        self.priv_group.managers.add(self.manager)
        self.secret_group.members.add(self.staff)

        self.folder_priv = Folder.objects.create(group=self.priv_group, name="实验目录", created_by=self.staff)

    def test_op2_detail_skips_relation_candidates_in_js_mode_and_keeps_nojs_fallback(self):
        mat_a, _ = _create_material(title="Detail A", uploaded_by=self.staff, groups=[self.pub_group])
        mat_b, _ = _create_material(title="Detail B Candidate", uploaded_by=self.staff, groups=[self.pub_group])
        mat_secret, _ = _create_material(title="Secret Hidden", uploaded_by=self.staff, groups=[self.secret_group])

        self.client.force_login(self.member)
        # No-JS (no cookie): loads <=30 slim candidates excluding secret
        resp_nojs = self.client.get(reverse("material_detail", args=[mat_a.pk]))
        self.assertEqual(resp_nojs.status_code, 200)
        cand_ids = [c.pk for c in resp_nojs.context["relation_candidates"]]
        self.assertIn(mat_b.pk, cand_ids)
        self.assertNotIn(mat_secret.pk, cand_ids)

        # JS mode (teaminfo_has_js=1, empty rel_q): skips candidate query
        self.client.cookies["teaminfo_has_js"] = "1"
        resp_js = self.client.get(reverse("material_detail", args=[mat_a.pk]))
        self.assertEqual(resp_js.status_code, 200)
        self.assertEqual(resp_js.context["relation_candidates"], [])

        # JS mode with explicit rel_q still queries filtered candidates
        resp_rel_q = self.client.get(reverse("material_detail", args=[mat_a.pk]), {"rel_q": "Candidate"})
        self.assertEqual([c.pk for c in resp_rel_q.context["relation_candidates"]], [mat_b.pk])

    def test_op5_upload_folder_choices_o1_queries_and_acl_badges(self):
        parent = self.folder_priv
        for idx in range(20):
            parent = Folder.objects.create(
                group=self.priv_group,
                parent=parent,
                name=f"Sub_{idx:02d}",
                created_by=self.staff,
            )

        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse("upload"))
        self.assertEqual(resp.status_code, 200)
        folder_queries = [q for q in ctx.captured_queries if "library_folder" in q["sql"].lower()]
        self.assertLessEqual(len(folder_queries), 2, msg=f"Unexpected folder queries: {len(folder_queries)}")
        choices = resp.context["folder_choices"]
        self.assertTrue(any("B4 私有组 / 实验目录 / Sub_00" in label for _, label, _ in choices))
        html = resp.content.decode()
        self.assertIn("acl-badge is-public", html)
        self.assertIn("acl-badge is-private", html)

    def test_op3_op7_directory_and_publications_quick_actions(self):
        mat_pdf, _ = _create_material(
            title="Browse Preview PDF",
            uploaded_by=self.staff,
            groups=[self.priv_group],
            folder=self.folder_priv,
            file_name="paper.pdf",
            content=b"%PDF-1.4\nbody",
            content_type="application/pdf",
            record_type=Material.RecordType.PUBLICATION,
        )
        PublicationMetadata.objects.create(material=mat_pdf, authors="Alice", publication_year=2025)
        mat_bin, _ = _create_material(
            title="Browse Binary",
            uploaded_by=self.staff,
            groups=[self.priv_group],
            folder=self.folder_priv,
            file_name="blob.bin",
            content=b"\x00\x01\x02",
            content_type="application/octet-stream",
        )
        pub_bib_only = Material.objects.create(
            title="Bib Only Record",
            uploaded_by=self.staff,
            record_type=Material.RecordType.PUBLICATION,
        )
        pub_bib_only.groups.add(self.pub_group)
        PublicationMetadata.objects.create(material=pub_bib_only, authors="Bob", publication_year=2024)
        StarredMaterial.objects.create(user=self.member, material=mat_pdf)

        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as dir_ctx:
            dir_resp = self.client.get(reverse("folder_browse", args=[self.priv_group.pk, self.folder_priv.pk]))
        self.assertEqual(dir_resp.status_code, 200)
        star_q = [q for q in dir_ctx.captured_queries if "library_starredmaterial" in q["sql"].lower()]
        self.assertEqual(len(star_q), 1)
        dir_html = dir_resp.content.decode()
        self.assertIn("directory-file-actions", dir_html)
        self.assertIn(reverse("preview_material", args=[mat_pdf.pk]), dir_html)
        self.assertNotIn(reverse("preview_material", args=[mat_bin.pk]), dir_html)
        self.assertIn(reverse("material_star_toggle", args=[mat_pdf.pk]), dir_html)
        self.assertIn("data-no-js-only", dir_html)

        with CaptureQueriesContext(connection) as pub_ctx:
            pub_resp = self.client.get(reverse("publications"))
        self.assertEqual(pub_resp.status_code, 200)
        pub_html = pub_resp.content.decode()
        self.assertIn(reverse("preview_material", args=[mat_pdf.pk]), pub_html)
        self.assertNotIn(reverse("preview_material", args=[pub_bib_only.pk]), pub_html)
        self.assertLessEqual(len(pub_ctx), 10)

    def test_op6_workspace_recent_optimization_acl_and_safe_next_redirect(self):
        mat_pub, _ = _create_material(title="Recent Public", uploaded_by=self.staff, groups=[self.pub_group])
        mat_sec, _ = _create_material(title="Recent Secret", uploaded_by=self.staff, groups=[self.secret_group])
        RecentMaterialAccess.record(self.member, mat_pub)
        RecentMaterialAccess.record(self.staff, mat_sec)
        StarredMaterial.objects.create(user=self.member, material=mat_pub)

        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as ctx:
            recent_resp = self.client.get(reverse("workspace_recent"))
        self.assertEqual(recent_resp.status_code, 200)
        self.assertLessEqual(len(ctx), 12)
        recent_html = recent_resp.content.decode()
        self.assertIn("Recent Public", recent_html)
        self.assertNotIn("Recent Secret", recent_html)
        self.assertNotIn("B4 绝密组", recent_html)
        self.assertIn("data-star-form", recent_html)
        self.assertIn('aria-pressed="true"', recent_html)

        # GET ?next= redirect works for HTML5 formaction button & rejects open redirects
        next_target = f"{reverse('home')}?q=Recent"
        toggle_ok = self.client.post(f"{reverse('material_star_toggle', args=[mat_pub.pk])}?next={next_target}")
        self.assertRedirects(toggle_ok, next_target, fetch_redirect_response=False)

        toggle_evil = self.client.post(
            f"{reverse('material_star_toggle', args=[mat_pub.pk])}?next=https://evil.example/"
        )
        self.assertRedirects(
            toggle_evil,
            reverse("material_detail", args=[mat_pub.pk]),
            fetch_redirect_response=False,
        )

        # Empty starred page hint updated
        StarredMaterial.objects.filter(user=self.member).delete()
        starred_html = self.client.get(reverse("workspace_starred")).content.decode()
        self.assertIn("在资料检索列表、项目目录、最近动态或详情页点击星标按钮", starred_html)

    def test_op8_manage_users_filters_query_budget_and_3tier_navigation(self):
        PersonalAccessToken.create_token(user=self.member, name="ActivePAT", scopes=["read"])

        self.client.force_login(self.superuser)
        with CaptureQueriesContext(connection) as ctx:
            resp_mgr = self.client.get(reverse("manage_users"), {"role": "manager", "status": "active"})
        self.assertEqual(resp_mgr.status_code, 200)
        self.assertLessEqual(len(ctx), 10)
        listed_mgr = {u.username for u in resp_mgr.context["users"]}
        self.assertEqual(listed_mgr, {"b4_manager"})

        resp_pat = self.client.get(reverse("manage_users"), {"status": "has_pat"})
        self.assertEqual({u.username for u in resp_pat.context["users"]}, {"b4_user"})

        resp_inactive = self.client.get(reverse("manage_users"), {"status": "inactive"})
        self.assertEqual({u.username for u in resp_inactive.context["users"]}, {"b4_inactive"})

        resp_staff = self.client.get(reverse("manage_users"), {"role": "staff"})
        self.assertEqual({u.username for u in resp_staff.context["users"]}, {"b4_admin", "b4_super"})
        self.assertEqual(resp_staff.context["filter_query"], "role=staff")

        # Group form renders checklist filter markers on members/managers
        grp_html = self.client.get(reverse("manage_groups")).content.decode()
        self.assertIn('data-checklist-filter="1"', grp_html)

        # Navigation groups and role-specific management links.
        staff_nav = re.search(r'<nav class="main-nav"[^>]*>(.*?)</nav>', grp_html, re.S).group(1)
        self.assertIn("找资料", staff_nav)
        self.assertIn("处理任务", staff_nav)
        self.assertIn("协作与工具", staff_nav)
        self.assertIn("系统治理", staff_nav)
        self.assertNotIn("治理与维护", staff_nav)
        self.assertEqual(staff_nav.count('aria-current="page"'), 1)

        self.client.force_login(self.manager)
        mgr_home = self.client.get(reverse("home")).content.decode()
        mgr_nav = re.search(r'<nav class="main-nav"[^>]*>(.*?)</nav>', mgr_home, re.S).group(1)
        self.assertIn("协作与工具", mgr_nav)
        self.assertIn("系统治理", mgr_nav)
        self.assertIn("回收站", mgr_nav)
        self.assertNotIn("系统状态", mgr_nav)
        self.assertNotIn("系统管理", mgr_nav)

        self.client.force_login(self.member)
        mem_home = self.client.get(reverse("home")).content.decode()
        mem_nav = re.search(r'<nav class="main-nav"[^>]*>(.*?)</nav>', mem_home, re.S).group(1)
        self.assertIn("协作与工具", mem_nav)
        self.assertIn("系统治理", mem_nav)
        self.assertIn("回收站", mem_nav)
        for admin_label in ("系统状态", "系统管理", "成员管理", "分组管理", "审计日志"):
            self.assertNotIn(admin_label, mem_nav)


class Batch4RemediationR2Tests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp.name))
        self._media.enable()
        self.addCleanup(self._media.disable)
        self.staff = _create_user("r2_staff", is_staff=True)
        self.pub_group = ArchiveGroup.objects.create(name="R2 公开组", is_public=True, is_active=True)
        self.category = MaterialCategory.objects.create(name="R2_Category_Alpha", sort_order=1)
        self.journal = Journal.objects.create(name="R2_Journal_Beta")

    def test_needs_extracted_text_for_snippet_skips_visible_metadata(self):
        mat = Material.objects.create(
            title="R2_Title_Token 论文研究",
            description="Summary field only",
            tags="TagDelta, TagEpsilon",
            record_type=Material.RecordType.PUBLICATION,
            category=self.category,
            uploaded_by=self.staff,
        )
        mat.groups.add(self.pub_group)
        PublicationMetadata.objects.create(
            material=mat,
            authors="Zhang San, Li Si",
            journal=self.journal,
            doi="10.1234/r2-doi-999",
        )
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile("FileNameGamma.txt", b"body content"),
            original_name="FileNameGamma.txt",
            extension=".txt",
            file_size=12,
            sha256="a" * 64,
            extracted_text="Deep body BodyOnlySigmaToken here",
            status=MaterialVersion.Status.READY,
            created_by=self.staff,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])

        for q in (
            "R2_Title_Token",
            "TagDelta",
            "FileNameGamma",
            "R2_Category_Alpha",
            "Zhang San",
            "R2_Journal_Beta",
            "10.1234/r2-doi-999",
        ):
            self.assertFalse(needs_extracted_text_for_snippet(mat, q), msg=f"Expected skip for {q}")

        self.assertTrue(needs_extracted_text_for_snippet(mat, "BodyOnlySigmaToken"))
        snippet, source = build_search_snippet(mat, "R2_Title_Token", extracted_text="R2_Title_Token in body")
        self.assertEqual(source, "正文")
        self.assertIn('<mark class="search-hl">R2_Title_Token</mark>', snippet)

    def test_material_text_chunk_sync_backfill_process_and_restore(self):
        long_text = ("A" * 1350) + "学术论文边界" + ("B" * 400) + " quantum方法 " + ("C" * 300)
        chunks = list(iter_text_chunks(long_text))
        self.assertGreaterEqual(len(chunks), 2)
        self.assertEqual(chunks[0][0], 0)
        self.assertEqual(len(chunks[0][1]), 1600)
        self.assertEqual(chunks[1][1][:200], chunks[0][1][1400:1600])

        tokens = chunk_search_tokens("学术论文 Quantum_Token 学术论文")
        token_list = tokens.split()
        self.assertEqual(token_list.count("学术"), 1)
        self.assertIn("术论", token_list)
        self.assertIn("论文", token_list)
        self.assertIn("quantum", token_list)
        self.assertIn("token", token_list)

        mat, ver1 = _create_material(
            title="Chunk Sync Doc",
            uploaded_by=self.staff,
            groups=[self.pub_group],
            extracted_text=long_text,
        )
        self.assertEqual(MaterialTextChunk.objects.filter(version=ver1).count(), len(chunks))

        # Non-extracted_text update_fields must NOT re-chunk or delete chunks
        with patch("library.services.search.sync_version_text_chunks") as sync_mock:
            ver1.error_message = "minor note"
            ver1.save(update_fields=["error_message"])
            sync_mock.assert_not_called()

        # Updating extracted_text without update_fields syncs once
        ver1.extracted_text = "Short updated 正文内容"
        ver1.save()
        self.assertEqual(MaterialTextChunk.objects.filter(version=ver1).count(), 1)
        self.assertEqual(MaterialTextChunk.objects.get(version=ver1).content, "Short updated 正文内容")

        # process_version syncs chunks exactly once
        from ..services.tasks import process_version

        mat2, ver2 = _create_material(
            title="Process Sync Doc",
            uploaded_by=self.staff,
            groups=[self.pub_group],
            file_name="proc.txt",
            content=b"Processed text payload for chunk sync",
            extracted_text="",
        )
        ver2.status = MaterialVersion.Status.PENDING
        ver2.save(update_fields=["status"])
        with patch("library.services.tasks.sync_version_text_chunks", wraps=lambda v: None) as task_sync:
            process_version(ver2.pk)
            self.assertEqual(task_sync.call_count, 1)

        # restore_version copies extracted_text and creates chunks for restored version
        self.client.force_login(self.staff)
        resp_restore = self.client.post(reverse("restore_version", args=[mat.pk, ver1.pk]))
        self.assertEqual(resp_restore.status_code, 302)
        mat.refresh_from_db()
        self.assertNotEqual(mat.current_version_id, ver1.pk)
        self.assertEqual(MaterialTextChunk.objects.filter(version_id=mat.current_version_id).count(), 1)

        # Migration 0015 backfill helper repopulates deleted chunks cleanly
        MaterialTextChunk.objects.all().delete()
        mig_mod = importlib.import_module("library.migrations.0015_materialtextchunk")
        mig_mod.backfill_material_text_chunks(django_apps, SimpleNamespace(connection=connection))
        self.assertEqual(MaterialTextChunk.objects.filter(version=ver1).count(), 1)

    def test_fetch_extracted_text_windows_postgresql_branch_and_tsquery_builder(self):
        self.assertEqual(_build_chunk_tsquery(["论文"]), "'论文'")
        self.assertEqual(_build_chunk_tsquery(["学术论文"]), "('学术' & '术论' & '论文')")
        self.assertEqual(_build_chunk_tsquery(["quantum方法"]), "('quantum':* & '方法')")
        self.assertEqual(_build_chunk_tsquery(["光"]), "'光'")
        self.assertIsNone(_build_chunk_tsquery(["a"]))

        mat_chunked, ver_chunked = _create_material(
            title="PG Chunked",
            uploaded_by=self.staff,
            groups=[self.pub_group],
            extracted_text="prefix " + ("x" * 500) + " 论文关键词 suffix",
        )
        mat_unchunked, ver_unchunked = _create_material(
            title="PG Unchunked",
            uploaded_by=self.staff,
            groups=[self.pub_group],
            extracted_text="prefix " + ("y" * 500) + " 论文关键词 fallback",
        )
        MaterialTextChunk.objects.filter(version=ver_unchunked).delete()

        real_cursor_factory = connection.cursor
        executed_pg_sql = []

        class _ProxyCursor:
            def __init__(self, real_cur):
                self._real = real_cur
                self._pg_rows = None

            def __enter__(self):
                self._real.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._real.__exit__(exc_type, exc, tb)

            def execute(self, sql, params=None):
                if "to_tsvector('simple', search_tokens)" in sql:
                    executed_pg_sql.append((sql, params))
                    self._pg_rows = [(ver_chunked.pk, "chunk hit 论文关键词")]
                    return None
                self._pg_rows = None
                return self._real.execute(sql, params)

            def fetchall(self):
                if self._pg_rows is not None:
                    return self._pg_rows
                return self._real.fetchall()

            def __getattr__(self, name):
                return getattr(self._real, name)

        with (
            patch.object(connection, "vendor", "postgresql"),
            patch.object(connection, "cursor", side_effect=lambda: _ProxyCursor(real_cursor_factory())),
            patch(
                "library.services.search._fetch_extracted_text_windows_substr",
                return_value={ver_unchunked.pk: "unchunked fallback 论文关键词"},
            ) as substr_fallback_mock,
        ):
            windows = fetch_extracted_text_windows([ver_chunked.pk, ver_unchunked.pk], "论文")
        self.assertEqual(windows[ver_chunked.pk], "chunk hit 论文关键词")
        self.assertEqual(windows[ver_unchunked.pk], "unchunked fallback 论文关键词")
        substr_fallback_mock.assert_called_once()
        self.assertEqual(substr_fallback_mock.call_args.args[0], [ver_unchunked.pk])
        self.assertEqual(len(executed_pg_sql), 1)
        self.assertIn("library_materialtextchunk", executed_pg_sql[0][0])
        self.assertEqual(executed_pg_sql[0][1][2], "'论文'")

        # Real SQLite Substr fallback still extracts window for unchunked or 1-char query
        sqlite_windows = fetch_extracted_text_windows([ver_unchunked.pk], "论文")
        self.assertIn("论文关键词", sqlite_windows[ver_unchunked.pk])

    def test_meili_batch_byte_budget_splits_large_documents(self):
        self.assertEqual(MEILI_MAX_BATCH_BYTES, 20 * 1024 * 1024)
        ver_ids = []
        for idx in range(3):
            _, ver = _create_material(
                title=f"LargeDoc-{idx}",
                uploaded_by=self.staff,
                groups=[self.pub_group],
                extracted_text="论文" * 500,
            )
            ver_ids.append(ver.pk)

        ok_get = MagicMock(status_code=200)
        ok_get.json.return_value = {"status": "succeeded"}
        ok_post = MagicMock(status_code=202)
        ok_post.json.return_value = {"taskUid": 1}
        ok_put = MagicMock(status_code=202)
        ok_put.json.return_value = {"taskUid": 2}
        ok_del = MagicMock(status_code=202)
        ok_del.json.return_value = {"taskUid": 3}

        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.services.search.MEILI_MAX_BATCH_BYTES", 2500),
            patch("library.services.search.ensure_index"),
            patch("library.services.search.update_index_settings", return_value=None),
            patch("library.services.search._wait_for_task"),
            patch("library.services.search.requests.get", return_value=ok_get),
            patch("library.services.search.requests.post", return_value=ok_post) as post_mock,
            patch("library.services.search.requests.delete", return_value=ok_del) as del_mock,
            patch("library.services.search.requests.put", return_value=ok_put) as put_mock,
        ):
            index_versions(ver_ids, chunk_size=50)
            self.assertEqual(put_mock.call_count, 3)

            put_mock.reset_mock()
            post_mock.reset_mock()
            del_mock.reset_mock()
            count = rebuild_search_index_all(chunk_size=50)
            self.assertEqual(count, 3)
            self.assertEqual(put_mock.call_count, 3)
            self.assertTrue(any("/swap-indexes" in c.args[0] for c in post_mock.call_args_list))
            del_mock.assert_called_once()

            put_mock.reset_mock()
            post_mock.reset_mock()
            del_mock.reset_mock()
            out = io.StringIO()
            call_command("rebuild_search_index", stdout=out)
            self.assertEqual(put_mock.call_count, 3)
            self.assertTrue(any("/swap-indexes" in c.args[0] for c in post_mock.call_args_list))
            del_mock.assert_called_once()
            self.assertIn("已将 3 条资料提交至搜索索引", out.getvalue())

    def test_search_materials_page_mode_list_prefetches_collections_only_on_fallback(self):
        col = MaterialCollection.objects.create(name="R2 合集", created_by=self.staff)
        col.groups.add(self.pub_group)
        mats = []
        for idx in range(5):
            mat, _ = _create_material(
                title=f"ListMode-{idx}",
                uploaded_by=self.staff,
                groups=[self.pub_group],
            )
            mat.collections.add(col)
            mats.append(mat)

        list_resp = MagicMock()
        list_resp.json.return_value = {"hits": [{"id": m.pk} for m in mats]}
        list_resp.raise_for_status.return_value = None

        paged_resp = MagicMock()
        paged_resp.json.return_value = {"hits": [{"id": m.pk} for m in mats], "totalHits": len(mats)}
        paged_resp.raise_for_status.return_value = None

        with override_settings(MEILI_ENABLED=True), patch("library.search.requests.post", return_value=list_resp):
            res_list = search_materials_page(self.staff, "ListMode")
        self.assertEqual(res_list["mode"], "list")
        with self.assertNumQueries(0):
            for item in res_list["items"]:
                self.assertEqual(list(item.collections.all()), [col])

        with override_settings(MEILI_ENABLED=True), patch("library.search.requests.post", return_value=paged_resp):
            res_paged = search_materials_page(self.staff, "ListMode")
        self.assertEqual(res_paged["mode"], "paged")
        self.assertFalse(
            hasattr(res_paged["items"][0], "_prefetched_objects_cache")
            and "collections" in res_paged["items"][0]._prefetched_objects_cache
        )

    def test_home_facet_cache_invalidation_signals(self):
        cache.clear()
        _create_material(
            title="Cache Doc 1", uploaded_by=self.staff, groups=[self.pub_group], file_name="a.pdf", content=b"pdf1"
        )
        self.client.force_login(self.staff)

        with override_settings(TESTING=False):
            r1 = self.client.get(reverse("home"))
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.context["extensions"], [".pdf"])

            # Warm hit uses cache (1 fewer query than cold)
            with CaptureQueriesContext(connection) as warm_ctx:
                r2 = self.client.get(reverse("home"))
            self.assertEqual(r2.status_code, 200)
            self.assertFalse(any("DISTINCT" in q["sql"].upper() for q in warm_ctx.captured_queries))

            # Creating a new material with .docx invalidates via Material/MaterialVersion signals
            _create_material(
                title="Cache Doc 2",
                uploaded_by=self.staff,
                groups=[self.pub_group],
                file_name="b.docx",
                content=b"docx2",
            )
            r3 = self.client.get(reverse("home"))
            self.assertEqual(r3.context["extensions"], [".docx", ".pdf"])

    def test_settings_cache_backend_selection(self):
        settings_path = str(settings.BASE_DIR / "config" / "settings.py")
        prod_secret = "s" * 64

        def _eval_settings(env_overrides: dict[str, str], argv: list[str]) -> dict:
            with (
                patch.dict(os.environ, env_overrides, clear=True),
                patch.object(sys, "argv", argv),
            ):
                saved_pytest = sys.modules.pop("pytest", None)
                try:
                    return runpy.run_path(settings_path)
                finally:
                    if saved_pytest is not None:
                        sys.modules["pytest"] = saved_pytest

        # 1. Production Postgres + Redis -> RedisCache
        ns = _eval_settings(
            {
                "DB_ENGINE": "postgres",
                "DEV_SYNC_FILE_PROCESSING": "0",
                "REDIS_URL": "redis://redis:6379/0",
                "DJANGO_SECRET_KEY": prod_secret,
            },
            ["gunicorn"],
        )
        self.assertEqual(ns["CACHES"]["default"]["BACKEND"], "django.core.cache.backends.redis.RedisCache")
        self.assertEqual(ns["CACHES"]["default"]["LOCATION"], "redis://redis:6379/1")
        self.assertEqual(ns["CACHES"]["default"]["KEY_PREFIX"], "teaminfo")

        # 1b. Explicit REDIS_CACHE_URL overrides derived /1 DB
        ns_explicit = _eval_settings(
            {
                "DB_ENGINE": "postgres",
                "DEV_SYNC_FILE_PROCESSING": "0",
                "REDIS_URL": "redis://redis:6379/0",
                "REDIS_CACHE_URL": "redis://redis:6379/2",
                "DJANGO_SECRET_KEY": prod_secret,
            },
            ["gunicorn"],
        )
        self.assertEqual(ns_explicit["CACHES"]["default"]["BACKEND"], "django.core.cache.backends.redis.RedisCache")
        self.assertEqual(ns_explicit["CACHES"]["default"]["LOCATION"], "redis://redis:6379/2")

        # 2. manage.py test -> LocMemCache even when Postgres + Redis env is set
        ns = _eval_settings(
            {
                "DB_ENGINE": "postgres",
                "DEV_SYNC_FILE_PROCESSING": "0",
                "REDIS_URL": "redis://redis:6379/0",
                "DJANGO_SECRET_KEY": prod_secret,
            },
            ["manage.py", "test"],
        )
        self.assertEqual(ns["CACHES"]["default"]["BACKEND"], "django.core.cache.backends.locmem.LocMemCache")

        # 3. Local sync dev -> LocMemCache
        ns = _eval_settings(
            {
                "DJANGO_DEBUG": "1",
                "DEV_SYNC_FILE_PROCESSING": "1",
                "REDIS_URL": "redis://127.0.0.1:6379/0",
            },
            ["manage.py", "runserver"],
        )
        self.assertEqual(ns["CACHES"]["default"]["BACKEND"], "django.core.cache.backends.locmem.LocMemCache")

        # 4. Port-0 placeholder REDIS_URL -> LocMemCache
        ns = _eval_settings(
            {
                "DB_ENGINE": "postgres",
                "DEV_SYNC_FILE_PROCESSING": "0",
                "REDIS_URL": "redis://127.0.0.1:0/0",
                "DJANGO_SECRET_KEY": prod_secret,
            },
            ["gunicorn"],
        )
        self.assertEqual(ns["CACHES"]["default"]["BACKEND"], "django.core.cache.backends.locmem.LocMemCache")

        # 5. Explicit CACHE_BACKEND=locmem -> LocMemCache even with prod Postgres + Redis
        ns = _eval_settings(
            {
                "DB_ENGINE": "postgres",
                "DEV_SYNC_FILE_PROCESSING": "0",
                "REDIS_URL": "redis://127.0.0.1:6379/0",
                "CACHE_BACKEND": "locmem",
                "DJANGO_SECRET_KEY": prod_secret,
            },
            ["gunicorn"],
        )
        self.assertEqual(ns["CACHES"]["default"]["BACKEND"], "django.core.cache.backends.locmem.LocMemCache")

        # 6. Explicit CACHE_BACKEND=redis with valid REDIS_URL + DEV_SYNC_FILE_PROCESSING=1 -> RedisCache
        ns = _eval_settings(
            {
                "DJANGO_DEBUG": "1",
                "DEV_SYNC_FILE_PROCESSING": "1",
                "REDIS_URL": "redis://127.0.0.1:6379/0",
                "CACHE_BACKEND": "redis",
            },
            ["manage.py", "runserver"],
        )
        self.assertEqual(ns["CACHES"]["default"]["BACKEND"], "django.core.cache.backends.redis.RedisCache")

        # 7. Explicit CACHE_BACKEND=redis with empty REDIS_URL -> LocMemCache
        ns = _eval_settings(
            {
                "DJANGO_DEBUG": "1",
                "DEV_SYNC_FILE_PROCESSING": "1",
                "REDIS_URL": "",
                "CACHE_BACKEND": "redis",
            },
            ["manage.py", "runserver"],
        )
        self.assertEqual(ns["CACHES"]["default"]["BACKEND"], "django.core.cache.backends.locmem.LocMemCache")
