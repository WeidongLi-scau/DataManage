import hashlib
import re
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import (
    ArchiveGroup,
    Folder,
    Material,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    RecentMaterialAccess,
    StarredMaterial,
    StoredFile,
    UserAccountState,
)

User = get_user_model()


def _mk_user(username: str, *, is_staff: bool = False, is_superuser: bool = False):
    user = User.objects.create_user(
        username=username,
        password="UiPolish-Password-!2026",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _mk_material(
    *,
    title: str,
    uploaded_by,
    groups: list[ArchiveGroup],
    folder: Folder | None = None,
    file_name: str = "notes.txt",
    content: bytes = b"research archive preview content",
    content_type: str = "text/plain",
    record_type: str = Material.RecordType.MATERIAL,
    with_file: bool = True,
    status: str = MaterialVersion.Status.READY,
):
    mat = Material.objects.create(
        title=title,
        description=f"{title} description",
        uploaded_by=uploaded_by,
        folder=folder,
        record_type=record_type,
    )
    mat.groups.set(groups)
    version = None
    if with_file:
        digest = hashlib.sha256(content).hexdigest()
        ext = f".{file_name.rsplit('.', 1)[-1].lower()}" if "." in file_name else ""
        blob, _ = StoredFile.objects.get_or_create(
            sha256=digest,
            defaults={
                "file": SimpleUploadedFile(file_name, content, content_type=content_type),
                "file_size": len(content),
                "content_type": content_type,
            },
        )
        version = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=blob.file,
            stored_file=blob,
            original_name=file_name,
            extension=ext,
            file_size=len(content),
            sha256=digest,
            content_type=content_type,
            status=status,
            created_by=uploaded_by,
        )
        mat.current_version = version
        mat.save(update_fields=["current_version"])
    return mat, version


class UiPolishUpgradeTests(TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.tmp_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.admin = _mk_user("ui_admin", is_staff=True, is_superuser=True)
        self.member_a = _mk_user("ui_member_a")
        self.member_b = _mk_user("ui_member_b")

        self.pub_group, _ = ArchiveGroup.objects.get_or_create(
            is_public=True,
            defaults={"name": "公共资料", "is_active": True},
        )
        self.priv_group = ArchiveGroup.objects.create(
            name="绝密私有课题组",
            is_public=False,
            is_active=True,
        )
        self.priv_group.members.add(self.member_a)

        self.pub_folder = Folder.objects.create(group=self.pub_group, name="公开规范")
        self.priv_folder = Folder.objects.create(group=self.priv_group, name="保密实验数据")

        self.pub_mat, _ = _mk_material(
            title="公开可见激光标定笔记",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            folder=self.pub_folder,
            file_name="calibration.txt",
            content=b"laser calibration notes text",
        )
        self.priv_mat, _ = _mk_material(
            title="绝密触觉芯片核心参数",
            uploaded_by=self.member_a,
            groups=[self.priv_group],
            folder=self.priv_folder,
            file_name="secret_chip.txt",
            content=b"confidential chip params",
        )
        self.bib_only_pub, _ = _mk_material(
            title="Fileless BibTeX Survey Paper",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            folder=self.pub_folder,
            record_type=Material.RecordType.PUBLICATION,
            with_file=False,
        )
        PublicationMetadata.objects.create(
            material=self.bib_only_pub,
            authors="Zhang, Ming and Li, Hua",
            journal_name="IEEE T-RO",
            publication_year=2025,
        )
        self.failed_mat, _ = _mk_material(
            title="解析失败扫描文档",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            folder=self.pub_folder,
            file_name="broken.txt",
            content=b"broken content",
            status=MaterialVersion.Status.FAILED,
        )
        self.bin_mat, _ = _mk_material(
            title="不可预览二进制固件",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            folder=self.pub_folder,
            file_name="firmware.bin",
            content=b"\x00\x01\x02\x03binary",
            content_type="application/octet-stream",
        )

    def test_quick_search_requires_login_and_enforces_strict_acl(self):
        unauth = self.client.get(reverse("workspace_quick_search"))
        self.assertEqual(unauth.status_code, 302)

        RecentMaterialAccess.objects.create(user=self.member_b, material=self.pub_mat)
        RecentMaterialAccess.objects.create(user=self.member_b, material=self.priv_mat)

        self.client.force_login(self.member_b)
        recent_resp = self.client.get(reverse("workspace_quick_search"))
        self.assertEqual(recent_resp.status_code, 200)
        self.assertIn("no-cache", recent_resp.headers.get("Cache-Control", "").lower())
        recent_data = recent_resp.json()
        self.assertEqual(recent_data["mode"], "recent")
        recent_ids = {item["id"] for item in recent_data["items"]}
        self.assertIn(self.pub_mat.pk, recent_ids)
        self.assertNotIn(self.priv_mat.pk, recent_ids)
        self.assertNotIn("绝密私有课题组", recent_resp.content.decode())
        self.assertNotIn("保密实验数据", recent_resp.content.decode())

        search_priv = self.client.get(reverse("workspace_quick_search"), {"q": "绝密触觉"})
        self.assertEqual(search_priv.status_code, 200)
        self.assertEqual(search_priv.json()["mode"], "search")
        self.assertEqual(search_priv.json()["items"], [])

        search_pub = self.client.get(reverse("workspace_quick_search"), {"q": "激光标定"})
        self.assertEqual(search_pub.status_code, 200)
        found = search_pub.json()["items"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["id"], self.pub_mat.pk)
        self.assertEqual(found[0]["ext_label"], "TXT")
        # Folder path must not duplicate group name (folder_path already includes group name)
        self.assertEqual(found[0]["path"], "公共资料 / 公开规范")
        self.assertNotIn("公共资料 / 公共资料", found[0]["path"])

        # Soft-deleted materials never appear in quick-search
        self.pub_mat.deleted_at = timezone.now()
        self.pub_mat.save(update_fields=["deleted_at"])
        after_del = self.client.get(reverse("workspace_quick_search"), {"q": "激光标定"})
        self.assertEqual(after_del.json()["items"], [])

        # Failed processing version must never advertise can_preview=True in quick-search, starred, or recent
        StarredMaterial.objects.create(user=self.member_b, material=self.failed_mat)
        RecentMaterialAccess.objects.create(user=self.member_b, material=self.failed_mat)
        failed_qs = self.client.get(reverse("workspace_quick_search"), {"q": "解析失败"}).json()["items"]
        self.assertEqual(len(failed_qs), 1)
        self.assertFalse(failed_qs[0]["can_preview"])
        self.assertEqual(failed_qs[0]["preview_url"], "")
        failed_preview_href = reverse("preview_material", args=[self.failed_mat.pk])
        starred_html = self.client.get(reverse("workspace_starred")).content.decode()
        recent_html = self.client.get(reverse("workspace_recent")).content.decode()
        self.assertNotIn(failed_preview_href, starred_html)
        self.assertNotIn(failed_preview_href, recent_html)
        self.assertNotIn("card-detail-link", starred_html)
        self.assertNotIn("card-detail-link", recent_html)
        self.assertIn('class="card-actions"', starred_html)
        self.assertIn('class="card-action"', starred_html)
        self.assertIn('class="card-action"', recent_html)

    def test_preview_fragment_json_acl_csp_and_error_paths(self):
        self.client.force_login(self.member_b)
        # Unauthorized private material -> 404 without leaking existence
        denied = self.client.get(reverse("preview_material", args=[self.priv_mat.pk]), {"fragment": "1"})
        self.assertEqual(denied.status_code, 404)

        # Authorized previewable text file -> JSON fragment, zero inline style/on*
        ok_resp = self.client.get(reverse("preview_material", args=[self.pub_mat.pk]), {"fragment": "1"})
        self.assertEqual(ok_resp.status_code, 200)
        self.assertIn("no-store", ok_resp.headers.get("Cache-Control", "").lower())
        payload = ok_resp.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["title"], self.pub_mat.title)
        self.assertIn("laser calibration notes text", payload["html"])
        self.assertNotRegex(payload["html"], r'\sstyle\s*=\s*["\']')
        self.assertNotRegex(payload["html"], r"\son[a-z]+\s*=")

        # Non-previewable extension -> 400 JSON
        unsupported = self.client.get(reverse("preview_material", args=[self.bin_mat.pk]), {"fragment": "1"})
        self.assertEqual(unsupported.status_code, 400)
        self.assertFalse(unsupported.json()["ok"])

        # Failed processing version -> 400 JSON
        failed = self.client.get(reverse("preview_material", args=[self.failed_mat.pk]), {"fragment": "1"})
        self.assertEqual(failed.status_code, 400)
        self.assertFalse(failed.json()["ok"])

    def test_pat_two_step_revoke_confirmation_across_all_four_surfaces(self):
        PersonalAccessToken.create_token(user=self.member_a, name="CLI Key A", scopes=["read"])

        # 1. /account/ (personal_settings)
        self.client.force_login(self.member_a)
        acc_html = self.client.get(reverse("personal_settings")).content.decode()
        self.assertIn("data-confirm-wrap", acc_html)
        self.assertIn("data-confirm-fallback", acc_html)
        self.assertIn("data-confirm-form", acc_html)
        self.assertIn("data-confirm-trigger", acc_html)
        # Account visual highlight active on personal_settings while preserving existing main-nav contract
        self.assertIn('data-route="personal_settings"', acc_html)
        self.assertIn('class="user-identity-link is-current"', acc_html)
        # No rogue autofocus on old_password in personal_settings
        old_pw_match = re.search(r'<input[^>]*name="old_password"[^>]*>', acc_html)
        self.assertIsNotNone(old_pw_match)
        self.assertNotIn("autofocus", old_pw_match.group(0))
        # Password help text wrapped in <div class="field-help">, never <small><ul>
        self.assertNotRegex(acc_html, r"<small[^>]*>\s*<ul")

        # 2. /account/agent-skill/ + strict 1 -> 2 -> 3 install channel order
        skill_html = self.client.get(reverse("agent_skill")).content.decode()
        self.assertIn("data-confirm-wrap", skill_html)
        self.assertIn("data-confirm-fallback", skill_html)
        self.assertIn("data-confirm-form", skill_html)
        self.assertIn("data-confirm-trigger", skill_html)
        c1 = skill_html.index("渠道 1：npx skills")
        c2 = skill_html.index("渠道 2：课题组内网离线安装包")
        c3 = skill_html.index("渠道 3：Claude Code 插件市场")
        self.assertLess(c1, c2)
        self.assertLess(c2, c3)

        # 3 & 4. /manage/users/ list row AND /manage/users/<id>/ edit sidebar
        self.client.force_login(self.admin)
        users_html = self.client.get(reverse("manage_users")).content.decode()
        self.assertIn("data-confirm-wrap", users_html)
        self.assertIn("data-confirm-fallback", users_html)
        self.assertIn("data-confirm-form", users_html)
        self.assertIn("data-confirm-trigger", users_html)

        edit_user_html = self.client.get(reverse("edit_managed_user", args=[self.member_a.pk])).content.decode()
        self.assertIn("data-confirm-wrap", edit_user_html)
        self.assertIn("data-confirm-fallback", edit_user_html)
        self.assertIn("data-confirm-form", edit_user_html)
        self.assertIn("data-confirm-trigger", edit_user_html)
        self.assertEqual(PersonalAccessToken.objects.filter(user=self.member_a, revoked_at__isnull=True).count(), 1)

    def test_cross_page_badges_content_first_detail_and_publications_popover(self):
        StarredMaterial.objects.create(user=self.admin, material=self.bib_only_pub)
        RecentMaterialAccess.objects.create(user=self.admin, material=self.bib_only_pub)
        self.client.force_login(self.admin)

        # Home: BIB badge for fileless publication, unified DOCX badge, sort linked via form=, kbd list & quick preview
        docx_mat, _ = _mk_material(
            title="Unified Badge Word Document",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            folder=self.pub_folder,
            file_name="spec.docx",
            content=b"PK\x03\x04dummy",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        StarredMaterial.objects.create(user=self.admin, material=docx_mat)
        home_html = self.client.get(reverse("home")).content.decode()
        self.assertIn('data-ext="bib"', home_html)
        self.assertIn(">BIB<", home_html)
        self.assertIn('data-ext="docx"', home_html)
        self.assertIn(">DOCX<", home_html)
        self.assertIn('form="home-search-form"', home_html)
        self.assertIn("data-sort-autosubmit", home_html)
        self.assertIn("data-sort-apply", home_html)
        self.assertIn('role="combobox"', home_html)
        self.assertIn('aria-expanded="false"', home_html)
        self.assertIn('aria-controls="cmd-palette-results"', home_html)
        self.assertIn('class="quick-preview-close-form"', home_html)
        self.assertIn("data-kbd-list", home_html)
        self.assertIn("data-quick-preview-scope", home_html)

        # Publications: export popover (no duplicate popovertarget+commandfor) + No-JS fallback + sticky bulk bar + BIB badge
        pub_html = self.client.get(reverse("publications")).content.decode()
        self.assertIn('id="pub-export-popover" popover="auto"', pub_html)
        self.assertNotIn('popovertarget="pub-export-popover"', pub_html)
        self.assertIn('command="toggle-popover" commandfor="pub-export-popover"', pub_html)
        self.assertIn('class="action-disclosure-fallback" data-no-js-only', pub_html)
        self.assertIn("data-pub-bulk-bar data-sticky-bar", pub_html)
        self.assertIn('data-pub-row-copy="gbt"', pub_html)
        self.assertIn('id="pub-cite-menu-shared"', pub_html)
        self.assertIn("#sec-citations", pub_html)
        self.assertNotIn("<pre", pub_html)
        self.assertIn('data-ext="bib"', pub_html)
        self.assertIn(f'详情<span class="visually-hidden"> {self.bib_only_pub.title}</span>', pub_html)

        # Starred & Recent: unified BIB badge & quick-preview scope
        starred_html = self.client.get(reverse("workspace_starred")).content.decode()
        self.assertIn('data-ext="bib"', starred_html)
        self.assertIn("data-quick-preview-scope", starred_html)
        recent_html = self.client.get(reverse("workspace_recent")).content.decode()
        self.assertIn('data-ext="bib"', recent_html)
        self.assertIn("data-quick-preview-scope", recent_html)

        # Detail: preview-section precedes bibliography-section and annotations-section; danger zone isolated
        pub_with_pdf, _ = _mk_material(
            title="Content First Publication",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            folder=self.pub_folder,
            file_name="paper.txt",
            content=b"paper body text",
            record_type=Material.RecordType.PUBLICATION,
        )
        PublicationMetadata.objects.create(
            material=pub_with_pdf,
            authors="Chen, Ming",
            journal_name="Science Robotics",
            publication_year=2026,
        )
        detail_html = self.client.get(reverse("material_detail", args=[pub_with_pdf.pk])).content.decode()
        self.assertLess(detail_html.index('id="preview-section"'), detail_html.index('id="bibliography-section"'))
        self.assertLess(detail_html.index('id="bibliography-section"'), detail_html.index('id="annotations-section"'))
        self.assertIn('class="detail-danger-zone"', detail_html)

        # ACL badges unified across Projects, Project Detail, Directory, and System Status
        projects_html = self.client.get(reverse("projects")).content.decode()
        self.assertIn("acl-badge is-public", projects_html)
        self.assertIn("acl-badge is-private", projects_html)
        proj_detail_html = self.client.get(reverse("project_detail", args=[self.priv_group.pk])).content.decode()
        self.assertIn("acl-badge is-private", proj_detail_html)
        dir_html = self.client.get(
            reverse("folder_browse", args=[self.priv_group.pk, self.priv_folder.pk])
        ).content.decode()
        self.assertIn("acl-badge is-private", dir_html)
        self.assertIn("data-mobile-tree", dir_html)
        sys_html = self.client.get(reverse("system_status")).content.decode()
        self.assertIn("acl-badge is-public", sys_html)
        # Empty preview states use <h2> (no h1->h3 skipped heading)
        self.assertNotIn("<h3>暂无已提取全文</h3>", detail_html)

    def test_css_craft_floor_and_safari_mwg_invariants(self):
        from pathlib import Path

        css_dir = Path(__file__).resolve().parent.parent / "static" / "library" / "css"
        for css_file in sorted(css_dir.glob("*.css")):
            text = css_file.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), 1):
                m = re.search(r"font-size:\s*([0-9.]+)(rem|px)", line)
                if m:
                    val, unit = float(m.group(1)), m.group(2)
                    px = val * 16 if unit == "rem" else val
                    self.assertGreaterEqual(
                        px,
                        12.0,
                        f"{css_file.name}:{lineno} has font-size < 12px: {line.strip()}",
                    )

        app_css = (css_dir / "app.css").read_text(encoding="utf-8")
        search_css = (css_dir / "search.css").read_text(encoding="utf-8")

        # Design tokens: core CSS custom properties declared in app.css
        for token in (
            "--canvas",
            "--surface",
            "--text",
            "--muted",
            "--border",
            "--accent",
            "--focus-ring",
            "--font-sans",
            "--font-mono",
        ):
            self.assertRegex(app_css, rf"{re.escape(token)}\s*:")

        # Focus ring, dark mode, forced-colors, and responsive breakpoint rules exist
        self.assertRegex(app_css, r":focus-visible\s*\{[^}]*outline:\s*[^;}]*var\(--focus-ring\)")
        self.assertRegex(app_css, r"@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)")
        self.assertRegex(app_css, r':root\[data-theme="dark"\]')
        self.assertRegex(app_css, r"@media\s*\(\s*forced-colors\s*:\s*active\s*\)")
        self.assertRegex(app_css, r"@media\s*\(\s*(?:min|max)-width\s*:\s*\d+(?:\.\d+)?(?:rem|px|em)\s*\)")

        # Safari safety: keep [hidden] { display: none !important; } intact and only
        # revert [hidden="until-found"] when JS feature-detects html.has-until-found.
        self.assertRegex(app_css, r"\[hidden\]\s*\{[^}]*display:\s*none\s*!important\s*[;}]")
        self.assertRegex(
            app_css,
            r'html\.has-until-found\s+\[hidden="until-found"\]\s*\{[^}]*display:\s*revert\s*!important\s*[;}]',
        )
        self.assertNotRegex(app_css, r'(?m)^\s*\[hidden="until-found"\]\s*\{')
        # Confirm dialog must retain non-zero padding (not beaten by dialog.confirm-dialog { padding: 0; })
        self.assertRegex(
            app_css,
            r"dialog\.confirm-dialog\s*\{[^}]*padding:\s*(?:var\(--space-[0-9_]+\)|(?!0(?:\s|;|}))[0-9.]+(?:rem|em|px))",
        )
        # Collapsed sidebar sticky bar selector must target :root.has-js[data-sidebar="collapsed"]
        self.assertNotRegex(app_css, r':root\[data-sidebar="collapsed"\]\s+\.has-js')
        self.assertRegex(app_css, r':root\.has-js\[data-sidebar="collapsed"\]')
        # Saved-filter rename/delete actions must keep WCAG AA contrast (never dimmed by opacity < 1)
        self.assertNotRegex(app_css, r"\.preset-chip-action\s*\{[^}]*opacity:\s*0\.")
        self.assertNotRegex(search_css, r"\.preset-chip-action\s*\{[^}]*opacity:\s*0\.")
        # Scrollable table wrappers must trap position:absolute .visually-hidden descendants
        self.assertRegex(app_css, r"\.table-wrap\s*\{[^}]*position:\s*relative\s*[;}]")
        # Sidebar nav-top-block must separate command trigger from navigation groups
        self.assertRegex(
            app_css,
            r"\.nav-top-block\s*\{[^}]*gap:\s*(?:var\(--space-[0-9_]+\)|[0-9.]+(?:rem|em|px))\s*[;}]",
        )

    def test_site_icons_manifest_and_auth_shell_completeness(self):
        # /favicon.ico works unauthenticated and even while must_change_password is active
        fav_resp = self.client.get("/favicon.ico")
        self.assertEqual(fav_resp.status_code, 200)
        self.assertEqual(fav_resp["Content-Type"], "image/x-icon")
        self.assertGreater(len(fav_resp.content), 100)

        login_resp = self.client.get(reverse("login"))
        self.assertEqual(login_resp.status_code, 200)
        login_html = login_resp.content.decode()
        self.assertIn("favicon.svg", login_html)
        self.assertIn("favicon.ico", login_html)
        self.assertIn("apple-touch-icon.png", login_html)
        self.assertIn("site.webmanifest", login_html)
        self.assertIn("og-cover.png", login_html)
        self.assertIn("auth-showcase", login_html)
        self.assertIn("auth-schematic-svg", login_html)
        self.assertIn("login-card", login_html)
        self.assertNotRegex(login_html, r"\sstyle\s*=")
        self.assertNotRegex(login_html, r"\son[a-z]+\s*=")

        # Password-change forced state must still allow /favicon.ico without redirect loop
        self.member_b.account_state.must_change_password = True
        self.member_b.account_state.save(update_fields=["must_change_password"])
        self.client.force_login(self.member_b)
        forced_fav = self.client.get("/favicon.ico")
        self.assertEqual(forced_fav.status_code, 200)
        pw_html = self.client.get(reverse("first_password_change")).content.decode()
        self.assertIn("is-password-layout", pw_html)
        self.assertIn("auth-feature-list", pw_html)
        self.member_b.account_state.must_change_password = False
        self.member_b.account_state.save(update_fields=["must_change_password"])

    def test_acl_image_thumbnails_and_card_covers(self):
        import io

        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (960, 640), color=(34, 84, 209)).save(buf, format="PNG")
        png_bytes = buf.getvalue()

        pub_img, _ = _mk_material(
            title="Public Sensor Spectrum",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            folder=self.pub_folder,
            file_name="spectrum.png",
            content=png_bytes,
        )
        priv_img, _ = _mk_material(
            title="Secret Hardware Photo",
            uploaded_by=self.admin,
            groups=[self.priv_group],
            folder=self.priv_folder,
            file_name="secret_rig.png",
            content=png_bytes,
        )
        failed_img, failed_ver = _mk_material(
            title="Corrupted Image",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            folder=self.pub_folder,
            file_name="broken.png",
            content=png_bytes,
        )
        failed_ver.status = MaterialVersion.Status.FAILED
        failed_ver.save(update_fields=["status"])

        # Unauthenticated redirects to login
        unauth_resp = self.client.get(reverse("material_thumbnail", args=[pub_img.pk]))
        self.assertEqual(unauth_resp.status_code, 302)

        # Member sees public image thumbnail (resized <= 480x300, private cache, ETag 304)
        self.client.force_login(self.member_b)
        thumb_url = reverse("material_thumbnail", args=[pub_img.pk])
        ok_resp = self.client.get(thumb_url)
        self.assertEqual(ok_resp.status_code, 200)
        self.assertIn(ok_resp["Content-Type"], {"image/jpeg", "image/png"})
        self.assertIn("private", ok_resp["Cache-Control"])
        self.assertEqual(ok_resp["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'none'", ok_resp["Content-Security-Policy"])
        with Image.open(io.BytesIO(ok_resp.content)) as resized:
            self.assertLessEqual(resized.width, 480)
            self.assertLessEqual(resized.height, 300)

        etag_resp = self.client.get(thumb_url, HTTP_IF_NONE_MATCH=ok_resp["ETag"])
        self.assertEqual(etag_resp.status_code, 304)

        # ACL 404 existence hiding for unauthorized private image, FAILED version, and non-image
        self.assertEqual(self.client.get(reverse("material_thumbnail", args=[priv_img.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("material_thumbnail", args=[failed_img.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("material_thumbnail", args=[self.pub_mat.pk])).status_code, 404)

        # Home page renders unified card-thumb (1 <img> per photo card, CSS-masked sheet glyph), no thumb for failed
        home_html = self.client.get(reverse("home")).content.decode()
        self.assertNotIn('class="file-badge has-thumb"', home_html)
        self.assertIn('class="card-thumb is-photo"', home_html)
        self.assertIn('class="card-thumb is-sheet"', home_html)
        self.assertEqual(home_html.count(thumb_url), 1)
        self.assertNotIn('<div class="card-thumb-glyph"><svg', home_html)
        self.assertNotIn(reverse("material_thumbnail", args=[failed_img.pk]), home_html)
        self.assertNotIn(reverse("material_thumbnail", args=[priv_img.pk]), home_html)

    def test_decluttered_account_skill_and_admin_progressive_disclosure(self):
        # 1. Agent Skill: full-width PAT composer, borderless code-card, collapsed security redlines
        self.client.force_login(self.member_b)
        skill_html = self.client.get(reverse("agent_skill")).content.decode()
        self.assertIn('class="pat-composer"', skill_html)
        self.assertIn('class="pat-empty-strip"', skill_html)
        self.assertNotIn('class="pat-layout"', skill_html)
        self.assertIn('class="code-card"', skill_html)
        self.assertIn('<details class="skill-safety-disclosure">', skill_html)
        self.assertNotIn('<details class="skill-safety-disclosure" open>', skill_html)

        # 2. Personal Settings: balanced left stack (profile + theme) beside password card
        acc_html = self.client.get(reverse("personal_settings")).content.decode()
        self.assertIn('class="settings-col-stack"', acc_html)
        self.assertIn('class="settings-name-row"', acc_html)
        self.assertIn('class="pat-composer"', acc_html)

        # 3. Admin CRUD pages: full-width table + collapsed create disclosure by default, expanded panel on edit
        self.client.force_login(self.admin)
        for url_name in (
            "manage_users",
            "manage_groups",
            "manage_collections",
            "manage_categories",
            "manage_journals",
        ):
            list_html = self.client.get(reverse(url_name)).content.decode()
            self.assertIn('class="manage-workspace-stack"', list_html, url_name)
            self.assertIn('<details class="manage-create-disclosure">', list_html, url_name)
            self.assertNotIn('class="manage-columns"', list_html, url_name)

        # Edit view opens directly without collapsed disclosure
        edit_user_html = self.client.get(reverse("edit_managed_user", args=[self.member_a.pk])).content.decode()
        self.assertIn("manage-edit-panel", edit_user_html)
        self.assertNotIn("manage-create-disclosure", edit_user_html)
        self.assertIn('class="cell-value"', edit_user_html)

        # Invalid POST auto-opens create disclosure so errors are visible immediately without JS
        err_resp = self.client.post(reverse("manage_users"), {"username": self.member_a.username})
        self.assertEqual(err_resp.status_code, 200)
        self.assertIn('<details class="manage-create-disclosure" open>', err_resp.content.decode())

    def test_publications_slimming_conditional_system_link_and_50pct_reduction(self):
        for i in range(40):
            pub_mat, _ = _mk_material(
                title=f"Slimming Benchmark Paper {i} on Multi-Objective Optimization",
                uploaded_by=self.admin,
                groups=[self.pub_group],
                folder=self.pub_folder,
                record_type=Material.RecordType.PUBLICATION,
                with_file=False,
            )
            PublicationMetadata.objects.create(
                material=pub_mat,
                citation_key=f"slim2026p{i}",
                authors="Zhang, San and Li, Si and Wang, Wu",
                journal_name="IEEE Transactions on Evolutionary Computation",
                publication_year=2025,
                volume="29",
                issue="1",
                pages="100--115",
                doi=f"10.1109/TEVC.2025.{2000 + i}",
            )

        # Ordinary member must NOT see /system/ link or disabled enricher hint
        self.client.force_login(self.member_b)
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=False):
            member_resp = self.client.get(reverse("publications"))
        self.assertEqual(member_resp.status_code, 200)
        member_html = member_resp.content.decode("utf-8")
        self.assertNotIn("/system/", member_html)
        self.assertNotIn("外部补全开关未开启", member_html)
        self.assertNotIn("<pre", member_html)
        self.assertIn("#sec-citations", member_html)
        self.assertIn("data-citations-url=", member_html)
        self.assertLessEqual(len(member_resp.content), 132_944)

        # Staff user sees /system/ link when enricher disabled
        self.client.force_login(self.admin)
        with override_settings(ENABLE_EXTERNAL_METADATA_ENRICHER=False):
            staff_resp = self.client.get(reverse("publications"))
        self.assertEqual(staff_resp.status_code, 200)
        staff_html = staff_resp.content.decode("utf-8")
        self.assertIn("/system/", staff_html)
        self.assertLessEqual(len(staff_resp.content), 132_944)

    def test_directory_home_stats_workbench_and_manage_tags_pagination(self):
        from ..models import FolderTemplate, GroupMembership

        # 1. Directory: single primary upload button + collapsible upload disclosure; template governance collapsed when missing==0
        GroupMembership.objects.update_or_create(
            user=self.member_a,
            group=self.priv_group,
            defaults={"role": GroupMembership.Role.MANAGER},
        )
        FolderTemplate.objects.create(
            name="Standard Deliverable Template",
            group=self.priv_group,
            is_active=True,
            structure_json=[{"name": "Papers", "required": True}],
        )
        self.client.force_login(self.member_a)
        dir_url = reverse("folder_root", args=[self.priv_group.pk])
        dir_html = self.client.get(dir_url).content.decode("utf-8")
        self.assertIn("批量选择上传", dir_html)
        self.assertIn("data-dir-pick-files", dir_html)
        self.assertIn("data-dir-pick-folder", dir_html)
        self.assertIn('<details class="manage-panel template-governance-card template-governance-disclosure"', dir_html)
        self.assertNotIn('template-governance-disclosure" open', dir_html)
        # Apply template -> missing=0 -> remains collapsed; preview opens it
        tpl = FolderTemplate.objects.get(name="Standard Deliverable Template")
        dir_preview_html = self.client.get(dir_url, {"preview_template_id": str(tpl.pk)}).content.decode("utf-8")
        self.assertIn('template-governance-disclosure" open', dir_preview_html)

        # 2. Home: 11 publication filters nested inside .advanced-filters-sub, auto-opened when active
        home_default = self.client.get(reverse("home")).content.decode("utf-8")
        self.assertIn('<details class="advanced-filters-sub"', home_default)
        self.assertNotIn('<details class="advanced-filters-sub" open', home_default)
        home_pub_filtered = self.client.get(reverse("home"), {"doi": "10.1000/test"}).content.decode("utf-8")
        self.assertIn('<details class="advanced-filters-sub" open', home_pub_filtered)

        # 3. Stats: 打包结题汇编 header link carries group, year_from, year_to
        self.client.force_login(self.admin)
        stats_html = self.client.get(
            reverse("research_stats"),
            {"group": str(self.pub_group.pk), "year_from": "2022", "year_to": "2026"},
        ).content.decode("utf-8")
        self.assertIn("打包结题汇编", stats_html)
        compile_base = reverse("publications_compile")
        self.assertRegex(
            stats_html,
            rf'{re.escape(compile_base)}\?[^"]*group={self.pub_group.pk}[^"]*year_from=2022[^"]*year_to=2026',
        )

        # 4. Workbench: unassigned-reviews card header links to filtered review queue & bulk triage
        in_rev, _ = _mk_material(
            title="Pending Unassigned Review Item",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            folder=self.pub_folder,
        )
        in_rev.lifecycle_status = Material.LifecycleStatus.IN_REVIEW
        in_rev.save(update_fields=["lifecycle_status"])
        wb_html = self.client.get(reverse("workbench")).content.decode("utf-8")
        self.assertIn("待审筛选队列", wb_html)
        self.assertIn("lifecycle_status=in_review", wb_html)
        self.assertIn("批量指派 / 整理", wb_html)

        # 5. /manage/tags/ pagination with 150 tags (50/page) preserving q search param
        for idx in range(150):
            tag_mat, _ = _mk_material(
                title=f"Tagged Doc {idx}",
                uploaded_by=self.admin,
                groups=[self.pub_group],
                folder=self.pub_folder,
                with_file=False,
            )
            tag_mat.tags = f"BatchTag{idx:03d}"
            tag_mat.save(update_fields=["tags"])

        tags_url = reverse("manage_tags")
        p1_resp = self.client.get(tags_url)
        self.assertEqual(p1_resp.status_code, 200)
        self.assertEqual(p1_resp.context["page_obj"].paginator.count, 150)
        self.assertEqual(len(p1_resp.context["tags"]), 50)
        p1_html = p1_resp.content.decode("utf-8")
        self.assertIn("共 150 个在用标签", p1_html)
        self.assertIn("第 1 / 3 页", p1_html)
        self.assertIn("?page=2", p1_html)

        p3_resp = self.client.get(tags_url, {"page": "3"})
        self.assertEqual(p3_resp.status_code, 200)
        self.assertEqual(len(p3_resp.context["tags"]), 50)
        self.assertIn("第 3 / 3 页", p3_resp.content.decode("utf-8"))

        q_resp = self.client.get(tags_url, {"q": "BatchTag0", "page": "2"})
        self.assertEqual(q_resp.status_code, 200)
        q_html = q_resp.content.decode("utf-8")
        self.assertEqual(q_resp.context["page_obj"].paginator.count, 100)
        self.assertIn("q=BatchTag0&amp;page=1", q_html)

    def test_density_preference_ajax_json_and_nojs_redirect(self):
        self.client.force_login(self.member_a)
        settings_url = reverse("personal_settings")

        # AJAX density toggle returns 200 JSON + cookie without queueing flash message
        ajax_resp = self.client.post(
            settings_url,
            {"section": "density", "density": "compact", "next": settings_url},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(ajax_resp.status_code, 200)
        self.assertEqual(ajax_resp.json(), {"ok": True, "density": "compact"})
        self.assertEqual(ajax_resp.cookies["teaminfo_density"].value, "compact")

        # No-JS POST redirects cleanly and blocks external next URLs
        nojs_resp = self.client.post(
            settings_url,
            {"section": "density", "density": "default", "next": "https://evil.example/phish"},
        )
        self.assertEqual(nojs_resp.status_code, 302)
        self.assertEqual(nojs_resp["Location"], settings_url)
        self.assertEqual(nojs_resp.cookies["teaminfo_density"].value, "default")

    def test_workspace_recent_resume_badge_for_draft_pdf_and_no_team_access_leak(self):
        draft_pdf, _ = _mk_material(
            title="Draft Reading Resume Paper",
            uploaded_by=self.member_a,
            groups=[self.pub_group],
            file_name="draft_resume.pdf",
            content=b"%PDF-1.4\n%fake\n",
            content_type="application/pdf",
        )
        draft_pdf.lifecycle_status = Material.LifecycleStatus.DRAFT
        draft_pdf.save(update_fields=["lifecycle_status"])
        RecentMaterialAccess.objects.update_or_create(
            user=self.member_a,
            material=draft_pdf,
            defaults={"last_page": 5, "last_version": draft_pdf.current_version},
        )

        teammate_pdf, _ = _mk_material(
            title="Teammate Approved PDF",
            uploaded_by=self.admin,
            groups=[self.pub_group],
            file_name="teammate.pdf",
            content=b"%PDF-1.4\n%fake2\n",
            content_type="application/pdf",
        )
        teammate_pdf.lifecycle_status = Material.LifecycleStatus.APPROVED
        teammate_pdf.save(update_fields=["lifecycle_status"])
        RecentMaterialAccess.objects.update_or_create(
            user=self.admin,
            material=teammate_pdf,
            defaults={"last_page": 7, "last_version": teammate_pdf.current_version},
        )

        self.client.force_login(self.member_a)
        personal_html = self.client.get(reverse("workspace_recent"), {"tab": "personal"}).content.decode("utf-8")
        self.assertIn("Draft Reading Resume Paper", personal_html)
        self.assertIn(f'data-resume-material-id="{draft_pdf.pk}"', personal_html)
        self.assertIn("读至第 5 页 · 续读", personal_html)

        team_html = self.client.get(reverse("workspace_recent"), {"tab": "team"}).content.decode("utf-8")
        self.assertIn("Teammate Approved PDF", team_html)
        self.assertNotIn(f'data-resume-material-id="{teammate_pdf.pk}"', team_html)
        self.assertNotIn("data-resume-link", team_html)
