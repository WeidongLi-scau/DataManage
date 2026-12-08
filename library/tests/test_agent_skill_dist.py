from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import re
import shutil
import socketserver
import subprocess
import sys
import tarfile
import tempfile
import threading
from unittest.mock import patch
import zipfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from library.models import PersonalAccessToken, UserAccountState
from library.services.skill_bundle import build_skill_bundle_artifacts, get_skill_source_dir

User = get_user_model()
REPO_ROOT = Path(settings.BASE_DIR)
SKILL_DIR = REPO_ROOT / "skills" / "teaminfo-library"
INSTALL_PY = SKILL_DIR / "scripts" / "install.py"
INSTALL_SH = SKILL_DIR / "scripts" / "install.sh"
INSTALL_PS1 = SKILL_DIR / "scripts" / "install.ps1"
MARKETPLACE_JSON = REPO_ROOT / ".claude-plugin" / "marketplace.json"


def _import_installer_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("teaminfo_skill_install", INSTALL_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_sha256sums_text(text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in text.strip().splitlines():
        digest, name = line.split("  ", 1)
        parsed[name.strip()] = digest.strip()
    return parsed


class SkillBundleEndpointAuthAndHeadersTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="bundle_member", password="BundleUserPass123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.pending_user = User.objects.create_user(username="bundle_pending", password="BundleUserPass123!")
        UserAccountState.objects.create(user=self.pending_user, must_change_password=True)
        self.routes = (
            ("agent_skill_bundle_tar", "application/gzip", 'attachment; filename="bundle.tar.gz"'),
            ("agent_skill_bundle_zip", "application/zip", 'attachment; filename="bundle.zip"'),
            ("agent_skill_sha256sums", "text/plain; charset=utf-8", 'inline; filename="SHA256SUMS"'),
        )

    def test_anonymous_redirects_to_login(self):
        for name, _, _ in self.routes:
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302, name)
            self.assertIn(reverse("login"), resp["Location"])

    def test_must_change_password_user_redirected_before_bundle_access(self):
        self.client.force_login(self.pending_user)
        for name, _, _ in self.routes:
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302, name)
            self.assertIn(reverse("first_password_change"), resp["Location"])
        skill_resp = self.client.get(reverse("agent_skill"))
        self.assertEqual(skill_resp.status_code, 302)
        self.assertIn(reverse("first_password_change"), skill_resp["Location"])

    def test_post_rejected_and_get_returns_security_headers(self):
        self.client.force_login(self.user)
        for name, content_type, disposition in self.routes:
            post_resp = self.client.post(reverse(name))
            self.assertEqual(post_resp.status_code, 405, name)

            get_resp = self.client.get(reverse(name))
            self.assertEqual(get_resp.status_code, 200, name)
            self.assertEqual(get_resp["Content-Type"], content_type)
            self.assertEqual(get_resp["Content-Disposition"], disposition)
            self.assertEqual(get_resp["X-Content-Type-Options"], "nosniff")
            self.assertIn("private", get_resp["Cache-Control"])
            self.assertIn("no-store", get_resp["Cache-Control"])
            self.assertEqual(int(get_resp["Content-Length"]), len(get_resp.content))


class SkillBundleDeterminismAndZeroSecretsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="det_member", password="DetUserPass123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.pat, self.raw_pat = PersonalAccessToken.create_token(
            user=self.user,
            name="Distribution Test Token",
            scopes=["read", "write"],
        )

    def test_bundle_determinism_checksums_contents_and_zero_secrets(self):
        self.client.force_login(self.user)

        tar_1 = self.client.get(reverse("agent_skill_bundle_tar")).content
        tar_2 = self.client.get(reverse("agent_skill_bundle_tar")).content
        zip_1 = self.client.get(reverse("agent_skill_bundle_zip")).content
        zip_2 = self.client.get(reverse("agent_skill_bundle_zip")).content
        sums_text = self.client.get(reverse("agent_skill_sha256sums")).content.decode("utf-8")

        self.assertEqual(tar_1, tar_2)
        self.assertEqual(zip_1, zip_2)

        sums = _parse_sha256sums_text(sums_text)
        self.assertEqual(set(sums.keys()), {"bundle.tar.gz", "bundle.zip"})
        self.assertEqual(sums["bundle.tar.gz"], hashlib.sha256(tar_1).hexdigest())
        self.assertEqual(sums["bundle.zip"], hashlib.sha256(zip_1).hexdigest())

        required_members = {
            "teaminfo-library/SKILL.md",
            "teaminfo-library/scripts/teaminfo_cli.py",
            "teaminfo-library/scripts/teaminfo_mcp.py",
            "teaminfo-library/scripts/install.py",
            "teaminfo-library/scripts/install.sh",
            "teaminfo-library/scripts/install.ps1",
            "teaminfo-library/references/cli-reference.md",
            "teaminfo-library/references/workflows.md",
            "teaminfo-library/references/safety-and-conflicts.md",
        }
        pat_re = re.compile(rb"ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{8,}")
        secret_bytes = settings.SECRET_KEY.encode("utf-8")
        raw_pat_bytes = self.raw_pat.encode("utf-8")

        self.assertNotIn(raw_pat_bytes, sums_text.encode("utf-8"))
        self.assertNotIn(secret_bytes, sums_text.encode("utf-8"))

        # Verify tar.gz members
        tar_files: set[str] = set()
        with tarfile.open(fileobj=io.BytesIO(tar_1), mode="r:gz") as tf:
            for member in tf.getmembers():
                self.assertTrue(member.name == "teaminfo-library" or member.name.startswith("teaminfo-library/"))
                self.assertFalse(
                    member.issym() or member.islnk() or member.isfifo() or member.ischr() or member.isblk()
                )
                self.assertNotIn("__pycache__", member.name)
                self.assertFalse(member.name.endswith((".pyc", ".pyo", ".DS_Store", ".env", "config.json")))
                if member.isfile():
                    tar_files.add(member.name)
                    fh = tf.extractfile(member)
                    self.assertIsNotNone(fh)
                    data = fh.read()
                    self.assertIsNone(pat_re.search(data), member.name)
                    self.assertNotIn(raw_pat_bytes, data, member.name)
                    self.assertNotIn(secret_bytes, data, member.name)
                    self.assertNotIn(b"DetUserPass123!", data, member.name)
        self.assertTrue(required_members.issubset(tar_files))

        # Verify zip members
        zip_files: set[str] = set()
        with zipfile.ZipFile(io.BytesIO(zip_1), mode="r") as zf:
            for info in zf.infolist():
                clean_name = info.filename.rstrip("/")
                self.assertTrue(clean_name == "teaminfo-library" or clean_name.startswith("teaminfo-library/"))
                self.assertNotIn("__pycache__", clean_name)
                self.assertFalse(clean_name.endswith((".pyc", ".pyo", ".DS_Store", ".env", "config.json")))
                if not info.is_dir():
                    zip_files.add(info.filename)
                    data = zf.read(info)
                    self.assertIsNone(pat_re.search(data), info.filename)
                    self.assertNotIn(raw_pat_bytes, data, info.filename)
                    self.assertNotIn(secret_bytes, data, info.filename)
                    self.assertNotIn(b"DetUserPass123!", data, info.filename)
        self.assertEqual(tar_files, zip_files)

    def test_builder_excludes_junk_files_and_blocks_embedded_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy_dir = Path(tmp) / "teaminfo-library"
            shutil.copytree(get_skill_source_dir(), copy_dir)
            (copy_dir / "__pycache__").mkdir(exist_ok=True)
            (copy_dir / "__pycache__" / "teaminfo_cli.cpython-313.pyc").write_bytes(b"bytecode")
            (copy_dir / ".DS_Store").write_bytes(b"junk")
            (copy_dir / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
            (copy_dir / "config.json").write_text(json.dumps({"token": self.raw_pat}), encoding="utf-8")

            artifacts = build_skill_bundle_artifacts(copy_dir)
            with tarfile.open(fileobj=io.BytesIO(artifacts.tar_bytes), mode="r:gz") as tf:
                names = [m.name for m in tf.getmembers()]
            self.assertFalse(
                any("__pycache__" in n or n.endswith(("config.json", ".DS_Store", ".env.local")) for n in names)
            )

            # If a normal file accidentally contains a real PAT token, refuse bundling
            (copy_dir / "references" / "leaked.md").write_text(f"token={self.raw_pat}\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_skill_bundle_artifacts(copy_dir)


class AgentSkillPageBundleAndCSPHygieneTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="ui_member", password="UiUserPass123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.pat, self.raw_pat = PersonalAccessToken.create_token(user=self.user, name="UI Token", scopes=["read"])

    @override_settings(TEAMINFO_SKILL_VERSION="1.2.3", TEAMINFO_MIN_SKILL_VERSION="1.1.0")
    def test_agent_skill_page_renders_bundle_links_hashes_versions_and_strict_csp(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("agent_skill"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertIn(reverse("agent_skill_bundle_tar"), html)
        self.assertIn(reverse("agent_skill_bundle_zip"), html)
        self.assertIn(reverse("agent_skill_sha256sums"), html)
        self.assertIn("1.2.3", html)
        self.assertIn("1.1.0", html)
        self.assertIn("npx skills add", html)
        self.assertIn("sha256sum -c --ignore-missing SHA256SUMS", html)
        self.assertIn(".claude-plugin/marketplace.json", html)
        self.assertNotIn(self.raw_pat, html)

        sums = _parse_sha256sums_text(self.client.get(reverse("agent_skill_sha256sums")).content.decode("utf-8"))
        self.assertIn(sums["bundle.tar.gz"], html)
        self.assertIn(sums["bundle.zip"], html)

        csp = resp["Content-Security-Policy"]
        self.assertIn("default-src 'self'", csp)
        self.assertIn("style-src 'self'", csp)
        self.assertNotIn("'unsafe-inline'", csp)
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE))
        self.assertIsNone(re.search(r"\sstyle\s*=", html, re.IGNORECASE))
        self.assertNotIn("javascript:", html.lower())
        self.assertNotIn("<style", html.lower())


class SkillInstallerBehaviorTests(TestCase):
    def _run_installer(self, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(INSTALL_PY), *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_source_install_check_tamper_update_and_uninstall_preserves_siblings(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            sibling_canonical = home / ".agents" / "skills" / "other-skill"
            sibling_claude = home / ".claude" / "skills" / "other-skill"
            sibling_canonical.mkdir(parents=True)
            sibling_claude.mkdir(parents=True)
            (sibling_canonical / "SKILL.md").write_text("sibling", encoding="utf-8")
            (sibling_claude / "SKILL.md").write_text("sibling", encoding="utf-8")

            res = self._run_installer("--home", str(home), "--source", str(SKILL_DIR), "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            canonical = home / ".agents" / "skills" / "teaminfo-library"
            self.assertEqual(Path(data["canonical_dir"]).resolve(), canonical.resolve())
            self.assertTrue((canonical / "SKILL.md").is_file())
            self.assertTrue((canonical / ".teaminfo-install.json").is_file())

            for agent_dir in (".claude", ".codex", ".gemini", ".cursor"):
                link = home / agent_dir / "skills" / "teaminfo-library"
                self.assertTrue(link.is_symlink(), f"Expected symlink at {link}")
                self.assertEqual(link.resolve(), canonical.resolve())

            check_ok = self._run_installer("--home", str(home), "--check", "--json")
            self.assertEqual(check_ok.returncode, 0, check_ok.stderr)
            self.assertTrue(json.loads(check_ok.stdout)["ok"])

            # Tamper a file -> --check fails
            (canonical / "references" / "workflows.md").write_text("tampered\n", encoding="utf-8")
            check_bad = self._run_installer("--home", str(home), "--check", "--json")
            self.assertEqual(check_bad.returncode, 2)
            self.assertIn("INTEGRITY_FAILED", check_bad.stderr)

            # --update repairs tampered installation
            upd = self._run_installer("--home", str(home), "--source", str(SKILL_DIR), "--update", "--json")
            self.assertEqual(upd.returncode, 0, upd.stderr)
            check_fixed = self._run_installer("--home", str(home), "--check", "--json")
            self.assertEqual(check_fixed.returncode, 0, check_fixed.stderr)

            # --uninstall cleans teaminfo-library and preserves sibling skills
            uninst = self._run_installer("--home", str(home), "--uninstall", "--json")
            self.assertEqual(uninst.returncode, 0, uninst.stderr)
            self.assertFalse(canonical.exists())
            for agent_dir in (".claude", ".codex", ".gemini", ".cursor"):
                link = home / agent_dir / "skills" / "teaminfo-library"
                self.assertFalse(link.exists() or link.is_symlink())
            self.assertTrue((sibling_canonical / "SKILL.md").is_file())
            self.assertTrue((sibling_claude / "SKILL.md").is_file())

    def test_bundle_tar_zip_checksum_verification_and_copy_mode(self):
        artifacts = build_skill_bundle_artifacts()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tar_path = tmp_path / "bundle.tar.gz"
            zip_path = tmp_path / "bundle.zip"
            sha_path = tmp_path / "SHA256SUMS"
            tar_path.write_bytes(artifacts.tar_bytes)
            zip_path.write_bytes(artifacts.zip_bytes)
            sha_path.write_text(artifacts.sha256sums_text, encoding="utf-8")

            home_tar = tmp_path / "home_tar"
            res_tar = self._run_installer(
                "--home",
                str(home_tar),
                "--bundle",
                str(tar_path),
                "--sha256-file",
                str(sha_path),
                "--agents",
                "claude,antigravity,opencode",
                "--json",
            )
            self.assertEqual(res_tar.returncode, 0, res_tar.stderr)
            self.assertTrue((home_tar / ".gemini" / "antigravity" / "skills" / "teaminfo-library").is_symlink())
            self.assertTrue((home_tar / ".config" / "opencode" / "skills" / "teaminfo-library").is_symlink())

            home_zip = tmp_path / "home_zip"
            res_zip = self._run_installer(
                "--home",
                str(home_zip),
                "--bundle",
                str(zip_path),
                "--sha256-file",
                str(sha_path),
                "--copy",
                "--agents",
                "claude,cursor",
                "--json",
            )
            self.assertEqual(res_zip.returncode, 0, res_zip.stderr)
            copied_claude = home_zip / ".claude" / "skills" / "teaminfo-library"
            self.assertTrue(copied_claude.is_dir() and not copied_claude.is_symlink())
            self.assertTrue((copied_claude / "SKILL.md").is_file())
            self.assertEqual(
                self._run_installer("--home", str(home_zip), "--check", "--agents", "claude,cursor").returncode, 0
            )

            # Tampered bundle fails SHA-256 check
            bad_tar = tmp_path / "bundle.tar.gz"
            bad_tar.write_bytes(artifacts.tar_bytes + b"tamper")
            res_bad = self._run_installer(
                "--home",
                str(tmp_path / "home_bad"),
                "--bundle",
                str(bad_tar),
                "--sha256-file",
                str(sha_path),
            )
            self.assertEqual(res_bad.returncode, 2)
            self.assertIn("SHA256_MISMATCH", res_bad.stderr)

    def test_bundle_traversal_and_symlink_entries_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bad_tar = tmp_path / "evil.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                info = tarfile.TarInfo("../escape.txt")
                data = b"pwn"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            res = self._run_installer(
                "--home",
                str(tmp_path / "home"),
                "--bundle",
                str(bad_tar),
                "--no-verify-sha256",
            )
            self.assertEqual(res.returncode, 2)
            self.assertIn("UNSAFE_ARCHIVE", res.stderr)

            sym_tar = tmp_path / "sym.tar.gz"
            with tarfile.open(sym_tar, "w:gz") as tf:
                sinfo = tarfile.TarInfo("teaminfo-library/link")
                sinfo.type = tarfile.SYMTYPE
                sinfo.linkname = "/etc/passwd"
                tf.addfile(sinfo)
            res_sym = self._run_installer(
                "--home",
                str(tmp_path / "home2"),
                "--bundle",
                str(sym_tar),
                "--no-verify-sha256",
            )
            self.assertEqual(res_sym.returncode, 2)
            self.assertIn("UNSAFE_ARCHIVE", res_sym.stderr)

    def test_bundle_url_and_capabilities_drift_check_against_local_http_server(self):
        artifacts = build_skill_bundle_artifacts()
        caps_payload = {
            "server_version": "1.0.0",
            "skill_version": "1.2.0",
            "min_skill_version": "1.0.0",
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/bundle.tar.gz":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/gzip")
                    self.end_headers()
                    self.wfile.write(artifacts.tar_bytes)
                elif self.path == "/SHA256SUMS":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(artifacts.sha256sums_text.encode("utf-8"))
                elif self.path == "/api/v1/capabilities/":
                    body = json.dumps(caps_payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        class ReusableTCPServer(socketserver.TCPServer):
            allow_reuse_address = True

        with ReusableTCPServer(("127.0.0.1", 0), Handler) as srv:
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}"
                with tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp) / "home"
                    res = self._run_installer(
                        "--home",
                        str(home),
                        "--bundle-url",
                        f"{base_url}/bundle.tar.gz",
                        "--json",
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)

                    # Drift detected: exit 0 by default, exit 2 with --strict
                    drift = self._run_installer("--home", str(home), "--check", "--url", base_url, "--json")
                    self.assertEqual(drift.returncode, 0, drift.stderr)
                    self.assertTrue(json.loads(drift.stdout)["version_drift"])

                    strict_drift = self._run_installer(
                        "--home", str(home), "--check", "--url", base_url, "--strict", "--json"
                    )
                    self.assertEqual(strict_drift.returncode, 2)

                    # Incompatible min_skill_version -> always exit 2
                    caps_payload["min_skill_version"] = "2.0.0"
                    incompat = self._run_installer("--home", str(home), "--check", "--url", base_url, "--json")
                    self.assertEqual(incompat.returncode, 2)
                    self.assertIn("SKILL_VERSION_INCOMPATIBLE", incompat.stderr)
            finally:
                srv.shutdown()

    def test_bundle_url_case_insensitive_zip_suffix(self):
        artifacts = build_skill_bundle_artifacts()
        canonical_sums = artifacts.sha256sums_text

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/BUNDLE.ZIP":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.end_headers()
                    self.wfile.write(artifacts.zip_bytes)
                elif self.path == "/SHA256SUMS":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(canonical_sums.encode("utf-8"))
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        class ReusableTCPServer(socketserver.TCPServer):
            allow_reuse_address = True

        with ReusableTCPServer(("127.0.0.1", 0), Handler) as srv:
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}"
                with tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp) / "home"
                    res = self._run_installer(
                        "--home",
                        str(home),
                        "--agents",
                        "codex",
                        "--bundle-url",
                        f"{base_url}/BUNDLE.ZIP",
                        "--json",
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    payload = json.loads(res.stdout)
                    self.assertEqual(payload["bundle_sha256"], artifacts.zip_sha256)
                    self.assertTrue((home / ".codex" / "skills" / "teaminfo-library" / "SKILL.md").exists())
            finally:
                srv.shutdown()

    def test_non_utf8_sha256sums_returns_exit_2_without_traceback(self):
        artifacts = build_skill_bundle_artifacts()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            home = tmp_dir / "home"
            bundle_path = tmp_dir / "bundle.tar.gz"
            bundle_path.write_bytes(artifacts.tar_bytes)
            bad_sums = tmp_dir / "BAD_SHA256SUMS"
            bad_sums.write_bytes(b"\xff\xfe\x00\x01")

            # 1) Local bundle + non-UTF-8 --sha256-file -> exit 2 INVALID_SHA256SUMS JSON
            res_install = self._run_installer(
                "--home",
                str(home),
                "--agents",
                "none",
                "--bundle",
                str(bundle_path),
                "--sha256-file",
                str(bad_sums),
                "--json",
            )
            self.assertEqual(res_install.returncode, 2, res_install.stderr)
            self.assertNotIn("Traceback", res_install.stderr)
            self.assertEqual(json.loads(res_install.stderr)["error"]["code"], "INVALID_SHA256SUMS")

            # 2) Valid install then --check with non-UTF-8 --sha256-file -> exit 2 INVALID_SHA256SUMS
            res_ok = self._run_installer(
                "--home",
                str(home),
                "--agents",
                "none",
                "--bundle",
                str(bundle_path),
                "--expected-sha256",
                artifacts.tar_sha256,
                "--json",
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

            res_check = self._run_installer(
                "--home",
                str(home),
                "--agents",
                "none",
                "--check",
                "--sha256-file",
                str(bad_sums),
                "--json",
            )
            self.assertEqual(res_check.returncode, 2, res_check.stderr)
            self.assertNotIn("Traceback", res_check.stderr)
            self.assertEqual(json.loads(res_check.stderr)["error"]["code"], "INVALID_SHA256SUMS")

            # 3) _fetch_server_capabilities and --bundle-url downloaded SHA256SUMS handle non-UTF-8 cleanly
            mod = _import_installer_module()

            class BadCapsHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    if self.path == "/bundle.tar.gz":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/gzip")
                        self.end_headers()
                        self.wfile.write(artifacts.tar_bytes)
                    elif self.path == "/SHA256SUMS":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain")
                        self.end_headers()
                        self.wfile.write(b"\xff\xfe\x00\x01")
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(b"\xff\xfe")

                def log_message(self, format, *args):
                    return

            class ReusableTCPServer(socketserver.TCPServer):
                allow_reuse_address = True

            with ReusableTCPServer(("127.0.0.1", 0), BadCapsHandler) as srv:
                port = srv.server_address[1]
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    with self.assertRaises(mod.InstallerError) as ctx:
                        mod._fetch_server_capabilities(f"http://127.0.0.1:{port}")
                    self.assertEqual(ctx.exception.code, "CAPABILITIES_FAILED")

                    res_url = self._run_installer(
                        "--home",
                        str(tmp_dir / "home_dl"),
                        "--agents",
                        "none",
                        "--bundle-url",
                        f"http://127.0.0.1:{port}/bundle.tar.gz",
                        "--json",
                    )
                    self.assertEqual(res_url.returncode, 2, res_url.stderr)
                    self.assertNotIn("Traceback", res_url.stderr)
                    self.assertEqual(json.loads(res_url.stderr)["error"]["code"], "INVALID_SHA256SUMS")
                finally:
                    srv.shutdown()

    def test_rejects_token_cli_flags_without_echoing_secret(self):
        secret = "ti_pat_12345678_super_secret_should_not_echo"
        for args in (
            ["--token", secret],
            [f"--token={secret}"],
            ["--tok", secret],
            [f"--tok={secret}"],
            [f"--token-extra={secret}"],
            ["--tok", secret, "--json"],
            [f"--tok={secret}", "--json"],
        ):
            res = self._run_installer(*args)
            self.assertEqual(res.returncode, 2, args)
            self.assertNotIn(secret, res.stdout)
            self.assertNotIn(secret, res.stderr)
            self.assertIn("FORBIDDEN_TOKEN_FLAG", res.stderr)

    def test_unknown_flag_errors_redact_secret_values(self):
        pat_secret = "ti_pat_deadbeef_SecretValue12345"
        raw_secret = "RawSecretValue98765"
        for args in (
            [f"--toke={pat_secret}"],
            ["--api-key", pat_secret],
            [f"--unknown={raw_secret}"],
            ["--unknown", raw_secret],
            [f"--check={raw_secret}"],
            ["--unknown", raw_secret, "--json"],
            [f"-t{raw_secret}"],
            [f"-t{raw_secret}", "--json"],
        ):
            res = self._run_installer(*args)
            self.assertEqual(res.returncode, 2, args)
            self.assertNotIn(pat_secret, res.stdout)
            self.assertNotIn(pat_secret, res.stderr)
            self.assertNotIn(raw_secret, res.stdout)
            self.assertNotIn(raw_secret, res.stderr)
            self.assertIn("INVALID_ARGS", res.stderr)
            self.assertIn("[REDACTED]", res.stderr)

    def test_non_argparse_errors_scrub_pat_literals(self):
        pat_secret = "ti_pat_deadbeef_SecretValue12345"
        for args in (
            [f"--bundle={pat_secret}"],
            [f"--bundle={pat_secret}", "--json"],
            [f"--source={pat_secret}"],
            [f"--source={pat_secret}", "--json"],
        ):
            res = self._run_installer(*args)
            self.assertEqual(res.returncode, 2, args)
            self.assertNotIn(pat_secret, res.stdout)
            self.assertNotIn(pat_secret, res.stderr)
            self.assertIn("[REDACTED]", res.stderr)
            if "--json" in args:
                payload = json.loads(res.stderr)
                self.assertIn("[REDACTED]", payload["error"]["message"])

    def test_update_and_receipted_reinstall_guard_unmanaged_target_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            canonical = home / ".agents" / "skills" / "teaminfo-library"
            claude_target = home / ".claude" / "skills" / "teaminfo-library"
            cursor_target = home / ".cursor" / "skills" / "teaminfo-library"

            res = self._run_installer("--home", str(home), "--source", str(SKILL_DIR), "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            receipt_before = (canonical / ".teaminfo-install.json").read_text(encoding="utf-8")
            self.assertTrue(claude_target.is_symlink())

            # Replace .cursor symlink with an unmanaged directory containing user data
            cursor_target.unlink()
            cursor_target.mkdir(parents=True)
            keep_file = cursor_target / "keep.txt"
            keep_file.write_text("USER_CUSTOM_DATA", encoding="utf-8")

            # --update without --force must abort before mutating canonical/receipt/siblings
            upd = self._run_installer("--home", str(home), "--source", str(SKILL_DIR), "--update")
            self.assertEqual(upd.returncode, 2)
            self.assertIn("TARGET_EXISTS", upd.stderr)
            self.assertEqual(keep_file.read_text(encoding="utf-8"), "USER_CUSTOM_DATA")
            self.assertTrue(claude_target.is_symlink())
            self.assertEqual(claude_target.resolve(), canonical.resolve())
            self.assertEqual((canonical / ".teaminfo-install.json").read_text(encoding="utf-8"), receipt_before)

            # Plain receipted re-install without --update or --force must also abort safely
            reinstall = self._run_installer("--home", str(home), "--source", str(SKILL_DIR))
            self.assertEqual(reinstall.returncode, 2)
            self.assertIn("TARGET_EXISTS", reinstall.stderr)
            self.assertEqual(keep_file.read_text(encoding="utf-8"), "USER_CUSTOM_DATA")
            self.assertEqual((canonical / ".teaminfo-install.json").read_text(encoding="utf-8"), receipt_before)

            # Retry with --update --force succeeds and prints "Updated" (not "Updateed")
            forced = self._run_installer("--home", str(home), "--source", str(SKILL_DIR), "--update", "--force")
            self.assertEqual(forced.returncode, 0, forced.stderr)
            self.assertIn("Updated ", forced.stdout)
            self.assertNotIn("Updateed", forced.stdout)
            self.assertTrue(cursor_target.is_symlink())
            self.assertEqual(cursor_target.resolve(), canonical.resolve())

            # Partial-agent receipted re-install (--agents claude first, then all agents) also protects unmanaged .cursor
            home2 = tmp_path / "home2"
            res2 = self._run_installer("--home", str(home2), "--source", str(SKILL_DIR), "--agents", "claude", "--json")
            self.assertEqual(res2.returncode, 0, res2.stderr)
            cursor2 = home2 / ".cursor" / "skills" / "teaminfo-library"
            cursor2.mkdir(parents=True)
            keep2 = cursor2 / "keep.txt"
            keep2.write_text("USER_CUSTOM_DATA_2", encoding="utf-8")
            reinstall2 = self._run_installer("--home", str(home2), "--source", str(SKILL_DIR))
            self.assertEqual(reinstall2.returncode, 2)
            self.assertIn("TARGET_EXISTS", reinstall2.stderr)
            self.assertEqual(keep2.read_text(encoding="utf-8"), "USER_CUSTOM_DATA_2")

            # Managed --copy targets can still be updated cleanly without --force
            home_copy = tmp_path / "home_copy"
            res_copy = self._run_installer(
                "--home", str(home_copy), "--source", str(SKILL_DIR), "--copy", "--agents", "claude,cursor", "--json"
            )
            self.assertEqual(res_copy.returncode, 0, res_copy.stderr)
            upd_copy = self._run_installer(
                "--home",
                str(home_copy),
                "--source",
                str(SKILL_DIR),
                "--update",
                "--copy",
                "--agents",
                "claude,cursor",
                "--json",
            )
            self.assertEqual(upd_copy.returncode, 0, upd_copy.stderr)

    def test_update_guards_externally_repointed_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            canonical = home / ".agents" / "skills" / "teaminfo-library"
            claude_target = home / ".claude" / "skills" / "teaminfo-library"

            res = self._run_installer("--home", str(home), "--source", str(SKILL_DIR), "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            receipt_before = (canonical / ".teaminfo-install.json").read_text(encoding="utf-8")

            other_dir = tmp_path / "other_skill"
            other_dir.mkdir(parents=True)
            other_keep = other_dir / "keep.txt"
            other_keep.write_text("OTHER_SKILL_DATA", encoding="utf-8")

            claude_target.unlink()
            claude_target.symlink_to(other_dir)

            upd = self._run_installer("--home", str(home), "--source", str(SKILL_DIR), "--update")
            self.assertEqual(upd.returncode, 2)
            self.assertIn("TARGET_EXISTS", upd.stderr)
            self.assertEqual(other_keep.read_text(encoding="utf-8"), "OTHER_SKILL_DATA")
            self.assertTrue(claude_target.is_symlink())
            self.assertEqual(claude_target.resolve(), other_dir.resolve())
            self.assertEqual((canonical / ".teaminfo-install.json").read_text(encoding="utf-8"), receipt_before)

            forced = self._run_installer("--home", str(home), "--source", str(SKILL_DIR), "--update", "--force")
            self.assertEqual(forced.returncode, 0, forced.stderr)
            self.assertEqual(claude_target.resolve(), canonical.resolve())
            self.assertEqual(other_keep.read_text(encoding="utf-8"), "OTHER_SKILL_DATA")

    def test_target_exists_precheck_leaves_canonical_and_siblings_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            canonical = home / ".agents" / "skills" / "teaminfo-library"
            claude_target = home / ".claude" / "skills" / "teaminfo-library"
            cursor_target = home / ".cursor" / "skills" / "teaminfo-library"
            cursor_target.mkdir(parents=True)
            keep_file = cursor_target / "keep.txt"
            keep_file.write_text("do-not-clobber", encoding="utf-8")

            res = self._run_installer("--home", str(home), "--source", str(SKILL_DIR))
            self.assertEqual(res.returncode, 2)
            self.assertIn("TARGET_EXISTS", res.stderr)
            self.assertEqual(keep_file.read_text(encoding="utf-8"), "do-not-clobber")
            self.assertFalse(canonical.exists() or canonical.is_symlink())
            self.assertFalse(claude_target.exists() or claude_target.is_symlink())

            # Pre-existing unmanaged .claude target also aborts atomically before touching canonical_dir
            shutil.rmtree(home / ".cursor")
            claude_target.mkdir(parents=True)
            claude_keep = claude_target / "keep.txt"
            claude_keep.write_text("keep-claude", encoding="utf-8")

            res2 = self._run_installer("--home", str(home), "--source", str(SKILL_DIR))
            self.assertEqual(res2.returncode, 2)
            self.assertIn("TARGET_EXISTS", res2.stderr)
            self.assertEqual(claude_keep.read_text(encoding="utf-8"), "keep-claude")
            self.assertFalse(canonical.exists() or canonical.is_symlink())

            # Retry with --force succeeds cleanly without CANONICAL_EXISTS failure
            forced = self._run_installer("--home", str(home), "--source", str(SKILL_DIR), "--force", "--json")
            self.assertEqual(forced.returncode, 0, forced.stderr)
            self.assertTrue((canonical / ".teaminfo-install.json").is_file())
            self.assertTrue(claude_target.is_symlink())

    def test_windows_junction_and_copytree_fallback_logic(self):
        mod = _import_installer_module()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            canonical = tmp_path / "canonical"
            canonical.mkdir()
            (canonical / "SKILL.md").write_text("ok", encoding="utf-8")
            (canonical / "__pycache__").mkdir()
            (canonical / "__pycache__" / "x.pyc").write_bytes(b"pyc")
            (canonical / ".teaminfo-install.json").write_text("{}", encoding="utf-8")

            # Junction fallback when os.symlink raises OSError on Windows
            junction_target = tmp_path / "win_junc" / "teaminfo-library"
            with (
                patch.object(mod.os, "name", "nt"),
                patch.object(mod.os, "symlink", side_effect=OSError("no symlink priv")),
                patch.object(mod.subprocess, "run") as mock_run,
            ):
                mode = mod._link_or_copy_agent_target(
                    canonical, junction_target, force_copy=False, allow_overwrite=True
                )
            self.assertEqual(mode, "junction")
            mock_run.assert_called_once()
            cmd_args = mock_run.call_args[0][0]
            self.assertEqual(cmd_args[:4], ["cmd", "/c", "mklink", "/J"])

            # Copytree fallback when both os.symlink and mklink /J fail
            copy_target = tmp_path / "win_copy" / "teaminfo-library"
            with (
                patch.object(mod.os, "name", "nt"),
                patch.object(mod.os, "symlink", side_effect=OSError("no symlink priv")),
                patch.object(mod.subprocess, "run", side_effect=OSError("mklink failed")),
            ):
                mode = mod._link_or_copy_agent_target(canonical, copy_target, force_copy=False, allow_overwrite=True)
            self.assertEqual(mode, "copy")
            self.assertTrue((copy_target / "SKILL.md").is_file())
            self.assertFalse((copy_target / "__pycache__").exists())
            self.assertFalse((copy_target / ".teaminfo-install.json").exists())

    def test_shell_bootstrapper_syntax_and_ps1_presence(self):
        self.assertTrue(INSTALL_SH.is_file())
        self.assertTrue(INSTALL_PS1.is_file())
        for shell_bin in ("sh", "bash"):
            res = subprocess.run([shell_bin, "-n", str(INSTALL_SH)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"{shell_bin} -n failed: {res.stderr}")
        ps1_text = INSTALL_PS1.read_text(encoding="utf-8")
        self.assertIn("install.py", ps1_text)
        self.assertNotIn("ti_pat_", ps1_text)

    def test_malformed_url_non_utf8_skill_and_non_dir_home_exit_2_without_traceback(self):
        mod = _import_installer_module()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1) Malformed IPv6 URLs in --bundle-url and --check --url -> exit 2 INVALID_URL JSON (no traceback)
            bad_bundle_url = "http://[::1/bundle.tar.gz"
            res_url = self._run_installer(
                "--home",
                str(tmp_dir / "ih_url"),
                "--agents",
                "none",
                "--bundle-url",
                bad_bundle_url,
                "--json",
            )
            self.assertEqual(res_url.returncode, 2, res_url.stderr)
            self.assertEqual(res_url.stdout, "")
            self.assertNotIn("Traceback", res_url.stderr)
            self.assertEqual(json.loads(res_url.stderr)["error"]["code"], "INVALID_URL")

            with self.assertRaises(mod.InstallerError) as url_ctx:
                mod._derive_sibling_sha_url(bad_bundle_url)
            self.assertEqual(url_ctx.exception.code, "INVALID_URL")
            self.assertEqual(url_ctx.exception.exit_code, 2)

            home_installed = tmp_dir / "home_installed"
            res_ok = self._run_installer(
                "--home",
                str(home_installed),
                "--agents",
                "none",
                "--source",
                str(SKILL_DIR),
                "--json",
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

            res_chk_url = self._run_installer(
                "--home",
                str(home_installed),
                "--agents",
                "none",
                "--check",
                "--url",
                "http://[::1",
                "--json",
            )
            self.assertEqual(res_chk_url.returncode, 2, res_chk_url.stderr)
            self.assertEqual(res_chk_url.stdout, "")
            self.assertNotIn("Traceback", res_chk_url.stderr)
            self.assertEqual(json.loads(res_chk_url.stderr)["error"]["code"], "INVALID_URL")

            # 2) Non-UTF-8 SKILL.md and non-UTF-8 teaminfo_cli.py in bundle -> exit 2 INVALID_SKILL_FILE
            bad_skill_tar = tmp_dir / "bad_utf8_skill.tar.gz"
            with tarfile.open(bad_skill_tar, mode="w:gz") as tf:
                skill_bytes = b"\xff\xfe\x00\x01"
                info_md = tarfile.TarInfo("teaminfo-library/SKILL.md")
                info_md.size = len(skill_bytes)
                tf.addfile(info_md, io.BytesIO(skill_bytes))

                cli_bytes = b'CLI_VERSION = "1.0.0"\n'
                info_cli = tarfile.TarInfo("teaminfo-library/scripts/teaminfo_cli.py")
                info_cli.size = len(cli_bytes)
                tf.addfile(info_cli, io.BytesIO(cli_bytes))

                mcp_bytes = b'CLI_VERSION = "1.0.0"\n'
                info_mcp = tarfile.TarInfo("teaminfo-library/scripts/teaminfo_mcp.py")
                info_mcp.size = len(mcp_bytes)
                tf.addfile(info_mcp, io.BytesIO(mcp_bytes))

            res_bad_md = self._run_installer(
                "--home",
                str(tmp_dir / "ih_bad_md"),
                "--agents",
                "none",
                "--bundle",
                str(bad_skill_tar),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_bad_md.returncode, 2, res_bad_md.stderr)
            self.assertEqual(res_bad_md.stdout, "")
            self.assertNotIn("Traceback", res_bad_md.stderr)
            self.assertEqual(json.loads(res_bad_md.stderr)["error"]["code"], "INVALID_SKILL_FILE")

            bad_cli_tar = tmp_dir / "bad_utf8_cli.tar.gz"
            valid_md = (SKILL_DIR / "SKILL.md").read_bytes()
            with tarfile.open(bad_cli_tar, mode="w:gz") as tf:
                info_md = tarfile.TarInfo("teaminfo-library/SKILL.md")
                info_md.size = len(valid_md)
                tf.addfile(info_md, io.BytesIO(valid_md))

                bad_cli_bytes = b"\xff\xfe\x00\x01"
                info_cli = tarfile.TarInfo("teaminfo-library/scripts/teaminfo_cli.py")
                info_cli.size = len(bad_cli_bytes)
                tf.addfile(info_cli, io.BytesIO(bad_cli_bytes))

                mcp_bytes = b'CLI_VERSION = "1.0.0"\n'
                info_mcp = tarfile.TarInfo("teaminfo-library/scripts/teaminfo_mcp.py")
                info_mcp.size = len(mcp_bytes)
                tf.addfile(info_mcp, io.BytesIO(mcp_bytes))

            res_bad_cli = self._run_installer(
                "--home",
                str(tmp_dir / "ih_bad_cli"),
                "--agents",
                "none",
                "--bundle",
                str(bad_cli_tar),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_bad_cli.returncode, 2, res_bad_cli.stderr)
            self.assertEqual(res_bad_cli.stdout, "")
            self.assertNotIn("Traceback", res_bad_cli.stderr)
            self.assertEqual(json.loads(res_bad_cli.stderr)["error"]["code"], "INVALID_SKILL_FILE")

            # 3) --home pointing to an existing regular file -> exit 2 INSTALL_IO_ERROR (no traceback)
            regular_home = tmp_dir / "regular_home_file"
            regular_home.write_text("not a directory", encoding="utf-8")
            res_home = self._run_installer(
                "--home",
                str(regular_home),
                "--agents",
                "none",
                "--source",
                str(SKILL_DIR),
                "--json",
            )
            self.assertEqual(res_home.returncode, 2, res_home.stderr)
            self.assertEqual(res_home.stdout, "")
            self.assertNotIn("Traceback", res_home.stderr)
            self.assertEqual(json.loads(res_home.stderr)["error"]["code"], "INSTALL_IO_ERROR")

    def test_non_ascii_url_non_latin1_token_chmod_000_and_enametoolong_exit_2_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1) Non-ASCII --bundle-url (path and hostname) -> exit 2 INVALID_URL JSON (no traceback)
            for non_ascii_bundle_url in (
                "http://127.0.0.1:8000/路径/bundle.tar.gz",
                "http://例え.jp/bundle.tar.gz",
            ):
                res = self._run_installer(
                    "--home",
                    str(tmp_dir / "home_non_ascii"),
                    "--agents",
                    "none",
                    "--bundle-url",
                    non_ascii_bundle_url,
                    "--json",
                )
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertEqual(res.stdout, "")
                self.assertNotIn("Traceback", res.stderr)
                self.assertEqual(json.loads(res.stderr)["error"]["code"], "INVALID_URL")

            # Prepare valid installed home for --check probes
            home_installed = tmp_dir / "home_installed"
            res_ok = self._run_installer(
                "--home",
                str(home_installed),
                "--agents",
                "none",
                "--source",
                str(SKILL_DIR),
                "--json",
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

            # 2) Non-ASCII --check --url and TEAMINFO_URL -> exit 2 INVALID_REQUEST JSON (no traceback)
            res_chk_url = self._run_installer(
                "--home",
                str(home_installed),
                "--agents",
                "none",
                "--check",
                "--url",
                "http://127.0.0.1:8000/路径",
                "--json",
            )
            self.assertEqual(res_chk_url.returncode, 2, res_chk_url.stderr)
            self.assertEqual(res_chk_url.stdout, "")
            self.assertNotIn("Traceback", res_chk_url.stderr)
            self.assertEqual(json.loads(res_chk_url.stderr)["error"]["code"], "INVALID_REQUEST")

            res_chk_env_url = self._run_installer(
                "--home",
                str(home_installed),
                "--agents",
                "none",
                "--check",
                "--json",
                env_extra={"TEAMINFO_URL": "http://127.0.0.1:8000/路径"},
            )
            self.assertEqual(res_chk_env_url.returncode, 2, res_chk_env_url.stderr)
            self.assertEqual(res_chk_env_url.stdout, "")
            self.assertNotIn("Traceback", res_chk_env_url.stderr)
            self.assertEqual(json.loads(res_chk_env_url.stderr)["error"]["code"], "INVALID_REQUEST")

            # 3) Non-latin-1 TEAMINFO_TOKEN -> exit 2 INVALID_REQUEST JSON, zero traceback, zero PAT leak
            bad_pat = "ti_pat_01234567_中文token0000000000000000000000"
            res_bad_tok = self._run_installer(
                "--home",
                str(home_installed),
                "--agents",
                "none",
                "--check",
                "--url",
                "http://127.0.0.1:8000",
                "--json",
                env_extra={"TEAMINFO_TOKEN": bad_pat},
            )
            self.assertEqual(res_bad_tok.returncode, 2, res_bad_tok.stderr)
            self.assertEqual(res_bad_tok.stdout, "")
            self.assertNotIn("Traceback", res_bad_tok.stderr)
            self.assertNotIn(bad_pat, res_bad_tok.stderr)
            self.assertNotIn("ti_pat_01234567", res_bad_tok.stderr)
            self.assertNotIn("中文token", res_bad_tok.stderr)
            self.assertEqual(json.loads(res_bad_tok.stderr)["error"]["code"], "INVALID_REQUEST")

            # Also verify _scrub_pat_literals redacts non-ASCII PAT literals completely
            mod = _import_installer_module()
            self.assertEqual(mod._scrub_pat_literals(f"header={bad_pat}"), "header=[REDACTED]")

            # 4) ENAMETOOLONG on --bundle, --source, and --home -> exit 2 JSON (no traceback)
            long_name = "a" * 5000
            for flag, expected_code in (
                (["--home", str(tmp_dir / "ih_long_b"), "--bundle", long_name], "INVALID_BUNDLE"),
                (["--home", str(tmp_dir / "ih_long_s"), "--source", long_name], "INVALID_SOURCE"),
                (["--home", long_name, "--source", str(SKILL_DIR)], "INSTALL_IO_ERROR"),
            ):
                res_long = self._run_installer("--agents", "none", *flag, "--json")
                self.assertEqual(res_long.returncode, 2, f"flag={flag} stderr={res_long.stderr}")
                self.assertEqual(res_long.stdout, "")
                self.assertNotIn("Traceback", res_long.stderr)
                self.assertEqual(json.loads(res_long.stderr)["error"]["code"], expected_code)

            # 5) chmod 000 directory on --source, --bundle, --home (--check / --uninstall) -> exit 2 JSON
            if os.name == "posix" and os.geteuid() != 0:
                locked_dir = tmp_dir / "locked_000"
                locked_dir.mkdir()
                (locked_dir / "sub").mkdir()
                (locked_dir / "bundle.tar.gz").write_bytes(b"x")
                os.chmod(locked_dir, 0o000)
                try:
                    locked_cases = [
                        (["--home", str(tmp_dir / "ih_lk_s"), "--source", str(locked_dir / "sub")], "INVALID_SOURCE"),
                        (
                            ["--home", str(tmp_dir / "ih_lk_b"), "--bundle", str(locked_dir / "bundle.tar.gz")],
                            "INVALID_BUNDLE",
                        ),
                        (["--home", str(locked_dir / "home"), "--check"], "INSTALL_IO_ERROR"),
                        (["--home", str(locked_dir / "home"), "--uninstall"], "INSTALL_IO_ERROR"),
                    ]
                    for flag, expected_code in locked_cases:
                        res_lk = self._run_installer("--agents", "none", *flag, "--json")
                        self.assertEqual(res_lk.returncode, 2, f"flag={flag} stderr={res_lk.stderr}")
                        self.assertEqual(res_lk.stdout, "")
                        self.assertNotIn("Traceback", res_lk.stderr)
                        self.assertEqual(json.loads(res_lk.stderr)["error"]["code"], expected_code)
                finally:
                    os.chmod(locked_dir, 0o700)

    def test_corrupt_truncated_encrypted_archives_incomplete_download_and_tilde_home_exit_2(self):
        artifacts = build_skill_bundle_artifacts()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1) Truncated .tar.gz (EOFError) -> exit 2 INVALID_ARCHIVE (no traceback)
            trunc_tar = tmp_dir / "truncated.tar.gz"
            trunc_tar.write_bytes(artifacts.tar_bytes[: max(32, len(artifacts.tar_bytes) // 2)])
            res_trunc = self._run_installer(
                "--home",
                str(tmp_dir / "h_trunc"),
                "--agents",
                "none",
                "--bundle",
                str(trunc_tar),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_trunc.returncode, 2, res_trunc.stderr)
            self.assertEqual(res_trunc.stdout, "")
            self.assertNotIn("Traceback", res_trunc.stderr)
            self.assertEqual(json.loads(res_trunc.stderr)["error"]["code"], "INVALID_ARCHIVE")

            # 2) Corrupt deflate stream inside .zip (zlib.error) -> exit 2 INVALID_ARCHIVE (no traceback)
            corrupt_zip = tmp_dir / "corrupt.zip"
            with zipfile.ZipFile(corrupt_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("teaminfo-library/SKILL.md", "A" * 512 + "B" * 512)
            raw_zip = bytearray(corrupt_zip.read_bytes())
            # Corrupt compressed data right after local file header ("teaminfo-library/SKILL.md")
            marker = b"teaminfo-library/SKILL.md"
            idx = raw_zip.find(marker)
            self.assertNotEqual(idx, -1)
            payload_pos = idx + len(marker) + 2
            raw_zip[payload_pos] ^= 0xFF
            raw_zip[payload_pos + 1] ^= 0xFF
            corrupt_zip.write_bytes(bytes(raw_zip))

            res_czip = self._run_installer(
                "--home",
                str(tmp_dir / "h_czip"),
                "--agents",
                "none",
                "--bundle",
                str(corrupt_zip),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_czip.returncode, 2, res_czip.stderr)
            self.assertEqual(res_czip.stdout, "")
            self.assertNotIn("Traceback", res_czip.stderr)
            self.assertEqual(json.loads(res_czip.stderr)["error"]["code"], "INVALID_ARCHIVE")

            # 3) Encrypted .zip entry (RuntimeError) -> exit 2 INVALID_ARCHIVE (no traceback)
            enc_zip = tmp_dir / "encrypted.zip"
            with zipfile.ZipFile(enc_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("teaminfo-library/SKILL.md", "hello")
            enc_bytes = bytearray(enc_zip.read_bytes())
            # Set general purpose bit 0 (encrypted) in both local header (offset 6) and central directory header
            enc_bytes[6] |= 0x01
            cd_idx = enc_bytes.find(b"PK\x01\x02")
            self.assertNotEqual(cd_idx, -1)
            enc_bytes[cd_idx + 8] |= 0x01
            enc_zip.write_bytes(bytes(enc_bytes))

            res_enc = self._run_installer(
                "--home",
                str(tmp_dir / "h_enc"),
                "--agents",
                "none",
                "--bundle",
                str(enc_zip),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_enc.returncode, 2, res_enc.stderr)
            self.assertEqual(res_enc.stdout, "")
            self.assertNotIn("Traceback", res_enc.stderr)
            self.assertEqual(json.loads(res_enc.stderr)["error"]["code"], "INVALID_ARCHIVE")

            home_ok = tmp_dir / "h_ok_cfg"
            self.assertEqual(
                self._run_installer("--home", str(home_ok), "--agents", "none", "--source", str(SKILL_DIR)).returncode,
                0,
            )

            # 4) Unresolvable ~user in --home / --bundle / --source / --sha256-file / TEAMINFO_CONFIG -> exit 2 INVALID_PATH
            tilde_cases = [
                (["--home", "~no_such_user_xyz_999", "--agents", "none", "--check", "--json"], None),
                (
                    [
                        "--home",
                        str(tmp_dir / "h_tb"),
                        "--agents",
                        "none",
                        "--bundle",
                        "~no_such_user_xyz_999/b.tar.gz",
                        "--json",
                    ],
                    None,
                ),
                (
                    [
                        "--home",
                        str(tmp_dir / "h_ts"),
                        "--agents",
                        "none",
                        "--source",
                        "~no_such_user_xyz_999/src",
                        "--json",
                    ],
                    None,
                ),
                (
                    [
                        "--home",
                        str(home_ok),
                        "--agents",
                        "none",
                        "--check",
                        "--sha256-file",
                        "~no_such_user_xyz_999/SUMS",
                        "--json",
                    ],
                    None,
                ),
            ]
            for argv, extra_env in tilde_cases:
                res_t = self._run_installer(*argv, env_extra=extra_env)
                self.assertEqual(res_t.returncode, 2, f"argv={argv} stderr={res_t.stderr}")
                self.assertEqual(res_t.stdout, "")
                self.assertNotIn("Traceback", res_t.stderr)
                self.assertEqual(json.loads(res_t.stderr)["error"]["code"], "INVALID_PATH")

            # Also verify TEAMINFO_CONFIG=~no_such_user_xyz_999 during --check --url
            res_cfg_tilde = self._run_installer(
                "--home",
                str(home_ok),
                "--agents",
                "none",
                "--check",
                "--url",
                "http://127.0.0.1:8000",
                "--json",
                env_extra={"TEAMINFO_CONFIG": "~no_such_user_xyz_999/cfg.json"},
            )
            self.assertEqual(res_cfg_tilde.returncode, 2, res_cfg_tilde.stderr)
            self.assertNotIn("Traceback", res_cfg_tilde.stderr)
            self.assertEqual(json.loads(res_cfg_tilde.stderr)["error"]["code"], "INVALID_PATH")

            # 5) Truncated HTTP response (IncompleteRead) on --bundle-url -> exit 2 DOWNLOAD_FAILED (no traceback)
            class IncompleteHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/gzip")
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.write(b"truncated")
                    self.wfile.flush()

                def log_message(self, format, *args):
                    return

            class ReusableTCPServer(socketserver.TCPServer):
                allow_reuse_address = True

            with ReusableTCPServer(("127.0.0.1", 0), IncompleteHandler) as srv:
                base_url = f"http://127.0.0.1:{srv.server_address[1]}"
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    res_dl = self._run_installer(
                        "--home",
                        str(tmp_dir / "h_dl_inc"),
                        "--agents",
                        "none",
                        "--bundle-url",
                        f"{base_url}/bundle.tar.gz",
                        "--json",
                    )
                    self.assertEqual(res_dl.returncode, 2, res_dl.stderr)
                    self.assertNotIn("Traceback", res_dl.stderr)
                    self.assertEqual(json.loads(res_dl.stderr)["error"]["code"], "DOWNLOAD_FAILED")
                finally:
                    srv.shutdown()

    def test_installer_surrogate_home_dir_json_and_human_output_succeeds(self):
        if os.name != "posix":
            return
        with tempfile.TemporaryDirectory() as tmp:
            sur_home_bytes = os.fsencode(tmp) + b"/h_\xff"
            os.mkdir(sur_home_bytes)
            sur_home = os.fsdecode(sur_home_bytes)

            # Error path (NOT_INSTALLED) with surrogate --home in both --json and human modes
            for extra_flags in ([], ["--json"]):
                res_err = self._run_installer("--home", sur_home, "--agents", "none", "--check", *extra_flags)
                self.assertEqual(res_err.returncode, 2, res_err.stderr)
                self.assertEqual(res_err.stdout, "")
                self.assertNotIn("Traceback", res_err.stderr)
                self.assertNotIn("UnicodeEncodeError", res_err.stderr)
                if extra_flags:
                    err_obj = json.loads(res_err.stderr)
                    self.assertEqual(err_obj["error"]["code"], "NOT_INSTALLED")
                    self.assertIn("\ufffd", err_obj["error"]["message"])
                else:
                    self.assertIn("NOT_INSTALLED", res_err.stderr)
                    self.assertIn("\ufffd", res_err.stderr)

            # Success lifecycle (install -> check -> uninstall) in --json mode
            res_inst_json = self._run_installer(
                "--home", sur_home, "--agents", "claude", "--source", str(SKILL_DIR), "--json"
            )
            self.assertEqual(res_inst_json.returncode, 0, res_inst_json.stderr)
            self.assertNotIn("Traceback", res_inst_json.stderr)
            inst_payload = json.loads(res_inst_json.stdout)
            self.assertEqual(inst_payload["action"], "install")
            self.assertIn("\ufffd", inst_payload["canonical_dir"])

            res_chk_json = self._run_installer("--home", sur_home, "--agents", "claude", "--check", "--json")
            self.assertEqual(res_chk_json.returncode, 0, res_chk_json.stderr)
            chk_payload = json.loads(res_chk_json.stdout)
            self.assertTrue(chk_payload["ok"])
            self.assertIn("\ufffd", chk_payload["canonical_dir"])

            res_un_json = self._run_installer("--home", sur_home, "--agents", "claude", "--uninstall", "--json")
            self.assertEqual(res_un_json.returncode, 0, res_un_json.stderr)
            un_payload = json.loads(res_un_json.stdout)
            self.assertTrue(un_payload["removed_canonical"])

            # Success lifecycle (install -> check -> uninstall) in human stdout mode
            res_inst_human = self._run_installer("--home", sur_home, "--agents", "claude", "--source", str(SKILL_DIR))
            self.assertEqual(res_inst_human.returncode, 0, res_inst_human.stderr)
            self.assertNotIn("Traceback", res_inst_human.stderr)
            self.assertIn("\ufffd", res_inst_human.stdout)

            res_chk_human = self._run_installer("--home", sur_home, "--agents", "claude", "--check")
            self.assertEqual(res_chk_human.returncode, 0, res_chk_human.stderr)
            self.assertIn("Check OK=True", res_chk_human.stdout)

            res_un_human = self._run_installer("--home", sur_home, "--agents", "claude", "--uninstall")
            self.assertEqual(res_un_human.returncode, 0, res_un_human.stderr)
            self.assertIn("Uninstalled", res_un_human.stdout)

    def test_p4_3_installer_requires_and_validates_teaminfo_mcp(self):
        install_mod = _import_installer_module()
        self.assertIn("scripts/teaminfo_mcp.py", install_mod.REQUIRED_SKILL_FILES)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            valid_md = (SKILL_DIR / "SKILL.md").read_bytes()
            valid_cli = b'CLI_VERSION = "1.0.0"\n'

            # 1) Bundle missing scripts/teaminfo_mcp.py -> exit 2 MISSING_SKILL_FILE
            missing_mcp_tar = tmp_dir / "missing_mcp.tar.gz"
            with tarfile.open(missing_mcp_tar, mode="w:gz") as tf:
                for rel, payload in (
                    ("teaminfo-library/SKILL.md", valid_md),
                    ("teaminfo-library/scripts/teaminfo_cli.py", valid_cli),
                ):
                    info = tarfile.TarInfo(rel)
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))

            res_missing = self._run_installer(
                "--home",
                str(tmp_dir / "home_missing"),
                "--agents",
                "none",
                "--bundle",
                str(missing_mcp_tar),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_missing.returncode, 2, res_missing.stderr)
            self.assertEqual(res_missing.stdout, "")
            self.assertNotIn("Traceback", res_missing.stderr)
            self.assertEqual(json.loads(res_missing.stderr)["error"]["code"], "MISSING_SKILL_FILE")

            # 2) Bundle with non-UTF-8 scripts/teaminfo_mcp.py -> exit 2 INVALID_SKILL_FILE
            bad_mcp_tar = tmp_dir / "bad_mcp.tar.gz"
            with tarfile.open(bad_mcp_tar, mode="w:gz") as tf:
                for rel, payload in (
                    ("teaminfo-library/SKILL.md", valid_md),
                    ("teaminfo-library/scripts/teaminfo_cli.py", valid_cli),
                    ("teaminfo-library/scripts/teaminfo_mcp.py", b"\xff\xfe\x00\x01"),
                ):
                    info = tarfile.TarInfo(rel)
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))

            res_bad = self._run_installer(
                "--home",
                str(tmp_dir / "home_bad_mcp"),
                "--agents",
                "none",
                "--bundle",
                str(bad_mcp_tar),
                "--no-verify-sha256",
                "--json",
            )
            self.assertEqual(res_bad.returncode, 2, res_bad.stderr)
            self.assertEqual(res_bad.stdout, "")
            self.assertNotIn("Traceback", res_bad.stderr)
            self.assertEqual(json.loads(res_bad.stderr)["error"]["code"], "INVALID_SKILL_FILE")


class SkillSpecAndMarketplaceContractTests(TestCase):
    def test_skill_md_word_count_and_frontmatter(self):
        skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertLess(len(skill_md.split()), 500)
        fm = re.match(r"^---\s*\n(.*?)\n---\s*\n", skill_md, re.DOTALL)
        self.assertIsNotNone(fm)
        body = fm.group(1)
        name_m = re.search(r"^name:\s*(.+)$", body, re.MULTILINE)
        desc_m = re.search(r"^description:\s*(.+)$", body, re.MULTILINE)
        self.assertIsNotNone(name_m)
        self.assertEqual(name_m.group(1).strip().strip("\"'"), "teaminfo-library")
        self.assertIsNotNone(desc_m)
        desc = desc_m.group(1).strip().strip("\"'")
        self.assertTrue(desc.startswith("Use when"))
        self.assertLessEqual(len(desc), 500)

    def test_marketplace_manifest_contract_and_zero_secrets(self):
        raw = MARKETPLACE_JSON.read_text(encoding="utf-8")
        self.assertNotIn("ti_pat_", raw)
        manifest = json.loads(raw)
        self.assertEqual(manifest["name"], "teaminfo-marketplace")
        self.assertTrue(manifest["metadata"]["pluginRoot"].startswith("./"))
        self.assertTrue(manifest["plugins"])
        for plugin in manifest["plugins"]:
            self.assertTrue(plugin["source"].startswith("./"))
            for skill_rel in plugin["skills"]:
                self.assertTrue(skill_rel.startswith("./"))
                self.assertTrue((REPO_ROOT / skill_rel / "SKILL.md").is_file())
