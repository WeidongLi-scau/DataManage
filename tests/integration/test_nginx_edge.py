from io import BytesIO
import os
import re
import time
import unittest
from urllib.parse import urljoin

from pypdf import PdfWriter
import requests


def _sample_pdf_bytes(text: str = "Perovskite Quantum Efficiency Topology") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": text})
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


@unittest.skipUnless(
    bool(os.environ.get("TOPOLOGY_BASE_URL")),
    "Requires TOPOLOGY_BASE_URL pointing to a live Nginx + Gunicorn + worker stack",
)
class LiveNginxEdgeTopologyTests(unittest.TestCase):
    base_url: str = ""
    session: requests.Session
    group_id: str = ""
    txt_material_id: str = ""
    pdf_material_id: str = ""
    payload: bytes = b"0123456789ABCDEF0123456789abcdef"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.base_url = os.environ["TOPOLOGY_BASE_URL"].rstrip("/") + "/"
        username = os.environ.get("TOPOLOGY_USERNAME", "topo_edge_user")
        password = os.environ.get("TOPOLOGY_PASSWORD", "TopologyEdgePass123!")
        cls.group_id = os.environ.get("TOPOLOGY_GROUP_ID", "")

        cls.session = requests.Session()
        login_url = urljoin(cls.base_url, "login/")
        login_page = cls.session.get(login_url, timeout=10)
        login_page.raise_for_status()
        csrf = cls.session.cookies.get("csrftoken") or re.search(
            r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', login_page.text
        ).group(1)
        login_resp = cls.session.post(
            login_url,
            data={"username": username, "password": password, "csrfmiddlewaretoken": csrf},
            headers={"Referer": login_url},
            allow_redirects=True,
            timeout=10,
        )
        if login_resp.status_code != 200 or "/login/" in login_resp.url:
            raise AssertionError(f"Edge topology login failed: status={login_resp.status_code} url={login_resp.url}")

        cls.txt_material_id = cls._upload_sample("edge-payload.txt", cls.payload, "text/plain", "Edge 32B Payload")
        cls.pdf_material_id = cls._upload_sample(
            "edge-preview.pdf",
            _sample_pdf_bytes("Edge Nginx Preview"),
            "application/pdf",
            "Edge PDF Preview",
        )
        cls._wait_until_ready(cls.txt_material_id)
        cls._wait_until_ready(cls.pdf_material_id)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "session"):
            cls.session.close()
        super().tearDownClass()

    @classmethod
    def _upload_sample(cls, filename: str, content: bytes, mime: str, title: str) -> str:
        upload_url = urljoin(cls.base_url, "upload/")
        page = cls.session.get(upload_url, timeout=10)
        page.raise_for_status()
        csrf = cls.session.cookies.get("csrftoken") or re.search(
            r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', page.text
        ).group(1)
        group_id = cls.group_id
        if not group_id:
            match = re.search(r'name="groups"\s+value="(\d+)"', page.text)
            if not match:
                raise AssertionError("No group checkbox found on /upload/ page")
            group_id = match.group(1)
        resp = cls.session.post(
            upload_url,
            data={
                "csrfmiddlewaretoken": csrf,
                "title": title,
                "description": "Live Nginx edge topology check",
                "tags": "edge,nginx",
                "groups": [group_id],
                "record_type": "material",
            },
            files={"files": (filename, content, mime)},
            headers={"Referer": upload_url},
            allow_redirects=True,
            timeout=20,
        )
        resp.raise_for_status()
        match = re.search(r"/materials/(\d+)/", resp.url)
        if not match:
            match = re.search(r"/materials/(\d+)/", resp.text)
        if not match:
            raise AssertionError(f"Could not extract uploaded material ID from {resp.url}")
        return match.group(1)

    @classmethod
    def _wait_until_ready(cls, material_id: str, timeout: float = 45.0):
        detail_url = urljoin(cls.base_url, f"materials/{material_id}/")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            resp = cls.session.get(detail_url, timeout=10)
            resp.raise_for_status()
            if 'class="processing-pill ready"' in resp.text or "已完成" in resp.text:
                return
            if 'class="processing-pill failed"' in resp.text or "解析失败" in resp.text:
                raise AssertionError(f"Worker marked material {material_id} as FAILED")
            time.sleep(0.5)
        raise TimeoutError(f"Timed out waiting for worker to process material {material_id}")

    def _assert_aligned_security_headers(self, headers):
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(headers.get("Referrer-Policy"), "same-origin")
        self.assertEqual(headers.get("Permissions-Policy"), "camera=(), microphone=(), geolocation=()")
        self.assertEqual(headers.get("Cross-Origin-Opener-Policy"), "same-origin")

    def test_nginx_x_accel_redirect_range_etag_and_internal_blocking(self):
        dl_url = urljoin(self.base_url, f"materials/{self.txt_material_id}/download/")
        full = self.session.get(dl_url, timeout=10)
        self.assertEqual(full.status_code, 200)
        self.assertNotIn("X-Accel-Redirect", full.headers)
        self.assertIn("nginx", full.headers.get("Server", "").lower())
        self.assertEqual(full.headers.get("Cache-Control"), "private, no-store")
        self._assert_aligned_security_headers(full.headers)
        self.assertEqual(full.content, self.payload)
        etag = full.headers.get("ETag")
        self.assertTrue(bool(etag))

        # Prefix Range 0-3
        r_prefix = self.session.get(dl_url, headers={"Range": "bytes=0-3"}, timeout=10)
        self.assertEqual(r_prefix.status_code, 206)
        self.assertEqual(r_prefix.headers.get("Content-Range"), "bytes 0-3/32")
        self.assertEqual(r_prefix.content, self.payload[:4])

        # Suffix Range -4
        r_suffix = self.session.get(dl_url, headers={"Range": "bytes=-4"}, timeout=10)
        self.assertEqual(r_suffix.status_code, 206)
        self.assertEqual(r_suffix.headers.get("Content-Range"), "bytes 28-31/32")
        self.assertEqual(r_suffix.content, self.payload[-4:])

        # Out-of-bounds Range -> 416
        r_oob = self.session.get(dl_url, headers={"Range": "bytes=100-200"}, timeout=10)
        self.assertEqual(r_oob.status_code, 416)
        self.assertEqual(r_oob.headers.get("Content-Range"), "bytes */32")
        self.assertEqual(r_oob.headers.get("Cache-Control"), "private, no-store")
        self._assert_aligned_security_headers(r_oob.headers)

        # Conditional If-None-Match -> 304
        r_304 = self.session.get(dl_url, headers={"If-None-Match": etag}, timeout=10)
        self.assertEqual(r_304.status_code, 304)
        self.assertEqual(r_304.content, b"")
        self.assertEqual(r_304.headers.get("Cache-Control"), "private, no-store")
        self._assert_aligned_security_headers(r_304.headers)

        # Direct internal-files access blocked by Nginx `internal;`
        direct_internal = self.session.get(urljoin(self.base_url, "internal-files/objects/00/nonexistent"), timeout=10)
        self.assertEqual(direct_internal.status_code, 404)

    def test_nginx_preview_sandbox_csp_and_aligned_html_static_headers(self):
        home = self.session.get(self.base_url, timeout=10)
        self.assertEqual(home.status_code, 200)
        self._assert_aligned_security_headers(home.headers)
        self.assertIn("script-src 'self' 'nonce-", home.headers.get("Content-Security-Policy", ""))

        css_resp = self.session.get(urljoin(self.base_url, "static/library/css/app.css"), timeout=10)
        self.assertEqual(css_resp.status_code, 200)
        self._assert_aligned_security_headers(css_resp.headers)

        preview_url = urljoin(self.base_url, f"materials/{self.pdf_material_id}/preview/content/")
        prev_resp = self.session.get(preview_url, timeout=10)
        self.assertIn(prev_resp.status_code, (200, 206))
        self._assert_aligned_security_headers(prev_resp.headers)
        self.assertEqual(prev_resp.headers.get("Cache-Control"), "private, no-store")
        self.assertIn("default-src 'none'", prev_resp.headers.get("Content-Security-Policy", ""))

    def test_nginx_z_post_only_rate_limit_and_accessible_429(self):
        account_url = urljoin(self.base_url, "account/")
        for idx in range(15):
            resp = self.session.get(account_url, timeout=10)
            self.assertEqual(
                resp.status_code, 200, f"GET /account/ #{idx + 1} unexpectedly returned {resp.status_code}"
            )

        anon = requests.Session()
        try:
            login_url = urljoin(self.base_url, "login/")
            csrf_token = ""
            for idx in range(15):
                resp = anon.get(login_url, timeout=10)
                self.assertEqual(
                    resp.status_code, 200, f"GET /login/ #{idx + 1} unexpectedly returned {resp.status_code}"
                )
                if not csrf_token:
                    csrf_token = anon.cookies.get("csrftoken") or re.search(
                        r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', resp.text
                    ).group(1)

            rate_limited_resp = None
            for _ in range(12):
                post_resp = anon.post(
                    login_url,
                    data={
                        "username": "rate_limit_probe_user",
                        "password": "invalid-password",
                        "csrfmiddlewaretoken": csrf_token,
                    },
                    headers={"Referer": login_url},
                    allow_redirects=False,
                    timeout=10,
                )
                if post_resp.status_code == 429:
                    rate_limited_resp = post_resp
                    break

            self.assertIsNotNone(rate_limited_resp, "Expected rapid POST /login/ to trigger Nginx 429")
            self.assertEqual(rate_limited_resp.headers.get("Retry-After"), "60")
            self.assertEqual(rate_limited_resp.headers.get("Cache-Control"), "no-store")
            ctype = (rate_limited_resp.headers.get("Content-Type") or "").lower()
            self.assertIn("text/html", ctype)
            self.assertIn("charset=utf-8", ctype)
            self._assert_aligned_security_headers(rate_limited_resp.headers)
            csp = rate_limited_resp.headers.get("Content-Security-Policy", "")
            self.assertIn("style-src 'self'", csp)
            self.assertIn("script-src 'none'", csp)
            body = rate_limited_resp.text
            self.assertIn('<html lang="zh-CN">', body)
            self.assertIn("<title>", body)
            self.assertIn('<main id="main-content"', body)
            self.assertIn('<h1 id="error-429-title">', body)
            self.assertIn("/static/library/css/app.css", body)
            self.assertNotRegex(body, r"\sstyle\s*=|\son[a-z]+\s*=")
        finally:
            anon.close()

    def test_nginx_z_api_v1_429_json_envelope(self):
        pat_token = os.environ.get("TOPOLOGY_PAT", "").strip()
        created_token_id = None
        skill_url = urljoin(self.base_url, "account/agent-skill/")
        if not pat_token:
            skill_page = self.session.get(skill_url, timeout=10)
            skill_page.raise_for_status()
            csrf = self.session.cookies.get("csrftoken") or re.search(
                r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', skill_page.text
            ).group(1)
            mint_resp = self.session.post(
                skill_url,
                data={
                    "csrfmiddlewaretoken": csrf,
                    "section": "pat_create",
                    "name": f"nginx-edge-429-{int(time.time())}",
                    "scopes": ["read"],
                },
                headers={"Referer": skill_url},
                timeout=10,
            )
            mint_resp.raise_for_status()
            token_match = re.search(r"(ti_pat_[0-9a-f]{8}_[A-Za-z0-9_-]{32,})", mint_resp.text)
            if not token_match:
                raise AssertionError("Failed to mint temporary PAT via /account/agent-skill/")
            pat_token = token_match.group(1)
            id_match = re.search(
                r'name="section"\s+value="pat_revoke"[^>]*>.*?name="token_id"\s+value="(\d+)"',
                mint_resp.text,
                flags=re.S,
            )
            if id_match:
                created_token_id = id_match.group(1)

        api_session = requests.Session()
        try:
            cap_url = urljoin(self.base_url, "api/v1/capabilities/")
            headers = {"Authorization": f"Bearer {pat_token}"}
            rate_limited_resp = None
            for _ in range(70):
                resp = api_session.get(cap_url, headers=headers, timeout=10)
                if resp.status_code == 429:
                    rate_limited_resp = resp
                    break
                self.assertEqual(resp.status_code, 200, f"Unexpected status from {cap_url}: {resp.status_code}")

            self.assertIsNotNone(rate_limited_resp, "Expected burst GET /api/v1/capabilities/ to trigger Nginx 429")
            ctype = (rate_limited_resp.headers.get("Content-Type") or "").lower()
            self.assertIn("application/json", ctype)
            self.assertEqual(rate_limited_resp.headers.get("Retry-After"), "60")
            self.assertEqual(rate_limited_resp.headers.get("Cache-Control"), "private, no-store")
            self._assert_aligned_security_headers(rate_limited_resp.headers)
            payload = rate_limited_resp.json()
            self.assertEqual(payload["error"]["code"], "RATE_LIMITED")
            self.assertTrue(bool(payload["error"]["message"]))
            self.assertIsInstance(payload["error"]["details"], dict)
        finally:
            api_session.close()
            if created_token_id:
                try:
                    page = self.session.get(skill_url, timeout=10)
                    csrf = self.session.cookies.get("csrftoken") or re.search(
                        r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', page.text
                    ).group(1)
                    self.session.post(
                        skill_url,
                        data={"csrfmiddlewaretoken": csrf, "section": "pat_revoke", "token_id": created_token_id},
                        headers={"Referer": skill_url},
                        timeout=10,
                    )
                except Exception:
                    pass
