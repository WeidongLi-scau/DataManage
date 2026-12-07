import csv
from datetime import date
from html.parser import HTMLParser
import importlib
import io
from pathlib import Path
import re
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
