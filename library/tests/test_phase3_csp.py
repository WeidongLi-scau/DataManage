from html.parser import HTMLParser
from pathlib import Path
import re
import tempfile
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.views.defaults import permission_denied

from library.middleware import StrictCSPMiddleware
from library.models import ArchiveGroup, Folder, Material, MaterialVersion
from library.services.preview import PreviewRateLimitError
from library.views.system import server_error

User = get_user_model()
BASE_DIR = Path(__file__).resolve().parent.parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"
NGINX_CONF_PATH = BASE_DIR / "deploy" / "nginx.conf"

_DJANGO_TAG_RE = re.compile(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", re.S)


class _TemplateAuditParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.events: list[tuple[str, str, str]] = []
        self.inline_styles: list[tuple[str, str]] = []
        self.js_uris: list[tuple[str, str, str]] = []
        self.style_tags: list[dict[str, str | None]] = []
        self.script_tags: list[dict[str, str | None]] = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        tag_lower = tag.lower()
        for name, value in attrs:
            lname = (name or "").lower()
            val = value or ""
            if re.fullmatch(r"on[a-z]+", lname):
                self.events.append((tag_lower, lname, val))
            if lname == "style":
                self.inline_styles.append((tag_lower, val))
            if lname in {"href", "src", "action", "formaction"} and val.strip().lower().startswith("javascript:"):
                self.js_uris.append((tag_lower, lname, val))
        if tag_lower == "style":
            self.style_tags.append(attr_map)
        elif tag_lower == "script":
            self.script_tags.append(attr_map)


def _expand_nginx_snippets(conf_text: str) -> str:
    snippets_dir = BASE_DIR / "deploy" / "snippets"

    def _replace(match: re.Match[str]) -> str:
        snippet_name = match.group(1)
        snippet_path = snippets_dir / snippet_name
        if snippet_path.is_file():
            return _expand_nginx_snippets(snippet_path.read_text(encoding="utf-8"))
        return match.group(0)

    return re.sub(r"include\s+/etc/nginx/snippets/([A-Za-z0-9_.-]+\.conf)\s*;", _replace, conf_text)


def _extract_nginx_location_blocks(conf_text: str) -> dict[str, str]:
    blocks: dict[str, str] = {}
    pattern = re.compile(r"location\s+((?:[^{}\n]|\{\d+(?:,\d*)?\})+?)\s+\{")
    for match in pattern.finditer(conf_text):
        key = " ".join(match.group(1).split())
        idx = match.end()
        depth = 1
        quote: str | None = None
        while idx < len(conf_text) and depth > 0:
            ch = conf_text[idx]
            if quote is not None:
                if ch == "\\" and idx + 1 < len(conf_text):
                    idx += 2
                    continue
                if ch == quote:
                    quote = None
            else:
                if ch in ("'", '"'):
                    quote = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
            idx += 1
        blocks[key] = conf_text[match.end() : idx - 1]
    return blocks


class TemplateCSPStaticHygieneTests(TestCase):
    def test_all_templates_have_zero_inline_handlers_and_zero_inline_style_attrs(self):
        template_files = sorted(TEMPLATES_DIR.rglob("*.html"))
        self.assertGreaterEqual(len(template_files), 40)

        for path in template_files:
            raw = path.read_text(encoding="utf-8")
            # Strip Django template comments first, then check raw template tags with attributes intact
            stripped_comments = re.sub(r"\{#.*?#\}", "", raw, flags=re.S)
            # Replace Django template expressions inside attribute values while keeping nonce placeholders recognizable
            sanitized = re.sub(r"\{%.*?%\}", "", stripped_comments, flags=re.S)
            parser = _TemplateAuditParser()
            parser.feed(sanitized)
            parser.close()

            rel = path.relative_to(BASE_DIR).as_posix()
            self.assertEqual(parser.events, [], f"Inline event handler(s) in {rel}: {parser.events}")
            self.assertEqual(parser.inline_styles, [], f"Inline style= attribute(s) in {rel}: {parser.inline_styles}")
            self.assertEqual(parser.js_uris, [], f"javascript: URI(s) in {rel}: {parser.js_uris}")

            for style_attrs in parser.style_tags:
                self.assertEqual(
                    rel,
                    "templates/500.html",
                    f"Unexpected <style> block outside 500.html in {rel}",
                )
                self.assertIn("nonce", style_attrs, f"<style> missing nonce in {rel}")
                self.assertIn("csp_nonce", style_attrs.get("nonce") or "", f"<style> nonce missing csp_nonce in {rel}")

            for script_attrs in parser.script_tags:
                if "src" in script_attrs:
                    continue
                if (script_attrs.get("type") or "").strip().lower() == "application/json":
                    continue
                self.assertIn("nonce", script_attrs, f"Inline <script> missing nonce in {rel}")
                self.assertIn(
                    "request.csp_nonce",
                    script_attrs.get("nonce") or "",
                    f"Inline <script> nonce must bind request.csp_nonce in {rel}",
                )

    def test_all_js_files_have_zero_inline_style_writes(self):
        js_dir = BASE_DIR / "library" / "static" / "library" / "js"
        vendor_wrappers = [
            BASE_DIR / "library" / "static" / "library" / "vendor" / "pdfjs" / "teaminfo-pdf-viewer.mjs",
            BASE_DIR / "library" / "static" / "library" / "vendor" / "katex" / "katex-render.js",
            BASE_DIR / "library" / "static" / "library" / "vendor" / "mermaid" / "mermaid-frame.js",
        ]
        app_js_files = sorted(js_dir.glob("*.js"))
        self.assertGreaterEqual(len(app_js_files), 8)
        for wrapper in vendor_wrappers:
            self.assertTrue(wrapper.is_file(), f"Missing vendor wrapper script: {wrapper}")
        js_files = [*app_js_files, *vendor_wrappers]
        string_or_comment_re = re.compile(
            r'("(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\])*`)|//[^\n]*|/\*[\s\S]*?\*/'
        )
        forbidden_patterns = (
            ("element .style.*", re.compile(r"\.style\b")),
            ("setAttribute('style', ...)", re.compile(r"\.setAttribute\s*\(\s*['\"]style['\"]")),
            (".cssText", re.compile(r"\.cssText\b")),
        )
        violations: list[str] = []
        for path in js_files:
            rel = path.relative_to(BASE_DIR).as_posix()
            raw = path.read_text(encoding="utf-8")
            stripped = string_or_comment_re.sub(
                lambda m: m.group(1) if m.group(1) is not None else "\n" * m.group(0).count("\n"),
                raw,
            )
            for lineno, line in enumerate(stripped.splitlines(), start=1):
                for label, pattern in forbidden_patterns:
                    if pattern.search(line):
                        violations.append(f"{rel}:{lineno} ({label}): {line.strip()}")
        self.assertEqual(violations, [], f"Forbidden inline style writes in JS: {violations}")


class StrictCSPMiddlewareAndHeadersTests(TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._media_override = override_settings(MEDIA_ROOT=Path(self._tmp_dir.name))
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)

        self.staff = User.objects.create_user(
            username="csp_staff", password="Password123!", is_staff=True, is_superuser=True
        )
        self.member = User.objects.create_user(username="csp_member", password="Password123!")
        self.group = ArchiveGroup.objects.create(name="CSP测试项目组", is_active=True)
        self.group.members.add(self.staff, self.member)
        self.folder = Folder.objects.create(group=self.group, name="实验数据")

        self.pdf_mat = Material.objects.create(
            title="CSP测试PDF",
            uploaded_by=self.staff,
            folder=self.folder,
        )
        self.pdf_mat.groups.add(self.group)
        self.pdf_ver = MaterialVersion.objects.create(
            material=self.pdf_mat,
            version_number=1,
            original_file=SimpleUploadedFile("sample.pdf", b"%PDF-1.4\n%test\n", content_type="application/pdf"),
            original_name="sample.pdf",
            extension=".pdf",
            file_size=15,
            status=MaterialVersion.Status.READY,
            created_by=self.staff,
        )
        self.pdf_mat.current_version = self.pdf_ver
        self.pdf_mat.save(update_fields=["current_version"])

        self.md_mat = Material.objects.create(
            title="CSP测试Markdown",
            uploaded_by=self.staff,
            folder=self.folder,
        )
        self.md_mat.groups.add(self.group)
        self.md_ver = MaterialVersion.objects.create(
            material=self.md_mat,
            version_number=1,
            original_file=SimpleUploadedFile("notes.md", b"# Heading\n\nBody text.\n", content_type="text/markdown"),
            original_name="notes.md",
            extension=".md",
            file_size=22,
            status=MaterialVersion.Status.READY,
            created_by=self.staff,
        )
        self.md_mat.current_version = self.md_ver
        self.md_mat.save(update_fields=["current_version"])

    def _assert_security_headers(self, response):
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        self.assertEqual(response["Permissions-Policy"], "camera=(), microphone=(), geolocation=()")
        self.assertEqual(response["Cross-Origin-Opener-Policy"], "same-origin")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")

    def _assert_strict_csp(self, response, *, allow_nonce_style=False):
        csp = response["Content-Security-Policy"]
        self.assertIn("default-src 'self'", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("form-action 'self'", csp)
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertNotIn("'unsafe-inline'", csp)
        self.assertNotIn("'unsafe-eval'", csp)

        script_match = re.search(r"script-src 'self' 'nonce-([^']+)'", csp)
        self.assertIsNotNone(script_match, f"Missing script-src nonce in CSP: {csp}")
        nonce = script_match.group(1)
        self.assertGreaterEqual(len(nonce), 16)

        if allow_nonce_style:
            self.assertIn(f"style-src 'self' 'nonce-{nonce}'", csp)
        else:
            self.assertIn("style-src 'self';", csp)
            self.assertNotIn("style-src 'self' 'nonce-", csp)
        return nonce

    def test_anonymous_and_authenticated_routes_emit_strict_csp_and_unique_nonces(self):
        anon_resp_1 = self.client.get(reverse("login"))
        anon_resp_2 = self.client.get(reverse("login"))
        self.assertEqual(anon_resp_1.status_code, 200)
        self.assertEqual(anon_resp_2.status_code, 200)
        self._assert_security_headers(anon_resp_1)
        nonce_1 = self._assert_strict_csp(anon_resp_1)
        nonce_2 = self._assert_strict_csp(anon_resp_2)
        self.assertNotEqual(nonce_1, nonce_2)
        self.assertIn(f'<script nonce="{nonce_1}">', anon_resp_1.content.decode())

        self.client.force_login(self.staff)
        routes = [
            reverse("home"),
            reverse("projects"),
            reverse("project_detail", args=[self.group.pk]),
            reverse("folder_browse", args=[self.group.pk, self.folder.pk]),
            reverse("upload"),
            reverse("publications"),
            reverse("workspace_starred"),
            reverse("workspace_recent"),
            reverse("personal_settings"),
            reverse("agent_skill"),
            reverse("management_home"),
            reverse("manage_audit"),
            reverse("system_status"),
            reverse("recycle_bin"),
            reverse("material_detail", args=[self.pdf_mat.pk]),
            reverse("edit_material", args=[self.pdf_mat.pk]),
            reverse("preview_material", args=[self.pdf_mat.pk]),
        ]
        seen_nonces = set()
        for url in routes:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Unexpected status on {url}: {resp.status_code}")
            self._assert_security_headers(resp)
            nonce = self._assert_strict_csp(resp)
            self.assertNotIn(nonce, seen_nonces)
            seen_nonces.add(nonce)
            self.assertIn(f'<script nonce="{nonce}">', resp.content.decode())

    def test_admin_login_and_dashboard_render_under_strict_csp(self):
        anon_admin = self.client.get("/admin/login/")
        self.assertEqual(anon_admin.status_code, 200)
        self._assert_security_headers(anon_admin)
        self._assert_strict_csp(anon_admin)

        self.client.force_login(self.staff)
        admin_index = self.client.get("/admin/")
        self.assertEqual(admin_index.status_code, 200)
        self._assert_security_headers(admin_index)
        self._assert_strict_csp(admin_index)

    def test_preview_content_preserves_stricter_sandbox_csp(self):
        sandbox_csp = "default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'"
        self.client.force_login(self.staff)
        for mat in (self.pdf_mat, self.md_mat):
            resp = self.client.get(reverse("preview_content", args=[mat.pk]))
            self.assertEqual(resp.status_code, 200)
            self._assert_security_headers(resp)
            self.assertEqual(resp["Content-Security-Policy"], sandbox_csp)
            if getattr(resp, "streaming", False):
                b"".join(resp.streaming_content)

        pdf_url = reverse("preview_content", args=[self.pdf_mat.pk])
        full_pdf = self.client.get(pdf_url)
        self.assertEqual(full_pdf.status_code, 200)
        etag = full_pdf["ETag"]
        if getattr(full_pdf, "streaming", False):
            b"".join(full_pdf.streaming_content)

        resp_304 = self.client.get(pdf_url, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(resp_304.status_code, 304)
        self._assert_security_headers(resp_304)
        self.assertEqual(resp_304["Content-Security-Policy"], sandbox_csp)

        resp_416 = self.client.get(pdf_url, HTTP_RANGE="bytes=999999-1000000")
        self.assertEqual(resp_416.status_code, 416)
        self._assert_security_headers(resp_416)
        self.assertEqual(resp_416["Content-Security-Policy"], sandbox_csp)

        with patch("library.views.files.check_preview_rate_limit", side_effect=PreviewRateLimitError("rate limited")):
            resp_429 = self.client.get(pdf_url)
        self.assertEqual(resp_429.status_code, 429)
        self._assert_security_headers(resp_429)
        self.assertEqual(resp_429["Content-Security-Policy"], sandbox_csp)

    def test_error_pages_403_404_500_under_debug_false_and_strict_csp(self):
        import config.urls as root_urls

        self.assertEqual(root_urls.handler500, "library.views.system.server_error")

        with override_settings(DEBUG=False, ALLOWED_HOSTS=["testserver"]):
            client = Client(raise_request_exception=False)
            resp_404 = client.get("/missing-route-for-csp-check/")
            self.assertEqual(resp_404.status_code, 404)
            self._assert_security_headers(resp_404)
            self._assert_strict_csp(resp_404)

            rf = RequestFactory()
            req_403 = rf.get("/forbidden/")
            resp_403 = StrictCSPMiddleware(lambda r: permission_denied(r, Exception("forbidden")))(req_403)
            self.assertEqual(resp_403.status_code, 403)
            self._assert_security_headers(resp_403)
            self._assert_strict_csp(resp_403)

            req_500 = rf.get("/boom/")
            resp_500 = StrictCSPMiddleware(lambda r: server_error(r))(req_500)
            self.assertEqual(resp_500.status_code, 500)
            self._assert_security_headers(resp_500)
            nonce = self._assert_strict_csp(resp_500, allow_nonce_style=True)
            html = resp_500.content.decode()
            self.assertIn(f'<style nonce="{nonce}">', html)
            self.assertIn("服务暂时遇到问题", html)
            self.assertNotIn("/static/", html)

            rendered_empty = render_to_string("500.html", {})
            self.assertIn("服务暂时遇到问题", rendered_empty)
            self.assertNotIn("/static/", rendered_empty)

    def test_nginx_conf_headers_aligned_across_static_internal_and_proxied_locations(self):
        import json

        raw_conf_text = NGINX_CONF_PATH.read_text(encoding="utf-8")
        conf_text = _expand_nginx_snippets(raw_conf_text)
        blocks = _extract_nginx_location_blocks(conf_text)

        immutable_static_loc = (
            r'~ "^/static/(.+\.[0-9a-f]{12}\.(?:css|js|mjs|wasm|woff2?|ttf|eot|svg|png|ico|webmanifest))$"'
        )
        proxied_locations = {
            "/",
            "= /login/",
            "= /password/change/",
            "= /account/",
            "= /account/agent-skill/",
            "^~ /admin/",
            "^~ /api/v1/",
        }
        expected_locations = [
            "/static/",
            immutable_static_loc,
            "/internal-files/",
            "/",
            "= /login/",
            "= /password/change/",
            "= /account/",
            "= /account/agent-skill/",
            "^~ /admin/",
            "^~ /api/v1/",
        ]
        required_headers = [
            'add_header X-Content-Type-Options "nosniff" always;',
            'add_header X-Frame-Options "SAMEORIGIN" always;',
            'add_header Referrer-Policy "same-origin" always;',
            'add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;',
            'add_header Cross-Origin-Opener-Policy "same-origin" always;',
        ]
        proxied_hide_headers = [
            "proxy_hide_header X-Content-Type-Options;",
            "proxy_hide_header X-Frame-Options;",
            "proxy_hide_header Referrer-Policy;",
            "proxy_hide_header Permissions-Policy;",
            "proxy_hide_header Cross-Origin-Opener-Policy;",
        ]

        self.assertIn("upstream teaminfo_web", conf_text)
        self.assertIn("keepalive", conf_text)
        self.assertIn("server_tokens off;", conf_text)
        self.assertIn("limit_req_zone $binary_remote_addr zone=api_limit:10m rate=120r/m;", conf_text)
        self.assertIn("text/csv", conf_text)
        self.assertIn("application/x-bibtex", conf_text)
        self.assertIn("application/javascript mjs;", conf_text)

        for loc in expected_locations:
            self.assertIn(loc, blocks, f"Missing Nginx location block: {loc}")
            body = blocks[loc]
            for directive in required_headers:
                self.assertIn(directive, body, f"Location {loc} missing directive: {directive}")
            if loc in proxied_locations:
                for hide in proxied_hide_headers:
                    self.assertIn(hide, body, f"Proxied location {loc} missing: {hide}")
                self.assertNotIn(
                    "proxy_hide_header Content-Security-Policy",
                    body,
                    f"Proxied location {loc} must pass through Django's nonce CSP",
                )
                self.assertIn("proxy_pass http://teaminfo_web;", body, f"Proxied location {loc} must use teaminfo_web")
                self.assertIn("proxy_http_version 1.1;", body, f"Proxied location {loc} must set HTTP/1.1")
                self.assertIn('proxy_set_header Connection "";', body, f"Proxied location {loc} must clear Connection")

        immutable_body = blocks[immutable_static_loc]
        self.assertIn("alias /srv/static/$1;", immutable_body)
        self.assertIn("expires 1y;", immutable_body)
        self.assertIn('add_header Cache-Control "public, max-age=31536000, immutable" always;', immutable_body)

        skill_body = blocks["= /account/agent-skill/"]
        self.assertIn("limit_req zone=account_limit burst=5 nodelay;", skill_body)

        api_body = blocks["^~ /api/v1/"]
        self.assertIn("limit_req zone=api_limit burst=40 nodelay;", api_body)
        self.assertIn("error_page 429 @api_429;", api_body)
        self.assertIn("proxy_request_buffering off;", api_body)

        self.assertIn("@api_429", blocks)
        api_rate_body = blocks["@api_429"]
        for directive in required_headers:
            self.assertIn(directive, api_rate_body)
        self.assertIn('default_type "application/json; charset=utf-8";', api_rate_body)
        self.assertIn('add_header Retry-After "60" always;', api_rate_body)
        self.assertIn('add_header Cache-Control "private, no-store" always;', api_rate_body)
        api_json_match = re.search(r"return\s+429\s+'([^']+)';", api_rate_body, flags=re.S)
        self.assertIsNotNone(api_json_match, "@api_429 must return inline JSON 429 payload")
        api_429_payload = json.loads(api_json_match.group(1))
        self.assertEqual(api_429_payload["error"]["code"], "RATE_LIMITED")

        internal_body = blocks["/internal-files/"]
        self.assertIn("internal;", internal_body)
        self.assertNotIn("add_header Cache-Control", internal_body)
        self.assertIn(
            "add_header Content-Security-Policy \"default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'\" always;",
            internal_body,
        )
        self.assertEqual(settings.SECURE_REFERRER_POLICY, "same-origin")
        self.assertEqual(settings.SECURE_CROSS_ORIGIN_OPENER_POLICY, "same-origin")

        # Op 10: POST-only rate limiting, non-sensitive timing log, and Strict-CSP 429 handler
        self.assertIn("map $request_method $limit_post_key", conf_text)
        self.assertIn("POST    $binary_remote_addr;", conf_text)
        self.assertIn("limit_req_zone $limit_post_key zone=login_limit:10m rate=10r/m;", conf_text)
        self.assertIn("limit_req_zone $limit_post_key zone=account_limit:10m rate=10r/m;", conf_text)
        self.assertIn("log_format teaminfo_timing", conf_text)
        self.assertIn('"$request_method $uri $server_protocol"', conf_text)
        self.assertIn('rt=$request_time urt="$upstream_response_time"', conf_text)
        self.assertIn("access_log /var/log/nginx/access.log teaminfo_timing;", conf_text)
        for sensitive_var in ("$args", "$request_uri", "$http_authorization", "$http_cookie"):
            self.assertNotIn(sensitive_var, conf_text)

        self.assertIn("error_page 429 @rate_limited;", conf_text)
        self.assertIn("@rate_limited", blocks)
        rate_body = blocks["@rate_limited"]
        for directive in required_headers:
            self.assertIn(directive, rate_body)
        self.assertIn('default_type "text/html; charset=utf-8";', rate_body)
        self.assertIn('add_header Retry-After "60" always;', rate_body)
        self.assertIn('add_header Cache-Control "no-store" always;', rate_body)
        self.assertIn("style-src 'self'; script-src 'none';", rate_body)
        html_match = re.search(r"return\s+429\s+'([^']+)';", rate_body, flags=re.S)
        self.assertIsNotNone(html_match, "@rate_limited must return inline UTF-8 HTML payload")
        html_429 = html_match.group(1)
        parser = _TemplateAuditParser()
        parser.feed(html_429)
        parser.close()
        self.assertEqual(parser.events, [])
        self.assertEqual(parser.inline_styles, [])
        self.assertEqual(parser.js_uris, [])
        self.assertEqual(parser.style_tags, [])
        self.assertEqual(parser.script_tags, [])
        self.assertIn('<html lang="zh-CN">', html_429)
        self.assertIn("<title>请求过于频繁 · 组内资料库</title>", html_429)
        self.assertIn('<link rel="stylesheet" href="/static/library/css/app.css">', html_429)
        self.assertIn('<main id="main-content"', html_429)
        self.assertIn('<h1 id="error-429-title">', html_429)
