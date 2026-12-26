from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socketserver
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
from unittest import mock
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import LiveServerTestCase, TestCase, override_settings
import yaml

from library.models import (
    ArchiveGroup,
    Folder,
    Material,
    MaterialVersion,
    PersonalAccessToken,
    UserAccountState,
)
from library.services.skill_bundle import build_skill_bundle_artifacts, skill_bundle_available

User = get_user_model()

REPO_ROOT = Path(settings.BASE_DIR)
SKILL_DIR = REPO_ROOT / "skills" / "teaminfo-library"
INSTALL_PY = SKILL_DIR / "scripts" / "install.py"
CLI_PY = SKILL_DIR / "scripts" / "teaminfo_cli.py"
MCP_PY = SKILL_DIR / "scripts" / "teaminfo_mcp.py"
BENCHMARK_PY = REPO_ROOT / "scripts" / "benchmark_scale.py"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load_script_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _create_verified_user(username: str, *, is_staff: bool = False):
    user = User.objects.create_user(username=username, password="Password123!", is_staff=is_staff)
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_self_signed_cert(cert_dir: Path) -> tuple[Path, Path]:
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    ext_cfg = cert_dir / "openssl.cnf"
    ext_cfg.write_text(
        "[req]\n"
        "distinguished_name = req_distinguished_name\n"
        "x509_extensions = v3_req\n"
        "prompt = no\n"
        "[req_distinguished_name]\n"
        "CN = 127.0.0.1\n"
        "[v3_req]\n"
        "subjectAltName = IP:127.0.0.1,DNS:localhost\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-config",
            str(ext_cfg),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return cert_path, key_path


class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Phase4InstallerHardeningTests(TestCase):
    """R6.1 regressions for skills/teaminfo-library/scripts/install.py."""

    def _run_installer(
        self,
        *args: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(INSTALL_PY), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

    def _build_minimal_valid_tar(
        self,
        dest: Path,
        *,
        extra_members: list[tuple[str, bytes]] | None = None,
        skill_dir_prefix: str = "teaminfo-library/",
    ) -> Path:
        skill_md = b"---\nname: teaminfo-library\ndescription: Use when testing installer.\n---\n\n# TeamInfo Library\n"
        cli_py = b'CLI_VERSION = "1.0.0"\n'
        mcp_py = b'CLI_VERSION = "1.0.0"\n'
        with tarfile.open(dest, "w:gz") as tf:
            for rel, payload in [
                (f"{skill_dir_prefix}SKILL.md", skill_md),
                (f"{skill_dir_prefix}scripts/teaminfo_cli.py", cli_py),
                (f"{skill_dir_prefix}scripts/teaminfo_mcp.py", mcp_py),
                *(extra_members or []),
            ]:
                info = tarfile.TarInfo(rel)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
        return dest

    def test_http_download_and_capabilities_bounds_redirect_and_ca_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            artifacts = build_skill_bundle_artifacts()
            oversized_len = (20 * 1024 * 1024) + 64
            oversized_caps = b'{"skill_version":"1.0.0","pad":"' + (b"x" * ((1024 * 1024) + 128)) + b'"}'

            class _Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):  # noqa: A002
                    return

                def do_GET(self):
                    if self.path == "/redirect-bundle":
                        self.send_response(302)
                        self.send_header("Location", "/bundle.tar.gz")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    elif self.path == "/huge-bundle":
                        self.send_response(200)
                        self.send_header("Content-Length", str(oversized_len))
                        self.end_headers()
                        self.wfile.write(b"x" * 65536)
                    elif self.path == "/api/v1/capabilities/":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(oversized_caps)))
                        self.end_headers()
                        self.wfile.write(oversized_caps)
                    elif self.path == "/redirect-caps/api/v1/capabilities/":
                        self.send_response(302)
                        self.send_header("Location", "/api/v1/capabilities/")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    else:
                        self.send_response(404)
                        self.end_headers()

            server = _ThreadedServer(("127.0.0.1", 0), _Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"

                # Redirect on --bundle-url -> UNSAFE_REDIRECT
                res_redir = self._run_installer(
                    "--home",
                    str(tmp_dir / "h_redir"),
                    "--agents",
                    "none",
                    "--bundle-url",
                    f"{base}/redirect-bundle",
                    "--no-verify-sha256",
                    "--json",
                )
                self.assertEqual(res_redir.returncode, 2, res_redir.stderr)
                self.assertEqual(json.loads(res_redir.stderr)["error"]["code"], "UNSAFE_REDIRECT")

                # Oversized bundle download -> DOWNLOAD_TOO_LARGE
                res_huge = self._run_installer(
                    "--home",
                    str(tmp_dir / "h_huge"),
                    "--agents",
                    "none",
                    "--bundle-url",
                    f"{base}/huge-bundle",
                    "--no-verify-sha256",
                    "--json",
                )
                self.assertEqual(res_huge.returncode, 2, res_huge.stderr)
                self.assertEqual(json.loads(res_huge.stderr)["error"]["code"], "DOWNLOAD_TOO_LARGE")

                # Install valid local source for --check tests
                home_ok = tmp_dir / "h_ok"
                self.assertEqual(
                    self._run_installer(
                        "--home", str(home_ok), "--agents", "none", "--source", str(SKILL_DIR)
                    ).returncode,
                    0,
                )

                # Oversized /api/v1/capabilities/ -> CAPABILITIES_TOO_LARGE
                res_caps = self._run_installer(
                    "--home",
                    str(home_ok),
                    "--agents",
                    "none",
                    "--check",
                    "--url",
                    base,
                    "--json",
                )
                self.assertEqual(res_caps.returncode, 2, res_caps.stderr)
                self.assertEqual(json.loads(res_caps.stderr)["error"]["code"], "CAPABILITIES_TOO_LARGE")

                # Redirect on /api/v1/capabilities/ -> UNSAFE_REDIRECT
                res_caps_redir = self._run_installer(
                    "--home",
                    str(home_ok),
                    "--agents",
                    "none",
                    "--check",
                    "--url",
                    f"{base}/redirect-caps",
                    "--json",
                )
                self.assertEqual(res_caps_redir.returncode, 2, res_caps_redir.stderr)
                self.assertEqual(json.loads(res_caps_redir.stderr)["error"]["code"], "UNSAFE_REDIRECT")
            finally:
                server.shutdown()
                server.server_close()

            # Invalid --ca-bundle -> INVALID_CA_BUNDLE
            res_bad_ca = self._run_installer(
                "--home",
                str(tmp_dir / "h_ca"),
                "--agents",
                "none",
                "--bundle-url",
                "https://127.0.0.1:9/bundle.tar.gz",
                "--ca-bundle",
                str(tmp_dir / "missing.pem"),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_bad_ca.returncode, 2, res_bad_ca.stderr)
            self.assertEqual(json.loads(res_bad_ca.stderr)["error"]["code"], "INVALID_CA_BUNDLE")

            # Valid --ca-bundle over TLS server
            cert_path, key_path = _make_self_signed_cert(tmp_dir)

            class _TLSHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):  # noqa: A002
                    return

                def do_GET(self):
                    if self.path == "/bundle.tar.gz":
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(artifacts.tar_bytes)))
                        self.end_headers()
                        self.wfile.write(artifacts.tar_bytes)
                    elif self.path == "/SHA256SUMS":
                        raw = artifacts.sha256sums_text.encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                    elif self.path == "/api/v1/capabilities/":
                        raw = json.dumps({"skill_version": "1.0.0", "min_skill_version": "1.0.0"}).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                    else:
                        self.send_response(404)
                        self.end_headers()

            tls_server = _ThreadedServer(("127.0.0.1", 0), _TLSHandler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            tls_server.socket = ctx.wrap_socket(tls_server.socket, server_side=True)
            tls_thread = threading.Thread(target=tls_server.serve_forever, daemon=True)
            tls_thread.start()
            try:
                tls_base = f"https://127.0.0.1:{tls_server.server_port}"
                res_tls = self._run_installer(
                    "--home",
                    str(tmp_dir / "h_tls"),
                    "--agents",
                    "none",
                    "--bundle-url",
                    f"{tls_base}/bundle.tar.gz",
                    "--ca-bundle",
                    str(cert_path),
                    "--json",
                )
                self.assertEqual(res_tls.returncode, 0, res_tls.stderr)
            finally:
                tls_server.shutdown()
                tls_server.server_close()

    def test_home_aware_token_resolution_and_insecure_http_with_token_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            home_dir = tmp_dir / "custom_home"
            cfg_dir = home_dir / ".config" / "teaminfo"
            cfg_dir.mkdir(parents=True)
            pat = "ti_pat_deadbeef_secret1234567890"
            (cfg_dir / "config.json").write_text(
                json.dumps(
                    {
                        "active_profile": "default",
                        "profiles": {
                            "default": {
                                "url": "http://teaminfo.internal:8000",
                                "token": pat,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                self._run_installer("--home", str(home_dir), "--agents", "none", "--source", str(SKILL_DIR)).returncode,
                0,
            )

            # Non-loopback http:// + PAT inside --home config -> refuses INSECURE_HTTP_WITH_TOKEN without --allow-insecure-http
            res_refuse = self._run_installer(
                "--home",
                str(home_dir),
                "--agents",
                "none",
                "--check",
                "--url",
                "http://teaminfo.internal:8000",
                "--json",
                extra_env={"HOME": str(tmp_dir / "unrelated_host_home"), "XDG_CONFIG_HOME": ""},
            )
            self.assertEqual(res_refuse.returncode, 2, res_refuse.stderr)
            self.assertEqual(json.loads(res_refuse.stderr)["error"]["code"], "INSECURE_HTTP_WITH_TOKEN")
            self.assertNotIn(pat, res_refuse.stderr)

            # With --allow-insecure-http and a local loopback server matching config URL, token is sent cleanly
            seen_auth: list[str] = []

            class _CapsHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):  # noqa: A002
                    return

                def do_GET(self):
                    seen_auth.append(self.headers.get("Authorization", ""))
                    body = json.dumps({"skill_version": "1.0.0", "min_skill_version": "1.0.0"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            server = _ThreadedServer(("127.0.0.1", 0), _CapsHandler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                loopback_url = f"http://127.0.0.1:{server.server_port}"
                (cfg_dir / "config.json").write_text(
                    json.dumps(
                        {"active_profile": "default", "profiles": {"default": {"url": loopback_url, "token": pat}}}
                    ),
                    encoding="utf-8",
                )
                res_loopback = self._run_installer(
                    "--home",
                    str(home_dir),
                    "--agents",
                    "none",
                    "--check",
                    "--url",
                    loopback_url,
                    "--json",
                    extra_env={"HOME": str(tmp_dir / "unrelated_host_home"), "XDG_CONFIG_HOME": ""},
                )
                self.assertEqual(res_loopback.returncode, 0, res_loopback.stderr)
                self.assertEqual(seen_auth, [f"Bearer {pat}"])
            finally:
                server.shutdown()
                server.server_close()

    def test_streaming_archive_limits_ratio_bomb_and_cross_chunk_secret_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1) Too many members (> 500) -> UNSAFE_ARCHIVE
            many_members = [(f"teaminfo-library/references/f_{i:03d}.txt", b"ok") for i in range(505)]
            many_tar = self._build_minimal_valid_tar(tmp_dir / "many.tar.gz", extra_members=many_members)
            res_many = self._run_installer(
                "--home",
                str(tmp_dir / "h_many"),
                "--agents",
                "none",
                "--bundle",
                str(many_tar),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_many.returncode, 2, res_many.stderr)
            self.assertEqual(json.loads(res_many.stderr)["error"]["code"], "UNSAFE_ARCHIVE")

            # 2) Compression bomb / ratio > 100x (2 MiB zeros compresses to ~2 KiB -> > 500x ratio)
            bomb_tar = self._build_minimal_valid_tar(
                tmp_dir / "bomb.tar.gz",
                extra_members=[("teaminfo-library/references/zeros.bin", b"\x00" * (2 * 1024 * 1024))],
            )
            res_bomb = self._run_installer(
                "--home",
                str(tmp_dir / "h_bomb"),
                "--agents",
                "none",
                "--bundle",
                str(bomb_tar),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_bomb.returncode, 2, res_bomb.stderr)
            self.assertEqual(json.loads(res_bomb.stderr)["error"]["code"], "UNSAFE_ARCHIVE")

            # 3) Zip oversized single member (> 8 MiB uncompressed) -> UNSAFE_ARCHIVE
            big_zip = tmp_dir / "big.zip"
            with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("teaminfo-library/SKILL.md", "---\nname: teaminfo-library\ndescription: Use when x.\n---\n")
                zf.writestr("teaminfo-library/scripts/teaminfo_cli.py", 'CLI_VERSION = "1.0.0"\n')
                zf.writestr("teaminfo-library/references/huge.bin", b"A" * ((8 * 1024 * 1024) + 128))
            res_big_zip = self._run_installer(
                "--home",
                str(tmp_dir / "h_bigzip"),
                "--agents",
                "none",
                "--bundle",
                str(big_zip),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_big_zip.returncode, 2, res_big_zip.stderr)
            self.assertEqual(json.loads(res_big_zip.stderr)["error"]["code"], "UNSAFE_ARCHIVE")

            # 4) Secret spanning the 65,536-byte streaming chunk boundary -> SECRET_DETECTED
            token = b"ti_pat_deadbeef_crosschunk9999"
            split_offset = 65536 - 10
            payload = (b"A" * split_offset) + token + (b"B" * 2048)
            secret_tar = self._build_minimal_valid_tar(
                tmp_dir / "cross_secret.tar.gz",
                extra_members=[("teaminfo-library/references/note.txt", payload)],
            )
            res_sec = self._run_installer(
                "--home",
                str(tmp_dir / "h_sec"),
                "--agents",
                "none",
                "--bundle",
                str(secret_tar),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_sec.returncode, 2, res_sec.stderr)
            self.assertEqual(json.loads(res_sec.stderr)["error"]["code"], "SECRET_DETECTED")
            self.assertNotIn(token.decode("ascii"), res_sec.stderr)

    def test_mandatory_local_bundle_sha256_and_hardened_check_integrity(self):
        artifacts = build_skill_bundle_artifacts()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            solo_dir = tmp_dir / "solo"
            solo_dir.mkdir()
            bundle_path = solo_dir / "bundle.tar.gz"
            bundle_path.write_bytes(artifacts.tar_bytes)

            # Local --bundle without SHA256SUMS / --sha256-file / --expected-sha256 / --no-verify-sha256 -> SHA256_REQUIRED
            res_req = self._run_installer(
                "--home",
                str(tmp_dir / "h_req"),
                "--agents",
                "none",
                "--bundle",
                str(bundle_path),
                "--json",
            )
            self.assertEqual(res_req.returncode, 2, res_req.stderr)
            self.assertEqual(json.loads(res_req.stderr)["error"]["code"], "SHA256_REQUIRED")

            # Sibling SHA256SUMS auto-verifies
            (solo_dir / "SHA256SUMS").write_text(artifacts.sha256sums_text, encoding="utf-8")
            home_dir = tmp_dir / "h_verified"
            res_ok = self._run_installer(
                "--home",
                str(home_dir),
                "--agents",
                "claude",
                "--bundle",
                str(bundle_path),
                "--json",
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

            canonical_dir = home_dir / ".agents" / "skills" / "teaminfo-library"

            # --check --sha256-file containing only archive entries without --bundle -> BUNDLE_REQUIRED
            res_bundle_req = self._run_installer(
                "--home",
                str(home_dir),
                "--agents",
                "claude",
                "--check",
                "--sha256-file",
                str(solo_dir / "SHA256SUMS"),
                "--json",
            )
            self.assertEqual(res_bundle_req.returncode, 2, res_bundle_req.stderr)
            self.assertEqual(json.loads(res_bundle_req.stderr)["error"]["code"], "BUNDLE_REQUIRED")

            # Empty / comment-only SHA256SUMS -> INVALID_SHA256SUMS
            empty_sums = tmp_dir / "EMPTY_SHA256SUMS"
            empty_sums.write_text("# comment only\n\n", encoding="utf-8")
            res_empty = self._run_installer(
                "--home",
                str(home_dir),
                "--agents",
                "claude",
                "--check",
                "--sha256-file",
                str(empty_sums),
                "--json",
            )
            self.assertEqual(res_empty.returncode, 2, res_empty.stderr)
            self.assertEqual(json.loads(res_empty.stderr)["error"]["code"], "INVALID_SHA256SUMS")

            # Traversal in SHA256SUMS -> INVALID_SHA256SUMS
            bad_rel_sums = tmp_dir / "TRAV_SHA256SUMS"
            bad_rel_sums.write_text(f"{'0' * 64}  ../escape.txt\n", encoding="utf-8")
            res_trav = self._run_installer(
                "--home",
                str(home_dir),
                "--agents",
                "claude",
                "--check",
                "--sha256-file",
                str(bad_rel_sums),
                "--json",
            )
            self.assertEqual(res_trav.returncode, 2, res_trav.stderr)
            self.assertEqual(json.loads(res_trav.stderr)["error"]["code"], "INVALID_SHA256SUMS")

            # Incomplete per-file SHA256SUMS missing SKILL.md -> INTEGRITY_FAILED with sha256sums_missing
            partial_sums = tmp_dir / "PARTIAL_SHA256SUMS"
            cli_hash = hashlib.sha256((canonical_dir / "scripts" / "teaminfo_cli.py").read_bytes()).hexdigest()
            partial_sums.write_text(f"{cli_hash}  scripts/teaminfo_cli.py\n", encoding="utf-8")
            res_partial = self._run_installer(
                "--home",
                str(home_dir),
                "--agents",
                "claude",
                "--check",
                "--sha256-file",
                str(partial_sums),
                "--json",
            )
            self.assertEqual(res_partial.returncode, 2, res_partial.stderr)
            err_partial = json.loads(res_partial.stderr)["error"]
            self.assertEqual(err_partial["code"], "INTEGRITY_FAILED")
            self.assertTrue(any(item.startswith("sha256sums_missing:") for item in err_partial["details"]["errors"]))

            # Extra injected file flagged by --check -> unexpected:<rel>
            injected = canonical_dir / "scripts" / "injected.py"
            injected.write_text("print('pwn')\n", encoding="utf-8")
            res_inj = self._run_installer("--home", str(home_dir), "--agents", "claude", "--check", "--json")
            self.assertEqual(res_inj.returncode, 2, res_inj.stderr)
            err_inj = json.loads(res_inj.stderr)["error"]
            self.assertTrue(any("unexpected:scripts/injected.py" in e for e in err_inj["details"]["errors"]))
            injected.unlink()

            # Missing receipt flagged by --check
            receipt = canonical_dir / ".teaminfo-install.json"
            receipt_bak = receipt.read_text(encoding="utf-8")
            receipt.unlink()
            res_no_rcpt = self._run_installer("--home", str(home_dir), "--agents", "claude", "--check", "--json")
            self.assertEqual(res_no_rcpt.returncode, 2, res_no_rcpt.stderr)
            err_rcpt = json.loads(res_no_rcpt.stderr)["error"]
            self.assertIn("missing_or_invalid_receipt", err_rcpt["details"]["errors"])
            receipt.write_text(receipt_bak, encoding="utf-8")

    def test_multi_target_atomicity_rollback_and_stale_agent_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            home_dir = tmp_dir / "home_atomic"

            # Install initially for claude + cursor + codex
            res_init = self._run_installer(
                "--home",
                str(home_dir),
                "--agents",
                "claude,cursor,codex",
                "--source",
                str(SKILL_DIR),
                "--json",
            )
            self.assertEqual(res_init.returncode, 0, res_init.stderr)
            claude_target = home_dir / ".claude" / "skills" / "teaminfo-library"
            cursor_target = home_dir / ".cursor" / "skills" / "teaminfo-library"
            codex_target = home_dir / ".codex" / "skills" / "teaminfo-library"
            self.assertTrue(claude_target.is_symlink() and cursor_target.is_symlink() and codex_target.is_symlink())

            # Place an unmanaged dir at opencode; then try --update --agents claude,opencode without --force
            # -> fails TARGET_EXISTS cleanly without deleting existing claude/cursor/codex or corrupting canonical!
            opencode_target = home_dir / ".config" / "opencode" / "skills" / "teaminfo-library"
            opencode_target.mkdir(parents=True)
            (opencode_target / "custom.txt").write_text("do-not-delete", encoding="utf-8")

            res_fail_upd = self._run_installer(
                "--home",
                str(home_dir),
                "--update",
                "--agents",
                "claude,opencode",
                "--source",
                str(SKILL_DIR),
                "--json",
            )
            self.assertEqual(res_fail_upd.returncode, 2, res_fail_upd.stderr)
            self.assertEqual(json.loads(res_fail_upd.stderr)["error"]["code"], "TARGET_EXISTS")
            self.assertTrue((opencode_target / "custom.txt").is_file())
            self.assertTrue(claude_target.is_symlink())
            self.assertTrue(cursor_target.is_symlink())

            # Shrinking --agents to claude prunes managed cursor + codex symlinks while leaving unmanaged opencode untouched
            res_shrink = self._run_installer(
                "--home",
                str(home_dir),
                "--update",
                "--agents",
                "claude",
                "--source",
                str(SKILL_DIR),
                "--json",
            )
            self.assertEqual(res_shrink.returncode, 0, res_shrink.stderr)
            self.assertTrue(claude_target.is_symlink())
            self.assertFalse(cursor_target.exists() or cursor_target.is_symlink())
            self.assertFalse(codex_target.exists() or codex_target.is_symlink())
            self.assertTrue((opencode_target / "custom.txt").is_file())

    def test_windows_junction_ownership_and_check_uninstall_unit(self):
        inst = _load_script_module("teaminfo_install_under_test", INSTALL_PY)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            canonical = (tmp_dir / ".agents" / "skills" / "teaminfo-library").resolve()
            canonical.mkdir(parents=True)
            target = tmp_dir / ".claude" / "skills" / "teaminfo-library"
            target.parent.mkdir(parents=True)
            target.mkdir()
            foreign = tmp_dir / "other_skill"
            foreign.mkdir()

            receipt = {
                "agent_targets": [
                    {"agent": "claude", "path": str(target), "mode": "junction", "ok": True},
                ]
            }

            with (
                mock.patch.object(inst, "_is_windows_junction", return_value=True),
                mock.patch.object(inst.os, "readlink", return_value=str(canonical)),
            ):
                self.assertTrue(inst._is_junction_to_canonical(target, canonical, receipt, "claude"))

            with (
                mock.patch.object(inst, "_is_windows_junction", return_value=True),
                mock.patch.object(inst.os, "readlink", return_value=str(foreign)),
            ):
                self.assertFalse(inst._is_junction_to_canonical(target, canonical, receipt, "claude"))


class Phase4CliUploadAndHttpHardeningTests(LiveServerTestCase):
    """R6.2 regressions for teaminfo_cli.py streaming upload, dry_run JSON, HTTP retries/pooling, and upload API."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cli_mod = _load_script_module("teaminfo_cli_under_test", CLI_PY)

    def setUp(self):
        super().setUp()
        cache.clear()
        self.temp_dir = Path(tempfile.mkdtemp(prefix="ti-phase4-cli-"))
        self.addCleanup(lambda: shutil.rmtree(self.temp_dir, ignore_errors=True))
        self.user = _create_verified_user("p4_alice")
        self.private_group = ArchiveGroup.objects.create(name="P4 Private", is_public=False)
        self.private_group.members.add(self.user)
        self.public_group = ArchiveGroup.objects.create(name="P4 Public", is_public=True)
        self.public_group.members.add(self.user)
        self.folder = Folder.objects.create(group=self.private_group, name="Papers")
        _, self.rw_token = PersonalAccessToken.create_token(
            user=self.user,
            name="p4-rw",
            scopes=["read", "write", "delete"],
        )

    def _run_cli(self, args: list[str], *, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.temp_dir / "home"),
            "XDG_CONFIG_HOME": str(self.temp_dir / "xdg"),
            "PYTHONIOENCODING": "utf-8",
            "TEAMINFO_URL": self.live_server_url,
            "TEAMINFO_TOKEN": self.rw_token,
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(CLI_PY), *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(self.temp_dir),
            timeout=30,
        )

    def test_streaming_multipart_body_and_cli_upload_dry_run_json_preflight(self):
        sample_file = self.temp_dir / "paper.txt"
        payload = b"Streaming upload payload line\n" * 400
        sample_file.write_bytes(payload)

        # 1) _StreamingMultipartBody computes Content-Length and streams chunks without Path.read_bytes
        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read_bytes must not be called")):
            body = self.cli_mod._StreamingMultipartBody(
                fields=[("title", "Streamed Title")],
                file_specs=[("files", sample_file, "paper.txt", "text/plain")],
            )
            self.assertIn("multipart/form-data; boundary=", body.content_type)
            collected = b"".join(body.iter_chunks(chunk_size=1024))
            self.assertEqual(len(collected), len(body))
            self.assertIn(b"Streamed Title", collected)
            self.assertIn(payload[:128], collected)

        # 2) upload --dry-run sends JSON metadata with zero raw file bytes over the wire
        captured_requests: list[dict[str, object]] = []

        class _CaptureHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                captured_requests.append(
                    {
                        "path": self.path,
                        "content_type": self.headers.get("Content-Type", ""),
                        "body": raw_body,
                    }
                )
                resp = json.dumps(
                    {
                        "dry_run": True,
                        "would_create_count": 1,
                        "target_group_ids": [1],
                        "target_folder_id": None,
                        "has_duplicates": False,
                        "public_exposure_confirmation_required": False,
                        "files": [
                            {
                                "index": 0,
                                "filename": "paper.txt",
                                "size": len(payload),
                                "sha256": hashlib.sha256(payload).hexdigest(),
                                "duplicate": False,
                                "matching_materials": [],
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        server = _ThreadedServer(("127.0.0.1", 0), _CaptureHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            res_dry = self._run_cli(
                ["upload", str(sample_file), "--group", str(self.private_group.pk), "--dry-run", "--json"],
                extra_env={"TEAMINFO_URL": f"http://127.0.0.1:{server.server_port}"},
            )
            self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
            self.assertEqual(len(captured_requests), 1)
            ctype_sent = str(captured_requests[0]["content_type"])
            raw_sent = bytes(captured_requests[0]["body"])
            self.assertIn("application/json", ctype_sent)
            self.assertNotIn(b"Streaming upload payload line", raw_sent)
            sent_json = json.loads(raw_sent.decode("utf-8"))
            self.assertTrue(sent_json["dry_run"])
            self.assertEqual(sent_json["file_manifests"][0]["filename"], "paper.txt")
            self.assertEqual(sent_json["file_manifests"][0]["size"], len(payload))
            self.assertEqual(sent_json["file_manifests"][0]["sha256"], hashlib.sha256(payload).hexdigest())
        finally:
            server.shutdown()
            server.server_close()

        # 3) Live server upload + replace using streaming multipart body
        res_up = self._run_cli(
            [
                "upload",
                str(sample_file),
                "--group",
                str(self.private_group.pk),
                "--title",
                "Streamed Live Material",
                "--json",
            ]
        )
        self.assertEqual(res_up.returncode, 0, res_up.stderr)
        up_json = json.loads(res_up.stdout)
        mat_id = up_json["items"][0]["id"]
        ver_tok = up_json["items"][0]["version_token"]

        v2_file = self.temp_dir / "paper_v2.txt"
        v2_file.write_bytes(b"Version 2 content")
        res_rep = self._run_cli(["replace", str(mat_id), str(v2_file), "--expected-updated-at", ver_tok, "--json"])
        self.assertEqual(res_rep.returncode, 0, res_rep.stderr)
        rep_json = json.loads(res_rep.stdout)
        self.assertEqual(rep_json["current_version"]["version_number"], 2)

    def test_upload_endpoint_json_dry_run_validation_and_multipart_preservation(self):
        auth = {"HTTP_AUTHORIZATION": f"Bearer {self.rw_token}"}
        existing_bytes = b"Already in archive"
        existing_sha = hashlib.sha256(existing_bytes).hexdigest()
        mat = Material.objects.create(title="Existing", uploaded_by=self.user)
        mat.groups.add(self.private_group)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile("existing.txt", existing_bytes),
            original_name="existing.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=len(existing_bytes),
            sha256=existing_sha,
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])

        # dry_run=False over JSON rejected
        r_live_json = self.client.post(
            "/api/v1/materials/upload/",
            data=json.dumps(
                {
                    "dry_run": False,
                    "group_ids": [self.private_group.pk],
                    "file_manifests": [{"filename": "a.txt", "size": 5}],
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_live_json.status_code, 400)

        # Valid JSON dry_run detects duplicate and respects public exposure flag
        r_dry = self.client.post(
            "/api/v1/materials/upload/",
            data=json.dumps(
                {
                    "dry_run": True,
                    "group_ids": [self.private_group.pk, self.public_group.pk],
                    "file_manifests": [{"filename": "copy.txt", "size": len(existing_bytes), "sha256": existing_sha}],
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_dry.status_code, 200, r_dry.content)
        data = r_dry.json()
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["would_create_count"], 1)
        self.assertTrue(data["has_duplicates"])
        self.assertTrue(data["public_exposure_confirmation_required"])

        # Bool size / negative size / empty cleaned filename / invalid sha256 -> 400
        for bad_manifest in (
            {"filename": "ok.txt", "size": True},
            {"filename": "ok.txt", "size": -1},
            {"filename": "   ", "size": 10},
            {"filename": "/../", "size": 10},
            {"filename": "ok.txt", "size": 10, "sha256": "xyz"},
        ):
            r_bad = self.client.post(
                "/api/v1/materials/upload/",
                data=json.dumps(
                    {"dry_run": True, "group_ids": [self.private_group.pk], "file_manifests": [bad_manifest]}
                ),
                content_type="application/json",
                **auth,
            )
            self.assertEqual(r_bad.status_code, 400, f"manifest={bad_manifest} body={r_bad.content}")

        # Oversized single file / batch size -> 413
        with override_settings(MAX_UPLOAD_SIZE=100, MAX_BATCH_UPLOAD_SIZE=150):
            r_big_single = self.client.post(
                "/api/v1/materials/upload/",
                data=json.dumps(
                    {
                        "dry_run": True,
                        "group_ids": [self.private_group.pk],
                        "file_manifests": [{"filename": "big.bin", "size": 101}],
                    }
                ),
                content_type="application/json",
                **auth,
            )
            self.assertEqual(r_big_single.status_code, 413)

            r_big_batch = self.client.post(
                "/api/v1/materials/upload/",
                data=json.dumps(
                    {
                        "dry_run": True,
                        "group_ids": [self.private_group.pk],
                        "file_manifests": [
                            {"filename": "a.bin", "size": 80},
                            {"filename": "b.bin", "size": 80},
                        ],
                    }
                ),
                content_type="application/json",
                **auth,
            )
            self.assertEqual(r_big_batch.status_code, 413)

        # Multipart dry_run=False upload still works identically
        r_multi = self.client.post(
            "/api/v1/materials/upload/",
            data={
                "group_ids": str(self.private_group.pk),
                "files": SimpleUploadedFile("real.txt", b"Multipart still works"),
            },
            **auth,
        )
        self.assertEqual(r_multi.status_code, 201, r_multi.content)

    def test_upload_endpoint_json_dry_run_validates_top_level_publication(self):
        auth = {"HTTP_AUTHORIZATION": f"Bearer {self.rw_token}"}
        r_bad_pub = self.client.post(
            "/api/v1/materials/upload/",
            data=json.dumps(
                {
                    "dry_run": True,
                    "group_ids": [self.private_group.pk],
                    "record_type": "publication",
                    "publication": {"publication_year": "invalid-year"},
                    "file_manifests": [{"filename": "paper.pdf", "size": 100}],
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_bad_pub.status_code, 400, r_bad_pub.content)
        self.assertEqual(r_bad_pub.json()["error"]["code"], "VALIDATION_ERROR")

    def test_open_request_pooling_ca_bundle_redirect_429_and_idempotent_retries(self):
        attempts: list[tuple[str, str]] = []
        server_state = {"accept_count": 0, "mode": "pool"}

        class _PoolServer(_ThreadedServer):
            def get_request(self):
                conn, addr = super().get_request()
                server_state["accept_count"] += 1
                return conn, addr

        class _PoolHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):
                attempts.append(("GET", self.path))
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/ok")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/429-short":
                    if len([a for a in attempts if a[1] == "/429-short"]) == 1:
                        body = b'{"error":{"code":"RATE_LIMITED","message":"slow down"}}'
                        self.send_response(429)
                        self.send_header("Retry-After", "0")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        body = b'{"ok":true}'
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                elif self.path == "/429-long":
                    body = b'{"error":{"code":"RATE_LIMITED","message":"too long"}}'
                    self.send_response(429)
                    self.send_header("Retry-After", "10")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/503-recover":
                    if len([a for a in attempts if a[1] == "/503-recover"]) == 1:
                        body = b"upstream busy"
                        self.send_response(503)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        body = b'{"recovered":true}'
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                elif self.path == "/500-immediate":
                    body = b"internal error"
                    self.send_response(500)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_POST(self):
                attempts.append(("POST", self.path))
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                body = b"bad gateway"
                self.send_response(502)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = _PoolServer(("127.0.0.1", 0), _PoolHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"

            # 1) Keep-alive connection reuse across multiple 200 GETs, then discard on >=400
            with self.cli_mod._open_request(method="GET", url=f"{base}/ok1", token=self.rw_token, timeout=5.0) as r1:
                self.assertEqual(r1.length, 11)
                self.assertEqual(r1.read(), b'{"ok":true}')
            with self.cli_mod._open_request(method="GET", url=f"{base}/ok2", token=self.rw_token, timeout=5.0) as r2:
                self.assertEqual(r2.read(), b'{"ok":true}')
            self.assertEqual(server_state["accept_count"], 1)

            # 2) Redirect refused without following
            with self.assertRaises(self.cli_mod.CLIError) as redir_cm:
                self.cli_mod._open_request(method="GET", url=f"{base}/redirect", token=self.rw_token, timeout=5.0)
            self.assertEqual(redir_cm.exception.code, "UNSAFE_REDIRECT")

            # After 3xx/error, pooled connection was discarded -> next request accepts a fresh TCP connection
            before_accepts = server_state["accept_count"]
            with self.cli_mod._open_request(method="GET", url=f"{base}/ok3", token=self.rw_token, timeout=5.0) as r3:
                self.assertEqual(r3.read(), b'{"ok":true}')
            self.assertGreater(server_state["accept_count"], before_accepts)

            # 3) 429 Retry-After <= 5s retries and succeeds; > 5s fast-fails RATE_LIMITED
            with self.cli_mod._open_request(
                method="GET", url=f"{base}/429-short", token=self.rw_token, timeout=5.0
            ) as r4:
                self.assertEqual(r4.read(), b'{"ok":true}')
            with self.assertRaises(self.cli_mod.CLIError) as r429_cm:
                self.cli_mod._open_request(method="GET", url=f"{base}/429-long", token=self.rw_token, timeout=5.0)
            self.assertEqual(r429_cm.exception.code, "RATE_LIMITED")

            # 4) GET 503 retries; GET 500 does not retry; POST 502 does not retry
            with self.cli_mod._open_request(
                method="GET", url=f"{base}/503-recover", token=self.rw_token, timeout=5.0
            ) as r5:
                self.assertEqual(r5.read(), b'{"recovered":true}')
            with self.assertRaises(self.cli_mod.CLIError):
                self.cli_mod._open_request(method="GET", url=f"{base}/500-immediate", token=self.rw_token, timeout=5.0)
            self.assertEqual(len([a for a in attempts if a == ("GET", "/500-immediate")]), 1)

            with self.assertRaises(self.cli_mod.CLIError):
                self.cli_mod._open_request(
                    method="POST", url=f"{base}/post-502", token=self.rw_token, timeout=5.0, body=b"{}"
                )
            self.assertEqual(len([a for a in attempts if a == ("POST", "/post-502")]), 1)
        finally:
            server.shutdown()
            server.server_close()

        # 5) Invalid TEAMINFO_CA_BUNDLE rejected cleanly; valid PEM CA bundle works against TLS
        bad_ca = self._run_cli(
            ["doctor", "--json"], extra_env={"TEAMINFO_CA_BUNDLE": str(self.temp_dir / "missing.pem")}
        )
        self.assertNotEqual(bad_ca.returncode, 0)
        self.assertNotIn("Traceback", bad_ca.stderr)

        cert_path, key_path = _make_self_signed_cert(self.temp_dir)

        class _TLSPing(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):
                body = json.dumps({"server_version": "1.0.0", "skill_version": "1.0.0"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        tls_srv = _ThreadedServer(("127.0.0.1", 0), _TLSPing)
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        tls_srv.socket = ssl_ctx.wrap_socket(tls_srv.socket, server_side=True)
        threading.Thread(target=tls_srv.serve_forever, daemon=True).start()
        try:
            with self.cli_mod._open_request(
                method="GET",
                url=f"https://127.0.0.1:{tls_srv.server_port}/api/v1/capabilities/",
                token=self.rw_token,
                timeout=5.0,
                ca_bundle=str(cert_path),
            ) as resp:
                self.assertEqual(json.loads(resp.read().decode("utf-8"))["skill_version"], "1.0.0")
        finally:
            tls_srv.shutdown()
            tls_srv.server_close()

    def test_live_nginx_edge_wait_until_ready_uses_status_endpoint(self):
        import re

        import requests

        from tests.integration.test_nginx_edge import LiveNginxEdgeTopologyTests

        def _make_material(title: str, status: str, *, error_message: str = "") -> Material:
            mat = Material.objects.create(title=title, uploaded_by=self.user, folder=self.folder)
            mat.groups.add(self.private_group)
            ver = MaterialVersion.objects.create(
                material=mat,
                version_number=1,
                original_file=SimpleUploadedFile(f"{status}.txt", b"hello", content_type="text/plain"),
                original_name=f"{status}.txt",
                extension=".txt",
                file_size=5,
                status=status,
                error_message=error_message,
                created_by=self.user,
            )
            mat.current_version = ver
            mat.save(update_fields=["current_version"])
            return mat

        with override_settings(MEDIA_ROOT=self.temp_dir / "files"):
            ready_mat = _make_material("Ready Edge Sample", MaterialVersion.Status.READY)
            failed_mat = _make_material(
                "Failed Edge Sample",
                MaterialVersion.Status.FAILED,
                error_message="mock ocr failure",
            )
            pending_mat = _make_material("Pending Edge Sample", MaterialVersion.Status.PENDING)

        base_url = self.live_server_url.rstrip("/") + "/"
        sess = requests.Session()
        self.addCleanup(sess.close)
        login_url = f"{base_url}login/"
        login_page = sess.get(login_url, timeout=10)
        login_page.raise_for_status()
        csrf = sess.cookies.get("csrftoken") or re.search(
            r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', login_page.text
        ).group(1)
        login_resp = sess.post(
            login_url,
            data={"username": self.user.username, "password": "Password123!", "csrfmiddlewaretoken": csrf},
            headers={"Referer": login_url},
            allow_redirects=True,
            timeout=10,
        )
        self.assertEqual(login_resp.status_code, 200)
        self.assertNotIn("/login/", login_resp.url)

        with (
            mock.patch.object(LiveNginxEdgeTopologyTests, "base_url", base_url),
            mock.patch.object(LiveNginxEdgeTopologyTests, "session", sess, create=True),
        ):
            LiveNginxEdgeTopologyTests._wait_until_ready(str(ready_mat.pk), timeout=1.0)
            with self.assertRaisesRegex(AssertionError, r"FAILED.*mock ocr failure"):
                LiveNginxEdgeTopologyTests._wait_until_ready(str(failed_mat.pk), timeout=1.0)
            with self.assertRaises(TimeoutError):
                LiveNginxEdgeTopologyTests._wait_until_ready(str(pending_mat.pk), timeout=0.2)


class Phase4McpServerTests(LiveServerTestCase):
    """R6.2 regressions for skills/teaminfo-library/scripts/teaminfo_mcp.py and skill_bundle_available."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.temp_dir = Path(tempfile.mkdtemp(prefix="ti-phase4-mcp-"))
        self.addCleanup(lambda: shutil.rmtree(self.temp_dir, ignore_errors=True))
        self.user = _create_verified_user("p4_mcp_user")
        self.group = ArchiveGroup.objects.create(name="MCP Group", is_public=False)
        self.group.members.add(self.user)
        self.mat = Material.objects.create(title="-dash-prefixed MCP Paper", uploaded_by=self.user)
        self.mat.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=self.mat,
            version_number=1,
            original_file=SimpleUploadedFile("mcp.txt", b"MCP paper content"),
            original_name="mcp.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=17,
            sha256=hashlib.sha256(b"MCP paper content").hexdigest(),
            extracted_text="MCP paper content",
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        self.mat.current_version = ver
        self.mat.save(update_fields=["current_version"])
        _, self.token = PersonalAccessToken.create_token(
            user=self.user,
            name="mcp-rw",
            scopes=["read", "write", "delete"],
        )

    def test_skill_bundle_requires_teaminfo_mcp(self):
        self.assertTrue(skill_bundle_available())
        partial_skill = self.temp_dir / "partial_skill"
        (partial_skill / "scripts").mkdir(parents=True)
        (partial_skill / "SKILL.md").write_text(
            "---\nname: teaminfo-library\ndescription: Use when x.\n---\n", encoding="utf-8"
        )
        (partial_skill / "scripts" / "teaminfo_cli.py").write_text('CLI_VERSION = "1.0.0"\n', encoding="utf-8")
        self.assertFalse(skill_bundle_available(partial_skill))

    def test_mcp_cli_flags_and_jsonrpc_stdio_protocol(self):
        for flag in ("--help", "--version"):
            res = subprocess.run([sys.executable, str(MCP_PY), flag], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr)

        env = os.environ.copy()
        env["TEAMINFO_URL"] = self.live_server_url
        env["TEAMINFO_TOKEN"] = self.token
        env["PYTHONIOENCODING"] = "utf-8"

        requests_payload = [
            "not valid json\n",
            json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
            + "\n",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "unknown/method"}) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}) + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "nonexistent_tool", "arguments": {}},
                }
            )
            + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "teaminfo_search", "arguments": {"q": "-dash-prefixed"}},
                }
            )
            + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "teaminfo_get_material", "arguments": {"material_id": 99999999}},
                }
            )
            + "\n",
        ]
        proc = subprocess.run(
            [sys.executable, str(MCP_PY)],
            input="".join(requests_payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        # notifications/initialized emits nothing, so 8 responses total
        self.assertEqual(len(lines), 8, lines)

        by_id = {item["id"]: item for item in lines if item.get("id") is not None}
        # 1) Parse error (-32700)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        # 2) id == 0 initialize preserved
        self.assertIn(0, by_id)
        self.assertEqual(by_id[0]["result"]["protocolVersion"], "2024-11-05")
        # 3) ping
        self.assertEqual(by_id[2]["result"], {})
        # 4) unknown method -> -32601
        self.assertEqual(by_id[3]["error"]["code"], -32601)
        # 5) tools/list schema safety
        tools = by_id[4]["result"]["tools"]
        self.assertTrue(tools)
        tool_names = {tool["name"] for tool in tools}
        self.assertTrue(
            {"teaminfo_search", "teaminfo_get_material", "teaminfo_upload", "teaminfo_update_material"}.issubset(
                tool_names
            )
        )
        for tool in tools:
            schema = tool["inputSchema"]
            self.assertFalse(schema.get("additionalProperties", True), tool["name"])
            props = schema.get("properties", {})
            for forbidden in ("token", "cookie", "hard_purge"):
                self.assertNotIn(forbidden, props, f"{tool['name']} must not expose {forbidden}")
        # 6) tools/call forwards '-' prefixed arg cleanly via "--" guard and finds material
        search_res = by_id[6]["result"]
        self.assertFalse(search_res.get("isError", False), search_res)
        self.assertIn("-dash-prefixed MCP Paper", search_res["content"][0]["text"])
        # 7) CLI error -> isError: True and zero PAT leaks
        err_res = by_id[7]["result"]
        self.assertTrue(err_res.get("isError"))
        self.assertNotIn(self.token, err_res["content"][0]["text"])
        # 8) Unknown tool -> -32602
        self.assertEqual(by_id[5]["error"]["code"], -32602)

    def test_mcp_positional_tools_and_null_dry_run_safety(self):
        sample_file = self.temp_dir / "mcp_upload_probe.txt"
        sample_file.write_bytes(b"Probe MCP upload content")

        env = os.environ.copy()
        env["TEAMINFO_URL"] = self.live_server_url
        env["TEAMINFO_TOKEN"] = self.token
        env["PYTHONIOENCODING"] = "utf-8"

        requests_payload = [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "teaminfo_get_material", "arguments": {"material_id": self.mat.pk}},
                }
            )
            + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "teaminfo_get_material", "arguments": {"material_id": 99999999}},
                }
            )
            + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {"name": "teaminfo_read_text", "arguments": {"material_id": self.mat.pk, "limit": 100}},
                }
            )
            + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {"name": "teaminfo_list_tree", "arguments": {"group_id": self.group.pk}},
                }
            )
            + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 14,
                    "method": "tools/call",
                    "params": {"name": "teaminfo_check_hash", "arguments": {"paths": [str(sample_file)]}},
                }
            )
            + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 15,
                    "method": "tools/call",
                    "params": {
                        "name": "teaminfo_upload",
                        "arguments": {
                            "paths": [str(sample_file)],
                            "group_ids": [self.group.pk],
                            "dry_run": None,
                        },
                    },
                }
            )
            + "\n",
        ]
        proc = subprocess.run(
            [sys.executable, str(MCP_PY)],
            input="".join(requests_payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        by_id = {item["id"]: item for item in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}

        # 1) teaminfo_get_material with valid ID succeeds (not CLI_USAGE_ERROR from '--json' after '--')
        get_ok = by_id[10]["result"]
        self.assertFalse(get_ok.get("isError", False), get_ok)
        self.assertEqual(json.loads(get_ok["content"][0]["text"])["id"], self.mat.pk)

        # 2) teaminfo_get_material with missing ID returns structured NOT_FOUND
        get_missing = by_id[11]["result"]
        self.assertTrue(get_missing.get("isError"))
        self.assertEqual(json.loads(get_missing["content"][0]["text"])["code"], "NOT_FOUND")

        # 3) teaminfo_read_text succeeds
        read_ok = by_id[12]["result"]
        self.assertFalse(read_ok.get("isError", False), read_ok)
        self.assertIn("MCP paper content", read_ok["content"][0]["text"])

        # 4) teaminfo_list_tree succeeds
        tree_ok = by_id[13]["result"]
        self.assertFalse(tree_ok.get("isError", False), tree_ok)

        # 5) teaminfo_check_hash with existing path succeeds (does not treat '--json' as a filename)
        chk_ok = by_id[14]["result"]
        self.assertFalse(chk_ok.get("isError", False), chk_ok)

        # 6) teaminfo_upload with dry_run=None must never execute a live upload
        initial_count = Material.objects.count()
        resp_15 = by_id[15]
        if "result" in resp_15:
            up_res = resp_15["result"]
            self.assertFalse(up_res.get("isError", False), up_res)
            self.assertTrue(json.loads(up_res["content"][0]["text"]).get("dry_run"))
        else:
            self.assertEqual(resp_15["error"]["code"], -32602)
        self.assertEqual(Material.objects.count(), initial_count)


class Phase4BenchmarkAndCiRegressionTests(TestCase):
    """R6.3 regressions for scripts/benchmark_scale.py, .github/workflows/ci.yml, and SKILL.md."""

    def test_benchmark_scale_smoke_and_sql_budget_assertion(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_out = Path(tmp) / "bench.json"
            res = subprocess.run(
                [
                    sys.executable,
                    str(BENCHMARK_PY),
                    "--scale",
                    "10",
                    "--runs",
                    "2",
                    "--realistic-text-kb",
                    "2",
                    "--stored-files",
                    "2",
                    "--skip-cwv",
                    "--assert-sql-budget",
                    "--json-out",
                    str(json_out),
                ],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
                timeout=120,
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            report = json.loads(json_out.read_text(encoding="utf-8"))
            sql_labels = {row["label"] for row in report["sql"]}
            http_labels = {row["label"] for row in report["http"]}
            for required_label in (
                "material_detail",
                "folder_browse",
                "quick_search",
                "api_materials",
                "api_workspace_recent",
                "plan_responsibilities",
                "dashboard_unchecked",
                "dashboard_recheck",
            ):
                self.assertIn(required_label, sql_labels)
                self.assertIn(required_label, http_labels)

        # Verify CLI flags and --db-engine choices black-box via --help & parse_args
        help_res = subprocess.run(
            [sys.executable, str(BENCHMARK_PY), "--help"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            timeout=15,
        )
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        for flag in ("--realistic-text-kb", "--stored-files", "--db-engine", "--assert-sql-budget"):
            self.assertIn(flag, help_res.stdout)

        bench_mod = _load_script_module("teaminfo_bench_under_test", BENCHMARK_PY)
        parsed_pg = bench_mod.parse_args(["--db-engine", "postgres", "--assert-sql-budget"])
        self.assertEqual(parsed_pg.db_engine, "postgres")
        self.assertTrue(parsed_pg.assert_sql_budget)
        with self.assertRaises(SystemExit):
            bench_mod.parse_args(["--db-engine", "mysql"])

    def test_ci_workflow_yaml_and_skill_md_requirements(self):
        ci_text = CI_YML.read_text(encoding="utf-8")
        ci_doc = yaml.safe_load(ci_text)
        self.assertIsInstance(ci_doc, dict)
        self.assertIn("jobs", ci_doc)

        triggers = ci_doc.get("on") if "on" in ci_doc else ci_doc.get(True)
        self.assertIsInstance(triggers, dict)
        self.assertEqual(triggers["push"]["branches"], ["main"])
        self.assertEqual(triggers["pull_request"]["branches"], ["main"])
        self.assertTrue(triggers.get("schedule"))
        self.assertIn("workflow_dispatch", triggers)

        concurrency = ci_doc.get("concurrency", {})
        self.assertIn("github.workflow", str(concurrency.get("group", "")))
        self.assertIn("pull_request", str(concurrency.get("cancel-in-progress", "")))
        self.assertIsNot(concurrency.get("cancel-in-progress"), True)

        jobs = ci_doc["jobs"]
        for required_job in (
            "changes",
            "lint-and-checks",
            "unit-tests",
            "e2e-tests",
            "docker-validate",
            "postgres-topology-integration",
        ):
            self.assertIn(required_job, jobs)

        changes_outputs = jobs["changes"].get("outputs", {})
        for out_key in ("code_changed", "docker_changed", "full_matrix"):
            self.assertIn(out_key, changes_outputs)

        for gated_job in ("unit-tests", "e2e-tests", "docker-validate", "postgres-topology-integration"):
            needs = jobs[gated_job].get("needs", [])
            if isinstance(needs, str):
                needs = [needs]
            self.assertIn("changes", needs)
            self.assertIn("needs.changes.outputs.", str(jobs[gated_job].get("if", "")))

        def _job_runs(job_name: str) -> str:
            return "\n".join(str(step.get("run", "")) for step in jobs[job_name].get("steps", []))

        def _job_uses(job_name: str) -> list[str]:
            return [str(step["uses"]) for step in jobs[job_name].get("steps", []) if "uses" in step]

        # lint-and-checks gates
        lint_runs = _job_runs("lint-and-checks")
        self.assertIn("ruff check", lint_runs)
        self.assertIn("ruff format --check", lint_runs)
        self.assertIn("node --check", lint_runs)
        self.assertIn("teaminfo_mcp.py", lint_runs)
        self.assertIn("makemigrations --check --dry-run", lint_runs)
        self.assertIn("check --deploy", lint_runs)
        self.assertIn("TemplateCSPStaticHygieneTests", lint_runs)
        self.assertNotIn("npx --yes skills add . --list", lint_runs)

        # unit-tests parallel coverage + fast DEBUG=1 verification
        unit_runs = _job_runs("unit-tests")
        self.assertIn("coverage run", unit_runs)
        self.assertIn("--parallel-mode", unit_runs)
        self.assertIn("--parallel=auto", unit_runs)
        self.assertIn("coverage combine", unit_runs)
        self.assertIn("--fail-under=85", unit_runs)
        self.assertIn("test_debug_static_handler", unit_runs)

        # e2e-tests weighted shards, Playwright cache, LibreOffice, DEBUG=0 only
        e2e_job = jobs["e2e-tests"]
        e2e_matrix = e2e_job.get("strategy", {}).get("matrix", {})
        self.assertNotIn("debug_flag", e2e_matrix)
        self.assertIn(len(e2e_matrix.get("shard", [])), (3, 4))
        self.assertTrue(any(u.startswith("actions/cache@") for u in _job_uses("e2e-tests")))
        e2e_runs = _job_runs("e2e-tests")
        self.assertIn("libreoffice-writer", e2e_runs)
        self.assertIn("tests/e2e/run_e2e.py", e2e_runs)
        self.assertIn("--shard", e2e_runs)
        self.assertIn("--full-a11y", e2e_runs)
        self.assertNotIn("a11y_axe.py --smoke", e2e_runs)
        e2e_run_step = next(step for step in e2e_job["steps"] if "tests/e2e/run_e2e.py" in str(step.get("run", "")))
        self.assertEqual(str(e2e_run_step.get("env", {}).get("DJANGO_DEBUG")), "0")

        # docker-validate Buildx + GHA cache
        docker_uses = _job_uses("docker-validate")
        self.assertTrue(any(u.startswith("docker/setup-buildx-action@") for u in docker_uses))
        build_steps = [
            step
            for step in jobs["docker-validate"]["steps"]
            if str(step.get("uses", "")).startswith("docker/build-push-action@")
        ]
        self.assertEqual({s["with"]["target"] for s in build_steps}, {"web", "worker"})
        for step in build_steps:
            self.assertIn("type=gha", str(step["with"].get("cache-from", "")))
            self.assertIn("type=gha", str(step["with"].get("cache-to", "")))

        # postgres-topology-integration services, Nginx/DR/Scale, no LibreOffice, no duplicate SQLite bench
        pg_job = jobs["postgres-topology-integration"]
        self.assertEqual(set(pg_job.get("services", {}).keys()), {"postgres", "redis", "meilisearch"})
        pg_runs = _job_runs("postgres-topology-integration")
        self.assertNotIn("libreoffice", pg_runs)
        self.assertIn("PostgresAndServicesTopologyTests", pg_runs)
        self.assertIn("NginxEdgeConfigTests", pg_runs)
        self.assertIn("LiveNginxEdgeTopologyTests", pg_runs)
        rqworker_lines = [line.strip() for line in pg_runs.splitlines() if "manage.py rqworker" in line]
        self.assertEqual(len(rqworker_lines), 1, f"Expected 1 rqworker command in CI, got: {rqworker_lines}")
        rqworker_tokens = rqworker_lines[0].rstrip("&").split()
        rqworker_queues = set(rqworker_tokens[rqworker_tokens.index("rqworker") + 1 :])
        for required_queue in ("search", "notifications", "default", "ocr"):
            self.assertIn(
                required_queue,
                rqworker_queues,
                f"CI rqworker must consume '{required_queue}' queue (found: {rqworker_lines[0]})",
            )
        self.assertIn("restore-check.sh", pg_runs)
        self.assertIn("restore.sh", pg_runs)
        bench_lines = [line.strip() for line in pg_runs.splitlines() if "benchmark_scale.py" in line]
        self.assertEqual(len(bench_lines), 1)
        self.assertIn("--db-engine postgres", bench_lines[0])
        self.assertIn("--assert-sql-budget", bench_lines[0])

        # R1/R6 SKILL.md word-count guard (< 500 words)
        skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertLess(len(skill_md.split()), 500)

    def test_p4_4_benchmark_scale_covers_batch_date_year_routes_and_sql_hygiene(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_out = Path(tmp) / "bench_p4.json"
            res = subprocess.run(
                [
                    sys.executable,
                    str(BENCHMARK_PY),
                    "--scale",
                    "10",
                    "--runs",
                    "1",
                    "--realistic-text-kb",
                    "2",
                    "--stored-files",
                    "2",
                    "--skip-cwv",
                    "--assert-sql-budget",
                    "--json-out",
                    str(json_out),
                ],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
                timeout=120,
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            report = json.loads(json_out.read_text(encoding="utf-8"))
            sql_labels = {row["label"] for row in report["sql"]}
            http_labels = {row["label"] for row in report["http"]}
            for required_label in (
                "upload_batch_detail",
                "upload_batch_status",
                "home_date_filter",
                "home_year_filter",
                "publications_year_filter",
            ):
                self.assertIn(required_label, sql_labels)
                self.assertIn(required_label, http_labels)

        bench_src = BENCHMARK_PY.read_text(encoding="utf-8")
        self.assertIn("UploadBatch", bench_src)
        self.assertIn("extracted_text", bench_src)
        self.assertIn("EXTRACT(", bench_src)

    def test_p4_4_ci_workflow_shellcheck_and_postgres_0018_offset_checks(self):
        ci_text = CI_YML.read_text(encoding="utf-8")
        ci_doc = yaml.safe_load(ci_text)
        lint_steps = ci_doc["jobs"]["lint-and-checks"]["steps"]
        shellcheck_runs = "\n".join(
            str(step.get("run", "")) for step in lint_steps if "shellcheck -S warning" in str(step.get("run", ""))
        )
        self.assertTrue(shellcheck_runs, "lint-and-checks must run shellcheck -S warning")
        repo_scripts = sorted(
            p.relative_to(REPO_ROOT).as_posix()
            for p in REPO_ROOT.rglob("*.sh")
            if not any(part.startswith(".") for part in p.relative_to(REPO_ROOT).parts)
        )
        self.assertTrue(repo_scripts)
        for script_rel in repo_scripts:
            self.assertIn(script_rel, shellcheck_runs)

        pg_steps = ci_doc["jobs"]["postgres-topology-integration"]["steps"]
        topo_step = next(
            (
                step
                for step in pg_steps
                if "tests.integration.test_topology.PostgresAndServicesTopologyTests" in str(step.get("run", ""))
            ),
            None,
        )
        self.assertIsNotNone(topo_step, "postgres-topology-integration must run PostgresAndServicesTopologyTests")
        assert topo_step is not None
        self.assertEqual(str(topo_step.get("env", {}).get("RUN_TOPOLOGY_TESTS")), "1")

        from tests.integration.test_topology import PostgresAndServicesTopologyTests

        self.assertTrue(
            hasattr(
                PostgresAndServicesTopologyTests,
                "test_postgres_0018_pub_date_idx_and_max_db_int32_text_offset_boundary",
            ),
            "PostgresAndServicesTopologyTests must own the 0018 pub_date_idx and MAX_DB_INT32 contract test",
        )


class Phase4McpHardeningTests(TestCase):
    """P4-2 regressions for teaminfo_mcp.py schema validation, timeout, redaction, and bib-import flags."""

    def test_p4_2_validate_tool_arguments_enforces_enum_min_max_and_rejects_bool(self):
        mcp_mod = _load_script_module("teaminfo_mcp_p4_val", MCP_PY)
        bad_calls = [
            ("teaminfo_cite", {"format": "invalid_fmt"}),
            ("teaminfo_search", {"page": 0}),
            ("teaminfo_search", {"page_size": 101}),
            ("teaminfo_read_text", {"material_id": 1, "offset": -1}),
            ("teaminfo_read_text", {"material_id": 1, "limit": 50001}),
            ("teaminfo_search", {"page": True}),
            ("teaminfo_read_text", {"material_id": 1, "offset": False}),
        ]
        with mock.patch.object(
            mcp_mod.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="{}", stderr=""),
        ) as mock_run:
            for idx, (tool_name, args) in enumerate(bad_calls, start=1):
                line = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": idx,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": args},
                    }
                )
                resp = mcp_mod.handle_jsonrpc_line(line)
                self.assertIsNotNone(resp)
                self.assertIn("error", resp, f"Expected JSON-RPC error for {(tool_name, args)}, got {resp}")
                self.assertEqual(resp["error"]["code"], -32602)
            mock_run.assert_not_called()

    def test_p4_2_subprocess_timeout_validation_timeout_expired_oserror_and_redaction(self):
        mcp_mod = _load_script_module("teaminfo_mcp_p4_to", MCP_PY)
        secret_pat = "ti_pat_deadbeef_secret1234567890"

        # Invalid/non-positive/NaN/Inf TEAMINFO_MCP_TIMEOUT must fall back cleanly to 120.0
        for raw_val, expected_timeout in [
            ("5.5", 5.5),
            ("0", 120.0),
            ("-3", 120.0),
            ("nan", 120.0),
            ("inf", 120.0),
            ("not-a-float", 120.0),
        ]:
            with (
                mock.patch.dict(os.environ, {"TEAMINFO_MCP_TIMEOUT": raw_val}, clear=False),
                mock.patch.object(
                    mcp_mod.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="{}", stderr=""),
                ) as mock_run,
            ):
                res = mcp_mod._call_tool("teaminfo_whoami", {})
                self.assertFalse(res.get("isError", False))
                self.assertEqual(mock_run.call_args.kwargs.get("timeout"), expected_timeout)

        # TimeoutExpired -> isError=True, CLI_TIMEOUT, raw PAT scrubbed if echoed
        timeout_exc = subprocess.TimeoutExpired(cmd=["cli", secret_pat], timeout=5.5, stderr=f"timed out {secret_pat}")
        with (
            mock.patch.dict(os.environ, {"TEAMINFO_MCP_TIMEOUT": "5.5"}, clear=False),
            mock.patch.object(mcp_mod.subprocess, "run", side_effect=timeout_exc),
        ):
            res_to = mcp_mod._call_tool("teaminfo_whoami", {})
            self.assertTrue(res_to.get("isError"))
            err_to = json.loads(res_to["content"][0]["text"])
            self.assertEqual(err_to["code"], "CLI_TIMEOUT")
            self.assertNotIn(secret_pat, res_to["content"][0]["text"])

        # OSError -> isError=True, CLI_EXEC_ERROR, scrubbed ti_pat_[REDACTED]
        with mock.patch.object(mcp_mod.subprocess, "run", side_effect=OSError(f"exec boom {secret_pat}")):
            res_os = mcp_mod._call_tool("teaminfo_whoami", {})
            self.assertTrue(res_os.get("isError"))
            err_os = json.loads(res_os["content"][0]["text"])
            self.assertEqual(err_os["code"], "CLI_EXEC_ERROR")
            self.assertNotIn(secret_pat, res_os["content"][0]["text"])
            self.assertIn("ti_pat_[REDACTED]", res_os["content"][0]["text"])

    def test_p4_2_allow_insecure_http_env_passthrough_and_bib_import_schema(self):
        mcp_mod = _load_script_module("teaminfo_mcp_p4_bib", MCP_PY)
        bib_spec = mcp_mod.TOOL_SPECS["teaminfo_bib_import"]
        schema = bib_spec["inputSchema"]
        self.assertFalse(schema.get("additionalProperties", True))
        props = schema["properties"]
        for forbidden in ("token", "cookie", "hard_purge", "purge"):
            self.assertNotIn(forbidden, props)
        for new_prop in ("author_role", "corresponding_authors", "journal_abbreviation", "entry_overrides_json"):
            self.assertIn(new_prop, props)

        cli_args, _ = mcp_mod._build_bib_import_args(
            {
                "bibtex": "@article{k,title={T}}",
                "dry_run": True,
                "author_role": "corresponding",
                "corresponding_authors": "Alice",
                "journal_abbreviation": "IEEE IoT J",
                "entry_overrides_json": '{"0":{"year":2024}}',
            }
        )
        joined = " ".join(cli_args)
        self.assertIn("--author-role", joined)
        self.assertIn("--corresponding-authors", joined)
        self.assertIn("--journal-abbreviation", joined)
        self.assertIn("--entry-overrides-json", joined)

        with (
            mock.patch.dict(os.environ, {"TEAMINFO_ALLOW_INSECURE_HTTP": "1"}, clear=False),
            mock.patch.object(
                mcp_mod.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="{}", stderr=""),
            ) as mock_run,
        ):
            mcp_mod._call_tool("teaminfo_whoami", {})
            passed_env = mock_run.call_args.kwargs.get("env")
            effective_env = passed_env if passed_env is not None else os.environ
            self.assertEqual(effective_env.get("TEAMINFO_ALLOW_INSECURE_HTTP"), "1")
