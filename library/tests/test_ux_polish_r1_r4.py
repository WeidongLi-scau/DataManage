from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from library.models import (
    ArchiveGroup,
    AuditLog,
    CollectionItem,
    ExternalShareLink,
    Folder,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    Notification,
    PublicationMetadata,
    RecentMaterialAccess,
    SavedFilter,
    StoredFile,
    UserAccountState,
)
from library.services import exports as exports_service
from library.services.search import sync_version_text_chunks
from library.templatetags import library_extras

User = get_user_model()
BASE_DIR = Path(__file__).resolve().parent.parent.parent


def _make_text_pdf_bytes(page_texts: list[str]) -> bytes:
    writer = PdfWriter()
    for text in page_texts:
        page = writer.add_blank_page(width=595, height=842)
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font_dict)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 14 Tf 72 720 Td ({safe}) Tj ET".encode("latin1", errors="replace"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


_HTML_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)


class _DomContractParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tag_stack: list[tuple[str, set[str]]] = []
        self.dialog_depth = 0
        self.nav_stack: list[set[str]] = []
        self.main_depth = 0
        self.nested_detail_cards: list[str] = []
        self.visible_h1_count = 0
        self.aria_current_page_locations: list[str] = []
        self.main_aria_current_page: list[str] = []
        self.nav_aria_current_page: list[tuple[str, str]] = []

    def _record_start(self, t: str, attrs: list[tuple[str, str | None]], *, self_closing: bool) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        is_void = self_closing or (t in _HTML_VOID_TAGS)

        if "detail-card" in classes:
            if any("detail-card" in parent_cls for _, parent_cls in self.tag_stack):
                self.nested_detail_cards.append(attr_map.get("data-material-shares-card") or attr_map.get("id") or t)

        aria_cur = attr_map.get("aria-current", "")
        if aria_cur == "page":
            href = attr_map.get("href", "")
            self.aria_current_page_locations.append(f"{t}:{href}")
            if self.main_depth > 0:
                self.main_aria_current_page.append(f"{t}:{href}")
            if self.nav_stack:
                self.nav_aria_current_page.append((" ".join(sorted(self.nav_stack[-1])), href))

        if t == "h1" and self.dialog_depth == 0:
            self.visible_h1_count += 1

        if not is_void:
            if t == "dialog":
                self.dialog_depth += 1
            elif t == "main":
                self.main_depth += 1
            elif t == "nav":
                self.nav_stack.append(classes)
            self.tag_stack.append((t, classes))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._record_start(tag.lower(), attrs, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._record_start(tag.lower(), attrs, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _HTML_VOID_TAGS:
            return
        while self.tag_stack:
            popped_tag, _ = self.tag_stack.pop()
            if popped_tag == "dialog" and self.dialog_depth > 0:
                self.dialog_depth -= 1
            elif popped_tag == "main" and self.main_depth > 0:
                self.main_depth -= 1
            elif popped_tag == "nav" and self.nav_stack:
                self.nav_stack.pop()
            if popped_tag == t:
                break


class _UxPolishBaseMixin:
    def _setup_ux_workspace(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=Path(self._tmp_dir.name))
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.staff = User.objects.create_user(
            username="ux_staff",
            password="UxPassword!2026",
            is_staff=True,
            is_superuser=True,
            first_name="管",
            last_name="理",
        )
        self.manager = User.objects.create_user(
            username="ux_manager",
            password="UxPassword!2026",
            first_name="负",
            last_name="责",
        )
        self.member = User.objects.create_user(
            username="ux_member",
            password="UxPassword!2026",
            first_name="成",
            last_name="员",
        )
        self.viewer = User.objects.create_user(
            username="ux_viewer",
            password="UxPassword!2026",
            first_name="只",
            last_name="读",
        )
        self.outsider = User.objects.create_user(
            username="ux_outsider",
            password="UxPassword!2026",
            first_name="外",
            last_name="部",
        )
        for usr in (self.staff, self.manager, self.member, self.viewer, self.outsider):
            UserAccountState.objects.create(user=usr, must_change_password=False, onboarding_dismissed=True)

        self.group_a = ArchiveGroup.objects.create(name="OpticsLab", is_public=False, is_active=True)
        GroupMembership.objects.create(group=self.group_a, user=self.manager, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.group_a, user=self.member, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(group=self.group_a, user=self.viewer, role=GroupMembership.Role.VIEWER)
        self.group_a.managers.add(self.manager)
        self.group_a.members.add(self.member, self.viewer)

        self.group_b = ArchiveGroup.objects.create(name="SecretLabB", is_public=False, is_active=True)
        GroupMembership.objects.create(group=self.group_b, user=self.outsider, role=GroupMembership.Role.MANAGER)
        self.group_b.managers.add(self.outsider)

        self.folder_a = Folder.objects.create(group=self.group_a, name="光子实验", created_by=self.manager)
        self.folder_b = Folder.objects.create(group=self.group_b, name="隔离目录", created_by=self.outsider)
        self.cat_paper = MaterialCategory.objects.create(name="期刊论文")

    def _create_pdf_material(
        self,
        *,
        title: str,
        page_texts: list[str],
        group: ArchiveGroup | None = None,
        folder: Folder | None = None,
        uploader=None,
        record_type: str = Material.RecordType.MATERIAL,
        tags: str = "optics, benchmark",
        category: MaterialCategory | None = None,
        filename: str = "sample.pdf",
    ) -> tuple[Material, MaterialVersion]:
        grp = group or self.group_a
        fld = folder or self.folder_a
        usr = uploader or self.manager
        raw_bytes = _make_text_pdf_bytes(page_texts)
        digest = hashlib.sha256(raw_bytes).hexdigest()
        blob, _ = StoredFile.objects.get_or_create(
            sha256=digest,
            defaults={
                "file": SimpleUploadedFile(filename, raw_bytes, content_type="application/pdf"),
                "file_size": len(raw_bytes),
                "content_type": "application/pdf",
            },
        )
        mat = Material.objects.create(
            title=title,
            description=f"{title} abstract",
            tags=tags,
            category=category or self.cat_paper,
            folder=fld,
            uploaded_by=usr,
            record_type=record_type,
        )
        mat.groups.add(grp)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=blob.file,
            stored_file=blob,
            original_name=filename,
            extension=".pdf",
            file_size=len(raw_bytes),
            sha256=digest,
            content_type="application/pdf",
            extracted_text="\n\f\n".join(page_texts),
            extraction_meta={"page_count": len(page_texts), "ocr_applied": False},
            status=MaterialVersion.Status.READY,
            created_by=usr,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        sync_version_text_chunks(ver)
        return mat, ver


class TestR1DetailTaxonomySharesAndNav(_UxPolishBaseMixin, TestCase):
    def setUp(self) -> None:
        self._setup_ux_workspace()
        self.pdf_mat, self.pdf_ver = self._create_pdf_material(
            title="R1 Detail Contract PDF",
            page_texts=["Page 1 intro", "Page 2 waveguide benchmark"],
            tags="waveguide, photonics",
        )
        self.collection = MaterialCollection.objects.create(
            name="R1 精读专题",
            description="R1 collection",
            created_by=self.manager,
            is_active=True,
        )
        self.collection.groups.add(self.group_a)
        CollectionItem.objects.create(
            collection=self.collection,
            material=self.pdf_mat,
            position=0,
            added_by=self.manager,
        )
        self.pdf_mat.collections.add(self.collection)
        self.share_link = ExternalShareLink.objects.create(
            token_hash=hashlib.sha256(b"r1-share-token").hexdigest(),
            token_prefix="r1tok001",
            material=self.pdf_mat,
            created_by=self.manager,
            label="合作方审阅",
            expires_at=self.pdf_mat.created_at + (self.pdf_mat.created_at - self.pdf_mat.created_at),
        )
        from datetime import timedelta

        self.share_link.expires_at = self.pdf_mat.created_at + timedelta(days=7)
        self.share_link.save(update_fields=["expires_at"])

    def test_r1_1_detail_taxonomy_group_hooks_rendered_for_admin_and_member(self) -> None:
        detail_url = reverse("material_detail", args=[self.pdf_mat.pk])
        home_url = reverse("home")
        for user in (self.staff, self.member):
            self.client.force_login(user)
            resp = self.client.get(detail_url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode("utf-8")
            self.assertIn(f'data-home-url="{home_url}"', html)
            self.assertIn('data-taxonomy-group="classification"', html)
            self.assertIn('data-taxonomy-row="classification"', html)
            self.assertIn('data-taxonomy-group="collections"', html)
            self.assertIn('data-taxonomy-group="tags"', html)
            self.assertIn('data-taxonomy-row="tags"', html)
            self.assertIn("OpticsLab", html)
            self.assertIn("R1 精读专题", html)

        # Quick-edit JSON contract matches detail-workspace.js expectations
        self.client.force_login(self.manager)
        qe_resp = self.client.post(
            detail_url,
            {
                "action": "quick_edit",
                "title": "R1 Detail Updated",
                "category": str(self.cat_paper.pk),
                "tags": "waveguide, silicon",
                "expected_updated_at": str(int(self.pdf_mat.updated_at.timestamp() * 1_000_000)),
            },
            HTTP_ACCEPT="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(qe_resp.status_code, 200)
        payload = qe_resp.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["category_name"], "期刊论文")
        self.assertEqual(payload["tag_list"], ["waveguide", "silicon"])

    def test_r1_2_no_nested_detail_cards_shares_details_hero_cta_and_pdf_fallback(self) -> None:
        self.client.force_login(self.manager)
        detail_url = reverse("material_detail", args=[self.pdf_mat.pk])
        resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        parser = _DomContractParser()
        parser.feed(html)
        parser.close()
        self.assertEqual(
            parser.nested_detail_cards,
            [],
            f"Found nested .detail-card inside .detail-card: {parser.nested_detail_cards}",
        )

        # Shares collapsed into <details> inside flat .detail-section with active count badge
        self.assertIn('class="detail-section detail-shares-section"', html)
        self.assertIn("data-shares-details", html)
        self.assertIn("data-shares-count", html)
        self.assertIn("1 个有效", html)
        self.assertNotRegex(html, r"<details[^>]*data-shares-details[^>]*\bopen\b")

        # ?shares_open=1 auto-opens <details data-shares-details>
        open_resp = self.client.get(detail_url, {"shares_open": "1"})
        self.assertEqual(open_resp.status_code, 200)
        self.assertRegex(open_resp.content.decode("utf-8"), r"<details[^>]*data-shares-details[^>]*\bopen\b")

        # Hero .detail-actions does not duplicate preview_material link when inline preview is active
        hero_match = re.search(r'<div class="detail-actions">(.*?)</div>', html, flags=re.S)
        self.assertIsNotNone(hero_match)
        preview_url = reverse("preview_material", args=[self.pdf_mat.pk])
        self.assertNotIn(f'href="{preview_url}"', hero_match.group(1))
        self.assertIn(f'href="{preview_url}" target="_blank"', html)

        # PDF fallback bar carries data-pdf-fallback-bar
        self.assertIn("data-pdf-fallback-bar", html)

    def test_r1_2_shares_redirect_includes_shares_open_and_preserves_json(self) -> None:
        self.client.force_login(self.manager)
        shares_url = reverse("material_shares", args=[self.pdf_mat.pk])
        detail_url = reverse("material_detail", args=[self.pdf_mat.pk])

        # Non-JSON create redirects with ?shares_open=1#shares-heading
        create_resp = self.client.post(
            shares_url,
            {"action": "create", "ttl_hours": "24", "label": "外部审阅"},
        )
        self.assertEqual(create_resp.status_code, 302)
        self.assertEqual(create_resp["Location"], f"{detail_url}?shares_open=1#shares-heading")

        # Non-JSON validation error also redirects with ?shares_open=1#shares-heading
        err_resp = self.client.post(
            shares_url,
            {"action": "create", "ttl_hours": "24", "max_views": "not-an-int"},
        )
        self.assertEqual(err_resp.status_code, 302)
        self.assertEqual(err_resp["Location"], f"{detail_url}?shares_open=1#shares-heading")

        # JSON API remains unchanged
        json_resp = self.client.post(
            shares_url,
            {"action": "create", "ttl_hours": "24", "label": "JSON审阅"},
            HTTP_ACCEPT="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(json_resp.status_code, 201)
        self.assertTrue(json_resp.json()["ok"])

    def test_r1_3_strict_single_h1_and_single_aria_current_page_across_routes(self) -> None:
        self.client.force_login(self.staff)
        routes = [
            reverse("home"),
            f"{reverse('home')}?q=waveguide&view=passages",
            reverse("workbench"),
            reverse("workspace_starred"),
            reverse("workspace_recent"),
            reverse("projects"),
            reverse("publications"),
            reverse("upload"),
            reverse("notifications"),
            reverse("collections_index"),
            reverse("collection_detail", args=[self.collection.pk]),
            reverse("personal_settings"),
            reverse("account_security"),
            reverse("account_sessions"),
            reverse("agent_skill"),
            reverse("user_guide"),
            reverse("material_detail", args=[self.pdf_mat.pk]),
            reverse("recycle_bin"),
            reverse("system_status"),
            reverse("management_home"),
            reverse("manage_audit"),
        ]
        account_routes = {
            reverse("personal_settings"),
            reverse("account_security"),
            reverse("account_sessions"),
        }
        for route in routes:
            with self.subTest(route=route):
                resp = self.client.get(route)
                self.assertEqual(resp.status_code, 200, f"Unexpected status on {route}")
                parser = _DomContractParser()
                parser.feed(resp.content.decode("utf-8"))
                parser.close()

                self.assertEqual(
                    parser.visible_h1_count,
                    1,
                    f"Expected strict single visible <h1> on {route}, got {parser.visible_h1_count}",
                )
                self.assertEqual(
                    len(parser.aria_current_page_locations),
                    1,
                    f"Expected strict single aria-current='page' on {route}, got {parser.aria_current_page_locations}",
                )
                self.assertEqual(
                    parser.main_aria_current_page,
                    [],
                    f"<main> secondary subnav must not use aria-current='page' on {route}: {parser.main_aria_current_page}",
                )
                self.assertEqual(len(parser.nav_aria_current_page), 1)
                nav_cls, _ = parser.nav_aria_current_page[0]
                if route in account_routes:
                    self.assertIn("sidebar-account-nav", nav_cls)
                    self.assertNotIn("main-nav", nav_cls)
                else:
                    self.assertIn("main-nav", nav_cls)


class TestR2QuickPreviewPassthroughAndSecurity(_UxPolishBaseMixin, TestCase):
    def setUp(self) -> None:
        self._setup_ux_workspace()
        self.pdf_mat, self.pdf_ver = self._create_pdf_material(
            title="R2 Quick Preview Optics",
            page_texts=[
                "Page 1 intro optics",
                "Page 2 metamaterial lens match",
                "Page 3 fabrication steps",
                "Page 4 metamaterial lens conclusion",
            ],
            filename="r2_optics.pdf",
        )
        self.private_mat, _ = self._create_pdf_material(
            title="R2 Private Secret",
            page_texts=["Secret metamaterial text"],
            group=self.group_b,
            folder=self.folder_b,
            uploader=self.outsider,
            filename="r2_secret.pdf",
        )

    def test_r2_5_preview_material_query_page_matches_can_annotate_and_fragment(self) -> None:
        preview_url = reverse("preview_material", args=[self.pdf_mat.pk])

        # Contributor gets data-can-annotate="1" + pdf_page_matches + q/page passthrough
        self.client.force_login(self.member)
        standalone = self.client.get(preview_url, {"q": "metamaterial", "page": "2"})
        self.assertEqual(standalone.status_code, 200)
        standalone_html = standalone.content.decode("utf-8")
        self.assertIn('data-can-annotate="1"', standalone_html)
        self.assertIn('data-initial-query="metamaterial"', standalone_html)
        self.assertIn('data-initial-page="2"', standalone_html)
        self.assertIn("data-viewer-url=", standalone_html)
        self.assertIn("#page=2", standalone_html)
        self.assertIn("pdf-nojs-matches", standalone_html)

        frag = self.client.get(preview_url, {"fragment": "1", "q": "metamaterial", "page": "4"})
        self.assertEqual(frag.status_code, 200)
        frag_data = frag.json()
        self.assertTrue(frag_data["ok"])
        frag_html = frag_data["html"]
        self.assertIn('data-can-annotate="1"', frag_html)
        self.assertIn('data-initial-query="metamaterial"', frag_html)
        self.assertIn('data-initial-page="4"', frag_html)
        self.assertIn("data-viewer-url=", frag_html)
        self.assertIn("pdf-nojs-matches", frag_html)

        # Read-only viewer gets data-can-annotate="0"
        self.client.force_login(self.viewer)
        viewer_frag = self.client.get(preview_url, {"fragment": "1", "q": "metamaterial", "page": "2"})
        self.assertEqual(viewer_frag.status_code, 200)
        self.assertIn('data-can-annotate="0"', viewer_frag.json()["html"])

        # Invalid page query safely ignored without 500
        bad_page_resp = self.client.get(preview_url, {"fragment": "1", "q": "metamaterial", "page": "invalid"})
        self.assertEqual(bad_page_resp.status_code, 200)
        self.assertIn('data-initial-page=""', bad_page_resp.json()["html"])

        # Base shell contains data-pdf-viewer-src on #quick-preview-dialog and data-home-url on #command-palette
        home_html = self.client.get(reverse("home")).content.decode("utf-8")
        self.assertIn("data-pdf-viewer-src=", home_html)
        self.assertIn(f'data-home-url="{reverse("home")}"', home_html)

    def test_r2_5_preview_material_acl_404_concealment(self) -> None:
        self.client.force_login(self.member)
        self.assertEqual(
            self.client.get(
                reverse("preview_material", args=[self.private_mat.pk]),
                {"fragment": "1", "q": "metamaterial", "page": "1"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse("preview_material", args=[999999]),
                {"fragment": "1", "q": "metamaterial", "page": "1"},
            ).status_code,
            404,
        )
        from django.utils import timezone

        self.pdf_mat.deleted_at = timezone.now()
        self.pdf_mat.save(update_fields=["deleted_at"])
        self.assertEqual(
            self.client.get(
                reverse("preview_material", args=[self.pdf_mat.pk]),
                {"fragment": "1", "q": "metamaterial", "page": "2"},
            ).status_code,
            404,
        )


class TestR3HomeDeClutterAndPassages(_UxPolishBaseMixin, TestCase):
    def setUp(self) -> None:
        self._setup_ux_workspace()
        self.pdf_multi, _ = self._create_pdf_material(
            title="Photonic Crystal Multi-Hit",
            page_texts=[
                "Page 1 abstract",
                "Page 2 nanophotonic waveguide dispersion",
                "Page 3 unrelated baseline",
                "Page 4 nanophotonic cavity Q-factor",
            ],
            filename="crystal_multi.pdf",
        )
        self.pdf_single, _ = self._create_pdf_material(
            title="Photonic Filter Single-Hit",
            page_texts=[
                "Page 1 intro",
                "Page 2 nanophotonic filter array",
            ],
            filename="filter_single.pdf",
        )
        self.secret_pdf, _ = self._create_pdf_material(
            title="Secret Nanophotonic Report",
            page_texts=["Page 1 nanophotonic classified payload"],
            group=self.group_b,
            folder=self.folder_b,
            uploader=self.outsider,
            filename="secret_nano.pdf",
        )

    def test_r3_1_preset_bar_hidden_when_empty_and_shared_view_toggle(self) -> None:
        self.client.force_login(self.member)

        # No saved presets + no filters -> hidden preset bar
        home_default = self.client.get(reverse("home"))
        self.assertEqual(home_default.status_code, 200)
        default_html = home_default.content.decode("utf-8")
        self.assertRegex(
            default_html, r'<div class="preset-bar"[^>]*data-saved-presets[^>]*data-has-filters="0"[^>]*\bhidden\b'
        )
        self.assertIn('aria-label="资料展示形态"', default_html)
        self.assertIn("view-toggle-divider", default_html)

        # With active filter -> preset bar visible (not hidden)
        home_filtered = self.client.get(reverse("home"), {"q": "nanophotonic"})
        self.assertEqual(home_filtered.status_code, 200)
        filtered_html = home_filtered.content.decode("utf-8")
        self.assertRegex(filtered_html, r'<div class="preset-bar"[^>]*data-has-filters="1"')
        self.assertNotRegex(filtered_html, r'<div class="preset-bar"[^>]*\bhidden\b')

        # With saved preset -> preset bar visible even without active filter
        SavedFilter.objects.create(
            user=self.member,
            name="Nano Preset",
            query_string="q=nanophotonic",
            query_params={"q": "nanophotonic"},
        )
        home_with_preset = self.client.get(reverse("home"))
        self.assertEqual(home_with_preset.status_code, 200)
        self.assertNotRegex(home_with_preset.content.decode("utf-8"), r'<div class="preset-bar"[^>]*\bhidden\b')

    def test_r3_2_r3_3_passages_batched_hydration_same_doc_grouping_zero_n_plus_one_and_acl(self) -> None:
        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse("home"), {"q": "nanophotonic", "view": "passages"})
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(ctx), 20, f"view=passages exceeded 20 SQL queries: {len(ctx)}")

        hits = resp.context["passage_hits"]
        self.assertEqual(len(hits), 3)
        self.assertTrue(all(h["material_id"] != self.secret_pdf.pk for h in hits))

        # Every hit has batched hydration metadata
        for h in hits:
            self.assertIn("ext_badge_key", h)
            self.assertEqual(h["ext_badge_key"], "pdf")
            self.assertEqual(h["ext_badge_label"], "PDF")
            self.assertTrue(h["can_preview"])
            self.assertIn("q=nanophotonic", h["preview_url"])
            self.assertIn(f"page={h['page_number']}", h["preview_url"])
            self.assertEqual(h["folder_url"], reverse("folder_browse", args=[self.group_a.pk, self.folder_a.pk]))
            self.assertIn("光子实验", h["folder_path_label"])

        multi_hits = [h for h in hits if h["material_id"] == self.pdf_multi.pk]
        self.assertEqual(len(multi_hits), 2)
        self.assertFalse(multi_hits[0]["same_doc_prev"])
        self.assertEqual(multi_hits[0]["doc_page_hit_count"], 2)
        self.assertTrue(multi_hits[0]["is_doc_group_start"])
        self.assertTrue(multi_hits[1]["same_doc_prev"])
        self.assertEqual(multi_hits[1]["doc_page_hit_count"], 2)
        self.assertFalse(multi_hits[1]["is_doc_group_start"])

        html = resp.content.decode("utf-8")
        self.assertIn('id="passage-results-list"', html)
        self.assertIn("data-kbd-list", html)
        self.assertIn("data-quick-preview-scope", html)
        self.assertIn("data-kbd-item", html)
        self.assertIn("data-kbd-open", html)
        self.assertIn("data-quick-preview", html)
        self.assertIn('data-quick-preview-query="nanophotonic"', html)
        self.assertIn("card-thumb-ext", html)
        self.assertIn("passage-folder-link", html)
        self.assertIn("is-same-doc-continuation", html)
        self.assertIn("本页共 2 处命中", html)
        self.assertIn("同文档命中", html)
        self.assertNotIn("Secret Nanophotonic Report", html)
        self.assertNotIn("SecretLabB", html)


class TestR4CrossPageCitationsWorkbenchNotificationsAndCollections(_UxPolishBaseMixin, TestCase):
    def setUp(self) -> None:
        self._setup_ux_workspace()
        self.pub_mat, self.pub_ver = self._create_pdf_material(
            title="Silicon Photonics Survey",
            page_texts=["Page 1 abstract", "Page 2 benchmark", "Page 3 results"],
            record_type=Material.RecordType.PUBLICATION,
            filename="survey.pdf",
        )
        PublicationMetadata.objects.create(
            material=self.pub_mat,
            citation_key="zhang2025survey",
            authors="Zhang, San and Li, Si",
            journal_name="Optics Express",
            publication_year=2025,
            volume="33",
            issue="4",
            pages="100--115",
            doi="10.1364/OE.2025.001",
        )

    def test_r4_1_six_format_citation_filters_detail_tabs_and_publications_bulk_bar(self) -> None:
        self.assertTrue(hasattr(library_extras, "citation_ieee"))
        self.assertTrue(hasattr(library_extras, "citation_ris"))
        self.assertTrue(hasattr(library_extras, "citation_csljson"))

        mat = Material.objects.select_related("publication", "publication__journal").get(pk=self.pub_mat.pk)
        self.assertEqual(library_extras.citation_ieee(mat), exports_service.format_citation_ieee(mat).strip())
        self.assertEqual(library_extras.citation_ris(mat), exports_service.format_citation_ris(mat).strip())
        csl_parsed = json.loads(library_extras.citation_csljson(mat))
        self.assertEqual(csl_parsed, exports_service.format_citation_csljson(mat))

        self.client.force_login(self.member)
        detail_html = self.client.get(reverse("material_detail", args=[self.pub_mat.pk])).content.decode("utf-8")
        for fmt in ("bibtex", "gbt", "apa", "ieee", "ris", "csljson"):
            self.assertIn(f'data-cite-tab="{fmt}"', detail_html)
            self.assertIn(f'data-cite-panel="{fmt}"', detail_html)

        pub_html = self.client.get(reverse("publications")).content.decode("utf-8")
        self.assertIn('data-pub-bulk-copy="gbt"', pub_html)
        self.assertIn('data-popover-trigger="pub-bulk-more-popover"', pub_html)
        self.assertIn('id="pub-bulk-more-popover"', pub_html)
        for fmt in ("apa", "bibtex", "ieee", "ris", "csljson"):
            self.assertIn(f'data-pub-bulk-copy="{fmt}"', pub_html)
        self.assertIn("data-pub-clear-selection", pub_html)

    def test_r4_2_workbench_recent_resume_anchors_empty_summary_location_hint_and_query_budget(self) -> None:
        private_mat, _ = self._create_pdf_material(
            title="Secret Workbench PDF",
            page_texts=["Secret page 1"],
            group=self.group_b,
            folder=self.folder_b,
            uploader=self.outsider,
            filename="secret_wb.pdf",
        )
        RecentMaterialAccess.record(self.member, self.pub_mat)
        RecentMaterialAccess.record(self.member, private_mat)

        ann = MaterialAnnotation.objects.create(
            material=self.pub_mat,
            version=self.pub_ver,
            version_number=self.pub_ver.version_number,
            author=self.member,
            location_hint="第 3 页",
            body="Check Table 1 on page 3",
            is_resolved=False,
        )

        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse("workbench"))
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(ctx), 25, f"workbench exceeded 25 SQL queries: {len(ctx)}")

        html = resp.content.decode("utf-8")
        # 6 clickable KPI anchor links with .is-zero for 0 counts
        for anchor in (
            "#wb-reviews",
            "#wb-drafts",
            "#wb-deadlines",
            "#wb-annotations",
            "#wb-notifications",
            "#wb-tokens",
        ):
            self.assertIn(f'href="{anchor}"', html)
        self.assertRegex(html, r'<a[^>]*class="workbench-stat[^"]*is-zero"')

        # Continue reading section renders accessible PDF and excludes private PDF
        self.assertIn('id="wb-continue-reading"', html)
        self.assertIn("data-resume-link", html)
        self.assertIn(f'data-resume-material-id="{self.pub_mat.pk}"', html)
        self.assertIn(f'data-resume-version-id="{self.pub_ver.pk}"', html)
        self.assertIn('data-resume-is-pdf="1"', html)
        self.assertIn("workbench.js", html)
        self.assertNotIn("Secret Workbench PDF", html)

        # Low-frequency empty cards collapsed into compact empty summary with preserved anchor IDs
        self.assertIn("workbench-empty-summary", html)
        for anchor_id in ("wb-reviews", "wb-drafts", "wb-deadlines", "wb-tokens"):
            self.assertIn(f'id="{anchor_id}"', html)

        # Unresolved annotation links directly to ?page=3#annotation-<pk>
        detail_url = reverse("material_detail", args=[self.pub_mat.pk])
        self.assertIn(f'href="{detail_url}?page=3#annotation-{ann.pk}"', html)
        self.assertIn("第 3 页 · 直达该页", html)

    def test_r4_3_collection_reorder_atomic_boundary_acl_and_zero_n_plus_one(self) -> None:
        m1, _ = self._create_pdf_material(title="Col Item 1", page_texts=["One"], filename="c1.pdf")
        m2, _ = self._create_pdf_material(title="Col Item 2", page_texts=["Two"], filename="c2.pdf")
        m3, _ = self._create_pdf_material(title="Col Item 3", page_texts=["Three"], filename="c3.pdf")
        col = MaterialCollection.objects.create(name="R4 Ordered List", created_by=self.manager, is_active=True)
        col.groups.add(self.group_a)
        CollectionItem.objects.create(collection=col, material=m1, position=0, added_by=self.manager)
        CollectionItem.objects.create(collection=col, material=m2, position=5, added_by=self.manager)
        CollectionItem.objects.create(collection=col, material=m3, position=5, added_by=self.manager)

        col_url = reverse("collection_detail", args=[col.pk])
        self.client.force_login(self.manager)
        with CaptureQueriesContext(connection) as ctx:
            get_resp = self.client.get(col_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertLessEqual(len(ctx), 18, f"collection_detail exceeded 18 SQL queries: {len(ctx)}")

        html = get_resp.content.decode("utf-8")
        self.assertIn("quick-preview.js", html)
        self.assertIn("data-quick-preview-scope", html)
        self.assertIn("card-thumb-ext", html)
        self.assertIn("data-quick-preview", html)
        self.assertIn('value="move_up"', html)
        self.assertIn('value="move_down"', html)

        # Boundary: move_up on first item is safe no-op
        self.client.post(col_url, {"action": "move_up", "material_id": str(m1.pk)})
        ordered = list(CollectionItem.objects.filter(collection=col).order_by("position", "added_at", "pk"))
        self.assertEqual([it.material_id for it in ordered], [m1.pk, m2.pk, m3.pk])

        # move_down on item 1 swaps with item 2 and normalizes positions + writes AuditLog
        move_resp = self.client.post(col_url, {"action": "move_down", "material_id": str(m1.pk)})
        self.assertEqual(move_resp.status_code, 302)
        ordered_after = list(CollectionItem.objects.filter(collection=col).order_by("position", "added_at", "pk"))
        self.assertEqual([it.material_id for it in ordered_after], [m2.pk, m1.pk, m3.pk])
        self.assertEqual([it.position for it in ordered_after], [0, 1, 2])
        self.assertTrue(AuditLog.objects.filter(action="collection.item.reorder", object_id=str(col.pk)).exists())

        # Boundary: move_down on last item is safe no-op
        self.client.post(col_url, {"action": "move_down", "material_id": str(m3.pk)})
        ordered_end = list(CollectionItem.objects.filter(collection=col).order_by("position", "added_at", "pk"))
        self.assertEqual([it.material_id for it in ordered_end], [m2.pk, m1.pk, m3.pk])

        # Non-manager contributor & outsider receive 404 on reorder POST (never 403)
        for denied_user in (self.member, self.outsider):
            self.client.force_login(denied_user)
            denied_resp = self.client.post(col_url, {"action": "move_up", "material_id": str(m1.pk)})
            self.assertEqual(denied_resp.status_code, 404)

    def test_r4_3_notifications_unread_markers_badge_and_json_mark_read(self) -> None:
        n1 = Notification.objects.create(
            recipient=self.member,
            actor=self.manager,
            group=self.group_a,
            material=self.pub_mat,
            kind=Notification.Kind.MENTION,
            title="R4 Mention 1",
            body="Please check eq 2",
        )
        Notification.objects.create(
            recipient=self.member,
            actor=self.manager,
            group=self.group_a,
            material=self.pub_mat,
            kind=Notification.Kind.REVIEW_ASSIGNED,
            title="R4 Review 2",
            body="Assigned for review",
        )

        self.client.force_login(self.member)
        list_resp = self.client.get(reverse("notifications"))
        self.assertEqual(list_resp.status_code, 200)
        html = list_resp.content.decode("utf-8")
        self.assertIn("data-notification-badge", html)
        self.assertIn("is-unread", html)
        self.assertIn("data-notification-read-form", html)
        self.assertIn("data-notif-total", html)
        self.assertIn("data-notif-unread", html)

        # JSON progressive mark-read returns updated unread_count
        read_url = reverse("notification_mark_read", args=[n1.pk])
        json_resp = self.client.post(
            read_url,
            HTTP_ACCEPT="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(json_resp.status_code, 200)
        data = json_resp.json()
        self.assertEqual(data, {"ok": True, "id": n1.pk, "is_read": True, "unread_count": 1})

        # Unauthorized user receives 404
        self.client.force_login(self.outsider)
        self.assertEqual(
            self.client.post(
                read_url,
                HTTP_ACCEPT="application/json",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            ).status_code,
            404,
        )

    def test_r4_4_detail_css_no_hardcoded_hex_fff_or_000(self) -> None:
        detail_css = (BASE_DIR / "library" / "static" / "library" / "css" / "detail.css").read_text(encoding="utf-8")
        raw_literals = re.findall(r"#(?:fff(?:fff)?|000(?:000)?)\b", detail_css, flags=re.IGNORECASE)
        self.assertEqual(raw_literals, [], f"Found hardcoded #fff/#000 in detail.css: {raw_literals}")
