from html.parser import HTMLParser
from pathlib import Path
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from library.models import (
    ArchiveGroup,
    Folder,
    Material,
    MaterialVersion,
    StarredMaterial,
    UserAccountState,
)


class _UiControlsHtmlParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.scripts: list[dict[str, object]] = []
        self.elements: list[dict[str, object]] = []
        self.form_depth = 0
        self.nested_forms_in_bulk = 0
        self._in_bulk_form = False
        self._bulk_depth = 0
        self._stack: list[dict[str, object]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        has_attr = {k.lower() for k, _ in attrs}
        classes = set(attr_map.get("class", "").split())

        if tag_l == "form":
            self.form_depth += 1
            if "bulk-select-form" in classes:
                self._in_bulk_form = True
                self._bulk_depth = self.form_depth
            elif self._in_bulk_form and self.form_depth > self._bulk_depth:
                self.nested_forms_in_bulk += 1

        node: dict[str, object] = {
            "tag": tag_l,
            "attrs": attr_map,
            "has_attr": has_attr,
            "classes": classes,
            "text_parts": [],
            "descendants": [],
            "children": [],
        }
        if self._stack:
            parent = self._stack[-1]
            parent["children"].append(node)
        for ancestor in self._stack:
            ancestor["descendants"].append(node)
        self._stack.append(node)
        self.elements.append(node)
        if tag_l == "script":
            self.scripts.append(node)

    def handle_data(self, data: str) -> None:
        if self._stack:
            # Capture direct text outside .visually-hidden
            top = self._stack[-1]
            if "visually-hidden" not in top["classes"]:
                top["text_parts"].append(data)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx]["tag"] == tag_l:
                del self._stack[idx:]
                break
        if tag_l == "form":
            if self._in_bulk_form and self.form_depth == self._bulk_depth:
                self._in_bulk_form = False
                self._bulk_depth = 0
            self.form_depth = max(0, self.form_depth - 1)


def _find_elements(
    parser: _UiControlsHtmlParser, *, tag: str | None = None, cls: str | None = None, attr: str | None = None
) -> list[dict[str, object]]:
    out = []
    for el in parser.elements:
        if tag and el["tag"] != tag:
            continue
        if cls and cls not in el["classes"]:
            continue
        if attr and attr not in el["has_attr"]:
            continue
        out.append(el)
    return out


def _collect_visible_text(node: dict[str, object]) -> str:
    if "visually-hidden" in node["classes"]:
        return ""
    parts = list(node["text_parts"])
    for child in node["children"]:
        parts.append(_collect_visible_text(child))
    return "".join(parts).strip()


class UiControlsUnitTests(TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp_dir.cleanup)
        cls.enterClassContext(override_settings(MEDIA_ROOT=cls._tmp_dir.name, MEILI_ENABLED=False))

    def setUp(self) -> None:
        User = get_user_model()
        self.staff = User.objects.create_user(
            username="ui_staff",
            password="SafePassword!2026",
            first_name="明",
            last_name="张",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)

        self.member = User.objects.create_user(
            username="ui_member",
            password="SafePassword!2026",
            first_name="华",
            last_name="李",
            is_staff=False,
        )
        UserAccountState.objects.create(user=self.member, must_change_password=False)

        self.forced_pw_user = User.objects.create_user(
            username="ui_forced",
            password="SafePassword!2026",
            first_name="新",
            last_name="赵",
            is_staff=False,
        )
        UserAccountState.objects.create(user=self.forced_pw_user, must_change_password=True)

        self.group = ArchiveGroup.objects.create(name="控件测试组")
        self.group.members.add(self.staff, self.member)
        self.group.managers.add(self.staff)
        self.folder = Folder.objects.create(group=self.group, name="测试目录", created_by=self.staff)

    def _create_material(
        self,
        *,
        title: str,
        filename: str,
        content: bytes = b"sample-bytes",
        content_type: str = "application/octet-stream",
        status: str = MaterialVersion.Status.READY,
    ) -> tuple[Material, MaterialVersion]:
        material = Material.objects.create(
            title=title,
            description=f"{title} 说明",
            uploaded_by=self.staff,
            folder=self.folder,
        )
        material.groups.add(self.group)
        ext = Path(filename).suffix.lower()
        version = MaterialVersion.objects.create(
            material=material,
            version_number=1,
            original_name=filename,
            extension=ext,
            content_type=content_type,
            file_size=len(content),
            sha256="b" * 64,
            created_by=self.staff,
            status=status,
            original_file=SimpleUploadedFile(filename, content),
        )
        material.current_version = version
        material.save(update_fields=["current_version"])
        return material, version

    def test_base_includes_ui_controls_js_before_app_core_js(self) -> None:
        login_html = self.client.get(reverse("login")).content.decode()
        self.client.force_login(self.staff)
        home_html = self.client.get(reverse("home")).content.decode()

        for route_name, html in (("login", login_html), ("home", home_html)):
            with self.subTest(route=route_name):
                self.assertEqual(html.count("ui-controls.js"), 1)
                self.assertEqual(html.count("app-core.js"), 1)
                self.assertNotIn("workflows.js", html)
                self.assertLess(html.index("ui-controls.js"), html.index("app-core.js"))
                parser = _UiControlsHtmlParser()
                parser.feed(html)
                ui_scripts = [s for s in parser.scripts if "ui-controls.js" in s["attrs"].get("src", "")]
                core_scripts = [s for s in parser.scripts if "app-core.js" in s["attrs"].get("src", "")]
                self.assertEqual(len(ui_scripts), 1)
                self.assertEqual(len(core_scripts), 1)
                self.assertIn("defer", ui_scripts[0]["has_attr"])
                self.assertIn("defer", core_scripts[0]["has_attr"])
                self.assertEqual("".join(ui_scripts[0]["text_parts"]).strip(), "")

    def test_extension_badges_data_ext_on_home_directory_and_starred(self) -> None:
        mat_pdf, _ = self._create_material(title="PDF 资料", filename="paper.pdf", content_type="application/pdf")
        self._create_material(
            title="DOCX 资料",
            filename="report.docx",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        self._create_material(title="PNG 资料", filename="figure.png", content_type="image/png")
        self._create_material(title="MD 资料", filename="notes.md", content_type="text/markdown")
        self._create_material(title="无扩展名资料", filename="readme")
        StarredMaterial.objects.create(user=self.staff, material=mat_pdf)

        self.client.force_login(self.staff)
        expected_exts = {"pdf", "docx", "png", "md", "file"}

        home_parser = _UiControlsHtmlParser()
        home_parser.feed(self.client.get(reverse("home")).content.decode())
        home_badges = {
            el["attrs"].get("data-ext") for el in _find_elements(home_parser, tag="span", cls="card-thumb-ext")
        }
        home_mobile = {
            el["attrs"].get("data-ext") for el in _find_elements(home_parser, tag="span", cls="mobile-ext-badge")
        }
        self.assertEqual(home_badges, expected_exts)
        self.assertEqual(home_mobile, expected_exts)

        dir_parser = _UiControlsHtmlParser()
        dir_parser.feed(
            self.client.get(reverse("folder_browse", args=[self.group.pk, self.folder.pk])).content.decode()
        )
        dir_badges = {el["attrs"].get("data-ext") for el in _find_elements(dir_parser, tag="span", cls="file-badge")}
        self.assertEqual(dir_badges, expected_exts)

        starred_parser = _UiControlsHtmlParser()
        starred_parser.feed(self.client.get(reverse("workspace_starred")).content.decode())
        starred_badges = {
            el["attrs"].get("data-ext") for el in _find_elements(starred_parser, tag="div", cls="file-badge")
        }
        starred_mobile = {
            el["attrs"].get("data-ext") for el in _find_elements(starred_parser, tag="span", cls="mobile-ext-badge")
        }
        self.assertEqual(starred_badges, {"pdf"})
        self.assertEqual(starred_mobile, {"pdf"})

    def test_date_presets_markup_on_home_and_manage_audit(self) -> None:
        self.client.force_login(self.staff)
        cases = (
            (reverse("home"), "#search-upload-after", "#search-upload-before"),
            (reverse("manage_audit"), "#audit-date-from", "#audit-date-to"),
        )
        for url, expected_from, expected_to in cases:
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                parser = _UiControlsHtmlParser()
                parser.feed(resp.content.decode())
                groups = _find_elements(parser, attr="data-date-preset-group")
                self.assertEqual(len(groups), 1)
                grp = groups[0]
                self.assertEqual(grp["attrs"].get("data-date-from"), expected_from)
                self.assertEqual(grp["attrs"].get("data-date-to"), expected_to)
                presets = {
                    el["attrs"].get("data-date-preset")
                    for el in grp["descendants"]
                    if el["tag"] == "button" and "data-date-preset" in el["has_attr"]
                }
                self.assertEqual(presets, {"7d", "30d", "year", "clear"})

    def test_file_picker_markup_on_detail_and_import_bib(self) -> None:
        mat_pdf, _ = self._create_material(title="替换测试资料", filename="base.pdf", content_type="application/pdf")

        # Non-manager must not see replace-details on detail page
        self.client.force_login(self.member)
        member_html = self.client.get(reverse("material_detail", args=[mat_pdf.pk])).content.decode()
        self.assertNotIn("replace-details", member_html)
        self.assertNotIn("replace-file-input", member_html)

        # Manager sees .ui-file-picker on detail and import-bib
        self.client.force_login(self.staff)
        for url, input_id in (
            (reverse("material_detail", args=[mat_pdf.pk]), "replace-file-input"),
            (reverse("publications_import_bib"), "bib-file-input"),
        ):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                parser = _UiControlsHtmlParser()
                parser.feed(resp.content.decode())
                pickers = [
                    el for el in _find_elements(parser, cls="ui-file-picker") if "data-file-picker" in el["has_attr"]
                ]
                self.assertEqual(len(pickers), 1)
                descendants = pickers[0]["descendants"]
                file_inputs = [
                    el
                    for el in descendants
                    if el["tag"] == "input" and el["attrs"].get("type") == "file" and el["attrs"].get("id") == input_id
                ]
                self.assertEqual(len(file_inputs), 1)
                statuses = [
                    el
                    for el in descendants
                    if "data-file-picker-status" in el["has_attr"] and el["attrs"].get("data-empty-text")
                ]
                self.assertEqual(len(statuses), 1)
                clears = [
                    el
                    for el in descendants
                    if el["tag"] == "button"
                    and el["attrs"].get("type") == "button"
                    and "data-file-picker-clear" in el["has_attr"]
                    and "data-js-only" in el["has_attr"]
                    and "hidden" in el["has_attr"]
                ]
                self.assertEqual(len(clears), 1)

    def test_password_toggle_monochrome_eye_svg_on_login_and_password_change(self) -> None:
        login_resp = self.client.get(reverse("login"))
        self.assertEqual(login_resp.status_code, 200)
        login_parser = _UiControlsHtmlParser()
        login_parser.feed(login_resp.content.decode())
        login_toggles = _find_elements(login_parser, tag="button", attr="data-password-toggle")
        self.assertEqual([t["attrs"].get("data-password-toggle") for t in login_toggles], ["id_password"])

        self.client.force_login(self.forced_pw_user)
        pw_resp = self.client.get(reverse("first_password_change"))
        self.assertEqual(pw_resp.status_code, 200)
        pw_parser = _UiControlsHtmlParser()
        pw_parser.feed(pw_resp.content.decode())
        pw_toggles = _find_elements(pw_parser, tag="button", attr="data-password-toggle")
        self.assertEqual(
            [t["attrs"].get("data-password-toggle") for t in pw_toggles],
            ["id_old_password", "id_new_password1", "id_new_password2"],
        )

        for toggle in [*login_toggles, *pw_toggles]:
            self.assertEqual(toggle["attrs"].get("aria-pressed"), "false")
            self.assertTrue(toggle["attrs"].get("aria-label"))
            eyes = [el for el in toggle["descendants"] if el["tag"] == "svg" and "data-password-eye" in el["has_attr"]]
            eyes_off = [
                el for el in toggle["descendants"] if el["tag"] == "svg" and "data-password-eye-off" in el["has_attr"]
            ]
            sr_labels = [
                el for el in toggle["descendants"] if el["tag"] == "span" and "visually-hidden" in el["classes"]
            ]
            self.assertEqual(len(eyes), 1)
            self.assertNotIn("hidden", eyes[0]["has_attr"])
            self.assertEqual(len(eyes_off), 1)
            self.assertIn("hidden", eyes_off[0]["has_attr"])
            self.assertEqual(len(sr_labels), 1)
            self.assertEqual(_collect_visible_text(toggle), "")

    def test_home_quick_star_and_preview_without_nested_forms(self) -> None:
        mat_pdf, _ = self._create_material(title="可预览 PDF", filename="doc.pdf", content_type="application/pdf")
        mat_bin, _ = self._create_material(
            title="不可预览 BIN", filename="blob.bin", content_type="application/octet-stream"
        )
        StarredMaterial.objects.create(user=self.staff, material=mat_pdf)

        self.client.force_login(self.staff)
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.status_code, 200)
        parser = _UiControlsHtmlParser()
        parser.feed(resp.content.decode())

        self.assertEqual(parser.nested_forms_in_bulk, 0)

        star_buttons = {
            el["attrs"].get("data-star-url"): el for el in _find_elements(parser, tag="button", attr="data-star-url")
        }
        pdf_star_url = reverse("material_star_toggle", args=[mat_pdf.pk])
        bin_star_url = reverse("material_star_toggle", args=[mat_bin.pk])
        self.assertIn(pdf_star_url, star_buttons)
        self.assertIn(bin_star_url, star_buttons)

        pdf_btn = star_buttons[pdf_star_url]
        self.assertEqual(pdf_btn["attrs"].get("type"), "button")
        self.assertEqual(pdf_btn["attrs"].get("aria-pressed"), "true")
        self.assertIn("is-starred", pdf_btn["classes"])

        bin_btn = star_buttons[bin_star_url]
        self.assertEqual(bin_btn["attrs"].get("type"), "button")
        self.assertEqual(bin_btn["attrs"].get("aria-pressed"), "false")
        self.assertNotIn("is-starred", bin_btn["classes"])

        links = {el["attrs"].get("href") for el in _find_elements(parser, tag="a", attr="href")}
        self.assertIn(reverse("preview_material", args=[mat_pdf.pk]), links)
        self.assertNotIn(reverse("preview_material", args=[mat_bin.pk]), links)

    def test_home_batched_starred_ids_query_count_and_membership(self) -> None:
        mats = [
            self._create_material(title=f"资料 {idx:02d}", filename=f"doc_{idx:02d}.txt", content_type="text/plain")[0]
            for idx in range(10)
        ]
        staff_starred = {mats[0].pk, mats[3].pk, mats[7].pk}
        for pk in staff_starred:
            StarredMaterial.objects.create(user=self.staff, material_id=pk)
        for pk in (mats[1].pk, mats[4].pk):
            StarredMaterial.objects.create(user=self.member, material_id=pk)

        self.client.force_login(self.staff)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse("home"))
        self.assertEqual(resp.status_code, 200)
        starred_queries = [q for q in ctx.captured_queries if "library_starredmaterial" in q["sql"].lower()]
        self.assertEqual(len(starred_queries), 1)
        self.assertEqual(resp.context["starred_ids"], staff_starred)
        self.assertEqual({m.pk for m in resp.context["page_obj"] if m.is_starred}, staff_starred)

        with CaptureQueriesContext(connection) as empty_ctx:
            empty_resp = self.client.get(reverse("home"), {"q": "nonexistent_xyz_999"})
        self.assertEqual(empty_resp.status_code, 200)
        empty_starred_queries = [q for q in empty_ctx.captured_queries if "library_starredmaterial" in q["sql"].lower()]
        self.assertEqual(len(empty_starred_queries), 0)
        self.assertEqual(empty_resp.context["starred_ids"], set())
