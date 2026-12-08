"""Opaque-box live-server E2E tests for `skills/teaminfo-library/scripts/teaminfo_cli.py`.

Covers F27 plus Tier 3 & Tier 4 end-to-end CLI workflows (Scenarios 1 & 6 from TEST_INFRA.md).
"""

from __future__ import annotations

from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import urljoin

import requests

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    REPO_ROOT,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_bibtex_str,
    make_pdf_bytes,
    seed_in_subprocess_db,
)

ensure_e2e_django()

_PAT_SECRET_RE = re.compile(r"\b(ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{24,})\b")


def _align_rate_limit_window(window_seconds: int = 60, min_remaining_seconds: float = 15.0) -> None:
    """Sleep past an imminent fixed-window rollover so a rate-limit burst stays in one bucket."""
    while True:
        now = time.time()
        remaining = window_seconds - (now % window_seconds)
        if remaining >= min_remaining_seconds:
            return
        time.sleep(remaining + 0.2)


def _cli_path() -> Path:
    path = REPO_ROOT / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"
    assert path.exists(), f"CLI script not found at {path}"
    return path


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
    scopes: tuple[str, ...] = ("read", "write", "delete"),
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


def _run_cli(
    args: list[str],
    *,
    home_dir: Path,
    env_overrides: dict[str, str] | None = None,
    stdin_text: str | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    env.pop("TEAMINFO_URL", None)
    env.pop("TEAMINFO_TOKEN", None)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, str(_cli_path()), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class AgentCliConfigAuthAndExitCodesTests(unittest.TestCase):
    """Tiers 1–2 coverage for CLI login, 0600 config, precedence, doctor, --json/--table & exit codes."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.core.cache import cache

        cache.clear()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.user = SeedFactory.create_user("cli_auth_user", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
        cls.grp = SeedFactory.create_group("CLI Auth Group", members=[cls.user], created_by=cls.user)
        cls.mat, _ = SeedFactory.create_material_with_version(
            title="CLI Exit Code Doc",
            uploaded_by=cls.user,
            groups=[cls.grp],
            file_name="cli_doc.txt",
            file_bytes=b"CLI sample text body.",
            extracted_text="CLI sample text body.",
        )
        cls.read_token = _create_pat_via_ui(cls.server, cls.user.username, name="CLI Read PAT", scopes=("read",))
        cls.full_token = _create_pat_via_ui(
            cls.server, cls.user.username, name="CLI Full PAT", scopes=("read", "write", "delete")
        )

    @classmethod
    def tearDownClass(cls) -> None:
        from django.core.cache import cache

        cls.server.stop()
        cache.clear()
        super().tearDownClass()

    def test_tier1_and_tier2_cli_login_config_0600_precedence_profiles_and_no_token_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_home:
            home = Path(tmp_home)

            # 1) --token <secret> on CLI args MUST be rejected with exit code 2
            bad_flag = _run_cli(
                ["me", "--token", self.read_token],
                home_dir=home,
                env_overrides={"TEAMINFO_URL": self.server.base_url},
            )
            self.assertEqual(bad_flag.returncode, 2, bad_flag.stderr)
            self.assertTrue(bool(bad_flag.stderr.strip()))

            # 2) Missing credentials -> exit code 3
            no_creds = _run_cli(["me"], home_dir=home)
            self.assertEqual(no_creds.returncode, 3, no_creds.stderr)

            # 3) login --token-stdin writes config.json with 0600 permissions + --profile support
            login_res = _run_cli(
                ["login", "--url", self.server.base_url, "--token-stdin"],
                home_dir=home,
                stdin_text=f"{self.read_token}\n",
            )
            self.assertEqual(login_res.returncode, 0, login_res.stderr)
            cfg_path = home / ".config" / "teaminfo" / "config.json"
            self.assertTrue(cfg_path.exists(), f"Expected config file at {cfg_path}")
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)

            login_prof2 = _run_cli(
                ["--profile", "lab2", "login", "--url", self.server.base_url, "--token-stdin"],
                home_dir=home,
                stdin_text=f"{self.full_token}\n",
            )
            self.assertEqual(login_prof2.returncode, 0, login_prof2.stderr)

            # 4) whoami on default profile & lab2 profile
            who = _run_cli(["whoami", "--json"], home_dir=home)
            self.assertEqual(who.returncode, 0, who.stderr)
            self.assertEqual(json.loads(who.stdout)["username"], self.user.username)

            who_p2 = _run_cli(["--profile", "lab2", "whoami", "--json"], home_dir=home)
            self.assertEqual(who_p2.returncode, 0, who_p2.stderr)
            who_p2_data = json.loads(who_p2.stdout)
            self.assertEqual(who_p2_data["username"], self.user.username)
            self.assertEqual(who_p2_data["profile"], "lab2")

            # 5) Env vars TEAMINFO_URL / TEAMINFO_TOKEN take precedence over config.json
            override_res = _run_cli(
                ["me", "--json"],
                home_dir=home,
                env_overrides={
                    "TEAMINFO_URL": self.server.base_url,
                    "TEAMINFO_TOKEN": "ti_pat_00000000_invalidenvoverride0000000",
                },
            )
            self.assertEqual(override_res.returncode, 3, override_res.stderr)

    def test_tier1_and_tier2_cli_doctor_and_exit_codes_0_2_3_4_5_6(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_home:
            home = Path(tmp_home)
            env_read = {"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": self.read_token}
            env_full = {"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": self.full_token}

            # Exit 0: doctor succeeds & warns about plain HTTP (non-TLS)
            doc = _run_cli(["doctor", "--json"], home_dir=home, env_overrides=env_read)
            self.assertEqual(doc.returncode, 0, doc.stderr)
            doc_data = json.loads(doc.stdout)
            self.assertIsInstance(doc_data, dict)
            self.assertTrue(any(k in doc_data for k in ("ok", "status", "healthy", "capabilities")))
            if "ok" in doc_data:
                self.assertTrue(doc_data["ok"])
            self.assertIn("http", json.dumps(doc_data).lower())

            # Exit 2: bad usage / invalid offset
            r_exit2 = _run_cli(
                ["text", str(self.mat.pk), "--offset", "-1", "--limit", "10"],
                home_dir=home,
                env_overrides=env_read,
            )
            self.assertEqual(r_exit2.returncode, 2, r_exit2.stderr)

            # Exit 3: 403 insufficient scope (read token calling write update) & 401 bad token
            r_exit3_scope = _run_cli(
                ["update", str(self.mat.pk), "--expected-updated-at", "1", "--title", "Denied"],
                home_dir=home,
                env_overrides=env_read,
            )
            self.assertEqual(r_exit3_scope.returncode, 3, r_exit3_scope.stderr)

            r_exit3_auth = _run_cli(
                ["me"],
                home_dir=home,
                env_overrides={"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": "ti_pat_deadbeef_invalid"},
            )
            self.assertEqual(r_exit3_auth.returncode, 3, r_exit3_auth.stderr)

            # Exit 4: 404 not found
            r_exit4 = _run_cli(["get", "999999999"], home_dir=home, env_overrides=env_read)
            self.assertEqual(r_exit4.returncode, 4, r_exit4.stderr)

            # Exit 5: 409 optimistic lock conflict
            r_exit5 = _run_cli(
                ["update", str(self.mat.pk), "--expected-updated-at", "1", "--title", "Stale"],
                home_dir=home,
                env_overrides=env_full,
            )
            self.assertEqual(r_exit5.returncode, 5, r_exit5.stderr)

            # Exit 6: unreachable server
            dead_port = _unused_port()
            r_exit6_conn = _run_cli(
                ["me"],
                home_dir=home,
                env_overrides={"TEAMINFO_URL": f"http://127.0.0.1:{dead_port}", "TEAMINFO_TOKEN": self.read_token},
            )
            self.assertEqual(r_exit6_conn.returncode, 6, r_exit6_conn.stderr)

        # Exit 6 on 429 RATE_LIMITED
        debug_flag = os.environ.get("DJANGO_DEBUG", "0") == "1"
        with IsolatedSubprocessServer(
            debug=debug_flag,
            extra_env={"AGENT_API_RATE_LIMIT": "1", "AGENT_API_RATE_WINDOW_SECONDS": "60"},
        ) as rl_srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    rl_srv,
                    """
import json
u = SeedFactory.create_user("cli_rl_u", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
print(json.dumps({"username": u.username}))
""",
                )
            )
            rl_tok = _create_pat_via_ui(rl_srv, seeded["username"], name="CLI RL PAT", scopes=("read",))
            with tempfile.TemporaryDirectory() as tmp_home2:
                h2 = Path(tmp_home2)
                rl_env = {"TEAMINFO_URL": rl_srv.base_url, "TEAMINFO_TOKEN": rl_tok}
                _align_rate_limit_window(window_seconds=60, min_remaining_seconds=15.0)
                first = _run_cli(["me"], home_dir=h2, env_overrides=rl_env)
                self.assertEqual(first.returncode, 0, first.stderr)
                second = _run_cli(["me"], home_dir=h2, env_overrides=rl_env)
                self.assertEqual(second.returncode, 6, second.stderr)

    def test_tier1_cli_json_and_table_output_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_home:
            home = Path(tmp_home)
            env = {"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": self.read_token}

            j_res = _run_cli(["search", "--q", "CLI Exit Code", "--json"], home_dir=home, env_overrides=env)
            self.assertEqual(j_res.returncode, 0, j_res.stderr)
            parsed = json.loads(j_res.stdout)
            self.assertIn("CLI Exit Code Doc", json.dumps(parsed))

            t_res = _run_cli(["search", "--q", "CLI Exit Code", "--table"], home_dir=home, env_overrides=env)
            self.assertEqual(t_res.returncode, 0, t_res.stderr)
            self.assertIn("CLI Exit Code Doc", t_res.stdout)

    def test_tier2_cli_doctor_detects_skill_version_drift(self) -> None:
        debug_flag = os.environ.get("DJANGO_DEBUG", "0") == "1"
        # 1) Soft version drift (TEAMINFO_SKILL_VERSION differs, min_skill_version compatible) -> exit 0 + warning
        with IsolatedSubprocessServer(
            debug=debug_flag,
            extra_env={"TEAMINFO_SKILL_VERSION": "99.0.0"},
        ) as drift_srv:
            seeded = json.loads(
                seed_in_subprocess_db(
                    drift_srv,
                    """
import json
u = SeedFactory.create_user("cli_drift_u", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
print(json.dumps({"username": u.username}))
""",
                )
            )
            drift_tok = _create_pat_via_ui(drift_srv, seeded["username"], name="CLI Drift PAT", scopes=("read",))
            with tempfile.TemporaryDirectory() as tmp_home:
                doc = _run_cli(
                    ["doctor", "--json"],
                    home_dir=Path(tmp_home),
                    env_overrides={"TEAMINFO_URL": drift_srv.base_url, "TEAMINFO_TOKEN": drift_tok},
                )
                self.assertEqual(doc.returncode, 0, doc.stderr)
                doc_data = json.loads(doc.stdout)
                self.assertIsInstance(doc_data, dict)
                self.assertTrue(doc_data.get("version_drift"))
                self.assertIn("skill_version_drift", doc_data.get("warnings", []))
                self.assertIn("99.0.0", json.dumps(doc_data))

        # 2) Hard incompatibility (TEAMINFO_MIN_SKILL_VERSION > CLI_VERSION) -> exit 2 SKILL_VERSION_INCOMPATIBLE
        with IsolatedSubprocessServer(
            debug=debug_flag,
            extra_env={"TEAMINFO_MIN_SKILL_VERSION": "99.0.0"},
        ) as incompat_srv:
            seeded_incompat = json.loads(
                seed_in_subprocess_db(
                    incompat_srv,
                    """
import json
u = SeedFactory.create_user("cli_incompat_u", password=DEFAULT_E2E_PASSWORD, must_change_password=False)
print(json.dumps({"username": u.username}))
""",
                )
            )
            incompat_tok = _create_pat_via_ui(
                incompat_srv, seeded_incompat["username"], name="CLI Incompat PAT", scopes=("read",)
            )
            with tempfile.TemporaryDirectory() as tmp_home:
                doc_incompat = _run_cli(
                    ["doctor", "--json"],
                    home_dir=Path(tmp_home),
                    env_overrides={"TEAMINFO_URL": incompat_srv.base_url, "TEAMINFO_TOKEN": incompat_tok},
                )
                self.assertEqual(doc_incompat.returncode, 2, doc_incompat.stderr)
                self.assertIn("SKILL_VERSION_INCOMPATIBLE", doc_incompat.stderr)


class AgentCliFullSubcommandAndWorkflowTests(unittest.TestCase):
    """Tiers 1, 3 & 4 coverage for all CLI subcommands and end-to-end research workflows."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.core.cache import cache

        cache.clear()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.researcher = SeedFactory.create_user(
            "cli_researcher", password=DEFAULT_E2E_PASSWORD, must_change_password=False
        )
        cls.grp = SeedFactory.create_group(
            "CLI Research Lab", members=[cls.researcher], managers=[cls.researcher], created_by=cls.researcher
        )
        cls.cat = SeedFactory.create_category("Preprint")
        cls.col = SeedFactory.create_collection("Semiconductor Review", groups=[cls.grp], created_by=cls.researcher)
        cls.seed_mat, _ = SeedFactory.create_material_with_version(
            title="Seed Reference Paper",
            uploaded_by=cls.researcher,
            groups=[cls.grp],
            file_name="seed_ref.txt",
            file_bytes=b"Reference content",
            extracted_text="Reference content",
        )
        cls.token = _create_pat_via_ui(
            cls.server, cls.researcher.username, name="CLI Full Lifecycle", scopes=("read", "write", "delete")
        )

    @classmethod
    def tearDownClass(cls) -> None:
        from django.core.cache import cache

        cls.server.stop()
        cache.clear()
        super().tearDownClass()

    def test_tier1_cli_read_and_write_subcommands_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            home = root / "home"
            home.mkdir()
            env = {"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": self.token}

            # 1) folder create / rename / tree
            f_create = _run_cli(
                ["folder", "create", str(self.grp.pk), "CLI Experiments", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(f_create.returncode, 0, f_create.stderr)
            folder_id = json.loads(f_create.stdout)["id"]
            folder_tok = json.loads(f_create.stdout)["version_token"]

            f_rename = _run_cli(
                [
                    "folder",
                    "rename",
                    str(folder_id),
                    "CLI Experiments v2",
                    "--expected-updated-at",
                    folder_tok,
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(f_rename.returncode, 0, f_rename.stderr)
            folder_tok2 = json.loads(f_rename.stdout)["version_token"]

            f_dest = _run_cli(
                ["folder", "create", str(self.grp.pk), "CLI Archive Parent", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(f_dest.returncode, 0, f_dest.stderr)
            dest_folder_id = json.loads(f_dest.stdout)["id"]

            f_move = _run_cli(
                [
                    "folder",
                    "move",
                    str(folder_id),
                    "--parent-id",
                    str(dest_folder_id),
                    "--expected-updated-at",
                    folder_tok2,
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(f_move.returncode, 0, f_move.stderr)

            tree = _run_cli(["tree", str(self.grp.pk), "--table"], home_dir=home, env_overrides=env)
            self.assertEqual(tree.returncode, 0, tree.stderr)
            self.assertIn("CLI Experiments v2", tree.stdout)

            # 2) upload --dry-run then commit
            sample_file = root / "experiment_notes.txt"
            sample_file.write_text("Long experiment note " * 40, encoding="utf-8")

            up_dry = _run_cli(
                [
                    "upload",
                    str(sample_file),
                    "--group",
                    str(self.grp.pk),
                    "--folder",
                    str(folder_id),
                    "--title",
                    "Experiment Notes v1",
                    "--dry-run",
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(up_dry.returncode, 0, up_dry.stderr)

            up_ok = _run_cli(
                [
                    "upload",
                    str(sample_file),
                    "--group",
                    str(self.grp.pk),
                    "--folder",
                    str(folder_id),
                    "--title",
                    "Experiment Notes v1",
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(up_ok.returncode, 0, up_ok.stderr)
            up_data = json.loads(up_ok.stdout)
            mat_id = up_data["items"][0]["id"]
            mat_tok = up_data["items"][0]["version_token"]

            # 3) get, text slicing, download, replace, update
            get_res = _run_cli(["get", str(mat_id), "--json"], home_dir=home, env_overrides=env)
            self.assertEqual(get_res.returncode, 0, get_res.stderr)

            text_res = _run_cli(
                ["text", str(mat_id), "--offset", "0", "--limit", "50", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(text_res.returncode, 0, text_res.stderr)
            self.assertEqual(len(json.loads(text_res.stdout)["text"]), 50)

            dl_out = root / "downloaded_notes.txt"
            dl_res = _run_cli(
                ["download", str(mat_id), "--output", str(dl_out)],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(dl_res.returncode, 0, dl_res.stderr)
            self.assertEqual(dl_out.read_text(encoding="utf-8"), sample_file.read_text(encoding="utf-8"))

            upd_res = _run_cli(
                [
                    "update",
                    str(mat_id),
                    "--expected-updated-at",
                    mat_tok,
                    "--title",
                    "Experiment Notes Updated",
                    "--tags",
                    "cli,notes",
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(upd_res.returncode, 0, upd_res.stderr)
            mat_tok2 = json.loads(upd_res.stdout)["version_token"]

            v2_file = root / "experiment_notes_v2.txt"
            v2_file.write_text("Updated experiment notes v2 body.", encoding="utf-8")
            rep_res = _run_cli(
                ["replace", str(mat_id), str(v2_file), "--expected-updated-at", mat_tok2, "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(rep_res.returncode, 0, rep_res.stderr)
            mat_tok3 = json.loads(rep_res.stdout)["version_token"]

            org_dry = _run_cli(
                [
                    "organize",
                    "--ids",
                    str(mat_id),
                    "--expected-updated-at",
                    mat_tok3,
                    "--folder",
                    str(dest_folder_id),
                    "--add-tags",
                    "organized-cli",
                    "--dry-run",
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(org_dry.returncode, 0, org_dry.stderr)

            org_ok = _run_cli(
                [
                    "organize",
                    "--ids",
                    str(mat_id),
                    "--expected-updated-at",
                    mat_tok3,
                    "--folder",
                    str(dest_folder_id),
                    "--add-tags",
                    "organized-cli",
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(org_ok.returncode, 0, org_ok.stderr)

            # 4) star / starred / recent / filter save/list/update/delete
            self.assertEqual(_run_cli(["star", str(mat_id)], home_dir=home, env_overrides=env).returncode, 0)
            starred = _run_cli(["starred", "--json"], home_dir=home, env_overrides=env)
            self.assertEqual(starred.returncode, 0, starred.stderr)
            self.assertIn("Experiment Notes Updated", starred.stdout)
            self.assertEqual(_run_cli(["unstar", str(mat_id)], home_dir=home, env_overrides=env).returncode, 0)

            recent = _run_cli(["recent", "--table"], home_dir=home, env_overrides=env)
            self.assertEqual(recent.returncode, 0, recent.stderr)

            f_save = _run_cli(
                ["filter", "save", "CLI Filter", "--query-string", "q=Experiment", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(f_save.returncode, 0, f_save.stderr)
            sf_data = json.loads(f_save.stdout)
            sf_id = sf_data["id"]
            sf_tok = sf_data["version_token"]
            f_upd_missing = _run_cli(
                ["filter", "update", str(sf_id), "--name", "CLI Filter Missing Lock", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(f_upd_missing.returncode, 2, f_upd_missing.stderr)
            self.assertIn(
                json.loads(f_upd_missing.stderr)["error"]["code"],
                ("MISSING_EXPECTED_UPDATED_AT", "CLI_USAGE_ERROR"),
            )
            f_upd = _run_cli(
                [
                    "filter",
                    "update",
                    str(sf_id),
                    "--name",
                    "CLI Filter v2",
                    "--expected-updated-at",
                    sf_tok,
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(f_upd.returncode, 0, f_upd.stderr)
            self.assertEqual(json.loads(f_upd.stdout)["name"], "CLI Filter v2")
            self.assertEqual(_run_cli(["filter", "list", "--table"], home_dir=home, env_overrides=env).returncode, 0)
            self.assertEqual(_run_cli(["filter", "delete", str(sf_id)], home_dir=home, env_overrides=env).returncode, 0)

            # 5) annotate add / list / edit / delete & relate add / list / remove
            ann_add = _run_cli(
                ["annotate", "add", str(mat_id), "CLI v2 check note", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(ann_add.returncode, 0, ann_add.stderr)
            ann_data = json.loads(ann_add.stdout)
            ann_id = ann_data["id"]
            ann_tok = ann_data["version_token"]
            self.assertEqual(
                _run_cli(["annotate", "list", str(mat_id), "--table"], home_dir=home, env_overrides=env).returncode, 0
            )
            ann_edit_missing = _run_cli(
                ["annotate", "edit", str(ann_id), "--body", "CLI v2 missing lock", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(ann_edit_missing.returncode, 2, ann_edit_missing.stderr)
            self.assertIn(
                json.loads(ann_edit_missing.stderr)["error"]["code"],
                ("MISSING_EXPECTED_UPDATED_AT", "CLI_USAGE_ERROR"),
            )
            ann_edit = _run_cli(
                [
                    "annotate",
                    "edit",
                    str(ann_id),
                    "--body",
                    "CLI v2 edited note",
                    "--expected-updated-at",
                    ann_tok,
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(ann_edit.returncode, 0, ann_edit.stderr)
            self.assertEqual(json.loads(ann_edit.stdout)["body"], "CLI v2 edited note")
            self.assertEqual(
                _run_cli(["annotate", "delete", str(ann_id)], home_dir=home, env_overrides=env).returncode, 0
            )

            rel_add = _run_cli(
                ["relate", "add", str(mat_id), str(self.seed_mat.pk), "--type", "related", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(rel_add.returncode, 0, rel_add.stderr)
            rel_id = json.loads(rel_add.stdout)["relation"]["id"]
            self.assertEqual(
                _run_cli(["relate", "list", str(mat_id), "--table"], home_dir=home, env_overrides=env).returncode, 0
            )
            self.assertEqual(
                _run_cli(["relate", "remove", str(mat_id), str(rel_id)], home_dir=home, env_overrides=env).returncode,
                0,
            )

            # 6) delete (soft) & restore (material and folder)
            self.assertEqual(_run_cli(["delete", str(mat_id)], home_dir=home, env_overrides=env).returncode, 0)
            self.assertEqual(_run_cli(["get", str(mat_id)], home_dir=home, env_overrides=env).returncode, 4)
            self.assertEqual(_run_cli(["restore", str(mat_id)], home_dir=home, env_overrides=env).returncode, 0)
            self.assertEqual(_run_cli(["get", str(mat_id)], home_dir=home, env_overrides=env).returncode, 0)

            self.assertEqual(
                _run_cli(["folder", "delete", str(folder_id)], home_dir=home, env_overrides=env).returncode, 0
            )
            self.assertEqual(
                _run_cli(["folder", "restore", str(folder_id)], home_dir=home, env_overrides=env).returncode, 0
            )

    def test_tier4_literature_ingestion_and_versioned_synthesis_workflow(self) -> None:
        from library.models import AuditLog

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            home = root / "home"
            home.mkdir()
            env = {"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": self.token}

            bib_path = root / "refs.bib"
            bib_path.write_text(
                make_bibtex_str(
                    title="CLI Ingestion Synthesis Paper",
                    author="Wei Zhang and Li Wang",
                    year="2026",
                    journal="Science Photonics",
                    doi="10.1126/sciphot.2026.042",
                ),
                encoding="utf-8",
            )
            pdf_path = root / "synthesis.pdf"
            pdf_path.write_bytes(make_pdf_bytes("CLI Ingestion Synthesis Paper Full Text Marker"))

            # 1) BibTeX dry-run then import
            bib_dry = _run_cli(
                ["bib-import", str(bib_path), "--group", str(self.grp.pk), "--dry-run", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(bib_dry.returncode, 0, bib_dry.stderr)
            bib_imp = _run_cli(
                ["bib-import", str(bib_path), "--group", str(self.grp.pk), "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(bib_imp.returncode, 0, bib_imp.stderr)

            # 2) Upload PDF (automatic SHA-256 preflight)
            up = _run_cli(
                [
                    "upload",
                    str(pdf_path),
                    "--group",
                    str(self.grp.pk),
                    "--record-type",
                    "publication",
                    "--authors",
                    "Wei Zhang",
                    "--year",
                    "2026",
                    "--title",
                    "Synthesis PDF Companion",
                    "--json",
                ],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(up.returncode, 0, up.stderr)
            pdf_id = json.loads(up.stdout)["items"][0]["id"]

            # 3) Slice full text + annotate + cite GB/T 7714 & BibTeX
            txt = _run_cli(
                ["text", str(pdf_id), "--offset", "0", "--limit", "500", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(txt.returncode, 0, txt.stderr)

            ann = _run_cli(
                ["annotate", "add", str(pdf_id), "Verified experimental setup.", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(ann.returncode, 0, ann.stderr)

            search_pub = _run_cli(
                ["search", "--q", "CLI Ingestion Synthesis Paper", "--json"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(search_pub.returncode, 0, search_pub.stderr)
            pub_items = json.loads(search_pub.stdout)
            pub_list = (
                pub_items
                if isinstance(pub_items, list)
                else pub_items.get("items") or pub_items.get("materials") or pub_items.get("results") or []
            )
            self.assertTrue(len(pub_list) >= 1)
            pub_match = next(
                (item for item in pub_list if item.get("title") == "CLI Ingestion Synthesis Paper"),
                None,
            )
            self.assertIsNotNone(pub_match, f"Expected BibTeX-imported paper in search results: {pub_list}")
            assert pub_match is not None
            pub_id = pub_match["id"]

            cite_gb = _run_cli(
                ["cite", str(pub_id), "--format", "gbt7714"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(cite_gb.returncode, 0, cite_gb.stderr)
            self.assertIn("CLI Ingestion Synthesis Paper", cite_gb.stdout)

            cite_bib = _run_cli(
                ["cite", str(pub_id), str(pdf_id), "--format", "bibtex"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(cite_bib.returncode, 0, cite_bib.stderr)
            self.assertIn("@article", cite_bib.stdout)

            cite_apa = _run_cli(
                ["cite", str(pub_id), "--format", "apa"],
                home_dir=home,
                env_overrides=env,
            )
            self.assertEqual(cite_apa.returncode, 0, cite_apa.stderr)
            self.assertIn("CLI Ingestion Synthesis Paper", cite_apa.stdout)

            self.assertTrue(AuditLog.objects.filter(actor=self.researcher, details__source="agent_api").exists())

    def test_tier4_full_cli_research_lifecycle_and_openapi_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            home = root / "home"
            home.mkdir()

            # Fresh 0600 profile login
            login = _run_cli(
                ["--profile", "research", "login", "--url", self.server.base_url, "--token-stdin"],
                home_dir=home,
                stdin_text=f"{self.token}\n",
            )
            self.assertEqual(login.returncode, 0, login.stderr)

            f_path = root / "lifecycle.txt"
            f_path.write_text("Lifecycle material content.", encoding="utf-8")

            self.assertEqual(
                _run_cli(["--profile", "research", "tree", str(self.grp.pk), "--table"], home_dir=home).returncode,
                0,
            )
            up = _run_cli(
                [
                    "--profile",
                    "research",
                    "upload",
                    str(f_path),
                    "--group",
                    str(self.grp.pk),
                    "--title",
                    "Lifecycle Draft",
                    "--json",
                ],
                home_dir=home,
            )
            self.assertEqual(up.returncode, 0, up.stderr)
            mat_id = json.loads(up.stdout)["items"][0]["id"]

            self.assertEqual(_run_cli(["--profile", "research", "star", str(mat_id)], home_dir=home).returncode, 0)
            self.assertEqual(
                _run_cli(
                    ["--profile", "research", "annotate", "add", str(mat_id), "Lifecycle note"],
                    home_dir=home,
                ).returncode,
                0,
            )
            self.assertEqual(
                _run_cli(
                    ["--profile", "research", "relate", "add", str(mat_id), str(self.seed_mat.pk)],
                    home_dir=home,
                ).returncode,
                0,
            )
            self.assertEqual(_run_cli(["--profile", "research", "delete", str(mat_id)], home_dir=home).returncode, 0)
            self.assertEqual(_run_cli(["--profile", "research", "restore", str(mat_id)], home_dir=home).returncode, 0)

            # OpenAPI contract parity check against live server
            openapi = requests.get(
                f"{self.server.base_url}/api/v1/openapi.json",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=10,
            )
            self.assertEqual(openapi.status_code, 200)
            paths = openapi.json().get("paths", {})
            for fragment in ("materials", "folders", "annotations", "relations", "restore", "import-bib"):
                self.assertTrue(any(fragment in p for p in paths), f"OpenAPI missing {fragment!r}")

    def test_tier5_cli_pat_redaction_login_precedence_and_chunked_upload(self) -> None:
        secret = "ti_pat_cafebabe_TIER5_CLI_SECRET_999"
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            home = root / "home"
            home.mkdir()

            # 1) Case variants, typos, and unknown flags must never leak PATs in text or --json stderr
            leak_cases = [
                ([f"--TOKEN={secret}", "me"], False),
                ([f"--tok={secret}", "me"], False),
                ([f"--TOKEN={secret}", "me", "--json"], True),
                ([f"--tok={secret}", "me", "--json"], True),
                (["me", "--unknown", secret], False),
                (["--json", "me", f"--unknown={secret}"], True),
                (["--json", "me", "--unknown", secret], True),
            ]
            for argv, expect_json in leak_cases:
                res = _run_cli(argv, home_dir=home)
                self.assertEqual(res.returncode, 2, f"argv={argv} stderr={res.stderr}")
                self.assertEqual(res.stdout, "")
                self.assertNotIn(secret, res.stderr)
                self.assertNotIn(secret, res.stdout)
                if expect_json:
                    err = json.loads(res.stderr)
                    self.assertEqual(err["error"]["code"], "CLI_USAGE_ERROR")
                    self.assertNotIn(secret, json.dumps(err))
                if "--unknown" in " ".join(argv):
                    self.assertIn("ti_pat_[REDACTED]", res.stderr)

            # 2) login profile precedence: TEAMINFO_PROFILE > active_profile > default, and --url "" fails exit 2
            res_env_login = _run_cli(
                ["login", "--url", self.server.base_url, "--token-stdin", "--json"],
                home_dir=home,
                env_overrides={"TEAMINFO_PROFILE": "lab_e2e"},
                stdin_text=f"{self.token}\n",
            )
            self.assertEqual(res_env_login.returncode, 0, res_env_login.stderr)
            self.assertEqual(json.loads(res_env_login.stdout)["profile"], "lab_e2e")

            res_reuse_active = _run_cli(
                ["login", "--url", self.server.base_url, "--token-stdin", "--json"],
                home_dir=home,
                stdin_text=f"{self.token}\n",
            )
            self.assertEqual(res_reuse_active.returncode, 0, res_reuse_active.stderr)
            self.assertEqual(json.loads(res_reuse_active.stdout)["profile"], "lab_e2e")

            res_empty_url = _run_cli(
                ["--url", "", "login", "--token-stdin", "--json"],
                home_dir=home,
                env_overrides={"TEAMINFO_URL": self.server.base_url},
                stdin_text=f"{self.token}\n",
            )
            self.assertEqual(res_empty_url.returncode, 2, res_empty_url.stderr)
            self.assertEqual(json.loads(res_empty_url.stderr)["error"]["code"], "INVALID_URL")

            # 3) Bulk upload >200 files chunks check-hash against live server cap (200)
            bulk_dir = root / "bulk_205"
            bulk_dir.mkdir()
            bulk_paths = []
            for idx in range(205):
                fp = bulk_dir / f"f_{idx:03d}.txt"
                fp.write_text(f"e2e-tier5-chunk-upload-{idx:03d}", encoding="utf-8")
                bulk_paths.append(str(fp))

            res_bulk = _run_cli(
                ["upload", *bulk_paths, "--group", str(self.grp.pk), "--json"],
                home_dir=home,
                env_overrides={"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": self.token},
            )
            self.assertEqual(res_bulk.returncode, 0, res_bulk.stderr)
            self.assertEqual(json.loads(res_bulk.stdout)["created_count"], 205)

            # 4) Invalid --timeout values, non-UTF-8 config/items, and unreadable local files -> exit 2 JSON errors
            for bad_timeout in ("-1", "0", "nan", "inf"):
                res_to = _run_cli(
                    ["--timeout", bad_timeout, "me", "--json"],
                    home_dir=home,
                    env_overrides={"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": self.token},
                )
                self.assertEqual(res_to.returncode, 2, res_to.stderr)
                self.assertNotIn("Traceback", res_to.stderr)
                self.assertEqual(json.loads(res_to.stderr)["error"]["code"], "INVALID_ARGUMENT")

            bad_cfg = root / "bad_config.json"
            bad_cfg.write_bytes(b"\xff\xfe\x00\x01")
            res_cfg = _run_cli(
                ["me", "--json"],
                home_dir=home,
                env_overrides={"TEAMINFO_CONFIG": str(bad_cfg)},
            )
            self.assertEqual(res_cfg.returncode, 2, res_cfg.stderr)
            self.assertNotIn("Traceback", res_cfg.stderr)
            self.assertEqual(json.loads(res_cfg.stderr)["error"]["code"], "INVALID_CONFIG")

            bad_items = root / "bad_items.json"
            bad_items.write_bytes(b"\xff\xfe")
            res_items = _run_cli(
                ["organize", "--items-file", str(bad_items), "--add-tags", "x", "--json"],
                home_dir=home,
                env_overrides={"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": self.token},
            )
            self.assertEqual(res_items.returncode, 2, res_items.stderr)
            self.assertNotIn("Traceback", res_items.stderr)
            self.assertEqual(json.loads(res_items.stderr)["error"]["code"], "INVALID_JSON")

            if os.geteuid() != 0:
                unreadable_file = root / "unreadable.txt"
                unreadable_file.write_text("locked", encoding="utf-8")
                os.chmod(unreadable_file, 0)
                try:
                    res_up = _run_cli(
                        ["upload", str(unreadable_file), "--group", str(self.grp.pk), "--json"],
                        home_dir=home,
                        env_overrides={"TEAMINFO_URL": self.server.base_url, "TEAMINFO_TOKEN": self.token},
                    )
                    self.assertEqual(res_up.returncode, 2, res_up.stderr)
                    self.assertNotIn("Traceback", res_up.stderr)
                    self.assertEqual(json.loads(res_up.stderr)["error"]["code"], "FILE_READ_ERROR")
                finally:
                    os.chmod(unreadable_file, 0o600)


if __name__ == "__main__":
    unittest.main()
