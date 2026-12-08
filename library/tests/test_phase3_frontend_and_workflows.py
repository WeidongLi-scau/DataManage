import csv
from datetime import date
from html.parser import HTMLParser
import importlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from unittest.mock import patch
from xml.etree import ElementTree as ET
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from ..models import (
    ArchiveGroup,
    Folder,
    Journal,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    RecentMaterialAccess,
    StarredMaterial,
    UploadBatch,
    UploadBatchItem,
    UserAccountState,
)
from ..services import exports
from ..services import preview as preview_service
from ..services.bibliography import parse_author_list

User = get_user_model()
BASE_DIR = Path(settings.BASE_DIR)


def _create_user(username: str, *, is_staff: bool = False, is_superuser: bool = False):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_png_bytes(width: int = 32, height: int = 32) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(32, 96, 180)).save(buf, format="PNG")
    return buf.getvalue()


def _make_material(
    *,
    title: str,
    uploaded_by,
    groups: list[ArchiveGroup],
    folder: Folder | None = None,
    record_type: str = Material.RecordType.MATERIAL,
    filename: str = "sample.txt",
    content: bytes = b"hello world",
    extension: str = ".txt",
    content_type: str = "text/plain",
    status: str = MaterialVersion.Status.READY,
    extracted_text: str = "hello world",
    error_message: str = "",
):
    mat = Material.objects.create(
        title=title,
        uploaded_by=uploaded_by,
        folder=folder,
        record_type=record_type,
    )
    mat.groups.set(groups)
    ver = MaterialVersion.objects.create(
        material=mat,
        version_number=1,
        original_file=SimpleUploadedFile(filename, content, content_type=content_type),
        original_name=filename,
        extension=extension,
        content_type=content_type,
        file_size=len(content),
        sha256="a" * 64,
        extracted_text=extracted_text,
        status=status,
        error_message=error_message,
        created_by=uploaded_by,
    )
    mat.current_version = ver
    mat.save(update_fields=["current_version"])
    return mat, ver


class Phase3CssAndHomeDietTests(TestCase):
    def setUp(self):
        cache.clear()
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp_dir.name))
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _create_user("r51_staff", is_staff=True, is_superuser=True)
        self.member = _create_user("r51_member")
        self.group = ArchiveGroup.objects.create(name="R51 Lab", is_active=True)
        self.group.members.add(self.staff, self.member)
        self.group.managers.add(self.staff)
        self.folder = Folder.objects.create(group=self.group, name="Docs", created_by=self.staff)
        self.category = MaterialCategory.objects.create(name="论文")
        self.collection = MaterialCollection.objects.create(name="专题A", created_by=self.staff, is_active=True)
        self.collection.groups.add(self.group)

        self.img_mat, _ = _make_material(
            title="Image Card",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            filename="fig.png",
            content=_make_png_bytes(),
            extension=".png",
            content_type="image/png",
        )
        self.doc_mat, _ = _make_material(
            title="Sheet Card",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            filename="notes.py",
            content=b"print('hi')\n",
            extension=".py",
            content_type="text/x-python",
        )
        StarredMaterial.objects.create(user=self.staff, material=self.img_mat)
        RecentMaterialAccess.record(self.staff, self.img_mat)
        self.deleted_mat, _ = _make_material(
            title="Deleted Card",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            filename="del.txt",
            content=b"gone",
            extension=".txt",
        )
        self.deleted_mat.deleted_at = timezone.now()
        self.deleted_mat.save(update_fields=["deleted_at"])

    def test_app_css_preserves_rate_limited_and_drops_extracted_rules(self):
        css_dir = BASE_DIR / "library" / "static" / "library" / "css"
        app_css = (css_dir / "app.css").read_text(encoding="utf-8")

        for filename in (
            "search.css",
            "publications.css",
            "auth.css",
            "detail.css",
            "directory.css",
            "guide.css",
            "manage.css",
        ):
            self.assertTrue((css_dir / filename).is_file(), f"Missing CSS module: {filename}")

        search_css = (css_dir / "search.css").read_text(encoding="utf-8")
        pubs_css = (css_dir / "publications.css").read_text(encoding="utf-8")
        auth_css = (css_dir / "auth.css").read_text(encoding="utf-8")
        detail_css = (css_dir / "detail.css").read_text(encoding="utf-8")
        directory_css = (css_dir / "directory.css").read_text(encoding="utf-8")
        guide_css = (css_dir / "guide.css").read_text(encoding="utf-8")
        manage_css = (css_dir / "manage.css").read_text(encoding="utf-8")

        # Required @rate_limited + shared primitives retained in app.css
        for sel in (
            ".workspace-frame.is-auth-shell",
            ".page-shell",
            ".manage-panel",
            ".error-state-panel",
            ".error-code-badge",
            ".form-actions",
            ".button",
            ".file-badge",
            ".search-surface",
            ".citation-box",
            ".bulk-selection-toolbar",
            "details:not(.toolbar-disclosure)::details-content",
            ".select-all-inline",
            ".archive-path",
            ".saved-filter-rename-disclosure",
        ):
            self.assertIn(sel, app_css, f"app.css dropped required selector {sel}")

        # Dead selector deleted everywhere
        self.assertNotIn(".pub-title-row", app_css)
        self.assertNotIn(".pub-title-row", pubs_css)

        # Page-specific rules extracted cleanly out of app.css
        for sel in (".search-filters-", ".preset-chip", ".material-list", ".card-thumb"):
            self.assertNotIn(sel, app_css, f"{sel} should be extracted from app.css")
            self.assertIn(sel, search_css, f"{sel} missing from search.css")

        for sel in (".publication-filters", ".pub-list", ".pub-overview-", ".pub-bulk-bar", ".pub-cite-disclosure"):
            self.assertNotIn(sel, app_css, f"{sel} should be extracted from app.css")
            self.assertIn(sel, pubs_css, f"{sel} missing from publications.css")

        for sel in (".login-layout", ".auth-showcase", ".login-card"):
            self.assertNotIn(sel, app_css, f"{sel} should be extracted from app.css")
            self.assertIn(sel, auth_css, f"{sel} missing from auth.css")

        for sel in (
            ".preview-mode-tab",
            ".bibtex-details",
            ".replace-details",
            ".annotation-edit-disclosure",
            ".delete-details",
        ):
            self.assertNotIn(sel, app_css, f"{sel} should be extracted from app.css")
            self.assertIn(sel, detail_css, f"{sel} missing from detail.css")

        self.assertIn(".code-preview-lines", detail_css)
        self.assertIn("minmax(3.5ch, auto)", detail_css)
        self.assertIn(".code-preview-lines", app_css)

        self.assertNotIn(".tree-expand-all", app_css)
        self.assertIn(".tree-expand-all", directory_css)
        self.assertNotIn(".guide-disclosure", app_css)
        self.assertIn(".guide-disclosure", guide_css)
        self.assertIn("delete-details", manage_css)

    def test_home_html_unified_card_thumb_and_script_placement(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        thumb_url = reverse("material_thumbnail", args=[self.img_mat.pk])
        self.assertNotIn('class="file-badge has-thumb"', html)
        self.assertIn('class="card-thumb is-photo"', html)
        self.assertIn('class="card-thumb is-sheet"', html)
        self.assertEqual(html.count(thumb_url), 1)

        # Zero per-card inline <svg> inside .card-thumb-glyph
        glyphs = re.findall(r'<div class="card-thumb-glyph"[^>]*>(.*?)</div>', html, flags=re.DOTALL)
        self.assertGreaterEqual(len(glyphs), 1)
        for inner in glyphs:
            self.assertNotIn("<svg", inner)

        # search-filters.js moved into extra_js (in <head> after app-core.js, before <main>)
        self.assertEqual(html.count("search-filters.js"), 1)
        self.assertLess(html.index("app-core.js"), html.index("search-filters.js"))
        self.assertLess(html.index("search-filters.js"), html.index("<main"))

    def test_all_page_templates_reference_valid_static_assets_without_workflows_js(self):
        # Anonymous auth pages & forced-password-change load auth.css + app-core.js
        for url_name in ("login",):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode("utf-8")
            self.assertIn("library/css/auth.css", html)
            self.assertIn("library/js/app-core.js", html)
            self.assertNotIn("workflows.js", html)

        pw_user = User.objects.create_user(username="r51_pw_change", password="Password123!")
        UserAccountState.objects.create(user=pw_user, must_change_password=True)
        self.client.force_login(pw_user)
        pw_resp = self.client.get(reverse("first_password_change"))
        self.assertEqual(pw_resp.status_code, 200)
        pw_html = pw_resp.content.decode("utf-8")
        self.assertIn("library/css/auth.css", pw_html)
        self.assertIn("library/js/app-core.js", pw_html)
        self.assertNotIn("workflows.js", pw_html)

        self.client.force_login(self.staff)
        expected_assets = {
            reverse("home"): (
                "library/css/search.css",
                "library/js/quick-preview.js",
                "library/js/list-actions.js",
                "library/js/search-filters.js",
            ),
            reverse("publications"): (
                "library/css/publications.css",
                "library/js/publications-bulk.js",
                "library/js/quick-preview.js",
            ),
            reverse("workspace_starred"): ("library/css/search.css", "library/js/quick-preview.js"),
            reverse("recycle_bin"): ("library/css/manage.css", "library/css/search.css"),
            reverse("folder_browse", args=[self.group.pk, self.folder.pk]): (
                "library/css/directory.css",
                "library/js/quick-preview.js",
                "library/js/list-actions.js",
            ),
            reverse("workspace_recent"): ("library/js/quick-preview.js", "library/js/list-actions.js"),
            reverse("material_detail", args=[self.doc_mat.pk]): (
                "library/css/detail.css",
                "library/js/detail-workspace.js",
                "library/js/list-actions.js",
            ),
            reverse("preview_material", args=[self.doc_mat.pk]): (
                "library/css/detail.css",
                "library/js/detail-workspace.js",
            ),
            reverse("manage_users"): ("library/css/manage.css", "library/js/table-filter.js"),
            reverse("manage_groups"): ("library/css/manage.css", "library/js/table-filter.js"),
            reverse("manage_collections"): ("library/css/manage.css", "library/js/table-filter.js"),
            reverse("manage_categories"): ("library/css/manage.css", "library/js/table-filter.js"),
            reverse("manage_journals"): ("library/css/manage.css", "library/js/table-filter.js"),
            reverse("system_status"): ("library/css/manage.css", "library/js/table-filter.js"),
        }

        static_url_re = re.compile(r"""(?:href|src)=["'](/static/([^"']+))["']""")
        for url, required_tokens in expected_assets.items():
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                html = resp.content.decode("utf-8")
                self.assertIn("library/js/app-core.js", html)
                self.assertNotIn("workflows.js", html)
                for token in required_tokens:
                    self.assertIn(token, html)
                for _, rel_asset in static_url_re.findall(html):
                    self.assertIsNotNone(
                        finders.find(rel_asset), f"Missing static asset {rel_asset} referenced on {url}"
                    )


class Phase3JsModularAndCsrfTests(TestCase):
    def setUp(self):
        cache.clear()
        self.member = _create_user("r52_member")

    def test_base_html_gated_csrf_meta_and_split_js_modules_exist(self):
        # Anonymous login & anonymous 404 omit <meta name="csrf-token">
        login_html = self.client.get(reverse("login")).content.decode("utf-8")
        self.assertNotIn('<meta name="csrf-token"', login_html)
        self.assertIn("app-core.js", login_html)
        self.assertNotIn("workflows.js", login_html)

        with override_settings(DEBUG=False, ALLOWED_HOSTS=["testserver"]):
            r404 = self.client.get("/no-such-phase3-route/")
            self.assertEqual(r404.status_code, 404)
            self.assertNotIn('<meta name="csrf-token"', r404.content.decode("utf-8"))

        # Authenticated pages include <meta name="csrf-token" content="...">
        self.client.force_login(self.member)
        acc_html = self.client.get(reverse("personal_settings")).content.decode("utf-8")
        m_csrf = re.search(r'<meta name="csrf-token" content="([^"]+)">', acc_html)
        self.assertIsNotNone(m_csrf)
        self.assertGreater(len(m_csrf.group(1)), 10)

        js_dir = BASE_DIR / "library" / "static" / "library" / "js"
        self.assertFalse((js_dir / "workflows.js").exists(), "Monolithic workflows.js must be deleted")

        expected_js = (
            "app-core.js",
            "detail-workspace.js",
            "publications-bulk.js",
            "quick-preview.js",
            "list-actions.js",
            "table-filter.js",
            "ui-controls.js",
        )
        for name in expected_js:
            self.assertTrue((js_dir / name).is_file(), f"Missing JS module: {name}")

        app_core_js = (js_dir / "app-core.js").read_text(encoding="utf-8")
        ui_controls_js = (js_dir / "ui-controls.js").read_text(encoding="utf-8")
        quick_preview_js = (js_dir / "quick-preview.js").read_text(encoding="utf-8")

        # Incremental CSSOM: no sheet.replaceSync in app-core.js or ui-controls.js
        self.assertNotIn("replaceSync", app_core_js)
        self.assertNotIn("replaceSync", ui_controls_js)

        for export_name in (
            "setCssRule",
            "deleteCssRule",
            "getCsrfToken",
            "copyText",
            "invalidateQuickSearchCache",
            "initStatusPolling",
        ):
            self.assertIn(export_name, app_core_js)

        self.assertIn("window.TeamInfoCore", app_core_js)
        self.assertIn("document.hidden", app_core_js)
        self.assertIn("CSS.escape", app_core_js)
        for js_path in sorted(js_dir.glob("*.js")):
            self.assertNotIn(
                "document.cookie",
                js_path.read_text(encoding="utf-8"),
                f"{js_path.name} must not read document.cookie for CSRF (use TeamInfoCore.getCsrfToken())",
            )
        self.assertIn("invalidateQuickSearchCache", quick_preview_js)

        # ui-controls.js performance & leak fixes
        self.assertIn("data-active", ui_controls_js)
        self.assertIn("requestAnimationFrame", ui_controls_js)
        self.assertIn("deleteDynamicCssRule", ui_controls_js)
        self.assertIn("selectDestroyMap", ui_controls_js)
        self.assertIn("uiDatePresetGroupReady", ui_controls_js)
        self.assertIn("removedNodes", ui_controls_js)


class Phase3BackendServicesAndWorkflowsTests(TestCase):
    def setUp(self):
        cache.clear()
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._media = override_settings(MEDIA_ROOT=Path(self._tmp_dir.name), DEV_SYNC_FILE_PROCESSING=True)
        self._media.enable()
        self.addCleanup(self._media.disable)

        self.staff = _create_user("r53_staff", is_staff=True, is_superuser=True)
        self.member = _create_user("r53_member")
        self.outsider = _create_user("r53_outsider")

        self.group = ArchiveGroup.objects.create(name="R53 Research", is_active=True)
        self.group.members.add(self.staff, self.member)
        self.group.managers.add(self.staff)
        self.folder = Folder.objects.create(group=self.group, name="Papers", created_by=self.staff)

        self.read_tok, self.read_raw = PersonalAccessToken.create_token(
            user=self.member, name="R53 Read", scopes=["read"]
        )
        self.write_tok, self.write_raw = PersonalAccessToken.create_token(
            user=self.member, name="R53 Write", scopes=["read", "write"]
        )

    def _auth(self, raw: str) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}

    def _make_pub(
        self,
        *,
        title: str,
        authors: str,
        year: int,
        journal: Journal | None = None,
        journal_name: str = "",
        author_role: str = "",
        corresponding_authors: str = "",
        doi: str = "",
    ) -> Material:
        mat = Material.objects.create(
            title=title,
            uploaded_by=self.staff,
            folder=self.folder,
            record_type=Material.RecordType.PUBLICATION,
        )
        mat.groups.add(self.group)
        PublicationMetadata.objects.create(
            material=mat,
            authors=authors,
            publication_year=year,
            publication_date=date(year, 5, 1),
            journal=journal,
            journal_name=journal_name,
            author_role=author_role,
            corresponding_authors=corresponding_authors,
            doi=doi,
        )
        return mat

    def test_domain_services_and_views_write_package_preserve_urls_and_patch_seams(self):
        for mod_name in (
            "library.services.material_query",
            "library.services.material_ops",
            "library.services.bib_import",
        ):
            mod = importlib.import_module(mod_name)
            self.assertIsNotNone(mod)

        api_dir = BASE_DIR / "library" / "api"
        self.assertFalse((api_dir / "views_write.py").exists(), "Monolithic views_write.py must be split")
        self.assertTrue((api_dir / "views_write" / "__init__.py").is_file())

        import library.api.views_write as views_write

        for attr in (
            "materials_check_hash",
            "materials_upload",
            "materials_batch_organize",
            "_material_update_view",
            "_material_delete_view",
            "material_replace",
            "material_restore",
            "material_star",
            "material_annotations",
            "annotation_detail",
            "material_relations",
            "material_relation_detail",
            "project_folders",
            "folder_detail",
            "folder_restore",
            "_saved_filter_create_view",
            "saved_filter_detail",
            "publications_import_bib",
            "visible_folders",
            "accessible_materials",
            "accessible_groups",
            "_call_enqueue_index_materials",
            "_call_enqueue_processing",
            "_call_audit",
            "_save_publication",
            "_ORIG_SAVE_PUBLICATION",
        ):
            self.assertTrue(hasattr(views_write, attr), f"views_write missing {attr}")

        # Verify patch seam on library.api.views_write.visible_folders still intercepts folder creation
        with patch("library.api.views_write.visible_folders", return_value=Folder.objects.none()) as vf_mock:
            resp = self.client.post(
                reverse("agent_api:project_folders", args=[self.group.pk]),
                data='{"name": "ViaPatchSeam"}',
                content_type="application/json",
                **self._auth(self.write_raw),
            )
        self.assertEqual(resp.status_code, 201)
        vf_mock.assert_called()

    def test_exports_15_columns_unified_authors_citations_and_row_cap(self):
        self.assertEqual(len(exports.HEADERS), 15)
        self.assertEqual(
            exports.HEADERS,
            [
                "标题",
                "作者",
                "署名角色",
                "通讯作者",
                "发表年份",
                "发表月份",
                "发表日期",
                "期刊/来源",
                "期刊缩写",
                "卷",
                "期",
                "页码",
                "DOI",
                "链接",
                "项目组",
            ],
        )
        self.assertIs(exports._split_authors, parse_author_list)

        journal = Journal.objects.create(
            name="IEEE Transactions on Evolutionary Computation",
            abbreviation="IEEE Trans. Evol. Comput.",
        )
        p1 = self._make_pub(
            title="Evolutionary Survey",
            authors="Zhang, Wei; Li, Ming",
            year=2025,
            journal=journal,
            author_role=PublicationMetadata.AuthorRole.CORRESPONDING,
            corresponding_authors="Li, Ming",
            doi="10.1109/TEVC.2025.1",
        )
        p2 = self._make_pub(
            title="Second Paper",
            authors="Wang, Lin",
            year=2024,
            journal=journal,
            author_role=PublicationMetadata.AuthorRole.FIRST,
        )

        self.client.force_login(self.member)
        csv_resp = self.client.get(reverse("publications"), {"format": "csv"})
        self.assertEqual(csv_resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0], exports.HEADERS)
        row1 = rows[1]
        self.assertEqual(row1[0], p1.title)
        self.assertEqual(row1[2], "通讯作者")
        self.assertEqual(row1[3], "Li, Ming")
        self.assertEqual(row1[8], "IEEE Trans. Evol. Comput.")
        self.assertEqual(row1[-1], self.group.name)

        gbt_resp = self.client.get(reverse("publications"), {"format": "gbt7714"})
        self.assertEqual(gbt_resp.status_code, 200)
        self.assertIn("text/plain", gbt_resp["Content-Type"])
        self.assertIn("publications-gbt7714.txt", gbt_resp["Content-Disposition"])
        self.assertIn("Evolutionary Survey", gbt_resp.content.decode("utf-8"))

        apa_resp = self.client.get(reverse("publications"), {"format": "apa"})
        self.assertEqual(apa_resp.status_code, 200)
        self.assertIn("text/plain", apa_resp["Content-Type"])
        self.assertIn("publications-apa.txt", apa_resp["Content-Disposition"])
        self.assertIn("Evolutionary Survey", apa_resp.content.decode("utf-8"))

        # Row cap enforced via redirect with warning while preserving active query filters
        with override_settings(PUBLICATION_EXPORT_MAX_ROWS=1):
            capped = self.client.get(
                reverse("publications"),
                {"year": "", "q": "Paper", "sort": "title", "format": "csv"},
            )
            # Only 1 match for q=Paper succeeds
            self.assertEqual(capped.status_code, 200)

            capped_over = self.client.get(
                reverse("publications"),
                {"sort": "title", "format": "csv"},
                follow=True,
            )
        self.assertEqual(capped_over.status_code, 200)
        self.assertIn("最多导出 1 条成果", capped_over.content.decode("utf-8"))
        self.assertNotIn("format=", capped_over.redirect_chain[-1][0])
        self.assertIn("sort=title", capped_over.redirect_chain[-1][0])
        self.assertEqual(p2.title, "Second Paper")

    def test_api_bib_import_author_role_and_corresponding_authors(self):
        Journal.objects.create(name="Nature Communications", abbreviation="Nat. Commun.")
        bib_content = (
            "@article{key2026,\n"
            "  title = {Perovskite Tandems},\n"
            "  author = {Alice Zhang and Bob Li},\n"
            "  journal = {Nature Communications},\n"
            "  year = {2026},\n"
            "  doi = {10.1038/s41467-026-0001}\n"
            "}\n"
        )
        url = reverse("agent_api:publications_import_bib")

        # Invalid author_role returns 400 VALIDATION_ERROR
        bad_resp = self.client.post(
            url,
            data={
                "bibtex": bib_content,
                "group_ids": [self.group.pk],
                "author_role": "ghost_author",
            },
            content_type="application/json",
            **self._auth(self.write_raw),
        )
        self.assertEqual(bad_resp.status_code, 400)
        self.assertEqual(bad_resp.json()["error"]["code"], "VALIDATION_ERROR")

        # dry_run returns author_role, corresponding_authors, journal_abbreviation in formatted entries
        dry_resp = self.client.post(
            url,
            data={
                "bibtex": bib_content,
                "group_ids": [self.group.pk],
                "dry_run": True,
                "author_role": PublicationMetadata.AuthorRole.FIRST,
                "corresponding_authors": "Bob Li",
            },
            content_type="application/json",
            **self._auth(self.write_raw),
        )
        self.assertEqual(dry_resp.status_code, 200)
        dry_entry = dry_resp.json()["entries"][0]
        self.assertEqual(dry_entry["author_role"], PublicationMetadata.AuthorRole.FIRST)
        self.assertEqual(dry_entry["corresponding_authors"], "Bob Li")
        self.assertEqual(dry_entry["journal_abbreviation"], "Nat. Commun.")

        # Live import persists author_role + corresponding_authors
        ok_resp = self.client.post(
            url,
            data={
                "bibtex": bib_content,
                "group_ids": [self.group.pk],
                "dry_run": False,
                "author_role": PublicationMetadata.AuthorRole.FIRST,
                "corresponding_authors": "Bob Li",
            },
            content_type="application/json",
            **self._auth(self.write_raw),
        )
        self.assertEqual(ok_resp.status_code, 201)
        mat_id = ok_resp.json()["created_material_ids"][0]
        pub = PublicationMetadata.objects.get(material_id=mat_id)
        self.assertEqual(pub.author_role, PublicationMetadata.AuthorRole.FIRST)
        self.assertEqual(pub.corresponding_authors, "Bob Li")
        self.assertEqual(pub.journal.abbreviation, "Nat. Commun.")

    def test_api_bib_import_entry_overrides(self):
        bib_two = (
            "@article{p1_key,\n"
            "  title = {Entry Default Role},\n"
            "  author = {Alice Zhang},\n"
            "  journal = {Journal A},\n"
            "  year = {2025}\n"
            "}\n"
            "@article{p2_key,\n"
            "  title = {Entry Overridden Role},\n"
            "  author = {Bob Li},\n"
            "  journal = {Journal B},\n"
            "  year = {2026}\n"
            "}\n"
        )
        url = reverse("agent_api:publications_import_bib")

        # Invalid author_role inside entry_overrides returns 400 VALIDATION_ERROR
        bad_override = self.client.post(
            url,
            data={
                "bibtex": bib_two,
                "group_ids": [self.group.pk],
                "entry_overrides": {"1": {"author_role": "bad_override_role"}},
            },
            content_type="application/json",
            **self._auth(self.write_raw),
        )
        self.assertEqual(bad_override.status_code, 400)
        self.assertEqual(bad_override.json()["error"]["code"], "VALIDATION_ERROR")

        # Valid entry_overrides overrides entry 1 while entry 0 inherits batch defaults
        dry_override = self.client.post(
            url,
            data={
                "bibtex": bib_two,
                "group_ids": [self.group.pk],
                "dry_run": True,
                "author_role": PublicationMetadata.AuthorRole.FIRST,
                "corresponding_authors": "Default Corr",
                "entry_overrides": {
                    "1": {
                        "author_role": PublicationMetadata.AuthorRole.CORRESPONDING,
                        "corresponding_authors": "Dr. Override",
                    }
                },
            },
            content_type="application/json",
            **self._auth(self.write_raw),
        )
        self.assertEqual(dry_override.status_code, 200)
        dry_entries = dry_override.json()["entries"]
        self.assertEqual(dry_entries[0]["author_role"], PublicationMetadata.AuthorRole.FIRST)
        self.assertEqual(dry_entries[0]["corresponding_authors"], "Default Corr")
        self.assertEqual(dry_entries[1]["author_role"], PublicationMetadata.AuthorRole.CORRESPONDING)
        self.assertEqual(dry_entries[1]["corresponding_authors"], "Dr. Override")

        live_override = self.client.post(
            url,
            data={
                "bibtex": bib_two,
                "group_ids": [self.group.pk],
                "dry_run": False,
                "author_role": PublicationMetadata.AuthorRole.FIRST,
                "corresponding_authors": "Default Corr",
                "entry_overrides": {
                    "1": {
                        "author_role": PublicationMetadata.AuthorRole.CORRESPONDING,
                        "corresponding_authors": "Dr. Override",
                    }
                },
            },
            content_type="application/json",
            **self._auth(self.write_raw),
        )
        self.assertEqual(live_override.status_code, 201)
        created_ids = live_override.json()["created_material_ids"]
        self.assertEqual(len(created_ids), 2)
        pub0 = PublicationMetadata.objects.get(material_id=created_ids[0])
        pub1 = PublicationMetadata.objects.get(material_id=created_ids[1])
        self.assertEqual(pub0.author_role, PublicationMetadata.AuthorRole.FIRST)
        self.assertEqual(pub0.corresponding_authors, "Default Corr")
        self.assertEqual(pub1.author_role, PublicationMetadata.AuthorRole.CORRESPONDING)
        self.assertEqual(pub1.corresponding_authors, "Dr. Override")

    def test_publications_keyword_search_sort_batch_export_and_bounded_queries(self):
        j1 = Journal.objects.create(name="Journal of Machine Learning Research", abbreviation="JMLR")
        self._make_pub(title="Zebra Study", authors="A. One", year=2022, journal=j1, corresponding_authors="Dr. Alpha")
        self._make_pub(title="Alpha Study", authors="B. Two", year=2025, journal=j1, corresponding_authors="Dr. Beta")
        self._make_pub(title="Middle Study", authors="C. Three", year=2023, journal_name="Other Venue")

        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as queries:
            resp_q = self.client.get(reverse("publications"), {"q": "Dr. Beta"})
        self.assertEqual(resp_q.status_code, 200)
        self.assertLessEqual(len(queries), 16)
        html_q = resp_q.content.decode("utf-8")
        self.assertIn("Alpha Study", html_q)
        self.assertNotIn("Zebra Study", html_q)

        # Abbreviation match in q
        resp_abbr = self.client.get(reverse("publications"), {"q": "JMLR"})
        html_abbr = resp_abbr.content.decode("utf-8")
        self.assertIn("Alpha Study", html_abbr)
        self.assertIn("Zebra Study", html_abbr)
        self.assertNotIn("Middle Study", html_abbr)

        # Sort by title ASC preserves q and sort across export links
        resp_sort = self.client.get(reverse("publications"), {"q": "JMLR", "sort": "title"})
        html_sort = resp_sort.content.decode("utf-8")
        self.assertLess(html_sort.index("Alpha Study"), html_sort.index("Zebra Study"))
        self.assertIn("format=gbt7714", html_sort)
        self.assertIn("format=apa", html_sort)
        self.assertIn("sort=title", html_sort)

    def test_processing_status_endpoints_acl_polling_banner_and_retry_next(self):
        pending_mat, pending_ver = _make_material(
            title="Pending Job",
            uploaded_by=self.member,
            groups=[self.group],
            folder=self.folder,
            filename="pending.pdf",
            content=b"%PDF-1.4\npending",
            extension=".pdf",
            content_type="application/pdf",
            status=MaterialVersion.Status.PENDING,
        )
        failed_mat, failed_ver = _make_material(
            title="Failed Job",
            uploaded_by=self.member,
            groups=[self.group],
            folder=self.folder,
            filename="failed.pdf",
            content=b"%PDF-1.4\nfailed",
            extension=".pdf",
            content_type="application/pdf",
            status=MaterialVersion.Status.FAILED,
            error_message="LibreOffice timeout",
        )
        batch = UploadBatch.objects.create(created_by=self.member, title="Batch R53")
        UploadBatchItem.objects.create(
            batch=batch,
            material=pending_mat,
            original_name="pending.pdf",
            status=MaterialVersion.Status.PENDING,
        )
        UploadBatchItem.objects.create(
            batch=batch,
            material=failed_mat,
            original_name="failed.pdf",
            status=MaterialVersion.Status.FAILED,
            error_message="LibreOffice timeout",
        )

        mat_status_url = reverse("material_processing_status", args=[pending_mat.pk])
        batch_status_url = reverse("upload_batch_status", args=[batch.pk])

        # Outsider gets 404 on both status endpoints
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(mat_status_url).status_code, 404)
        self.assertEqual(self.client.get(batch_status_url).status_code, 404)

        # Authorized owner gets JSON status with private, no-store
        self.client.force_login(self.member)
        r_mat = self.client.get(mat_status_url)
        self.assertEqual(r_mat.status_code, 200)
        self.assertEqual(r_mat["Cache-Control"], "private, no-store")
        mat_data = r_mat.json()
        self.assertEqual(mat_data["status"], MaterialVersion.Status.PENDING)
        self.assertFalse(mat_data["is_terminal"])

        r_batch = self.client.get(batch_status_url)
        self.assertEqual(r_batch.status_code, 200)
        self.assertEqual(r_batch["Cache-Control"], "private, no-store")
        batch_data = r_batch.json()
        self.assertEqual(batch_data["pending_count"], 1)
        self.assertEqual(batch_data["failed_count"], 1)
        self.assertFalse(batch_data["is_terminal"])

        # detail.html & upload_batch.html render polling banner + No-JS refresh + retry form
        detail_html = self.client.get(reverse("material_detail", args=[pending_mat.pk])).content.decode("utf-8")
        self.assertIn(f'data-processing-poll-url="{mat_status_url}"', detail_html)
        self.assertIn("data-processing-pill", detail_html)
        self.assertIn("刷新状态", detail_html)

        # Staff also sees 1-click retry button inside pending polling banner when can_retry=True
        self.client.force_login(self.staff)
        staff_pending_html = self.client.get(reverse("material_detail", args=[pending_mat.pk])).content.decode("utf-8")
        self.assertIn(reverse("retry_processing", args=[pending_mat.pk, pending_ver.pk]), staff_pending_html)
        self.client.force_login(self.member)

        batch_url = reverse("upload_batch_detail", args=[batch.pk])
        batch_html = self.client.get(batch_url).content.decode("utf-8")
        self.assertIn(f'data-processing-poll-url="{batch_status_url}"', batch_html)
        self.assertIn("data-batch-ready-count", batch_html)
        self.assertIn("data-batch-pending-count", batch_html)
        self.assertIn("data-batch-failed-count", batch_html)
        self.assertIn("data-batch-item-id=", batch_html)
        self.assertIn(f'name="next" value="{batch_url}"', batch_html)

        # Safe next redirect works on retry_processing; external open redirect is blocked
        retry_url = reverse("retry_processing", args=[failed_mat.pk, failed_ver.pk])
        with patch("library.views.materials._call_enqueue_processing"):
            r_safe = self.client.post(retry_url, {"next": batch_url})
        self.assertEqual(r_safe.status_code, 302)
        self.assertEqual(r_safe["Location"], batch_url)

        failed_ver.status = MaterialVersion.Status.FAILED
        failed_ver.save(update_fields=["status"])
        with patch("library.views.materials._call_enqueue_processing"):
            r_unsafe = self.client.post(retry_url, {"next": "https://evil.example/phish"})
        self.assertEqual(r_unsafe.status_code, 302)
        self.assertEqual(r_unsafe["Location"], reverse("material_detail", args=[failed_mat.pk]))

    def test_expanded_code_preview_extensions_line_numbers_and_5000_line_cap(self):
        for ext in (
            ".ts",
            ".tsx",
            ".jsx",
            ".rs",
            ".go",
            ".cpp",
            ".java",
            ".sh",
            ".sql",
            ".css",
            ".html",
            ".xml",
            ".toml",
            ".log",
        ):
            self.assertIn(ext, preview_service.CODE_TEXT_PREVIEW_EXTENSIONS)

        self.client.force_login(self.member)
        short_mat, _ = _make_material(
            title="Rust Source",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            filename="main.rs",
            content=b'fn main() {\n    println!("hello");\n}\n',
            extension=".rs",
            content_type="text/x-rust",
        )
        detail_html = self.client.get(reverse("material_detail", args=[short_mat.pk])).content.decode("utf-8")
        self.assertIn('<ol class="code-preview-lines">', detail_html)
        self.assertEqual(detail_html.count('<li class="code-preview-line">'), 4)

        frag_resp = self.client.get(reverse("preview_material", args=[short_mat.pk]), {"fragment": "1"})
        self.assertEqual(frag_resp.status_code, 200)
        self.assertIn('<ol class="code-preview-lines">', frag_resp.json()["html"])

        # Exceeding PREVIEW_CODE_MAX_LINES (5000) falls back to plain <pre><code> without <li> bloat
        self.assertEqual(preview_service.PREVIEW_CODE_MAX_LINES, 5000)
        big_lines = "\n".join(f"line {i}" for i in range(5005)).encode("utf-8")
        big_mat, _ = _make_material(
            title="Huge Log",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            filename="huge.log",
            content=big_lines,
            extension=".log",
            content_type="text/plain",
        )
        big_html = self.client.get(reverse("material_detail", args=[big_mat.pk])).content.decode("utf-8")
        self.assertIn('<pre class="code-preview" tabindex="0"><code>', big_html)
        self.assertNotIn('<ol class="code-preview-lines">', big_html)

    def test_capabilities_exposes_extra_metadata_schemas_and_author_roles(self):
        resp = self.client.get(reverse("agent_api:capabilities"), **self._auth(self.read_raw))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data["features"]["hard_purge_exposed"])
        self.assertEqual(
            data["author_roles"],
            [{"value": v, "label": label} for v, label in PublicationMetadata.AuthorRole.choices],
        )
        schemas = data["extra_metadata_schemas"]
        self.assertIn("common_fields", schemas)
        self.assertIn("by_record_type", schemas)
        for rt in ("patent", "project", "thesis", "code_data", "teaching"):
            self.assertIn(rt, schemas["by_record_type"])
            self.assertGreaterEqual(len(schemas["by_record_type"][rt]), 1)

    def test_upload_batch_pending_renders_single_unwrapped_polling_banner(self):
        pending_mat, _ = _make_material(
            title="Batch Pending Item",
            uploaded_by=self.member,
            groups=[self.group],
            folder=self.folder,
            filename="pending.pdf",
            content=b"%PDF-1.4\npending",
            extension=".pdf",
            content_type="application/pdf",
            status=MaterialVersion.Status.PENDING,
        )
        batch = UploadBatch.objects.create(created_by=self.member, title="Pending Batch")
        UploadBatchItem.objects.create(
            batch=batch,
            material=pending_mat,
            original_name="pending.pdf",
            status=MaterialVersion.Status.PENDING,
        )
        self.client.force_login(self.member)
        html = self.client.get(reverse("upload_batch_detail", args=[batch.pk])).content.decode("utf-8")
        self.assertEqual(html.count("data-processing-poll-url="), 1)
        self.assertNotRegex(html, r'<a\b[^>]*>.*?class="alert info processing-poll-banner".*?</a>')

    def test_detail_failed_status_without_error_message_renders_retry_banner(self):
        failed_mat, failed_ver = _make_material(
            title="Silent Failed Job",
            uploaded_by=self.member,
            groups=[self.group],
            folder=self.folder,
            filename="silent_fail.pdf",
            content=b"%PDF-1.4\nfail",
            extension=".pdf",
            content_type="application/pdf",
            status=MaterialVersion.Status.FAILED,
            error_message="",
        )
        self.client.force_login(self.member)
        html = self.client.get(reverse("material_detail", args=[failed_mat.pk])).content.decode("utf-8")
        self.assertIn("detail-failed-banner", html)
        self.assertIn(reverse("retry_processing", args=[failed_mat.pk, failed_ver.pk]), html)

    def test_code_preview_preserves_newlines_in_text_content_and_escapes_xss(self):
        class _CodeTextExtractor(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.depth = 0
                self.chunks = []

            def handle_starttag(self, tag, attrs):
                classes = (dict(attrs).get("class") or "").split()
                if self.depth > 0:
                    self.depth += 1
                elif "code-preview" in classes:
                    self.depth = 1

            def handle_endtag(self, tag):
                if self.depth > 0:
                    self.depth -= 1

            def handle_data(self, data):
                if self.depth > 0:
                    self.chunks.append(data)

        self.client.force_login(self.member)
        payload = "line1 <script>alert(1)</script>\nline2 <img src=x onerror=alert(1)>\nline3"
        xss_mat, _ = _make_material(
            title="XSS Code",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            filename="evil.html",
            content=payload.encode("utf-8"),
            extension=".html",
            content_type="text/html",
        )
        html = self.client.get(reverse("material_detail", args=[xss_mat.pk])).content.decode("utf-8")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("onerror=alert(1)>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn('<ol class="code-preview-lines">', html)

        extractor = _CodeTextExtractor()
        extractor.feed(html)
        extracted_lines = [line for line in "".join(extractor.chunks).splitlines() if line.strip()]
        self.assertEqual(
            extracted_lines,
            [
                "line1 <script>alert(1)</script>",
                "line2 <img src=x onerror=alert(1)>",
                "line3",
            ],
        )

    def test_adversarial_exports_acl_and_retry_redirect_boundaries(self):
        secret_group = ArchiveGroup.objects.create(name="Secret Beta Group", is_active=True)
        secret_folder = Folder.objects.create(group=secret_group, name="SecretDocs", created_by=self.staff)
        j_inj = Journal.objects.create(name="Evil Venue", abbreviation="=CMD|' /C calc'!A0")
        shared_pub = self._make_pub(
            title="=1+1 Shared Formula Pub",
            authors="+Alice; -Bob",
            year=2025,
            journal=j_inj,
            corresponding_authors='\t=HYPERLINK("http://evil","click")',
        )
        shared_pub.groups.add(secret_group)

        secret_pub = Material.objects.create(
            title="PrivateBetaOnlyTitle",
            uploaded_by=self.staff,
            folder=secret_folder,
            record_type=Material.RecordType.PUBLICATION,
        )
        secret_pub.groups.add(secret_group)
        PublicationMetadata.objects.create(
            material=secret_pub,
            authors="Secret Author",
            corresponding_authors="SecretCorrAuthor",
            publication_year=2025,
            journal_name="SecretJournal",
        )

        self.client.force_login(self.member)
        csv_resp = self.client.get(reverse("publications"), {"format": "csv"})
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.content.decode("utf-8-sig")
        self.assertNotIn("PrivateBetaOnlyTitle", csv_text)
        rows = list(csv.reader(io.StringIO(csv_text)))
        inj_row = next(r for r in rows[1:] if "Shared Formula Pub" in r[0])
        self.assertTrue(inj_row[0].startswith("'="))
        self.assertTrue(inj_row[3].startswith("'\t="))
        self.assertTrue(inj_row[8].startswith("'="))
        self.assertEqual(inj_row[-1], self.group.name)
        self.assertNotIn("Secret Beta Group", inj_row[-1])

        xlsx_resp = self.client.get(reverse("publications"), {"format": "xlsx"})
        self.assertEqual(xlsx_resp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(xlsx_resp.content)) as zf:
            sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        self.assertNotIn("PrivateBetaOnlyTitle", sheet_xml)
        self.assertNotIn("Secret Beta Group", sheet_xml)
        xml_root = ET.fromstring(sheet_xml)
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        self.assertEqual(len(xml_root.findall(".//s:f", ns)), 0)

        for secret_term in ("PrivateBetaOnlyTitle", "SecretCorrAuthor", "SecretJournal"):
            resp_q = self.client.get(reverse("publications"), {"q": secret_term, "sort": "title"})
            self.assertEqual(resp_q.status_code, 200)
            self.assertEqual(resp_q.context["page_obj"].paginator.count, 0)

        # Retry open-redirect guards for //evil.example, javascript:alert(1), https://evil.example
        failed_mat, failed_ver = _make_material(
            title="Redirect Guard Job",
            uploaded_by=self.member,
            groups=[self.group],
            folder=self.folder,
            filename="redir.pdf",
            content=b"%PDF-1.4\nredir",
            extension=".pdf",
            content_type="application/pdf",
            status=MaterialVersion.Status.FAILED,
            error_message="failed",
        )
        retry_url = reverse("retry_processing", args=[failed_mat.pk, failed_ver.pk])
        default_dest = reverse("material_detail", args=[failed_mat.pk])
        for payload in ("//evil.example", "///evil.example", "javascript:alert(1)", "https://evil.example/x"):
            failed_ver.status = MaterialVersion.Status.FAILED
            failed_ver.save(update_fields=["status"])
            with patch("library.views.materials._call_enqueue_processing"):
                resp = self.client.post(retry_url, {"next": payload})
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp["Location"], default_dest)


class Phase3HardeningRegressionTests(TestCase):
    """P3-1..P3-4 black-box + contract regression tests."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.base_dir = Path(settings.BASE_DIR)

    def _run_node_vm(self, script: str, payload: dict) -> dict:
        node = shutil.which("node")
        if not node:
            self.fail("node executable is required for Phase 3 JS VM behavioral verification")
        proc = subprocess.run(
            [node, "-e", script],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            self.fail(f"Node VM check failed (rc={proc.returncode}):\nstdout={proc.stdout}\nstderr={proc.stderr}")
        lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
        if not lines:
            self.fail(f"Node VM check produced empty output: stderr={proc.stderr}")
        return json.loads(lines[-1])

    def test_p3_1_upload_queue_hardening_contract_and_vm_behavior(self) -> None:
        js_path = self.base_dir / "library" / "static" / "library" / "js" / "upload-queue.js"
        src = js_path.read_text(encoding="utf-8")

        # Structural & Contract #21 checks
        self.assertIn("renderFieldErrors", src)
        self.assertIn("setUploadingState", src)
        self.assertIn("validateBeforeUpload", src)
        self.assertIn("CSS.escape", src)
        self.assertNotIn('[name="${fieldName}"]', src, "Raw unescaped fieldName selector must use CSS.escape")
        self.assertNotIn("document.cookie", src)
        self.assertNotIn("replaceSync(", src)

        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

class FakeClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  add(...tokens) { tokens.forEach((t) => this.set.add(t)); }
  remove(...tokens) { tokens.forEach((t) => this.set.delete(t)); }
  contains(t) { return this.set.has(t); }
  toggle(t, force) {
    if (force === undefined) {
      if (this.set.has(t)) { this.set.delete(t); return false; }
      this.set.add(t); return true;
    }
    if (force) this.set.add(t); else this.set.delete(t);
    return Boolean(force);
  }
}

class FakeElement {
  constructor(tag, { id = "", name = "", type = "", value = "" } = {}) {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.name = name;
    this.type = type;
    this.value = value;
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.className = "";
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    this.parentNode = null;
    this.listeners = {};
    this.classList = new FakeClassList(this);
    this._textContent = "";
    this.files = [];
    this.tabIndex = 0;
    this.max = 100;
  }
  get textContent() {
    if (this.children.length === 0) return this._textContent;
    return this._textContent + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    this._textContent = String(v ?? "");
    this.children = [];
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "name") this.name = String(v);
  }
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; }
  removeAttribute(k) { delete this.attributes[k]; }
  hasAttribute(k) { return k in this.attributes; }
  append(...nodes) {
    nodes.forEach((n) => {
      if (typeof n === "string") {
        this._textContent += n;
      } else if (n) {
        n.parentNode = this;
        this.children.push(n);
      }
    });
  }
  prepend(...nodes) {
    for (let i = nodes.length - 1; i >= 0; i -= 1) {
      const n = nodes[i];
      if (n && typeof n !== "string") {
        n.parentNode = this;
        this.children.unshift(n);
      }
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._textContent = "";
    this.append(...nodes);
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
    this.parentNode = null;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    ev.currentTarget = this;
    ev.preventDefault = ev.preventDefault || (() => { ev.defaultPrevented = true; });
    (this.listeners[ev.type] || []).forEach((fn) => fn(ev));
    return !ev.defaultPrevented;
  }
  click() { this.dispatchEvent({ type: "click" }); }
  focus() {}
  checkValidity() { return true; }
  reportValidity() { return true; }
  _walk() {
    const out = [];
    for (const c of this.children) {
      out.push(c, ...c._walk());
    }
    return out;
  }
  _matches(sel) {
    return sel.split(",").map((s) => s.trim()).some((part) => {
      if (part === "#public-confirm-box") return this.id === "public-confirm-box";
      if (part === "[data-server-field-error]") return "data-server-field-error" in this.attributes;
      if (part === "[data-upload-alert]") return "data-upload-alert" in this.attributes;
      if (part === ".alert.error") return this.className.includes("alert") && this.className.includes("error");
      if (part === "[data-file-field]") return "fileField" in this.dataset;
      if (part === "fieldset") return this.tagName === "FIELDSET";
      if (part === ".field") return this.className.includes("field");
      if (part === ".form-card") return this.className.includes("form-card");
      if (part === 'input[type="checkbox"]') return this.tagName === "INPUT" && this.type === "checkbox";
      if (part === 'button[type="submit"]') return this.tagName === "BUTTON" && this.type === "submit";
      if (part === "[data-file-picker]:not([hidden])") return "data-file-picker" in this.attributes && !this.hidden;
      const nameMatch = part.match(/^\[name="(.+)"\]$/);
      if (nameMatch) {
        const unescaped = nameMatch[1].replace(/\\(.)/g, "$1");
        return this.name === unescaped;
      }
      if (part.startsWith("#")) return this.id === part.slice(1);
      if (part.startsWith(".")) return this.className.split(/\s+/).includes(part.slice(1));
      return false;
    });
  }
  querySelectorAll(sel) { return this._walk().filter((el) => el._matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur._matches(sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
}

const root = new FakeElement("body");
const form = new FakeElement("form");
form.setAttribute("action", "/upload/");
root.append(form);

const idMap = {};
const mk = (tag, id, extra = {}) => {
  const el = new FakeElement(tag, { id, ...extra });
  if (id) idMap[id] = el;
  return el;
};

const fileInput = mk("input", "id_files", { name: "files", type: "file" });
const fileSummary = mk("p", "selected-files");
const fileMetadata = mk("div", "per-file-metadata");
const dropZone = mk("div", "upload-drop-zone");
dropZone.dataset = {
  maxFileSize: "100",
  maxBatchSizeMb: "1024",
  maxFiles: "500",
  chunkMaxFiles: "1",
  chunkMaxSizeMb: "200",
  chunkConcurrency: "1",
};
const catScript = mk("script", "category-options");
catScript.textContent = "[]";
const selectionError = mk("p", "file-selection-error");
selectionError.hidden = true;
const queueWarnings = mk("p", "queue-warnings");
queueWarnings.hidden = true;
const clearFiles = mk("button", "clear-files", { type: "button" });
clearFiles.hidden = true;
const progressWrap = mk("div", "upload-progress-wrap");
progressWrap.hidden = true;
const progressEl = mk("progress", "upload-progress");
const progressLabel = mk("label", "upload-progress-label");
const progressMeta = mk("div", "upload-progress-meta");
const chunkStatusEl = mk("span", "upload-chunk-status");
const transferredEl = mk("span", "upload-transferred");
const speedEl = mk("span", "upload-speed");
const etaEl = mk("span", "upload-eta");
const cancelBtn = mk("button", "cancel-upload", { type: "button" });
cancelBtn.hidden = true;
const retryBtn = mk("button", "retry-failed-uploads", { type: "button" });
retryBtn.hidden = true;
const submitBtn = mk("button", "upload-submit-btn", { type: "submit" });

const groupSet = mk("fieldset", "upload-groups");
groupSet.dataset = { publicGroupIds: "10", hasPrivateGroups: "1" };
const grpPriv = mk("input", "grp_priv", { name: "groups", type: "checkbox", value: "20" });
grpPriv.checked = true;
const grpPub = mk("input", "grp_pub", { name: "groups", type: "checkbox", value: "10" });
const groupError = mk("p", "group-error");
groupError.hidden = true;
groupSet.append(grpPriv, grpPub, groupError);

const publicConfirmBox = mk("div", "public-confirm-box");
publicConfirmBox.hidden = true;
const publicConfirmInput = mk("input", "id_confirm_public", { name: "confirm_public", type: "checkbox", value: "yes" });
publicConfirmBox.append(publicConfirmInput);

form.append(
  fileInput, fileSummary, fileMetadata, dropZone, selectionError, queueWarnings, clearFiles,
  progressWrap, progressEl, progressLabel, progressMeta, chunkStatusEl, transferredEl, speedEl, etaEl,
  cancelBtn, retryBtn, submitBtn, groupSet, publicConfirmBox
);
root.append(catScript);

class FakeFormData {
  constructor() { this.entries = []; }
  append(k, v) { this.entries.push([k, v]); }
  set(k, v) {
    this.entries = this.entries.filter(([ek]) => ek !== k);
    this.append(k, v);
  }
  delete(k) { this.entries = this.entries.filter(([ek]) => ek !== k); }
  keys() { return Array.from(new Set(this.entries.map(([k]) => k))); }
  getAll(k) { return this.entries.filter(([ek]) => ek === k).map(([, v]) => v); }
}

const xhrLog = [];
let xhrStep = 0;
class FakeXHR {
  constructor() {
    this.listeners = {};
    this.upload = { listeners: {}, addEventListener: (t, f) => (this.upload.listeners[t] ||= []).push(f) };
    this.status = 0;
    this.responseText = "";
  }
  open(method, url) { this.method = method; this.url = url; }
  setRequestHeader() {}
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  abort() {}
  send(fd) {
    xhrStep += 1;
    const files = fd.getAll("files").map((f) => f.name);
    xhrLog.push({ step: xhrStep, files, batchId: fd.getAll("batch_id")[0] || null });
    const step = xhrStep;
    setTimeout(() => {
      if (step === 1) {
        (this.upload.listeners.progress || []).forEach((fn) => fn({ lengthComputable: true, loaded: 10, total: 10 }));
        this.status = 500;
        this.responseText = JSON.stringify({
          ok: false,
          errors: ["temporary server error"],
        });
      } else if (step === 2) {
        (this.upload.listeners.progress || []).forEach((fn) => fn({ lengthComputable: true, loaded: 2, total: 10 }));
        windowObj._transferredDuringChunk2 = transferredEl.textContent;
        this.status = 400;
        this.responseText = JSON.stringify({
          ok: false,
          batch_id: 501,
          batch_url: "/batches/501/",
          field_errors: { confirm_public: ["请确认公开可见性"] },
          errors: ["请确认公开可见性"],
        });
      } else {
        this.status = 200;
        this.responseText = JSON.stringify({
          ok: true,
          batch_id: 501,
          batch_url: "/batches/501/",
          items: files.map((_, idx) => ({ index: idx, ok: true })),
        });
      }
      (this.listeners.load || []).forEach((fn) => fn());
    }, 0);
  }
}

const document = {
  createElement: (tag) => new FakeElement(tag),
  querySelector: (sel) => idMap[sel.slice(1)] || root.querySelector(sel),
  querySelectorAll: (sel) => root.querySelectorAll(sel),
  getElementById: (id) => idMap[id] || null,
};
const windowListeners = {};
const windowObj = {
  location: { href: "http://127.0.0.1/upload/", assign: (u) => { windowObj._assigned = u; } },
  XMLHttpRequest: FakeXHR,
  FormData: FakeFormData,
  addEventListener: (t, f) => (windowListeners[t] ||= []).push(f),
};
const sandbox = {
  window: windowObj,
  document,
  navigator: { onLine: true },
  performance: { now: () => 1000 },
  CSS: { escape: (s) => String(s).replace(/([^a-zA-Z0-9_-])/g, "\\$1") },
  Event: class Event { constructor(t) { this.type = t; } },
  FormData: FakeFormData,
  XMLHttpRequest: FakeXHR,
  setTimeout,
  clearTimeout,
  console,
};
vm.runInNewContext(source, sandbox);

const api = windowObj.TeamInfoUploadQueue.init(form);
if (!api) throw new Error("TeamInfoUploadQueue.init returned null");

// Attach 3 files of 10 bytes each -> 3 chunks because chunkMaxFiles = 1
fileInput.files = [
  { name: "a.txt", size: 10, lastModified: 1 },
  { name: "b.txt", size: 10, lastModified: 2 },
  { name: "c.txt", size: 10, lastModified: 3 },
];
fileInput.dispatchEvent({ type: "change" });

(async () => {
  await new Promise((r) => setTimeout(r, 20));
  form.dispatchEvent({ type: "submit" });
  await new Promise((r) => setTimeout(r, 80));

  const rows = fileMetadata.children;
  const statusesAfterHalt = rows.map((row) => ({
    isDone: row.classList.contains("is-done"),
    isFailed: row.classList.contains("is-failed"),
    isPaused: row.classList.contains("is-paused"),
    text: row.children[row.children.length - 1]?.textContent || "",
  }));
  const transferredDuringChunk2 = windowObj._transferredDuringChunk2 || "";
  const confirmBoxVisibleAfterHalt = !publicConfirmBox.hidden;
  const confirmErrorsCount = publicConfirmBox.querySelectorAll("[data-server-field-error]").length;

  // Now check retry validation guard: check public group without checking confirm_public, click retry
  grpPub.checked = true;
  publicConfirmInput.checked = false;
  const beforeRetryCount = xhrLog.length;
  retryBtn.click();
  await new Promise((r) => setTimeout(r, 20));
  const afterBlockedRetryCount = xhrLog.length;

  // Now check confirm_public and click retry -> all 3 failed/paused files should upload
  publicConfirmInput.checked = true;
  retryBtn.click();
  await new Promise((r) => setTimeout(r, 80));

  console.log(JSON.stringify({
    xhrLog,
    statusesAfterHalt,
    transferredDuringChunk2,
    confirmBoxVisibleAfterHalt,
    confirmErrorsCount,
    beforeRetryCount,
    afterBlockedRetryCount,
    assignedUrl: windowObj._assigned || null,
  }));
})();
"""
        res = self._run_node_vm(node_script, {"jsPath": str(js_path)})
        self.assertTrue(res["confirmBoxVisibleAfterHalt"], "publicConfirmBox must unhide on confirm_public field_error")
        self.assertGreaterEqual(res["confirmErrorsCount"], 1)
        # Chunk 0 failed (HTTP 500), chunk 1 failed (HTTP 400), chunk 2 (unsent) must be paused (not queued/已取消)
        self.assertTrue(res["statusesAfterHalt"][0]["isFailed"])
        self.assertTrue(res["statusesAfterHalt"][1]["isFailed"])
        self.assertTrue(res["statusesAfterHalt"][2]["isPaused"])
        self.assertNotIn("已取消", res["statusesAfterHalt"][2]["text"])
        # completedBytes must NOT include failed chunk 0 (10 B) during chunk 1 progress (2 B)
        self.assertEqual(res["transferredDuringChunk2"], "2 B / 30 B")
        # Retry must run validateBeforeUpload before dispatching XHR
        self.assertEqual(res["beforeRetryCount"], 2)
        self.assertEqual(res["afterBlockedRetryCount"], 2)
        retried_files = [f for entry in res["xhrLog"][2:] for f in entry["files"]]
        self.assertEqual(retried_files, ["a.txt", "b.txt", "c.txt"])
        self.assertEqual(res["assignedUrl"], "/batches/501/")

    def test_p3_2_ui_controls_abort_controller_and_raf_guard(self) -> None:
        js_path = self.base_dir / "library" / "static" / "library" / "js" / "ui-controls.js"
        src = js_path.read_text(encoding="utf-8")

        # Preserve Contract #21 + verify P3-2 AbortController & rAF guard
        for preserved in (
            "selectDestroyMap",
            "deleteDynamicCssRule",
            "data-active",
            "uiDatePresetGroupReady",
            "removedNodes",
        ):
            self.assertIn(preserved, src)
        self.assertIn("AbortController", src)
        self.assertIn(".abort()", src)
        self.assertIn("signal:", src)
        self.assertIn("isConnected", src)
        self.assertNotIn("document.cookie", src)
        self.assertNotIn("replaceSync(", src)

        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

const rafQueue = [];
const signalRecords = [];
let focusCalls = 0;

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...t) { t.forEach((x) => this.set.add(x)); }
  remove(...t) { t.forEach((x) => this.set.delete(x)); }
  contains(t) { return this.set.has(t); }
  toggle(t, force) {
    if (force === undefined) {
      if (this.set.has(t)) { this.set.delete(t); return false; }
      this.set.add(t); return true;
    }
    if (force) this.set.add(t); else this.set.delete(t);
    return Boolean(force);
  }
}

class FakeNode {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.id = "";
    this.className = "";
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    this.parentNode = null;
    this.listeners = [];
    this.classList = new FakeClassList();
    this.hidden = false;
    this.disabled = false;
    this.required = false;
    this.tabIndex = 0;
    this.value = "";
    this.textContent = "";
    this.isConnected = true;
  }
  get options() { return this.children.filter((c) => c.tagName === "OPTION"); }
  get selectedIndex() {
    const idx = this.options.findIndex((o) => o.selected);
    return idx >= 0 ? idx : 0;
  }
  set selectedIndex(i) {
    this.options.forEach((o, idx) => { o.selected = idx === i; });
    this.value = this.options[i]?.value || "";
  }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === "id") this.id = String(v); }
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; }
  removeAttribute(k) { delete this.attributes[k]; }
  hasAttribute(k) { return k in this.attributes; }
  append(...nodes) {
    nodes.forEach((n) => {
      if (n && typeof n !== "string") { n.parentNode = this; n.isConnected = this.isConnected; this.children.push(n); }
    });
  }
  insertBefore(n, ref) {
    n.parentNode = this;
    n.isConnected = this.isConnected;
    const idx = this.children.indexOf(ref);
    if (idx >= 0) this.children.splice(idx, 0, n); else this.children.push(n);
  }
  remove() {
    this.isConnected = false;
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
      this.parentNode = null;
    }
  }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  addEventListener(type, fn, opts) {
    const sig = opts && opts.signal;
    if (sig) {
      signalRecords.push({ tag: this.tagName, type, signal: sig });
      if (sig.aborted) return;
      sig.addEventListener("abort", () => {
        this.listeners = this.listeners.filter((x) => x.fn !== fn || x.type !== type);
      });
    }
    this.listeners.push({ type, fn });
  }
  dispatchEvent(ev) {
    this.listeners.filter((x) => x.type === ev.type).forEach((x) => x.fn(ev));
  }
  focus() {
    if (this.className.includes("ui-select-search")) focusCalls += 1;
  }
  getBoundingClientRect() { return { left: 10, top: 20, bottom: 50, width: 180, height: 30 }; }
  _walk() {
    const out = [];
    for (const c of this.children) out.push(c, ...c._walk());
    return out;
  }
  _matches(sel) {
    if (sel === ":disabled") return this.disabled;
    if (sel.startsWith(".")) return this.className.split(/\s+/).includes(sel.slice(1));
    return false;
  }
  matches(sel) { return this._matches(sel); }
  querySelectorAll(sel) { return this._walk().filter((el) => el._matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  closest() { return null; }
  contains(n) { return n === this || this._walk().includes(n); }
}

class FakeHTMLSelectElement extends FakeNode { constructor() { super("SELECT"); } }
class FakeHTMLInputElement extends FakeNode { constructor() { super("INPUT"); } }
class FakeHTMLElement extends FakeNode {}

const body = new FakeNode("BODY");
const select = new FakeHTMLSelectElement();
select.id = "test-sel";
select.dataset.searchable = "true";
for (let i = 0; i < 10; i += 1) {
  const opt = new FakeNode("OPTION");
  opt.value = String(i);
  opt.textContent = `Option ${i}`;
  if (i === 0) opt.selected = true;
  select.append(opt);
}
body.append(select);

const document = {
  body,
  documentElement: { clientWidth: 1280, clientHeight: 800, style: {} },
  createElement: (t) => (t.toLowerCase() === "input" ? new FakeHTMLInputElement("input") : new FakeNode(t)),
  createElementNS: (_ns, t) => new FakeNode(t),
  querySelector: (s) => body.querySelector(s),
  querySelectorAll: (s) => body.querySelectorAll(s),
  addEventListener: () => {},
  removeEventListener: () => {},
};

const windowObj = {
  innerWidth: 1280,
  innerHeight: 800,
  addEventListener: () => {},
  removeEventListener: () => {},
  CSS: { supports: () => false, escape: (s) => s },
};

const sandbox = {
  window: windowObj,
  document,
  Element: FakeNode,
  HTMLElement: FakeHTMLElement,
  HTMLSelectElement: FakeHTMLSelectElement,
  HTMLInputElement: FakeHTMLInputElement,
  AbortController,
  MutationObserver: class { observe() {} disconnect() {} },
  Event: class Event { constructor(t) { this.type = t; } },
  CSS: windowObj.CSS,
  requestAnimationFrame: (cb) => { rafQueue.push(cb); return rafQueue.length; },
  setTimeout,
  clearTimeout,
  console,
};
vm.runInNewContext(source, sandbox);

const inst = windowObj.TeamInfoUIControls.enhanceSelect(select);
if (!inst) throw new Error("enhanceSelect returned null");

// Open then immediately close before rAF runs -> searchInput.focus must NOT be invoked!
inst.trigger.dispatchEvent({ type: "click" });
inst.close();
while (rafQueue.length) { rafQueue.shift()(); }

const focusCallsAfterClosedRaf = focusCalls;
const signalsAttached = signalRecords.length;

inst.destroy();
const abortedAfterDestroy = signalRecords.every((r) => r.signal.aborted);

// Clicking destroyed trigger must NOT open a popover or throw
inst.trigger.dispatchEvent({ type: "click" });
const expandedAfterDestroyClick = inst.trigger.getAttribute("aria-expanded");

console.log(JSON.stringify({
  focusCallsAfterClosedRaf,
  signalsAttached,
  abortedAfterDestroy,
  expandedAfterDestroyClick,
}));
"""
        res = self._run_node_vm(node_script, {"jsPath": str(js_path)})
        self.assertEqual(res["focusCallsAfterClosedRaf"], 0, "Closed popover rAF must not steal focus")
        self.assertGreaterEqual(res["signalsAttached"], 4)
        self.assertTrue(res["abortedAfterDestroy"], "destroy() must abort AbortController signals")
        self.assertEqual(res["expandedAfterDestroyClick"], "false")

    def test_p3_3_saved_filters_user_scoped_storage_and_home_attr(self) -> None:
        user_a = _create_user("p3_filter_user_a")
        user_b = _create_user("p3_filter_user_b")
        group = ArchiveGroup.objects.create(name="P3 Filter Group")
        group.members.add(user_a, user_b)

        self.client.force_login(user_a)
        resp_a = self.client.get(reverse("home"))
        self.assertEqual(resp_a.status_code, 200)
        self.assertIn("Content-Security-Policy", resp_a.headers)
        html_a = resp_a.content.decode("utf-8")
        self.assertIn('data-saved-presets data-server-synced="1"', html_a)
        self.assertIn(f'data-user-id="{user_a.pk}"', html_a)

        self.client.force_login(user_b)
        resp_b = self.client.get(reverse("home"))
        self.assertEqual(resp_b.status_code, 200)
        html_b = resp_b.content.decode("utf-8")
        self.assertIn(f'data-user-id="{user_b.pk}"', html_b)

        js_path = self.base_dir / "library" / "static" / "library" / "js" / "search-filters.js"
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

class FakeEl {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    this.textContent = "";
    this.hidden = false;
  }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  append(...nodes) { nodes.forEach((n) => { if (n && typeof n !== "string") this.children.push(n); }); }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  addEventListener() {}
  querySelectorAll() { return []; }
  querySelector() { return null; }
}

const presetBar = new FakeEl("div");
presetBar.dataset = {
  savedPresets: "",
  serverSynced: "1",
  userId: "42",
  saveUrl: "/filters/saved/",
};
const presetList = new FakeEl("div");

const store = {
  "teaminfo:saved-filters": JSON.stringify([{ label: "Legacy Leak", query: "q=legacy" }]),
  "teaminfo:saved-filters:u99": JSON.stringify([{ label: "Other User", query: "q=other99" }]),
};
const localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
const fetchCalls = [];
const sandbox = {
  window: { TeamInfoCore: { getCsrfToken: () => "tok" } },
  document: {
    createElement: (t) => new FakeEl(t),
    querySelector: (sel) => {
      if (sel === "[data-saved-presets]") return presetBar;
      if (sel === "[data-preset-list]") return presetList;
      return null;
    },
    querySelectorAll: () => [],
  },
  localStorage,
  fetch: (url, opts) => {
    fetchCalls.push({ url, opts });
    return Promise.resolve({ ok: true, json: async () => ({ items: [] }) });
  },
  URLSearchParams,
  HTMLInputElement: class {},
  console,
};
vm.runInNewContext(source, sandbox);

console.log(JSON.stringify({
  fetchCallsCount: fetchCalls.length,
  storeKeys: Object.keys(store),
  user42Store: store["teaminfo:saved-filters:u42"] || null,
  renderedCount: presetList.children.length,
  renderedText: JSON.stringify(presetList.children),
}));
"""
        res = self._run_node_vm(node_script, {"jsPath": str(js_path)})
        self.assertEqual(res["fetchCallsCount"], 0, "Legacy unscoped storage must NOT be uploaded when server-synced")
        self.assertNotIn("Legacy Leak", res["renderedText"])
        self.assertNotIn("Other User", res["renderedText"])
        self.assertIsNotNone(res["user42Store"], "User-scoped storage key teaminfo:saved-filters:u42 must be used")
        self.assertNotIn("Legacy Leak", res["user42Store"])

    def test_p3_4_directory_drop_chunking_public_confirm_and_safe_dom(self) -> None:
        private_group = ArchiveGroup.objects.create(name="P3 Private Group", is_public=False)
        public_group = ArchiveGroup.objects.create(name="P3 Public Group", is_public=True)
        member = _create_user("p3_dir_member")
        private_group.members.add(member)
        public_group.members.add(member)
        public_folder = Folder.objects.create(group=public_group, name="Public Drop Dir", created_by=member)

        self.client.force_login(member)
        resp = self.client.get(reverse("folder_browse", args=[public_group.pk, public_folder.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Content-Security-Policy", resp.headers)
        html = resp.content.decode("utf-8")

        # Strict CSP hygiene checks on directory page
        self.assertNotIn("style=", html)
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE))

        # P3-4 template/context attributes & <dialog>
        self.assertIn('data-group-is-public="1"', html)
        self.assertIn('data-has-private-groups="1"', html)
        self.assertIn('data-chunk-max-files="50"', html)
        self.assertIn('data-chunk-max-size-mb="200"', html)
        self.assertIn('<dialog id="drop-public-confirm-dialog"', html)

        js_path = self.base_dir / "library" / "static" / "library" / "js" / "directory.js"
        src = js_path.read_text(encoding="utf-8")
        self.assertIn("TeamInfoCore?.getCsrfToken?.()", src)
        self.assertIn("drop-public-confirm-dialog", src)
        self.assertIn("confirm_public", src)
        self.assertIn("chunkMaxFiles", src)
        self.assertIn("batch_id", src)
        self.assertIn('createElement("a")', src.replace("'", '"'))
        self.assertNotIn("innerHTML", src)
        self.assertNotIn("document.cookie", src)

        # Verify non-public group skips dialog and still chunks sequentially + uses TeamInfoCore CSRF fallback
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(payload.jsPath, "utf8");

class FakeEl {
  constructor(tag = "div", id = "") {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    this.listeners = {};
    this.hidden = false;
    this.open = false;
    this._text = "";
    this.href = "";
    this.className = "";
    this.value = 0;
  }
  get textContent() {
    if (!this.children.length) return this._text;
    return this._text + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  toggleAttribute() {}
  append(...nodes) { nodes.forEach((n) => { if (n && typeof n !== "string") this.children.push(n); }); }
  replaceChildren(...nodes) { this.children = []; this._text = ""; this.append(...nodes); }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  dispatchEvent(ev) {
    ev.preventDefault = ev.preventDefault || (() => {});
    (this.listeners[ev.type] || []).forEach((f) => f(ev));
  }
  querySelector(sel) {
    if (sel === "[data-drop-overlay]") return dropOverlay;
    if (sel === "[data-drop-progress]") return dropProgress;
    if (sel === "[data-drop-progress-label]") return dropLabel;
    if (sel === "[data-drop-progress-bar]") return dropBar;
    if (sel === "[data-drop-cancel]") return dropCancel;
    if (sel === "[data-drop-retry]") return dropRetry;
    return null;
  }
  querySelectorAll() { return []; }
}

const dropContainer = new FakeEl("section");
dropContainer.dataset = {
  dropUploadUrl: "/upload/",
  dropFolderId: "9",
  dropGroupId: "5",
  groupIsPublic: "0",
  hasPrivateGroups: "1",
  chunkMaxFiles: "2",
  chunkMaxSizeMb: "200",
};
const dropOverlay = new FakeEl("div");
const dropProgress = new FakeEl("div");
const dropLabel = new FakeEl("span");
const dropBar = new FakeEl("progress");
const dropCancel = new FakeEl("button");
const dropRetry = new FakeEl("button");

class FakeFormData {
  constructor() { this.entries = []; }
  append(k, v) { this.entries.push([k, v]); }
  getAll(k) { return this.entries.filter(([ek]) => ek === k).map(([, v]) => v); }
}

const xhrRequests = [];
class FakeXHR {
  constructor() {
    this.listeners = {};
    this.upload = { addEventListener: () => {} };
  }
  open(m, u) { this.method = m; this.url = u; }
  setRequestHeader() {}
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  send(fd) {
    const idx = xhrRequests.length + 1;
    xhrRequests.push({
      csrf: fd.getAll("csrfmiddlewaretoken")[0] || "",
      batchId: fd.getAll("batch_id")[0] || null,
      files: fd.getAll("files").map((f) => f.name),
    });
    setTimeout(() => {
      this.status = 200;
      if (idx === 1) {
        this.responseText = JSON.stringify({
          ok: true, batch_id: 88, batch_url: "/batches/88/", success_count: 2, failed_count: 0,
        });
      } else {
        this.responseText = JSON.stringify({
          ok: true, batch_id: 88, batch_url: "/batches/88/", success_count: 0, failed_count: 1,
        });
      }
      (this.listeners.load || []).forEach((f) => f());
    }, 0);
  }
}

const windowObj = {
  TeamInfoCore: { getCsrfToken: () => "core-csrf-tok" },
  TeamInfoUI: { showToast: () => {} },
  XMLHttpRequest: FakeXHR,
  location: { reload: () => { windowObj.reloaded = true; } },
};
const sandbox = {
  window: windowObj,
  document: {
    createElement: (t) => new FakeEl(t),
    getElementById: () => null,
    querySelector: (sel) => (sel === "[data-drop-upload-url]" ? dropContainer : null),
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  FormData: FakeFormData,
  XMLHttpRequest: FakeXHR,
  setTimeout,
  clearTimeout,
  console,
};
vm.runInNewContext(source, sandbox);

(async () => {
  await dropContainer.dispatchEvent({
    type: "drop",
    dataTransfer: {
      types: ["Files"],
      items: [],
      files: [
        { name: "f1.txt", size: 5 },
        { name: "f2.txt", size: 5 },
        { name: "f3.txt", size: 5 },
      ],
    },
  });
  await new Promise((r) => setTimeout(r, 60));

  const links = dropLabel.children.concat(dropProgress.children).filter((c) => c.tagName === "A");
  console.log(JSON.stringify({
    xhrRequests,
    linkCount: links.length,
    linkHref: links[0]?.href || null,
  }));
})();
"""
        res = self._run_node_vm(node_script, {"jsPath": str(js_path)})
        self.assertEqual(len(res["xhrRequests"]), 2, "3 files with chunkMaxFiles=2 must send 2 sequential chunks")
        self.assertEqual(res["xhrRequests"][0]["csrf"], "core-csrf-tok")
        self.assertIsNone(res["xhrRequests"][0]["batchId"])
        self.assertEqual(res["xhrRequests"][0]["files"], ["f1.txt", "f2.txt"])
        self.assertEqual(res["xhrRequests"][1]["batchId"], "88")
        self.assertEqual(res["xhrRequests"][1]["files"], ["f3.txt"])
        self.assertGreaterEqual(res["linkCount"], 1, "batch_url must be rendered as an <a> element")
        self.assertEqual(res["linkHref"], "/batches/88/")
