from pathlib import Path
import re
import tempfile

from django.contrib.auth import get_user_model
from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse

from library.models import UserAccountState
from library.services.guide import (
    GUIDE_CHAPTERS,
    GuideChapter,
    get_chapter_or_404,
    render_guide_chapter,
    search_guide,
)

User = get_user_model()


class LabGuideTests(TestCase):
    def setUp(self):
        super().setUp()
        self.member = User.objects.create_user(username="guide_member", password="Password123!")
        UserAccountState.objects.update_or_create(user=self.member, defaults={"must_change_password": False})
        self.staff = User.objects.create_user(username="guide_staff", password="Password123!", is_staff=True)
        UserAccountState.objects.update_or_create(user=self.staff, defaults={"must_change_password": False})

    def test_guide_requires_login_and_password_change(self):
        for url in (reverse("user_guide"), reverse("user_guide_chapter", args=["agent-skills"])):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login/", resp["Location"])

        UserAccountState.objects.filter(user=self.member).update(must_change_password=True)
        self.client.force_login(self.member)
        resp = self.client.get(reverse("user_guide"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/password/change/", resp["Location"])

    def test_all_guide_chapters_render_with_strict_csp_single_h1_and_valid_links(self):
        self.client.force_login(self.member)
        for chapter in GUIDE_CHAPTERS:
            url = (
                reverse("user_guide")
                if chapter.slug == "overview"
                else reverse("user_guide_chapter", args=[chapter.slug])
            )
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Chapter {chapter.slug} failed")
            self.assertIn("script-src 'self' 'nonce-", resp.headers.get("Content-Security-Policy", ""))
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")

            html = resp.content.decode("utf-8")
            main_match = re.search(r'<main id="main-content"[^>]*>(.*?)</main>', html, flags=re.S)
            self.assertIsNotNone(main_match)
            main_html = main_match.group(1)
            self.assertEqual(len(re.findall(r"<h1\b", main_html)), 1, f"Expected single h1 on {chapter.slug}")

            nav_match = re.search(r'<nav class="main-nav"[^>]*>(.*?)</nav>', html, flags=re.S)
            self.assertIsNotNone(nav_match)
            self.assertEqual(nav_match.group(1).count('aria-current="page"'), 1)

            self.assertIsNone(re.search(r'\sstyle\s*=\s*["\']', html, flags=re.I))
            self.assertIsNone(re.search(r'\son[a-z]+\s*=\s*["\']', html, flags=re.I))

            prose_match = re.search(
                r'<div class="guide-prose">(.*?)</div>\s*(?:<nav|</article>)', main_html, flags=re.S
            )
            self.assertIsNotNone(prose_match)
            prose_html = prose_match.group(1)
            self.assertIsNone(
                re.search(r'href="[^"]*\.md(?:#[^"]*)?"', prose_html),
                f"Unrewritten .md href found in {chapter.slug}",
            )

            if "<table" in prose_html:
                self.assertIn('class="guide-table-wrap" tabindex="0" role="region"', prose_html)
                self.assertIn('<th scope="col"', prose_html)
            if "<pre" in prose_html:
                self.assertIn('<pre tabindex="0"', prose_html)
                self.assertIn('command="--guide-copy"', prose_html)
                self.assertIn("guide-copy-status", prose_html)

    def test_guide_unknown_slug_returns_404(self):
        self.client.force_login(self.member)
        for bad_slug in ("does-not-exist", "readme", "secrets"):
            resp = self.client.get(reverse("user_guide_chapter", args=[bad_slug]))
            self.assertEqual(resp.status_code, 404)

    def test_guide_chapter_links_and_cross_links(self):
        self.client.force_login(self.member)
        overview_html = self.client.get(reverse("user_guide")).content.decode("utf-8")
        self.assertIn('href="/guide/quick-start/"', overview_html)
        self.assertIn('href="/guide/agent-skills/"', overview_html)
        self.assertIn('class="guide-hub-grid"', overview_html)
        self.assertIn('name="q"', overview_html)

        agent_guide_html = self.client.get(reverse("user_guide_chapter", args=["agent-skills"])).content.decode("utf-8")
        self.assertIn('href="/account/agent-skill/"', agent_guide_html)
        self.assertIn("teaminfo_cli.py", agent_guide_html)
        self.assertIn("bundle.tar.gz", agent_guide_html)
        self.assertIn("guide-callout--danger", agent_guide_html)
        self.assertIn("guide-callout--example", agent_guide_html)
        self.assertIn("guide-heading-anchor", agent_guide_html)

        agent_page_html = self.client.get(reverse("agent_skill")).content.decode("utf-8")
        self.assertIn('href="/guide/agent-skills/"', agent_page_html)

    def test_guide_contextual_entry_points_and_footer(self):
        self.client.force_login(self.member)
        for route, expected_href in (
            (reverse("home"), "/guide/"),
            (reverse("upload"), "/guide/upload-and-folders/"),
            (reverse("publications"), "/guide/publications-and-collab/"),
        ):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200)
            self.assertIn(f'href="{expected_href}"', resp.content.decode("utf-8"))

        self.client.force_login(self.staff)
        manage_resp = self.client.get(reverse("management_home"))
        self.assertEqual(manage_resp.status_code, 200)
        self.assertIn('href="/guide/admin-and-faq/"', manage_resp.content.decode("utf-8"))

    def test_guide_search_finds_sections_and_escapes_html(self):
        self.client.force_login(self.member)
        hits = search_guide("BibTeX")
        self.assertTrue(hits)
        self.assertTrue(any(hit.chapter.slug == "publications-and-collab" for hit in hits))

        resp = self.client.get(reverse("user_guide"), {"q": "BibTeX"})
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn('<mark class="guide-hl">', html)
        self.assertIn("/guide/publications-and-collab/#sec-", html)

        xss_resp = self.client.get(reverse("user_guide"), {"q": "<script>alert(1)</script>"})
        self.assertEqual(xss_resp.status_code, 200)
        xss_html = xss_resp.content.decode("utf-8")
        self.assertNotIn("<script>alert(1)</script>", xss_html)
        self.assertIn("未找到", xss_html)

    def test_guide_renderer_sanitizes_untrusted_html(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            guide_dir = Path(tmp_dir) / "docs" / "guide"
            guide_dir.mkdir(parents=True)
            sample = guide_dir / "sample.md"
            sample.write_text(
                "# 安全测试\n\n## 第一节\n\n<script>alert(1)</script>\n\n"
                "[恶意链接](javascript:alert(1))\n\n[站内链接](01-quick-start.md)\n\n"
                "<img src=x onerror=alert(2)>\n\n> **提示**：安全提示内容。\n",
                encoding="utf-8",
            )
            fake_chapter = GuideChapter(
                slug="xss-check",
                filename="sample.md",
                title="安全测试",
                short_title="安全测试",
                summary="验证过滤",
                audience="测试",
            )
            with override_settings(BASE_DIR=Path(tmp_dir)):
                rendered = render_guide_chapter(fake_chapter)
                html = str(rendered.html)
                self.assertNotIn("<script", html)
                self.assertNotIn("alert(1)", html)
                self.assertNotIn("javascript:", html)
                self.assertNotIn("onerror", html)
                self.assertIn('id="sec-1"', html)
                self.assertIn('tabindex="-1"', html)
                self.assertIn('href="/guide/quick-start/"', html)
                self.assertIn("guide-callout--info", html)
                self.assertEqual(len(rendered.toc), 1)
                self.assertEqual(rendered.toc[0].anchor, "sec-1")
                self.assertGreaterEqual(rendered.reading_minutes, 1)

    def test_get_chapter_or_404_resolves_default_overview(self):
        self.assertEqual(get_chapter_or_404(None).slug, "overview")
        self.assertEqual(get_chapter_or_404("agent-skills").slug, "agent-skills")
        with self.assertRaises(Http404):
            get_chapter_or_404("nonexistent")
