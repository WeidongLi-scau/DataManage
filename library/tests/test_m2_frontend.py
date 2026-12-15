from pathlib import Path
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template import Template
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.forms import LoginForm, ManagedUserEditForm, PersonalProfileForm
from library.models import ArchiveGroup, Folder, Material, MaterialVersion, UploadBatch, UserAccountState
from library.templatetags.library_extras import prepare_password_field, recent_failed_versions


class M2FrontendRegressionTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.staff = User.objects.create_user(
            username="admin_zhang",
            password="StrongPassword!123",
            first_name="明",
            last_name="张",
            is_staff=True,
            is_superuser=True,
        )
        UserAccountState.objects.create(user=self.staff, must_change_password=False)

        self.member = User.objects.create_user(
            username="member_li",
            password="StrongPassword!123",
            first_name="华",
            last_name="李",
            is_staff=False,
        )
        UserAccountState.objects.create(user=self.member, must_change_password=False)

        self.group = ArchiveGroup.objects.create(name="课题组A")
        self.group.members.add(self.staff, self.member)
        self.group.managers.add(self.staff)
        self.folder = Folder.objects.create(group=self.group, name="实验数据目录")
        self.sub_folder = Folder.objects.create(group=self.group, parent=self.folder, name="子目录一")

    def _create_material(
        self,
        *,
        title="测试资料",
        filename="notes.txt",
        content=b"hello",
        tags="实验, 记录，归档",
        uploader=None,
        folder=None,
        status=MaterialVersion.Status.READY,
    ):
        uploader = uploader or self.staff
        folder = folder or self.folder
        material = Material.objects.create(
            title=title,
            description="资料说明内容",
            tags=tags,
            uploaded_by=uploader,
            folder=folder,
        )
        material.groups.add(self.group)
        ext = Path(filename).suffix.lower()
        version = MaterialVersion.objects.create(
            material=material,
            version_number=1,
            original_name=filename,
            extension=ext,
            content_type="text/plain",
            file_size=len(content),
            sha256="a" * 64,
            created_by=uploader,
            status=status,
            error_message="解析失败示例" if status == MaterialVersion.Status.FAILED else "",
            original_file=SimpleUploadedFile(filename, content),
        )
        material.current_version = version
        material.save(update_fields=["current_version"])
        return material, version

    def test_base_meta_and_skip_link_and_single_app_core_js(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('<meta name="color-scheme" content="light dark">', html)
        self.assertIn('<meta name="theme-color" content="#f7f7f8" media="(prefers-color-scheme: light)">', html)
        self.assertIn('<meta name="theme-color" content="#0d0f12" media="(prefers-color-scheme: dark)">', html)
        self.assertIn('<meta name="text-scale" content="scale">', html)
        self.assertNotIn("status.css", html)
        self.assertIn('<main id="main-content" class="page-shell" tabindex="-1">', html)
        self.assertEqual(html.count("app-core.js"), 1)
        self.assertNotIn("workflows.js", html)

        dir_resp = self.client.get(reverse("folder_browse", args=[self.group.pk, self.folder.pk]))
        self.assertEqual(dir_resp.status_code, 200)
        dir_html = dir_resp.content.decode()
        self.assertEqual(dir_html.count("app-core.js"), 1)
        self.assertNotIn("workflows.js", dir_html)

    def test_error_pages_render_under_debug_false(self):
        with override_settings(DEBUG=False, ALLOWED_HOSTS=["testserver"]):
            client = Client(raise_request_exception=False)
            resp_404 = client.get("/nonexistent-route-m2-check/")
            self.assertEqual(resp_404.status_code, 404)
            html_404 = resp_404.content.decode()
            self.assertIn("页面不存在或暂无访问权限", html_404)
            self.assertIn("前往登录", html_404)

            client.force_login(self.member)
            resp_403 = client.get(reverse("management_home"))
            self.assertEqual(resp_403.status_code, 404)

            from django.views.defaults import permission_denied

            rendered_403_resp = permission_denied(resp_404.wsgi_request, Exception("forbidden"))
            self.assertEqual(rendered_403_resp.status_code, 403)
            self.assertIn("无权访问此页面", rendered_403_resp.content.decode())

            rendered_500 = render_to_string("500.html", {})
            self.assertIn("服务暂时遇到问题", rendered_500)
            self.assertIn('href="/"', rendered_500)
            self.assertNotIn("/static/", rendered_500)

    def test_can_preview_gating_on_material_detail(self):
        bin_mat, _ = self._create_material(title="二进制资料", filename="archive.bin")
        pdf_mat, _ = self._create_material(title="PDF报告", filename="report.pdf", content=b"%PDF-1.4\n")
        self.client.force_login(self.staff)

        bin_resp = self.client.get(reverse("material_detail", args=[bin_mat.pk]))
        self.assertEqual(bin_resp.status_code, 200)
        bin_html = bin_resp.content.decode()
        self.assertNotIn(reverse("preview_material", args=[bin_mat.pk]), bin_html)
        self.assertNotIn(">在线预览<", bin_html)
        self.assertIn("该格式暂不支持在线预览，请直接下载", bin_html)
        self.assertNotIn(reverse("version_preview", args=[bin_mat.pk, bin_mat.current_version_id]), bin_html)

        pdf_resp = self.client.get(reverse("material_detail", args=[pdf_mat.pk]))
        self.assertEqual(pdf_resp.status_code, 200)
        pdf_html = pdf_resp.content.decode()
        self.assertIn("在线预览", pdf_html)
        self.assertIn(reverse("version_preview", args=[pdf_mat.pk, pdf_mat.current_version_id]), pdf_html)

    def test_delete_dialog_and_fallback_only_rendered_for_managers(self):
        material, _ = self._create_material(title="待确认删除资料", uploader=self.staff)

        self.client.force_login(self.member)
        viewer_resp = self.client.get(reverse("material_detail", args=[material.pk]))
        self.assertEqual(viewer_resp.status_code, 200)
        viewer_html = viewer_resp.content.decode()
        self.assertNotIn("移入回收站", viewer_html)
        self.assertNotIn("delete-material-dialog", viewer_html)

        self.client.force_login(self.staff)
        owner_resp = self.client.get(reverse("material_detail", args=[material.pk]))
        self.assertEqual(owner_resp.status_code, 200)
        owner_html = owner_resp.content.decode()
        self.assertIn('<dialog id="delete-material-dialog"', owner_html)
        self.assertIn("data-delete-fallback", owner_html)
        self.assertIn('value="cancel" autofocus', owner_html)

    def test_must_change_password_suppresses_nav_and_profile_link(self):
        state = self.member.account_state
        state.must_change_password = True
        state.save(update_fields=["must_change_password"])
        self.client.force_login(self.member)
        resp = self.client.get(reverse("first_password_change"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertNotIn('<nav class="main-nav"', html)
        self.assertNotIn(reverse("personal_settings"), html)
        self.assertNotIn('<a class="brand"', html)

    def test_aria_current_page_uniqueness_on_collections_and_management(self):
        self.client.force_login(self.staff)
        for url_name in (
            "manage_collections",
            "management_home",
            "manage_users",
            "manage_categories",
            "manage_journals",
        ):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            nav_match = re.search(r'<nav class="main-nav"[^>]*>(.*?)</nav>', html, re.S)
            self.assertIsNotNone(nav_match)
            nav_html = nav_match.group(1)
            self.assertEqual(nav_html.count('aria-current="page"'), 1, f"Failed uniqueness for {url_name}")
            if url_name == "manage_collections":
                self.assertIn('href="/collections/" aria-current="page"', nav_html)
            else:
                self.assertIn('href="/manage/" aria-current="page"', nav_html)

    def test_display_name_chinese_order_and_form_field_ordering(self):
        self.assertEqual(list(ManagedUserEditForm.Meta.fields)[:3], ["username", "last_name", "first_name"])
        self.assertEqual(list(PersonalProfileForm.Meta.fields), ["last_name", "first_name", "email"])

        self._create_material(title="中文姓名资料", uploader=self.staff)
        self.client.force_login(self.staff)

        for url in (
            reverse("home"),
            reverse("manage_users"),
            reverse("manage_groups"),
            reverse("projects"),
            reverse("project_detail", args=[self.group.pk]),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            self.assertIn("张明", html)
            self.assertNotIn("明 张", html)

    def test_split_tags_and_time_elements_and_recycle_bin_heading(self):
        material, _ = self._create_material(title="标签时间测试", tags="红外光谱, 论文草稿，实验A")
        self.client.force_login(self.staff)

        home_html = self.client.get(reverse("home")).content.decode()
        self.assertIn('<span class="tag">红外光谱</span>', home_html)
        self.assertIn('<span class="tag">论文草稿</span>', home_html)
        self.assertIn('title="实验A">+1</span>', home_html)
        self.assertRegex(home_html, r'<time datetime="[^"]+">\d{4}-\d{2}-\d{2}</time>')

        detail_html = self.client.get(reverse("material_detail", args=[material.pk])).content.decode()
        self.assertIn('<span class="tag">红外光谱</span>', detail_html)
        self.assertIn('<span class="tag">论文草稿</span>', detail_html)
        self.assertIn('<span class="tag">实验A</span>', detail_html)
        self.assertRegex(detail_html, r'<time datetime="[^"]+">\d{4}-\d{2}-\d{2} \d{2}:\d{2}</time>')

        recycle_html = self.client.get(reverse("recycle_bin")).content.decode()
        self.assertIn('<h2 id="deleted-materials-heading">已删除资料</h2>', recycle_html)

    def test_login_and_password_forms_autofill_and_toggle_markup(self):
        login_form = LoginForm()
        self.assertEqual(login_form.fields["username"].widget.attrs["autocomplete"], "username")
        self.assertEqual(login_form.fields["username"].widget.attrs["autocorrect"], "off")
        self.assertEqual(login_form.fields["username"].widget.attrs["autocapitalize"], "none")
        self.assertEqual(login_form.fields["username"].widget.attrs["spellcheck"], "false")
        self.assertEqual(login_form.fields["username"].widget.attrs["enterkeyhint"], "next")
        self.assertEqual(login_form.fields["password"].widget.attrs["autocomplete"], "current-password")
        self.assertEqual(login_form.fields["password"].widget.attrs["enterkeyhint"], "done")

        login_html = self.client.get(reverse("login")).content.decode()
        self.assertIn('data-password-toggle="id_password"', login_html)
        self.assertIn('aria-pressed="false"', login_html)

        self.client.force_login(self.staff)
        settings_html = self.client.get(reverse("personal_settings")).content.decode()
        self.assertIn('autocomplete="family-name"', settings_html)
        self.assertIn('autocomplete="given-name"', settings_html)
        self.assertIn('autocomplete="email"', settings_html)
        self.assertIn('data-password-toggle="id_old_password"', settings_html)
        self.assertIn('data-password-toggle="id_new_password1"', settings_html)
        self.assertIn('data-password-toggle="id_new_password2"', settings_html)

        tpl = Template("{% load library_extras %}{{ form.old_password|prepare_password_field }}")
        self.assertTrue(callable(prepare_password_field))
        self.assertIsNotNone(tpl)

    def test_upload_template_aria_describedby_and_unified_picker_and_progress(self):
        self.client.force_login(self.staff)
        get_html = self.client.get(reverse("upload")).content.decode()
        self.assertIn('<h1 id="upload-page-title">上传资料</h1>', get_html)
        self.assertIn('aria-labelledby="upload-page-title"', get_html)
        self.assertIn('id="upload-groups" aria-describedby="group-help">', get_html)
        self.assertNotIn('aria-describedby="group-help group-error"', get_html)
        self.assertIn('data-max-batch-size-mb="1024"', get_html)
        self.assertIn('data-max-files="500"', get_html)
        self.assertIn('<progress id="upload-progress"', get_html)
        # Verify directory picker sits inside Card 2 (after #upload-heading), not Card 1
        card2_idx = get_html.index('id="upload-heading"')
        dir_picker_idx = get_html.index("data-directory-picker")
        self.assertGreater(dir_picker_idx, card2_idx)

        post_resp = self.client.post(reverse("upload"), data={"record_type": "material", "title": "无分组测试"})
        self.assertEqual(post_resp.status_code, 200)
        post_html = post_resp.content.decode()
        self.assertIn('id="upload-groups" aria-describedby="group-help group-error"', post_html)

    def test_copy_button_markup_on_manage_users_and_reset_password(self):
        self.client.force_login(self.staff)
        create_resp = self.client.post(
            reverse("manage_users"),
            data={"username": "new_user_copy", "archive_groups": [str(self.group.pk)]},
        )
        self.assertEqual(create_resp.status_code, 200)
        create_html = create_resp.content.decode()
        self.assertIn('command="--copy" commandfor="initial-credentials"', create_html)
        self.assertIn('class="copy-status muted" role="status" aria-live="polite"', create_html)

        reset_resp = self.client.post(reverse("reset_member_password", args=[self.member.pk]))
        self.assertEqual(reset_resp.status_code, 200)
        reset_html = reset_resp.content.decode()
        self.assertIn('command="--copy" commandfor="reset-credentials"', reset_html)
        self.assertIn('class="copy-status muted" role="status" aria-live="polite"', reset_html)

    def test_directory_toolbar_disclosure_and_open_folder_suppression(self):
        self._create_material(title="根目录测试文件", folder=self.folder)
        self._create_material(title="子目录测试文件", folder=self.sub_folder)
        self.client.force_login(self.staff)

        dir_html = self.client.get(reverse("folder_browse", args=[self.group.pk, self.folder.pk])).content.decode()
        self.assertIn('<details class="toolbar-disclosure">', dir_html)
        self.assertIn("data-folder-batch-toolbar", dir_html)
        self.assertNotIn("打开所在文件夹", dir_html)
        self.assertNotIn('title="实验数据目录"', dir_html)

        search_html = self.client.get(
            reverse("folder_browse", args=[self.group.pk, self.folder.pk]),
            {"q": "子目录测试文件", "scope": "subtree"},
        ).content.decode()
        self.assertIn("打开所在文件夹", search_html)

    def test_system_status_neutral_vs_bad_and_failed_versions_list(self):
        mat, ver = self._create_material(title="解析失败文件", status=MaterialVersion.Status.FAILED)
        self.assertEqual(len(recent_failed_versions()), 1)
        self.client.force_login(self.staff)

        with override_settings(MEILI_ENABLED=False):
            html_disabled = self.client.get(reverse("system_status")).content.decode()
            self.assertIn('class="status-word neutral">未启用（使用数据库检索）', html_disabled)
            self.assertIn('href="#failed-versions"', html_disabled)
            self.assertIn("解析失败文件", html_disabled)
            self.assertIn(reverse("material_detail", args=[mat.pk]), html_disabled)

        import requests as req_lib

        with override_settings(MEILI_ENABLED=True), patch("requests.get", side_effect=req_lib.RequestException("down")):
            html_down = self.client.get(reverse("system_status")).content.decode()
            self.assertIn('class="status-word bad">连接异常（已切换至数据库检索）', html_down)

    def test_upload_batch_table_data_labels(self):
        batch = UploadBatch.objects.create(created_by=self.staff, title="测试批次")
        mat, _ = self._create_material(title="批次文件")
        batch.items.create(material=mat, original_name="batch.txt", status=MaterialVersion.Status.READY)
        self.client.force_login(self.staff)
        html = self.client.get(reverse("upload_batch_detail", args=[batch.pk])).content.decode()
        self.assertIn('data-label="资料记录"', html)
        self.assertIn('data-label="处理状态"', html)
        self.assertIn('data-label="说明"', html)
        self.assertRegex(html, r'<time datetime="[^"]+">\d{4}-\d{2}-\d{2} \d{2}:\d{2}</time>')

    def test_manage_form_fields_wraps_boolean_checkboxes_in_labels(self):
        self.client.force_login(self.staff)
        for url in (
            reverse("edit_managed_user", args=[self.member.pk]),
            reverse("manage_groups"),
            reverse("manage_categories"),
            reverse("manage_journals"),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            self.assertRegex(
                html,
                r'<label class="checkbox-field" for="id_is_active">\s*<input[^>]+name="is_active"',
                f"Expected wrapped is_active checkbox on {url}",
            )

    def test_recent_failed_versions_excludes_soft_deleted_folders(self):
        deleted_folder = Folder.objects.create(
            group=self.group,
            name="已删除实验目录",
            deleted_at=timezone.now(),
        )
        active_mat, active_ver = self._create_material(
            title="有效目录失败资料",
            folder=self.folder,
            status=MaterialVersion.Status.FAILED,
        )
        root_mat, root_ver = self._create_material(
            title="根目录失败资料",
            folder=None,
            status=MaterialVersion.Status.FAILED,
        )
        root_mat.folder = None
        root_mat.save(update_fields=["folder"])
        deleted_mat, deleted_ver = self._create_material(
            title="已删除目录失败资料",
            folder=deleted_folder,
            status=MaterialVersion.Status.FAILED,
        )

        failed_ids = {ver.pk for ver in recent_failed_versions(limit=20)}
        self.assertIn(active_ver.pk, failed_ids)
        self.assertIn(root_ver.pk, failed_ids)
        self.assertNotIn(deleted_ver.pk, failed_ids)

        self.client.force_login(self.staff)
        sys_html = self.client.get(reverse("system_status")).content.decode()
        self.assertIn(active_mat.title, sys_html)
        self.assertIn(root_mat.title, sys_html)
        self.assertNotIn(deleted_mat.title, sys_html)

    def test_system_status_excludes_soft_deleted_failed_materials_from_failed_count(self):
        deleted_folder = Folder.objects.create(
            group=self.group,
            name="已删除失败目录",
            deleted_at=timezone.now(),
        )
        soft_deleted_mat, _ = self._create_material(
            title="已软删失败资料",
            folder=self.folder,
            status=MaterialVersion.Status.FAILED,
        )
        soft_deleted_mat.deleted_at = timezone.now()
        soft_deleted_mat.save(update_fields=["deleted_at"])
        self._create_material(
            title="已删目录内失败资料",
            folder=deleted_folder,
            status=MaterialVersion.Status.FAILED,
        )

        self.client.force_login(self.staff)
        resp = self.client.get(reverse("system_status"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["failed_count"], 0)
        html = resp.content.decode()
        self.assertIn("0 个解析失败", html)
        self.assertNotIn('href="#failed-versions"', html)
        self.assertNotIn('id="failed-versions"', html)

    def test_app_css_hidden_cascade_button_contrast_and_overflow_rules(self):
        css = Path(__file__).resolve().parent.parent.joinpath("static/library/css/app.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\[hidden\]\s*\{[^}]*display:\s*none\s*!important\s*[;}]")
        self.assertRegex(css, r"\.button\.secondary\s*\{[^}]*border-color:\s*var\(--hairline-strong\)\s*[;}]")
        self.assertRegex(css, r"\.button\.ghost\s*\{[^}]*border-color:\s*transparent\s*[;}]")
        self.assertRegex(css, r"\.manage-panel\s+h2\s*\{[^}]*overflow-wrap:\s*anywhere\s*[;}]")

        # Design tokens, focus rings, dark/forced-colors, and responsive rules
        for token in ("--border-control", "--focus-ring", "--surface", "--text"):
            self.assertRegex(css, rf"{re.escape(token)}\s*:")
        self.assertRegex(css, r":focus-visible\s*\{[^}]*outline:\s*[^;}]*var\(--focus-ring\)")
        self.assertRegex(css, r"@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)")
        self.assertRegex(css, r"@media\s*\(\s*forced-colors\s*:\s*active\s*\)")
        self.assertRegex(css, r"@media\s*\(\s*(?:min|max)-width\s*:\s*\d+(?:\.\d+)?(?:rem|px|em)\s*\)")
