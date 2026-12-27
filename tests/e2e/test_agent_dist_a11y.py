"""Opaque-box E2E tests for skill distribution bundles, installer, docs/CI gates, and `/account/agent-skill/` a11y.

Covers F11, F28, F29, and F30 plus Tier 3 & Tier 4 Workflows 4 & 5 from TEST_INFRA.md.
"""

from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from urllib.parse import urljoin
import zipfile

import requests
import yaml

from tests.e2e.a11y_axe import WAIT_FOR_SETTLED_ANIMATIONS_JS, assert_no_a11y_violations, audit_routes_matrix
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    REPO_ROOT,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    seed_in_subprocess_db,
)
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()

_PAT_SECRET_RE = re.compile(r"\b(ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{24,})\b")
_PAT_LEAK_RE = re.compile(r"ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{16,}")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)


def _align_rate_limit_window(window_seconds: int = 60, min_remaining_seconds: float = 15.0) -> None:
    """Sleep past an imminent fixed-window rollover so a rate-limit burst stays in one bucket."""
    while True:
        now = time.time()
        remaining = window_seconds - (now % window_seconds)
        if remaining >= min_remaining_seconds:
            return
        time.sleep(remaining + 0.2)


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self._cur: dict | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "form":
            self._cur = {"action": amap.get("action", ""), "method": amap.get("method", "get").lower(), "inputs": []}
        elif self._cur is not None and tag_l == "input":
            self._cur["inputs"].append(
                {
                    "name": amap.get("name", ""),
                    "type": amap.get("type", "text").lower(),
                    "value": amap.get("value", ""),
                }
            )

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form" and self._cur is not None:
            self.forms.append(self._cur)
            self._cur = None


def _is_pat_create_form(form: dict) -> bool:
    if form["method"] != "post":
        return False
    non_csrf_hidden = [
        i["value"].lower() for i in form["inputs"] if i["type"] == "hidden" and i["name"] != "csrfmiddlewaretoken"
    ]
    if any("revoke" in val for val in non_csrf_hidden) or "revoke" in form["action"].lower():
        return False
    return any(i["name"] == "scopes" for i in form["inputs"]) or any("pat" in val for val in non_csrf_hidden)


def _create_pat_via_ui(
    server: LiveE2EServer,
    username: str,
    *,
    name: str,
    scopes: tuple[str, ...] = ("read", "write"),
) -> str:
    client = server.make_client()
    try:
        client.login(username, DEFAULT_E2E_PASSWORD, expect_success=True)
        page_path = "/account/"
        resp = client.get(page_path)
        parser = _FormParser()
        parser.feed(resp.text)
        pat_form = next((f for f in parser.forms if _is_pat_create_form(f)), None)
        if pat_form is None:
            page_path = "/account/agent-skill/"
            resp = client.get(page_path)
            parser = _FormParser()
            parser.feed(resp.text)
            pat_form = next((f for f in parser.forms if _is_pat_create_form(f)), None)
        assert pat_form is not None, "PAT creation form not found on /account/ or /account/agent-skill/"
        data: dict[str, str | list[str]] = {}
        name_field = "name"
        scope_field = "scopes"
        for inp in pat_form["inputs"]:
            fname = inp["name"]
            if not fname or fname == "csrfmiddlewaretoken":
                continue
            if inp["type"] == "hidden":
                data[fname] = inp["value"]
            elif inp["type"] in ("text", "search") and ("name" in fname or "label" in fname):
                name_field = fname
            elif inp["type"] == "checkbox" and "scope" in fname:
                scope_field = fname
        data[name_field] = name
        data[scope_field] = list(scopes)
        action = pat_form["action"] or page_path
        post_path = urljoin(page_path, action)
        if post_path.startswith("http"):
            post_path = "/" + post_path.split("/", 3)[3]
        post_resp = client.post(post_path, data=data, csrf_from=page_path)
        match = _PAT_SECRET_RE.search(post_resp.text)
        assert match is not None, f"Expected ti_pat_ secret in {post_path} response"
        return match.group(1)
    finally:
        client.close()


def _parse_frontmatter(text: str) -> tuple[dict[str, object], str]:
    m = _FRONTMATTER_RE.match(text)
    assert m is not None, "SKILL.md missing YAML frontmatter delimited by ---"
    fm_raw, body = m.group(1), m.group(2)
    meta = yaml.safe_load(fm_raw)
    assert isinstance(meta, dict), f"SKILL.md frontmatter must parse as a YAML mapping, got {type(meta).__name__}"
    return meta, body


class AgentSkillContractAndDocsParityTests(unittest.TestCase):
    """Tiers 1–2 checks for SKILL.md, references, marketplace.json, docs, and CI workflow."""

    def test_tier1_and_tier2_skill_structure_frontmatter_and_references(self) -> None:
        skill_dir = REPO_ROOT / "skills" / "teaminfo-library"
        skill_md = skill_dir / "SKILL.md"
        self.assertTrue(skill_md.exists(), f"Missing {skill_md}")
        raw = skill_md.read_text(encoding="utf-8")
        meta, body = _parse_frontmatter(raw)

        self.assertEqual(meta.get("name"), "teaminfo-library")
        desc = meta.get("description", "")
        self.assertIsInstance(desc, str)
        desc_text = desc.strip()
        self.assertTrue(
            desc_text.startswith("Use when"), f"Skill description must start with 'Use when': {desc_text!r}"
        )
        self.assertLessEqual(len(desc_text), 500)
        self.assertIn("TeamInfo", desc_text)

        # Total word count in SKILL.md (<500 words per /writing-skills & R4)
        word_count = len(re.findall(r"\S+", raw))
        self.assertLess(word_count, 500, f"SKILL.md too long ({word_count} words >= 500)")

        self.assertIn("python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py", body)
        self.assertIsNone(_PAT_LEAK_RE.search(raw), "SKILL.md must not contain a real PAT secret")

        for rel_path in (
            "scripts/teaminfo_cli.py",
            "scripts/teaminfo_mcp.py",
            "scripts/install.py",
            "scripts/install.sh",
            "scripts/install.ps1",
            "references/cli-reference.md",
            "references/workflows.md",
            "references/safety-and-conflicts.md",
        ):
            target = skill_dir / rel_path
            self.assertTrue(target.exists(), f"Missing {target}")
            self.assertGreater(target.stat().st_size, 0, f"Empty {target}")

        # .claude-plugin/marketplace.json
        marketplace = REPO_ROOT / ".claude-plugin" / "marketplace.json"
        self.assertTrue(marketplace.exists(), f"Missing {marketplace}")
        mp_data = json.loads(marketplace.read_text(encoding="utf-8"))
        self.assertIn("teaminfo-library", json.dumps(mp_data))

        # Docs & CI parity (F30 + P4-4)
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        arch_doc = (REPO_ROOT / "docs" / "technical" / "architecture.md").read_text(encoding="utf-8")
        skill_guide = (REPO_ROOT / "docs" / "guide" / "05-agent-skills.md").read_text(encoding="utf-8")
        ci_doc = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))

        all_docs = readme + "\n" + arch_doc + "\n" + skill_guide
        self.assertIn("/api/v1/", all_docs)
        self.assertIn("teaminfo_cli.py", all_docs)
        self.assertIn("SKILL.md", all_docs)
        self.assertIn("install.py", all_docs)
        self.assertIn("MCP", skill_guide + arch_doc)

        self.assertIsInstance(ci_doc, dict)
        jobs = ci_doc.get("jobs", {})
        for job_name in ("lint-and-checks", "unit-tests", "e2e-tests", "postgres-topology-integration"):
            self.assertIn(job_name, jobs)
        e2e_runs = "\n".join(str(s.get("run", "")) for s in jobs["e2e-tests"].get("steps", []))
        unit_runs = "\n".join(str(s.get("run", "")) for s in jobs["unit-tests"].get("steps", []))
        lint_runs = "\n".join(str(s.get("run", "")) for s in jobs["lint-and-checks"].get("steps", []))
        pg_runs = "\n".join(str(s.get("run", "")) for s in jobs["postgres-topology-integration"].get("steps", []))
        self.assertIn("run_e2e.py", e2e_runs)
        self.assertIn("manage.py test", unit_runs)
        self.assertIn("teaminfo_mcp.py", lint_runs)
        self.assertIn("PostgresAndServicesTopologyTests", pg_runs)


class AgentSkillBundleAndInstallerE2ETests(unittest.TestCase):
    """Tiers 1–4 coverage for self-hosted bundles, SHA256SUMS, install.py, CSP/a11y & end-to-end setup."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.member = SeedFactory.create_user("dist_member", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        cls.grp = SeedFactory.create_group("Dist Lab Group", members=[cls.member], created_by=cls.member)
        cls.mat, _ = SeedFactory.create_material_with_version(
            title="Dist Range Manual",
            uploaded_by=cls.member,
            groups=[cls.grp],
            file_name="manual.bin",
            file_bytes=b"0123456789ABCDEF" * 16,
            extracted_text="Dist Range Manual text body",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_tier1_and_tier2_bundle_download_sha256_and_zero_secrets(self) -> None:
        # Unauthenticated requests to bundle endpoints must NOT expose archives publicly.
        anon = self.server.make_client()
        try:
            for path in (
                "/account/agent-skill/",
                "/account/agent-skill/bundle.tar.gz",
                "/account/agent-skill/bundle.zip",
                "/account/agent-skill/SHA256SUMS",
            ):
                r = anon.get(path, allow_redirects=False)
                self.assertIn(r.status_code, (302, 401, 403), f"Expected auth gate on {path}, got {r.status_code}")
        finally:
            anon.close()

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            # Create a real PAT first to ensure no active user token ever bleeds into downloaded bundles.
            pat_secret = _create_pat_via_ui(self.server, self.member.username, name="Leak Guard PAT")

            tar_resp = client.get("/account/agent-skill/bundle.tar.gz")
            zip_resp = client.get("/account/agent-skill/bundle.zip")
            sums_resp = client.get("/account/agent-skill/SHA256SUMS")

            self.assertEqual(tar_resp.status_code, 200)
            self.assertEqual(zip_resp.status_code, 200)
            self.assertEqual(sums_resp.status_code, 200)
            self.assertEqual(tar_resp.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertIn("no-store", tar_resp.headers.get("Cache-Control", "").lower())

            tar_sha = hashlib.sha256(tar_resp.content).hexdigest()
            zip_sha = hashlib.sha256(zip_resp.content).hexdigest()
            self.assertIn(tar_sha, sums_resp.text)
            self.assertIn(zip_sha, sums_resp.text)

            forbidden_markers = (pat_secret, DEFAULT_E2E_PASSWORD, "SECRET_KEY =")
            expected_files = (
                "SKILL.md",
                "scripts/teaminfo_cli.py",
                "scripts/install.py",
                "references/cli-reference.md",
                "references/workflows.md",
                "references/safety-and-conflicts.md",
            )

            # Inspect tar.gz
            with tarfile.open(fileobj=io.BytesIO(tar_resp.content), mode="r:gz") as tf:
                names = [m.name for m in tf.getmembers()]
                self.assertFalse(
                    any(Path(name).name == "config.json" or name.endswith(".env") for name in names),
                    f"Credential file leaked in tar archive: {names}",
                )
                for member_info in tf.getmembers():
                    self.assertFalse(member_info.name.startswith("/"))
                    self.assertNotIn("..", Path(member_info.name).parts)
                    if member_info.isfile():
                        f_obj = tf.extractfile(member_info)
                        assert f_obj is not None
                        content = f_obj.read().decode("utf-8", errors="ignore")
                        self.assertIsNone(
                            _PAT_LEAK_RE.search(content),
                            f"Real PAT secret leaked in tar {member_info.name}",
                        )
                        for marker in forbidden_markers:
                            self.assertNotIn(
                                marker, content, f"Secret marker {marker!r} leaked in tar {member_info.name}"
                            )
                for exp in expected_files:
                    self.assertTrue(any(n.endswith(exp) for n in names), f"tar bundle missing {exp}")

            # Inspect zip
            with zipfile.ZipFile(io.BytesIO(zip_resp.content), mode="r") as zf:
                z_names = zf.namelist()
                self.assertFalse(
                    any(Path(name).name == "config.json" or name.endswith(".env") for name in z_names),
                    f"Credential file leaked in zip archive: {z_names}",
                )
                for z_name in z_names:
                    self.assertFalse(z_name.startswith("/"))
                    self.assertNotIn("..", Path(z_name).parts)
                    if not z_name.endswith("/"):
                        content = zf.read(z_name).decode("utf-8", errors="ignore")
                        self.assertIsNone(
                            _PAT_LEAK_RE.search(content),
                            f"Real PAT secret leaked in zip {z_name}",
                        )
                        for marker in forbidden_markers:
                            self.assertNotIn(marker, content, f"Secret marker {marker!r} leaked in zip {z_name}")
                for exp in expected_files:
                    self.assertTrue(any(n.endswith(exp) for n in z_names), f"zip bundle missing {exp}")
        finally:
            client.close()

    def test_tier1_and_tier2_install_py_install_update_uninstall_in_isolated_home(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            tar_resp = client.get("/account/agent-skill/bundle.tar.gz")
            self.assertEqual(tar_resp.status_code, 200)
        finally:
            client.close()

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            extract_dir = root / "bundle"
            extract_dir.mkdir()
            with tarfile.open(fileobj=io.BytesIO(tar_resp.content), mode="r:gz") as tf:
                tf.extractall(extract_dir, filter="data")

            install_scripts = list(extract_dir.rglob("scripts/install.py"))
            self.assertEqual(len(install_scripts), 1)
            install_py = install_scripts[0]

            home = root / "home"
            sibling_skill = home / ".agents" / "skills" / "other-skill"
            sibling_skill.mkdir(parents=True)
            (sibling_skill / "SKILL.md").write_text("---\nname: other-skill\ndescription: Use when unrelated.\n---\n")

            env = os.environ.copy()
            env["HOME"] = str(home)
            env["XDG_CONFIG_HOME"] = str(home / ".config")

            # 1) Install
            res_install = subprocess.run(
                [sys.executable, str(install_py)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(res_install.returncode, 0, res_install.stderr + res_install.stdout)
            installed_skill = home / ".agents" / "skills" / "teaminfo-library"
            self.assertTrue((installed_skill / "SKILL.md").exists())
            self.assertTrue((installed_skill / "scripts" / "teaminfo_cli.py").exists())

            # 2) --update
            res_update = subprocess.run(
                [sys.executable, str(install_py), "--update"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(res_update.returncode, 0, res_update.stderr + res_update.stdout)
            self.assertTrue((installed_skill / "SKILL.md").exists())

            # 3) --uninstall removes teaminfo-library while preserving sibling skill
            res_uninst = subprocess.run(
                [sys.executable, str(install_py), "--uninstall"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(res_uninst.returncode, 0, res_uninst.stderr + res_uninst.stdout)
            self.assertFalse(installed_skill.exists())
            self.assertTrue((sibling_skill / "SKILL.md").exists())

    def test_tier3_playwright_agent_skill_page_strict_csp_copy_and_a11y(self) -> None:
        # Generic 4x3 matrix on /account/agent-skill/ is covered by a11y_axe.run_canonical_a11y_audit;
        # verify Strict CSP, zero external requests, 390px overflow, clipboard fallback, and post-copy axe here.
        scenario_js = r"""
const baseOrigin = new URL(payload.baseUrl).origin;
const ctx = await browser.newContext({
  viewport: { width: 390, height: 844 },
  bypassCSP: false,
  storageState: helpers.storageState || undefined,
});
const page = await ctx.newPage();
const cspViolations = [];
const pageErrors = [];
const consoleErrors = [];
const externalRequests = [];

await page.addInitScript(() => {
  window.__cspViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__cspViolations.push({ directive: e.violatedDirective, blockedURI: e.blockedURI });
  });
});
page.on("pageerror", (e) => pageErrors.push(e.message));
page.on("console", (msg) => {
  if (msg.type() === "error") consoleErrors.push(msg.text());
});
page.on("request", (req) => {
  if (!helpers.isAllowedOrigin(req.url(), baseOrigin)) externalRequests.push(req.url());
});

const collectCsp = async () => {
  const items = await page.evaluate(() => window.__cspViolations || []);
  if (items.length) cspViolations.push(...items);
};

await helpers.gotoReady(page, `${payload.baseUrl}/account/agent-skill/`);
const overflow = await page.evaluate(() => ({
  sw: document.documentElement.scrollWidth,
  iw: window.innerWidth,
  copyCount: document.querySelectorAll(".copy-button").length,
}));
if (overflow.sw > overflow.iw) {
  throw new Error(`Horizontal overflow on /account/agent-skill/ at 390px: ${JSON.stringify(overflow)}`);
}
if (overflow.copyCount > 0) {
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: () => Promise.reject(new Error("PlainHTTP")) },
      configurable: true,
    });
  });
  const firstCopyBtn = page.locator(".copy-button").first();
  await firstCopyBtn.click();
  await page.waitForTimeout(80);
  const statusText = await firstCopyBtn.evaluate(
    (btn) => (btn.parentElement?.querySelector(".copy-status") || document.querySelector(".copy-status"))?.textContent || ""
  );
  if (!statusText || !statusText.trim()) {
    throw new Error("Copy button fallback did not update .copy-status on /account/agent-skill/");
  }
}

await page.evaluate(helpers.axeSrc);
const axeBlocking = await page.evaluate(async () => {
  const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
  await settleAnimations();
  const report = await window.axe.run(document, {
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
    iframes: false,
  });
  return (report.violations || []).filter((v) => ["critical", "serious"].includes(v.impact));
});

await collectCsp();
await ctx.close();
if (axeBlocking.length || cspViolations.length || pageErrors.length || consoleErrors.length || externalRequests.length) {
  throw new Error(JSON.stringify({ axeBlocking, cspViolations, pageErrors, consoleErrors, externalRequests }));
}
return { ok: true };
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)
        run_playwright_script(
            self,
            scenario_js,
            {"baseUrl": self.server.base_url},
            include_axe=True,
            credentials=(self.member.username, DEFAULT_E2E_PASSWORD),
            base_url=self.server.base_url,
            skip_if_unavailable=False,
        )

    def test_tier3_playwright_lab_guide_pages_strict_csp_and_a11y(self) -> None:
        # /guide/ and /guide/quick-start/ are covered by a11y_axe.run_canonical_a11y_audit;
        # scan the unique query/skill guide routes here under canonical profile (PR vs --full-a11y).
        reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=[
                "/guide/?q=BibTeX",
                "/guide/agent-skills/",
                "/guide/?q=archive_2026_image_set_for_graduate_student_lab_calibration_2026_12_report.pdf",
            ],
            credentials=(self.member.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            test_case=self,
        )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)

    def test_tier4_fresh_machine_zero_git_bundle_install_and_research_workflow(self) -> None:
        pat_token = _create_pat_via_ui(
            self.server, self.member.username, name="Fresh Machine Token", scopes=("read", "write")
        )
        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            tar_bytes = client.get("/account/agent-skill/bundle.tar.gz").content
            sums_text = client.get("/account/agent-skill/SHA256SUMS").text
        finally:
            client.close()

        self.assertIn(hashlib.sha256(tar_bytes).hexdigest(), sums_text)

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            extract_dir = root / "unpacked"
            extract_dir.mkdir()
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
                tf.extractall(extract_dir, filter="data")

            install_py = next(extract_dir.rglob("scripts/install.py"))
            home = root / "fresh_home"
            home.mkdir()
            env = os.environ.copy()
            env["HOME"] = str(home)
            env["XDG_CONFIG_HOME"] = str(home / ".config")
            env.pop("TEAMINFO_URL", None)
            env.pop("TEAMINFO_TOKEN", None)

            self.assertEqual(subprocess.run([sys.executable, str(install_py)], env=env, timeout=30).returncode, 0)
            installed_cli = home / ".agents" / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"
            self.assertTrue(installed_cli.exists())

            # Login via --token-stdin, run doctor, save filter, download file, then --uninstall
            login = subprocess.run(
                [sys.executable, str(installed_cli), "login", "--url", self.server.base_url, "--token-stdin"],
                input=f"{pat_token}\n",
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(login.returncode, 0, login.stderr)

            doctor = subprocess.run(
                [sys.executable, str(installed_cli), "doctor", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(doctor.returncode, 0, doctor.stderr)

            f_save = subprocess.run(
                [
                    sys.executable,
                    str(installed_cli),
                    "filter",
                    "save",
                    "Fresh Machine Filter",
                    "--query-string",
                    "q=Manual",
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(f_save.returncode, 0, f_save.stderr)

            dl_out = root / "manual_dl.bin"
            dl = subprocess.run(
                [sys.executable, str(installed_cli), "download", str(self.mat.pk), "--output", str(dl_out)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(dl.returncode, 0, dl.stderr)
            self.assertEqual(dl_out.read_bytes(), b"0123456789ABCDEF" * 16)

            range_resp = requests.get(
                f"{self.server.base_url}/api/v1/materials/{self.mat.pk}/download/",
                headers={"Authorization": f"Bearer {pat_token}", "Range": "bytes=0-15"},
                timeout=10,
            )
            self.assertEqual(range_resp.status_code, 206)
            self.assertEqual(range_resp.content, b"0123456789ABCDEF")

            uninst = subprocess.run(
                [sys.executable, str(install_py), "--uninstall"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(uninst.returncode, 0, uninst.stderr)
            self.assertFalse((home / ".agents" / "skills" / "teaminfo-library").exists())

    def test_tier4_multi_group_concealment_and_perimeter_enforcement_via_cli_and_api(self) -> None:
        debug_flag = os.environ.get("DJANGO_DEBUG", "0") == "1"
        cli_path = REPO_ROOT / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"
        with IsolatedSubprocessServer(
            debug=debug_flag,
            extra_env={
                "AGENT_API_ALLOWED_CIDRS": "127.0.0.1/32",
                "AGENT_API_RATE_LIMIT": "6",
                "AGENT_API_RATE_WINDOW_SECONDS": "60",
            },
        ) as srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    srv,
                    """
import hashlib, json
u_a = SeedFactory.create_user("peri_alice", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
u_b = SeedFactory.create_user("peri_bob", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
grp_a = SeedFactory.create_group("Perimeter Group A", members=[u_a], created_by=u_a)
grp_b = SeedFactory.create_group("Perimeter Group B", members=[u_b], created_by=u_b)
mat_a, _ = SeedFactory.create_material_with_version(
    title="Perimeter Public Doc", uploaded_by=u_a, groups=[grp_a], file_name="pub.txt", file_bytes=b"pub", extracted_text="pub"
)
priv_bytes = b"Perimeter Secret Bytes"
mat_b, _ = SeedFactory.create_material_with_version(
    title="Perimeter Secret Doc", uploaded_by=u_b, groups=[grp_b], file_name="sec.txt", file_bytes=priv_bytes, extracted_text="sec"
)
print(json.dumps({
    "alice": u_a.username,
    "grp_a": grp_a.pk,
    "grp_b": grp_b.pk,
    "mat_a": mat_a.pk,
    "mat_b": mat_b.pk,
    "priv_sha": hashlib.sha256(priv_bytes).hexdigest(),
}))
""",
                )
            )
            tok = _create_pat_via_ui(srv, seeded["alice"], name="Perimeter Token", scopes=("read", "write"))
            tok_state = _create_pat_via_ui(srv, seeded["alice"], name="Perimeter State Token", scopes=("read",))
            with tempfile.TemporaryDirectory() as tmp_home:
                env = os.environ.copy()
                env["HOME"] = tmp_home
                env["XDG_CONFIG_HOME"] = str(Path(tmp_home) / ".config")
                env["TEAMINFO_URL"] = srv.base_url
                env["TEAMINFO_TOKEN"] = tok

                # 1) CLI search & get conceal Group B material
                s_res = subprocess.run(
                    [sys.executable, str(cli_path), "search", "--q", "Perimeter Secret", "--json"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                self.assertEqual(s_res.returncode, 0, s_res.stderr)
                self.assertNotIn("Perimeter Secret Doc", s_res.stdout)

                g_res = subprocess.run(
                    [sys.executable, str(cli_path), "get", str(seeded["mat_b"])],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                self.assertEqual(g_res.returncode, 4)

                # 2) check-hash conceals private Group B SHA-256
                chk = requests.post(
                    f"{srv.base_url}/api/v1/materials/check-hash/",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"sha256": seeded["priv_sha"]},
                    timeout=10,
                )
                self.assertEqual(chk.status_code, 200)
                chk_data = chk.json()
                self.assertFalse(chk_data["has_duplicates"])
                self.assertFalse(chk_data["results"][0]["duplicate"])

                # 3) Cross-group relate & tree concealed with 404
                rel_404 = requests.post(
                    f"{srv.base_url}/api/v1/materials/{seeded['mat_a']}/relations/",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"target_material_id": seeded["mat_b"], "relation_type": "related"},
                    timeout=10,
                )
                self.assertEqual(rel_404.status_code, 404)

                tree_404 = subprocess.run(
                    [sys.executable, str(cli_path), "tree", str(seeded["grp_b"])],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                self.assertEqual(tree_404.returncode, 4)

                # 4) Exceed rate limit -> CLI returns exit code 6
                _align_rate_limit_window(window_seconds=60, min_remaining_seconds=15.0)
                for _ in range(6):
                    prime = requests.get(
                        f"{srv.base_url}/api/v1/me/",
                        headers={"Authorization": f"Bearer {tok}"},
                        timeout=10,
                    )
                    self.assertIn(prime.status_code, (200, 429))
                rl_cli = subprocess.run(
                    [sys.executable, str(cli_path), "me"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                self.assertEqual(rl_cli.returncode, 6, rl_cli.stderr)

                # 5) Transition user to must_change_password=True -> CLI returns exit code 3
                seed_in_subprocess_db(
                    srv,
                    """
from django.contrib.auth import get_user_model
from library.models import UserAccountState
u = get_user_model().objects.get(username=payload["alice"])
UserAccountState.objects.update_or_create(user=u, defaults={"must_change_password": True})
""",
                    extra_payload={"alice": seeded["alice"]},
                )
                mcp_cli = subprocess.run(
                    [sys.executable, str(cli_path), "me"],
                    capture_output=True,
                    text=True,
                    env={**env, "TEAMINFO_TOKEN": tok_state},
                    timeout=30,
                )
                self.assertEqual(mcp_cli.returncode, 3)

    def test_tier5_install_py_bundle_url_case_insensitive_zip_suffix(self) -> None:
        import http.server
        import socketserver
        import threading

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            zip_resp = client.get("/account/agent-skill/bundle.zip")
            self.assertEqual(zip_resp.status_code, 200)
        finally:
            client.close()

        zip_bytes = zip_resp.content
        zip_sha = hashlib.sha256(zip_bytes).hexdigest()
        sums_bytes = f"{zip_sha}  BUNDLE.ZIP\n".encode()

        class UpperZipHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/BUNDLE.ZIP":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.end_headers()
                    self.wfile.write(zip_bytes)
                elif self.path == "/SHA256SUMS":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(sums_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        class ReusableTCPServer(socketserver.TCPServer):
            allow_reuse_address = True

        install_py = REPO_ROOT / "skills" / "teaminfo-library" / "scripts" / "install.py"
        with ReusableTCPServer(("127.0.0.1", 0), UpperZipHandler) as srv:
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    home = Path(tmp_dir) / "home"
                    res = subprocess.run(
                        [
                            sys.executable,
                            str(install_py),
                            "--home",
                            str(home),
                            "--agents",
                            "codex",
                            "--bundle-url",
                            f"http://127.0.0.1:{port}/BUNDLE.ZIP",
                            "--json",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
                    payload = json.loads(res.stdout)
                    self.assertEqual(payload["bundle_sha256"], zip_sha)
                    self.assertTrue((home / ".codex" / "skills" / "teaminfo-library" / "SKILL.md").exists())
            finally:
                srv.shutdown()

    def test_tier5_install_py_uppercase_zip_against_canonical_lowercase_sha256sums_and_bad_sums(self) -> None:
        import http.server
        import socketserver
        import threading

        client = self.server.make_client()
        try:
            client.login(self.member.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            zip_resp = client.get("/account/agent-skill/bundle.zip")
            sums_resp = client.get("/account/agent-skill/SHA256SUMS")
            self.assertEqual(zip_resp.status_code, 200)
            self.assertEqual(sums_resp.status_code, 200)
        finally:
            client.close()

        zip_bytes = zip_resp.content
        zip_sha = hashlib.sha256(zip_bytes).hexdigest()
        # Canonical SHA256SUMS from server contains lowercase "bundle.zip"
        canonical_sums_bytes = sums_resp.content
        self.assertIn(b"bundle.zip", canonical_sums_bytes)

        class CanonicalLowerSumsHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/BUNDLE.ZIP":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.end_headers()
                    self.wfile.write(zip_bytes)
                elif self.path == "/SHA256SUMS":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(canonical_sums_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        class ReusableTCPServer(socketserver.TCPServer):
            allow_reuse_address = True

        install_py = REPO_ROOT / "skills" / "teaminfo-library" / "scripts" / "install.py"
        with ReusableTCPServer(("127.0.0.1", 0), CanonicalLowerSumsHandler) as srv:
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    root = Path(tmp_dir)
                    home = root / "home"
                    res = subprocess.run(
                        [
                            sys.executable,
                            str(install_py),
                            "--home",
                            str(home),
                            "--agents",
                            "codex",
                            "--bundle-url",
                            f"http://127.0.0.1:{port}/BUNDLE.ZIP",
                            "--json",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
                    payload = json.loads(res.stdout)
                    self.assertEqual(payload["bundle_sha256"], zip_sha)
                    self.assertTrue((home / ".codex" / "skills" / "teaminfo-library" / "SKILL.md").exists())

                    # Non-UTF-8 SHA256SUMS fails cleanly with exit 2 INVALID_SHA256SUMS
                    local_zip = root / "bundle.zip"
                    local_zip.write_bytes(zip_bytes)
                    bad_sums = root / "SHA256SUMS.bad"
                    bad_sums.write_bytes(b"\xff\xfe")
                    res_bad = subprocess.run(
                        [
                            sys.executable,
                            str(install_py),
                            "--home",
                            str(root / "home_bad"),
                            "--agents",
                            "codex",
                            "--bundle",
                            str(local_zip),
                            "--sha256-file",
                            str(bad_sums),
                            "--json",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(res_bad.returncode, 2, res_bad.stderr)
                    self.assertNotIn("Traceback", res_bad.stderr)
                    self.assertEqual(json.loads(res_bad.stderr)["error"]["code"], "INVALID_SHA256SUMS")
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
