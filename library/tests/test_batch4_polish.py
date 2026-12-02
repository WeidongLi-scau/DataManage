import hashlib
from pathlib import Path
import re
import tempfile
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ..models import (
    ArchiveGroup,
    Folder,
    Material,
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
    _HL_END,
    _HL_START,
    fetch_extracted_text_windows,
    needs_extracted_text_for_snippet,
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
        extracted_text=extracted_text or content.decode("utf-8", errors="ignore"),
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
            "hits": [
                {
                    "id": mat_pub.pk,
                    "_formatted": {
                        "title": f"{_HL_START}<b>Unsafe</b>{_HL_END} Title",
                        "description": f"<script>alert(1)</script> {_HL_START}optical{_HL_END} {_HL_START}unclosed sensor data",
                    },
                },
                {
                    "id": mat_priv.pk,
                    "_formatted": {"title": "Private Secret Doc", "description": "secret leak"},
                },
            ],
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
        self.assertEqual([item.pk for item in res["items"]], [mat_pub.pk])
        self.assertEqual(post_mock.call_count, 2)
        first_payload = post_mock.call_args_list[0].kwargs["json"]
        self.assertEqual(first_payload["attributesToRetrieve"], ["id"])
        self.assertEqual(first_payload["hitsPerPage"], 20)
        self.assertIn("attributesToCrop", first_payload)
        self.assertIn("attributesToHighlight", first_payload)

        highlighted_title, snippet, source = res["snippets"][mat_pub.pk]
        self.assertEqual(source, "摘要")
        self.assertNotIn("<script>", str(snippet))
        self.assertNotIn("<b>", str(highlighted_title))
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", str(snippet))
        self.assertIn('<mark class="search-hl">optical</mark>', str(snippet))
        self.assertNotIn(_HL_START, str(snippet))

    def test_home_paged_meili_skips_postgres_extracted_text_query(self):
        mat, _ = _create_material(
            title="Quantum Paper",
            uploaded_by=self.staff,
            groups=[self.public_group],
            folder=self.folder_pub,
            extracted_text="A" * 5000 + " quantum_token " + "B" * 5000,
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "hits": [
                {
                    "id": mat.pk,
                    "_formatted": {
                        "title": "Quantum Paper",
                        "extracted_text": f"…{_HL_START}quantum_token{_HL_END}…",
                    },
                }
            ],
            "totalHits": 1,
        }
        mock_resp.raise_for_status.return_value = None

        self.client.force_login(self.member)
        with (
            override_settings(MEILI_ENABLED=True),
            patch("library.search.requests.post", return_value=mock_resp),
            CaptureQueriesContext(connection) as ctx,
        ):
            resp = self.client.get(reverse("home"), {"q": "quantum_token"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["page_obj"].paginator.count, 1)
        sql_blob = "\n".join(q["sql"] for q in ctx.captured_queries)
        self.assertNotIn("SUBSTR(", sql_blob.upper())
        self.assertIn('<mark class="search-hl">quantum_token</mark>', resp.content.decode())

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

        # 3-tier nav visibility per role
        staff_nav = re.search(r'<nav class="main-nav"[^>]*>(.*?)</nav>', grp_html, re.S).group(1)
        self.assertIn("工作区", staff_nav)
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
        self.assertNotIn("系统治理", mem_nav)
        self.assertNotIn("回收站", mem_nav)
