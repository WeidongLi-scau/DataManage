from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.parse import urljoin

from pypdf import PdfWriter
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
NGINX_CONF_PATH = REPO_ROOT / "deploy" / "nginx.conf"

PROXIED_LOCATIONS = (
    "/",
    "= /login/",
    "= /login/2fa/",
    "^~ /login/oidc/",
    "^~ /s/",
    "= /password/change/",
    "= /account/",
    "= /account/agent-skill/",
    "^~ /admin/",
    "^~ /upload/chunked/",
    "^~ /api/v1/uploads/chunked/",
    "^~ /api/v1/",
)


def _expand_nginx_snippets(conf_text: str) -> str:
    snippets_dir = REPO_ROOT / "deploy" / "snippets"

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


def _unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _build_nginx_wrapper(
    conf_text: str,
    *,
    work_dir: Path,
    listen_port: int,
    upstream_port: int,
    realip_glob: Path,
) -> Path:
    static_dir = work_dir / "static"
    files_dir = work_dir / "files"
    logs_dir = work_dir / "logs"
    snippets_dir = work_dir / "snippets"
    for d in (static_dir, files_dir, logs_dir, snippets_dir):
        d.mkdir(parents=True, exist_ok=True)
    for sub in ("body", "proxy", "fastcgi", "uwsgi", "scgi"):
        (work_dir / sub).mkdir(parents=True, exist_ok=True)

    for snippet_file in (REPO_ROOT / "deploy" / "snippets").glob("*.conf"):
        snippet_text = snippet_file.read_text(encoding="utf-8")
        snippet_text = snippet_text.replace("/etc/nginx/snippets/", str(snippets_dir).rstrip("/") + "/")
        (snippets_dir / snippet_file.name).write_text(snippet_text, encoding="utf-8")

    rendered = conf_text
    rendered = rendered.replace("listen 80;", f"listen 127.0.0.1:{listen_port};")
    rendered = rendered.replace("web:8000", f"127.0.0.1:{upstream_port}")
    rendered = rendered.replace("/srv/static/", str(static_dir).rstrip("/") + "/")
    rendered = rendered.replace("/app/data/files/", str(files_dir).rstrip("/") + "/")
    rendered = rendered.replace("/var/log/nginx/access.log", str(logs_dir / "access.log"))
    rendered = rendered.replace("/etc/nginx/snippets/", str(snippets_dir).rstrip("/") + "/")
    rendered = rendered.replace("include /etc/nginx/realip*.conf;", f"include {realip_glob};")

    mime_types = Path("/etc/nginx/mime.types")
    mime_line = f"  include {mime_types};\n" if mime_types.is_file() else ""
    wrapper_path = work_dir / "nginx.conf"
    wrapper_path.write_text(
        (
            f"pid {work_dir / 'nginx.pid'};\n"
            f"error_log {logs_dir / 'error.log'};\n"
            "events { worker_connections 128; }\n"
            "http {\n"
            f"{mime_line}"
            f"  access_log {logs_dir / 'access.log'};\n"
            f"  client_body_temp_path {work_dir / 'body'};\n"
            f"  proxy_temp_path {work_dir / 'proxy'};\n"
            f"  fastcgi_temp_path {work_dir / 'fastcgi'};\n"
            f"  uwsgi_temp_path {work_dir / 'uwsgi'};\n"
            f"  scgi_temp_path {work_dir / 'scgi'};\n" + rendered + "\n}\n"
        ),
        encoding="utf-8",
    )
    return wrapper_path


def _sample_pdf_bytes(text: str = "Perovskite Quantum Efficiency Topology") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": text})
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


class NginxEdgeConfigTests(unittest.TestCase):
    """Static and nginx-binary checks for deploy/nginx.conf Decision 1 Option A."""

    def test_nginx_conf_forwarded_proto_map_and_realip_include(self) -> None:
        import json

        raw_conf_text = NGINX_CONF_PATH.read_text(encoding="utf-8")
        conf_text = _expand_nginx_snippets(raw_conf_text)
        server_idx = conf_text.find("server {")
        self.assertGreater(server_idx, 0, "Missing server { block in deploy/nginx.conf")
        http_preamble = conf_text[:server_idx]

        geo_match = re.search(
            r"geo\s+\$realip_remote_addr\s+\$teaminfo_trusted_proxy\s*\{([^}]*)\}",
            http_preamble,
            flags=re.S,
        )
        self.assertIsNotNone(geo_match, "deploy/nginx.conf must define geo $realip_remote_addr $teaminfo_trusted_proxy")
        assert geo_match is not None
        geo_body = geo_match.group(1)
        self.assertRegex(geo_body, r"\bdefault\s+0\s*;")
        self.assertRegex(geo_body, r"127\.0\.0\.1/32\s+1\s*;")
        self.assertRegex(geo_body, r"::1/128\s+1\s*;")
        self.assertNotIn("172.", geo_body)
        self.assertNotIn("10.", geo_body)
        self.assertNotIn("192.168.", geo_body)

        cand_match = re.search(
            r"map\s+\$http_x_forwarded_proto\s+\$teaminfo_candidate_proto\s*\{([^}]*)\}",
            http_preamble,
            flags=re.S,
        )
        self.assertIsNotNone(
            cand_match,
            "deploy/nginx.conf must define `map $http_x_forwarded_proto $teaminfo_candidate_proto` in http context",
        )
        assert cand_match is not None
        cand_body = cand_match.group(1)
        self.assertRegex(cand_body, r"\bdefault\s+\$scheme\s*;")
        self.assertRegex(cand_body, r"\bhttps\s+https\s*;")
        self.assertRegex(cand_body, r"\bhttp\s+http\s*;")

        map_match = re.search(
            r'map\s+"\$teaminfo_trusted_proxy:\$teaminfo_candidate_proto"\s+\$teaminfo_forwarded_proto\s*\{([^}]*)\}',
            http_preamble,
            flags=re.S,
        )
        self.assertIsNotNone(
            map_match,
            "deploy/nginx.conf must gate $teaminfo_forwarded_proto on $teaminfo_trusted_proxy",
        )
        assert map_match is not None
        map_body = map_match.group(1)
        self.assertRegex(map_body, r"\bdefault\s+\$scheme\s*;")
        self.assertRegex(map_body, r'"1:https"\s+https\s*;')
        self.assertRegex(map_body, r'"1:http"\s+http\s*;')

        self.assertIn("include /etc/nginx/realip*.conf;", http_preamble)
        self.assertNotIn("/etc/nginx/conf.d/realip", conf_text)
        self.assertNotIn("$proxy_add_x_forwarded_for", conf_text)
        self.assertNotIn("proxy_set_header X-Forwarded-Proto $scheme;", conf_text)

        blocks = _extract_nginx_location_blocks(conf_text)
        for loc in PROXIED_LOCATIONS:
            self.assertIn(loc, blocks, f"Missing proxied location: {loc}")
            body = blocks[loc]
            self.assertIn(
                "proxy_set_header X-Forwarded-Proto $teaminfo_forwarded_proto;",
                body,
                f"Location {loc} must forward $teaminfo_forwarded_proto",
            )
            self.assertIn(
                "proxy_set_header X-Forwarded-For $remote_addr;",
                body,
                f"Location {loc} must preserve anti-spoofing X-Forwarded-For $remote_addr",
            )

        # Track A A5 edge hardening checks: chunked body size, limit_req, JSON error mappings
        for chunked_loc in ("^~ /upload/chunked/", "^~ /api/v1/uploads/chunked/"):
            self.assertIn("client_max_body_size 205m;", blocks[chunked_loc])
            self.assertIn("limit_req zone=chunk_upload_limit", blocks[chunked_loc])

        self.assertIn("limit_req zone=twofa_limit", blocks["= /login/2fa/"])
        self.assertIn("limit_req zone=oidc_limit", blocks["^~ /login/oidc/"])
        self.assertIn("limit_req zone=share_limit", blocks["^~ /s/"])
        self.assertIn("limit_req zone=share_post_limit", blocks["^~ /s/"])
        self.assertIn("limit_req zone=api_limit", blocks["^~ /api/v1/"])

        for api_loc in ("^~ /upload/chunked/", "^~ /api/v1/uploads/chunked/", "^~ /api/v1/"):
            api_body = blocks[api_loc]
            self.assertIn("proxy_intercept_errors off;", api_body)
            for code in (413, 429, 502, 504):
                self.assertIn(f"error_page {code} @api_{code};", api_body)

        for code, expected_err_code in (
            (413, "PAYLOAD_TOO_LARGE"),
            (429, "RATE_LIMITED"),
            (502, "BAD_GATEWAY"),
            (504, "GATEWAY_TIMEOUT"),
        ):
            err_block = blocks[f"@api_{code}"]
            self.assertIn('default_type "application/json; charset=utf-8";', err_block)
            m = re.search(rf"return\s+{code}\s+'([^']+)';", err_block, flags=re.S)
            self.assertIsNotNone(m, f"@api_{code} missing JSON return")
            payload = json.loads(m.group(1))
            self.assertEqual(payload["error"]["code"], expected_err_code)

    def test_nginx_binary_syntax_and_forwarded_proto_proxy_behavior(self) -> None:
        nginx_bin = shutil.which("nginx")
        if nginx_bin is None:
            self.skipTest("Requires nginx binary installed locally")

        conf_text = NGINX_CONF_PATH.read_text(encoding="utf-8")
        self.assertIn("include /etc/nginx/realip*.conf;", conf_text)

        class _ProtoEchoHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                proto = self.headers.get("X-Forwarded-Proto", "")
                if self.path.startswith("/require-https") and proto != "https":
                    self.send_response(301)
                    self.send_header("Location", f"https://{self.headers.get('Host', 'localhost')}{self.path}")
                    self.end_headers()
                    return
                payload = proto.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("X-Echo-Forwarded-Proto", proto)
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args) -> None:
                return

        with tempfile.TemporaryDirectory(prefix="teaminfo-nginx-test-") as tmp_str:
            work_dir = Path(tmp_str)
            realip_glob = work_dir / "realip*.conf"
            realip_file = work_dir / "realip.conf"

            upstream = ThreadingHTTPServer(("127.0.0.1", 0), _ProtoEchoHandler)
            upstream_port = upstream.server_address[1]
            upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
            upstream_thread.start()
            listen_port = _unused_tcp_port()

            try:
                wrapper_absent = _build_nginx_wrapper(
                    conf_text,
                    work_dir=work_dir,
                    listen_port=listen_port,
                    upstream_port=upstream_port,
                    realip_glob=realip_glob,
                )
                chk_absent = subprocess.run(
                    [nginx_bin, "-t", "-c", str(wrapper_absent), "-p", str(work_dir)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(chk_absent.returncode, 0, chk_absent.stderr)

                realip_file.write_text(
                    "set_real_ip_from 10.0.0.0/8;\nreal_ip_header X-Forwarded-For;\nreal_ip_recursive on;\n",
                    encoding="utf-8",
                )
                chk_present = subprocess.run(
                    [nginx_bin, "-t", "-c", str(wrapper_absent), "-p", str(work_dir)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(chk_present.returncode, 0, chk_present.stderr)

                proc = subprocess.Popen(
                    [nginx_bin, "-g", "daemon off;", "-c", str(wrapper_absent), "-p", str(work_dir)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    base = f"http://127.0.0.1:{listen_port}"
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        try:
                            health = requests.get(f"{base}/nginx-health", timeout=1)
                            if health.status_code == 200:
                                break
                        except requests.RequestException:
                            pass
                        time.sleep(0.1)

                    r_https = requests.get(
                        f"{base}/require-https",
                        headers={"X-Forwarded-Proto": "https"},
                        allow_redirects=False,
                        timeout=5,
                    )
                    self.assertEqual(r_https.status_code, 200)
                    self.assertEqual(r_https.headers.get("X-Echo-Forwarded-Proto"), "https")

                    r_http = requests.get(
                        f"{base}/echo",
                        headers={"X-Forwarded-Proto": "http"},
                        allow_redirects=False,
                        timeout=5,
                    )
                    self.assertEqual(r_http.status_code, 200)
                    self.assertEqual(r_http.headers.get("X-Echo-Forwarded-Proto"), "http")

                    r_evil = requests.get(
                        f"{base}/echo",
                        headers={"X-Forwarded-Proto": "javascript"},
                        allow_redirects=False,
                        timeout=5,
                    )
                    self.assertEqual(r_evil.status_code, 200)
                    self.assertEqual(r_evil.headers.get("X-Echo-Forwarded-Proto"), "http")
                finally:
                    proc.terminate()
                    proc.wait(timeout=5)
            finally:
                upstream.shutdown()
                upstream.server_close()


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
        status_url = urljoin(cls.base_url, f"materials/{material_id}/status/")
        deadline = time.monotonic() + timeout
        last_status = None
        while time.monotonic() < deadline:
            resp = cls.session.get(status_url, timeout=10)
            resp.raise_for_status()
            payload = resp.json()
            status = payload.get("status") or payload.get("processing_status")
            last_status = status
            if status == "ready":
                return
            if status == "failed":
                err = payload.get("error_message") or ""
                detail = f": {err}" if err else ""
                raise AssertionError(f"Worker marked material {material_id} as FAILED{detail}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))
        raise TimeoutError(
            f"Timed out waiting for worker to process material {material_id} (last_status={last_status!r})"
        )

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

    def test_nginx_forwarded_proto_map_and_no_redirect_loop(self):
        home_https = self.session.get(
            self.base_url,
            headers={"X-Forwarded-Proto": "https"},
            allow_redirects=False,
            timeout=10,
        )
        self.assertEqual(
            home_https.status_code,
            200,
            f"Expected 200 without 301 redirect loop when X-Forwarded-Proto=https, got {home_https.status_code}",
        )
        self.assertNotIn("Location", home_https.headers)

        api_https = requests.get(
            urljoin(self.base_url, "api/v1/capabilities/"),
            headers={"X-Forwarded-Proto": "https"},
            allow_redirects=False,
            timeout=10,
        )
        self.assertNotIn(api_https.status_code, (301, 302, 307, 308))

        login_invalid_proto = requests.get(
            urljoin(self.base_url, "login/"),
            headers={"X-Forwarded-Proto": "javascript"},
            allow_redirects=False,
            timeout=10,
        )
        self.assertEqual(login_invalid_proto.status_code, 200)
        self.assertNotIn("javascript:", login_invalid_proto.headers.get("Location", "").lower())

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
