import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import LiveServerTestCase, TestCase, override_settings

from library.models import (
    ArchiveGroup,
    Folder,
    Material,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    UserAccountState,
)

User = get_user_model()
CLI_PATH = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _create_verified_user(username: str, *, is_staff: bool = False, is_superuser: bool = False):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    UserAccountState.objects.create(user=user, must_change_password=False)
    return user


def _make_material(
    *,
    title: str,
    uploaded_by,
    groups: list[ArchiveGroup],
    folder: Folder | None = None,
    category: MaterialCategory | None = None,
    collections: list[MaterialCollection] | None = None,
    tags: str = "",
    record_type: str = Material.RecordType.MATERIAL,
    filename: str = "sample.txt",
    content: bytes = b"alpha beta gamma delta",
    extension: str = ".txt",
):
    material = Material.objects.create(
        title=title,
        folder=folder,
        category=category,
        tags=tags,
        record_type=record_type,
        uploaded_by=uploaded_by,
    )
    material.groups.set(groups)
    if collections:
        material.collections.set(collections)
    version = MaterialVersion.objects.create(
        material=material,
        version_number=1,
        original_file=SimpleUploadedFile(filename, content),
        original_name=filename,
        extension=extension,
        content_type="text/plain",
        file_size=len(content),
        sha256=_sha256(content),
        extracted_text=content.decode("utf-8", errors="replace"),
        status=MaterialVersion.Status.READY,
        created_by=uploaded_by,
    )
    material.current_version = version
    material.save(update_fields=["current_version"])
    return material, version


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@override_settings(MEILI_ENABLED=False, DEV_SYNC_FILE_PROCESSING=True, AGENT_API_RATE_LIMIT=1000)
class AgentCLIIntegrationTests(LiveServerTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.tmp_root = Path(self.tmp_dir.name)
        self.media_root = self.tmp_root / "media"
        self.media_root.mkdir(parents=True, exist_ok=True)
        self.home_dir = self.tmp_root / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.xdg_dir = self.tmp_root / "xdg"
        self.xdg_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir = self.tmp_root / "work"
        self.work_dir.mkdir(parents=True, exist_ok=True)

        media_override = override_settings(MEDIA_ROOT=self.media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)

        self.staff = _create_verified_user("cli_staff", is_staff=True)
        self.alice = _create_verified_user("cli_alice")
        self.outsider = _create_verified_user("cli_outsider")

        self.group_a = ArchiveGroup.objects.create(name="Group Alpha", is_public=False)
        self.group_a.managers.add(self.alice)
        self.group_a.members.add(self.alice)

        self.group_b = ArchiveGroup.objects.create(name="Group Beta", is_public=False)
        self.group_b.managers.add(self.outsider)
        self.group_b.members.add(self.outsider)

        self.category = MaterialCategory.objects.create(name="Papers")
        self.collection_a = MaterialCollection.objects.create(name="Core Reading", created_by=self.alice)
        self.collection_a.groups.add(self.group_a)

        self.folder_a = Folder.objects.create(
            group=self.group_a,
            name="Week1",
            normalized_name="week1",
            created_by=self.alice,
        )
        self.folder_b = Folder.objects.create(
            group=self.group_b,
            name="BetaInbox",
            normalized_name="betainbox",
            created_by=self.outsider,
        )

        self.mat1, self.ver1 = _make_material(
            title="Alpha Transformer Study",
            uploaded_by=self.alice,
            groups=[self.group_a],
            folder=self.folder_a,
            category=self.category,
            collections=[self.collection_a],
            tags="transformer,ml",
            filename="alpha.txt",
            content=b"Transformer attention mechanism full text payload.",
        )
        self.mat2, _ = _make_material(
            title="Alpha Dataset Notes",
            uploaded_by=self.alice,
            groups=[self.group_a],
            folder=self.folder_a,
            tags="dataset",
            filename="notes.txt",
            content=b"Dataset notes for experiment tracking.",
        )
        self.pub1, _ = _make_material(
            title="Attention Is All You Need",
            uploaded_by=self.alice,
            groups=[self.group_a],
            record_type=Material.RecordType.PUBLICATION,
            filename="vaswani2017.txt",
            content=b"Vaswani et al. 2017 paper text.",
        )
        PublicationMetadata.objects.create(
            material=self.pub1,
            authors="Ashish Vaswani, Noam Shazeer",
            journal_name="NeurIPS",
            publication_year=2017,
            doi="10.5555/3295222.3295349",
        )
        self.secret_mat, _ = _make_material(
            title="Outsider Confidential",
            uploaded_by=self.outsider,
            groups=[self.group_b],
            filename="secret.txt",
            content=b"Top secret outsider content.",
        )

        _, self.alice_rw_token = PersonalAccessToken.create_token(
            user=self.alice,
            name="alice-rw",
            scopes=["read", "write", "delete"],
        )
        _, self.alice_ro_token = PersonalAccessToken.create_token(
            user=self.alice,
            name="alice-ro",
            scopes=["read"],
        )
        _, self.staff_rw_token = PersonalAccessToken.create_token(
            user=self.staff,
            name="staff-rw",
            scopes=["read", "write", "delete"],
        )

    def _run_cli(
        self,
        args: list[str],
        *,
        token: str | None = None,
        url: str | None = None,
        use_env_creds: bool = True,
        stdin_text: str | None = None,
        stdin_devnull: bool = False,
        start_new_session: bool = False,
        extra_env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.home_dir),
            "XDG_CONFIG_HOME": str(self.xdg_dir),
            "PYTHONIOENCODING": "utf-8",
        }
        if use_env_creds:
            env["TEAMINFO_URL"] = url or self.live_server_url
            env["TEAMINFO_TOKEN"] = token or self.alice_rw_token
        if extra_env:
            env.update(extra_env)
        run_kwargs: dict[str, object] = {
            "capture_output": True,
            "text": True,
            "env": env,
            "cwd": str(cwd or self.work_dir),
            "timeout": 30,
            "start_new_session": start_new_session,
        }
        if stdin_devnull:
            run_kwargs["stdin"] = subprocess.DEVNULL
        else:
            run_kwargs["input"] = stdin_text
        return subprocess.run([sys.executable, str(CLI_PATH), *args], **run_kwargs)

    def test_login_permissions_env_precedence_and_token_flag_rejected(self):
        cfg_path = self.xdg_dir / "teaminfo" / "config.json"

        # Passing --token on CLI must be rejected with exit 2
        bad_flag = self._run_cli(
            ["login", "--url", self.live_server_url, "--token", self.alice_rw_token], use_env_creds=False
        )
        self.assertEqual(bad_flag.returncode, 2)

        # Invalid URL scheme rejected with exit 2
        bad_scheme = self._run_cli(
            ["login", "--url", "ftp://teaminfo.local", "--token-stdin"],
            use_env_creds=False,
            stdin_text=self.alice_rw_token,
        )
        self.assertEqual(bad_scheme.returncode, 2)

        # Valid login via --token-stdin creates 0600 config and masks secret
        res = self._run_cli(
            ["login", "--url", self.live_server_url, "--token-stdin", "--json"],
            use_env_creds=False,
            stdin_text=f"{self.alice_rw_token}\n",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn(self.alice_rw_token, res.stdout)
        self.assertNotIn(self.alice_rw_token, res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["status"], "authenticated")
        self.assertTrue(payload["token_masked"].endswith("_***"))
        self.assertTrue(cfg_path.exists())
        self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(cfg_path.parent.stat().st_mode), 0o700)

        # whoami reads config when env vars are absent
        who_cfg = self._run_cli(["whoami", "--json"], use_env_creds=False)
        self.assertEqual(who_cfg.returncode, 0, who_cfg.stderr)
        who_data = json.loads(who_cfg.stdout)
        self.assertEqual(who_data["username"], "cli_alice")
        self.assertTrue(who_data["source"].startswith("config:"))

        # Permissive 0644 config suppresses stderr WARNING in --json mode while reporting in JSON warnings;
        # human/table mode keeps emitting WARNING on stderr.
        os.chmod(cfg_path, 0o644)
        doc_perm = self._run_cli(["doctor", "--json"], use_env_creds=False)
        self.assertEqual(doc_perm.returncode, 0, doc_perm.stderr)
        self.assertEqual(doc_perm.stderr, "")
        doc_data = json.loads(doc_perm.stdout)
        self.assertTrue(doc_data["config_permissions_insecure"])
        self.assertIn("config_permissions_insecure", doc_data["warnings"])

        doc_perm_text = self._run_cli(["doctor"], use_env_creds=False)
        self.assertEqual(doc_perm_text.returncode, 0, doc_perm_text.stderr)
        self.assertIn("insecure permissions", doc_perm_text.stderr)
        os.chmod(cfg_path, 0o600)

        # Multiple profiles & --profile flag
        res_prof = self._run_cli(
            ["login", "--url", self.live_server_url, "--profile", "staff", "--token-stdin", "--json"],
            use_env_creds=False,
            stdin_text=self.staff_rw_token,
        )
        self.assertEqual(res_prof.returncode, 0, res_prof.stderr)
        who_default = self._run_cli(["whoami", "--profile", "default", "--json"], use_env_creds=False)
        self.assertEqual(who_default.returncode, 0, who_default.stderr)
        self.assertEqual(json.loads(who_default.stdout)["username"], "cli_alice")

        # TEAMINFO_TOKEN / TEAMINFO_URL env overrides config.json
        who_env = self._run_cli(
            ["whoami", "--json"],
            use_env_creds=False,
            extra_env={"TEAMINFO_URL": self.live_server_url, "TEAMINFO_TOKEN": self.staff_rw_token},
        )
        self.assertEqual(who_env.returncode, 0, who_env.stderr)
        self.assertEqual(json.loads(who_env.stdout)["username"], "cli_staff")
        self.assertEqual(json.loads(who_env.stdout)["source"], "env")

        # Missing creds (isolated empty HOME/XDG) -> exit 3
        empty_cfg = self.tmp_root / "empty_cfg.json"
        no_creds = self._run_cli(
            ["whoami"],
            use_env_creds=False,
            extra_env={"TEAMINFO_CONFIG": str(empty_cfg)},
        )
        self.assertEqual(no_creds.returncode, 3)

    def test_doctor_drift_http_warning_and_discovery_endpoints(self):
        # Healthy doctor
        doc_ok = self._run_cli(["doctor", "--json"])
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stderr)
        doc_payload = json.loads(doc_ok.stdout)
        self.assertTrue(doc_payload["healthy"])
        self.assertFalse(doc_payload["version_drift"])

        # Version drift warning (still exit 0 because >= min_skill_version)
        with override_settings(TEAMINFO_SKILL_VERSION="1.2.0"):
            doc_drift = self._run_cli(["doctor", "--json"])
            doc_drift_text = self._run_cli(["doctor"])
        self.assertEqual(doc_drift.returncode, 0, doc_drift.stderr)
        self.assertEqual(doc_drift.stderr, "")
        doc_drift_data = json.loads(doc_drift.stdout)
        self.assertTrue(doc_drift_data["version_drift"])
        self.assertIn("skill_version_drift", doc_drift_data["warnings"])
        self.assertEqual(doc_drift_text.returncode, 0, doc_drift_text.stderr)
        self.assertIn("differs from server skill_version", doc_drift_text.stderr)

        # Incompatible min_skill_version -> exit 2
        with override_settings(TEAMINFO_MIN_SKILL_VERSION="2.0.0", TEAMINFO_SKILL_VERSION="2.0.0"):
            doc_incompat = self._run_cli(["doctor", "--json"])
        self.assertEqual(doc_incompat.returncode, 2)
        self.assertIn("SKILL_VERSION_INCOMPATIBLE", doc_incompat.stderr)

        # Non-loopback http:// warning emitted on stderr when --allow-insecure-http permits connecting
        doc_http = self._run_cli(["doctor", "--allow-insecure-http", "--url", "http://teaminfo.internal:8000"])
        self.assertEqual(doc_http.returncode, 6)
        self.assertIn("plain http://", doc_http.stderr)

        # Invalid token -> exit 3
        doc_bad = self._run_cli(["doctor"], token="ti_pat_00000000_invalid_secret_value")
        self.assertEqual(doc_bad.returncode, 3)

        # me & capabilities & tree
        me_res = self._run_cli(["me", "--json"])
        self.assertEqual(me_res.returncode, 0, me_res.stderr)
        self.assertEqual(json.loads(me_res.stdout)["user"]["username"], "cli_alice")

        caps_res = self._run_cli(["capabilities", "--json"])
        self.assertEqual(caps_res.returncode, 0, caps_res.stderr)
        self.assertEqual(json.loads(caps_res.stdout)["api_version"], "v1")

        tree_res = self._run_cli(["tree", str(self.group_a.pk), "--table"])
        self.assertEqual(tree_res.returncode, 0, tree_res.stderr)
        self.assertIn("Week1", tree_res.stdout)

    def test_search_get_text_and_download(self):
        # Global --json BEFORE and AFTER subcommand; "Transformer" intentionally expands via
        # DEFAULT_ACADEMIC_SYNONYMS ("attention" <-> "transformer") to also match pub1 ("Attention Is All You Need").
        s_before = self._run_cli(["--json", "search", "--q", "Transformer"])
        self.assertEqual(s_before.returncode, 0, s_before.stderr)
        s_ids = [item["id"] for item in json.loads(s_before.stdout)["items"]]
        self.assertEqual(set(s_ids), {self.mat1.pk, self.pub1.pk})

        s_exact = self._run_cli(["--json", "search", "--q", "Alpha Transformer"])
        self.assertEqual(s_exact.returncode, 0, s_exact.stderr)
        self.assertEqual([item["id"] for item in json.loads(s_exact.stdout)["items"]], [self.mat1.pk])

        s_after = self._run_cli(["search", "--tag", "ml", "--group", str(self.group_a.pk), "--json"])
        self.assertEqual(s_after.returncode, 0, s_after.stderr)
        self.assertEqual(json.loads(s_after.stdout)["items"][0]["id"], self.mat1.pk)

        s_table = self._run_cli(["search", "--table"])
        self.assertEqual(s_table.returncode, 0, s_table.stderr)
        self.assertIn("Alpha Transformer Study", s_table.stdout)

        # get
        g_res = self._run_cli(["get", str(self.mat1.pk), "--json"])
        self.assertEqual(g_res.returncode, 0, g_res.stderr)
        g_data = json.loads(g_res.stdout)
        self.assertEqual(g_data["id"], self.mat1.pk)
        self.assertTrue(g_data["version_token"])

        # text slicing (JSON and plain text mode)
        t_res = self._run_cli(["text", str(self.mat1.pk), "--offset", "12", "--limit", "9", "--json"])
        self.assertEqual(t_res.returncode, 0, t_res.stderr)
        t_data = json.loads(t_res.stdout)
        self.assertEqual(t_data["text"], "attention")
        self.assertTrue(t_data["has_more"])

        t_plain = self._run_cli(["text", str(self.mat1.pk), "--offset", "0", "--limit", "11"])
        self.assertEqual(t_plain.returncode, 0, t_plain.stderr)
        self.assertEqual(t_plain.stdout.strip(), "Transformer")
        self.assertIn("has_more=true", t_plain.stderr)

        # download default filename in cwd + -o + --force refusal + overwrite + --range + --version-id
        d_auto = self._run_cli(["download", str(self.mat1.pk)])
        self.assertEqual(d_auto.returncode, 0, d_auto.stderr)
        self.assertTrue((self.work_dir / "alpha.txt").exists())
        out_file = self.work_dir / "downloaded.txt"
        d1 = self._run_cli(["download", str(self.mat1.pk), "-o", str(out_file), "--json"])
        self.assertEqual(d1.returncode, 0, d1.stderr)
        self.assertEqual(out_file.read_bytes(), b"Transformer attention mechanism full text payload.")

        # Overwrite refused without --force
        out_file.write_bytes(b"keep-me")
        d_refuse = self._run_cli(["download", str(self.mat1.pk), "-o", str(out_file)])
        self.assertEqual(d_refuse.returncode, 2)
        self.assertEqual(out_file.read_bytes(), b"keep-me")

        # --force + --version-id + --range
        d_range = self._run_cli(
            [
                "download",
                str(self.mat1.pk),
                "--version-id",
                str(self.ver1.pk),
                "--range",
                "bytes=0-10",
                "--force",
                "-o",
                str(out_file),
            ]
        )
        self.assertEqual(d_range.returncode, 0, d_range.stderr)
        self.assertEqual(out_file.read_bytes(), b"Transformer")

    def test_upload_replace_and_update_optimistic_lock(self):
        unique_bytes = b"brand new unique experiment report 2026"
        src_dir = self.work_dir / "nested" / "sub"
        src_dir.mkdir(parents=True, exist_ok=True)
        upload_file = src_dir / "report.txt"
        upload_file.write_bytes(unique_bytes)

        # dry-run
        dry = self._run_cli(
            [
                "upload",
                str(upload_file),
                "--group",
                str(self.group_a.pk),
                "--dry-run",
                "--json",
            ]
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_data = json.loads(dry.stdout)
        self.assertTrue(dry_data["dry_run"])
        self.assertFalse(dry_data["has_duplicates"])

        # commit upload with preserve-tree from work_dir
        up = self._run_cli(
            [
                "upload",
                "nested/sub/report.txt",
                "--group",
                str(self.group_a.pk),
                "--tags",
                "lab,2026",
                "--preserve-tree",
                "--json",
            ]
        )
        self.assertEqual(up.returncode, 0, up.stderr)
        up_data = json.loads(up.stdout)
        self.assertEqual(up_data["created_count"], 1)
        new_id = up_data["items"][0]["id"]
        token_v1 = up_data["items"][0]["version_token"]

        # Duplicate SHA-256 preflight blocks with exit 5
        dup = self._run_cli(["upload", str(upload_file), "--group", str(self.group_a.pk), "--json"])
        self.assertEqual(dup.returncode, 5)
        self.assertIn("HASH_DUPLICATE", dup.stderr)

        # --allow-duplicate succeeds
        dup_ok = self._run_cli(
            ["upload", str(upload_file), "--group", str(self.group_a.pk), "--allow-duplicate", "--json"]
        )
        self.assertEqual(dup_ok.returncode, 0, dup_ok.stderr)

        # update missing --expected-updated-at -> exit 2
        upd_missing = self._run_cli(["update", str(new_id), "--title", "Should Fail"])
        self.assertEqual(upd_missing.returncode, 2)

        # update stale token -> exit 5
        upd_stale = self._run_cli(["update", str(new_id), "--expected-updated-at", "123456789", "--title", "Stale"])
        self.assertEqual(upd_stale.returncode, 5)

        # update valid token -> exit 0
        upd_ok = self._run_cli(
            ["update", str(new_id), "--expected-updated-at", token_v1, "--title", "Renamed Report", "--json"]
        )
        self.assertEqual(upd_ok.returncode, 0, upd_ok.stderr)
        token_v2 = json.loads(upd_ok.stdout)["version_token"]

        # replace missing token -> exit 2, stale -> exit 5, valid -> exit 0
        rep_file = self.work_dir / "report_v2.txt"
        rep_file.write_bytes(b"updated version 2 content")
        self.assertEqual(self._run_cli(["replace", str(new_id), str(rep_file)]).returncode, 2)
        self.assertEqual(
            self._run_cli(["replace", str(new_id), str(rep_file), "--expected-updated-at", token_v1]).returncode,
            5,
        )
        rep_ok = self._run_cli(["replace", str(new_id), str(rep_file), "--expected-updated-at", token_v2, "--json"])
        self.assertEqual(rep_ok.returncode, 0, rep_ok.stderr)
        self.assertEqual(json.loads(rep_ok.stdout)["current_version"]["version_number"], 2)

    def test_organize_dry_run_atomic_rollback_and_cross_group(self):
        tok1 = json.loads(self._run_cli(["get", str(self.mat1.pk), "--json"]).stdout)["version_token"]
        tok2 = json.loads(self._run_cli(["get", str(self.mat2.pk), "--json"]).stdout)["version_token"]

        # dry-run
        dry = self._run_cli(
            [
                "organize",
                "--ids",
                f"{self.mat1.pk},{self.mat2.pk}",
                "--expected-updated-at",
                json.dumps({str(self.mat1.pk): tok1, str(self.mat2.pk): tok2}),
                "--add-tags",
                "reviewed",
                "--dry-run",
                "--json",
            ]
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertTrue(json.loads(dry.stdout)["dry_run"])

        # Atomic rollback when one item has stale token -> exit 5, neither gets tag
        rollback = self._run_cli(
            [
                "organize",
                "--item",
                f"{self.mat1.pk}:{tok1}",
                "--item",
                f"{self.mat2.pk}:999999",
                "--add-tags",
                "atomic_tag",
            ]
        )
        self.assertEqual(rollback.returncode, 5)
        self.mat1.refresh_from_db()
        self.assertNotIn("atomic_tag", self.mat1.tags)

        # Atomic apply succeeds
        apply_ok = self._run_cli(
            [
                "organize",
                "--item",
                f"{self.mat1.pk}:{tok1}",
                "--item",
                f"{self.mat2.pk}:{tok2}",
                "--add-tags",
                "reviewed",
                "--json",
            ]
        )
        self.assertEqual(apply_ok.returncode, 0, apply_ok.stderr)
        self.assertEqual(json.loads(apply_ok.stdout)["updated_count"], 2)

        # Cross-group folder move requires --confirm-cross-group for staff
        tok1_new = json.loads(self._run_cli(["get", str(self.mat1.pk), "--json"]).stdout)["version_token"]
        cross_reject = self._run_cli(
            [
                "organize",
                "--item",
                f"{self.mat1.pk}:{tok1_new}",
                "--folder",
                str(self.folder_b.pk),
            ],
            token=self.staff_rw_token,
        )
        self.assertEqual(cross_reject.returncode, 2)

        cross_ok = self._run_cli(
            [
                "organize",
                "--item",
                f"{self.mat1.pk}:{tok1_new}",
                "--folder",
                str(self.folder_b.pk),
                "--confirm-cross-group",
                "--json",
            ],
            token=self.staff_rw_token,
        )
        self.assertEqual(cross_ok.returncode, 0, cross_ok.stderr)
        cross_data = json.loads(cross_ok.stdout)
        self.assertEqual(cross_data["items"][0]["folder_id"], self.folder_b.pk)
        self.assertEqual(cross_data["items"][0]["group_ids"], [self.group_b.pk])

    def test_folder_lifecycle_and_workspace_collaboration_and_publications(self):
        # folder create/rename/move/delete/restore
        f_create = self._run_cli(["folder", "create", str(self.group_a.pk), "Archive2026", "--json"])
        self.assertEqual(f_create.returncode, 0, f_create.stderr)
        f_data = json.loads(f_create.stdout)
        fid = f_data["id"]
        f_tok = f_data["version_token"]

        # rename & move missing lock -> exit 2
        self.assertEqual(self._run_cli(["folder", "rename", str(fid), "Renamed"]).returncode, 2)
        self.assertEqual(self._run_cli(["folder", "move", str(fid), "--to-root"]).returncode, 2)

        f_ren = self._run_cli(["folder", "rename", str(fid), "Renamed2026", "--expected-updated-at", f_tok, "--json"])
        self.assertEqual(f_ren.returncode, 0, f_ren.stderr)
        f_tok2 = json.loads(f_ren.stdout)["version_token"]

        f_mov = self._run_cli(
            [
                "folder",
                "move",
                str(fid),
                "--parent-id",
                str(self.folder_a.pk),
                "--expected-updated-at",
                f_tok2,
                "--json",
            ]
        )
        self.assertEqual(f_mov.returncode, 0, f_mov.stderr)

        self.assertEqual(self._run_cli(["folder", "delete", str(fid), "--json"]).returncode, 0)
        f_res = self._run_cli(["folder", "restore", str(fid), "--to-root", "--json"])
        self.assertEqual(f_res.returncode, 0, f_res.stderr)
        self.assertTrue(json.loads(f_res.stdout)["restored"])

        # star / starred / unstar / recent
        self.assertEqual(self._run_cli(["star", str(self.mat1.pk), "--json"]).returncode, 0)
        starred = self._run_cli(["starred", "--json"])
        self.assertEqual(starred.returncode, 0, starred.stderr)
        self.assertEqual(json.loads(starred.stdout)["items"][0]["id"], self.mat1.pk)
        self.assertEqual(self._run_cli(["unstar", str(self.mat1.pk), "--json"]).returncode, 0)
        self.assertEqual(self._run_cli(["recent", "--tab", "all", "--json"]).returncode, 0)
        self.assertEqual(self._run_cli(["recent", "--tab", "personal", "--table"]).returncode, 0)

        # filter save/list/update/delete
        fl_save = self._run_cli(["filter", "save", "Transformers", "--query-string", "q=Transformer", "--json"])
        self.assertEqual(fl_save.returncode, 0, fl_save.stderr)
        fl_data = json.loads(fl_save.stdout)
        fl_id = fl_data["id"]
        fl_tok = fl_data["version_token"]
        self.assertEqual(self._run_cli(["filter", "list", "--table"]).returncode, 0)
        self.assertEqual(
            self._run_cli(
                [
                    "filter",
                    "update",
                    str(fl_id),
                    "--name",
                    "TransformersV2",
                    "--expected-updated-at",
                    fl_tok,
                    "--json",
                ]
            ).returncode,
            0,
        )
        fl_missing = self._run_cli(["filter", "update", str(fl_id), "--name", "TransformersNoLock", "--json"])
        self.assertEqual(fl_missing.returncode, 2, fl_missing.stderr)
        self.assertIn("MISSING_EXPECTED_UPDATED_AT", fl_missing.stderr)
        self.assertEqual(self._run_cli(["filter", "delete", str(fl_id), "--json"]).returncode, 0)

        # annotate add/list/edit/delete
        an_add = self._run_cli(["annotate", "add", str(self.mat1.pk), "Check method section", "--json"])
        self.assertEqual(an_add.returncode, 0, an_add.stderr)
        an_data = json.loads(an_add.stdout)
        an_id = an_data["id"]
        an_tok = an_data["version_token"]
        self.assertEqual(self._run_cli(["annotate", "list", str(self.mat1.pk), "--json"]).returncode, 0)
        self.assertEqual(
            self._run_cli(
                [
                    "annotate",
                    "edit",
                    str(an_id),
                    "--body",
                    "Verified method",
                    "--expected-updated-at",
                    an_tok,
                    "--json",
                ]
            ).returncode,
            0,
        )
        an_missing = self._run_cli(["annotate", "edit", str(an_id), "--body", "VerifiedNoLock", "--json"])
        self.assertEqual(an_missing.returncode, 2, an_missing.stderr)
        self.assertIn("MISSING_EXPECTED_UPDATED_AT", an_missing.stderr)
        self.assertEqual(self._run_cli(["annotate", "delete", str(an_id), "--json"]).returncode, 0)

        # relate add/list/remove
        rl_add = self._run_cli(
            ["relate", "add", str(self.mat1.pk), str(self.mat2.pk), "--type", "paper_dataset", "--json"]
        )
        self.assertEqual(rl_add.returncode, 0, rl_add.stderr)
        rl_id = json.loads(rl_add.stdout)["relation"]["id"]
        self.assertEqual(self._run_cli(["relate", "list", str(self.mat1.pk), "--table"]).returncode, 0)
        self.assertEqual(self._run_cli(["relate", "remove", str(self.mat1.pk), str(rl_id), "--json"]).returncode, 0)

        # cite formats
        for fmt in ("bibtex", "gbt7714", "apa"):
            c_res = self._run_cli(["cite", str(self.pub1.pk), "--format", fmt])
            self.assertEqual(c_res.returncode, 0, c_res.stderr)
            self.assertIn("Attention", c_res.stdout)
        c_json = self._run_cli(["cite", str(self.pub1.pk), "--format", "json", "--json"])
        self.assertEqual(c_json.returncode, 0, c_json.stderr)
        self.assertEqual(json.loads(c_json.stdout)["count"], 1)

        # bib-import dry-run + selected import
        bib_file = self.work_dir / "refs.bib"
        bib_file.write_text(
            "@article{vaswani2017attention,\n"
            "  title={Attention Is All You Need},\n"
            "  author={Vaswani, Ashish},\n"
            "  journal={NeurIPS},\n"
            "  year={2017},\n"
            "  doi={10.5555/3295222.3295349}\n"
            "}\n"
            "@article{newpaper2026,\n"
            "  title={Novel Agent Benchmark},\n"
            "  author={Doe, Jane},\n"
            "  journal={ICML},\n"
            "  year={2026},\n"
            "  doi={10.1000/agent2026}\n"
            "}\n",
            encoding="utf-8",
        )
        bib_dry = self._run_cli(["bib-import", str(bib_file), "--group", str(self.group_a.pk), "--dry-run", "--json"])
        self.assertEqual(bib_dry.returncode, 0, bib_dry.stderr)
        bib_dry_data = json.loads(bib_dry.stdout)
        self.assertEqual(bib_dry_data["total_count"], 2)
        self.assertEqual(bib_dry_data["duplicate_count"], 1)

        bib_imp = self._run_cli(
            [
                "bib-import",
                str(bib_file),
                "--group",
                str(self.group_a.pk),
                "--selected-indices",
                "1",
                "--json",
            ]
        )
        self.assertEqual(bib_imp.returncode, 0, bib_imp.stderr)
        self.assertEqual(json.loads(bib_imp.stdout)["imported_count"], 1)

        # bib-import from stdin (-) dry-run detects both as duplicates now
        bib_stdin = self._run_cli(
            ["bib-import", "-", "--group", str(self.group_a.pk), "--dry-run", "--json"],
            stdin_text=bib_file.read_text(encoding="utf-8"),
        )
        self.assertEqual(bib_stdin.returncode, 0, bib_stdin.stderr)
        self.assertEqual(json.loads(bib_stdin.stdout)["duplicate_count"], 2)

    def test_soft_delete_restore_and_error_exit_codes(self):
        # Soft delete & restore
        del_res = self._run_cli(["delete", str(self.mat2.pk), "--json"])
        self.assertEqual(del_res.returncode, 0, del_res.stderr)
        self.assertTrue(json.loads(del_res.stdout)["deleted"])
        self.assertEqual(self._run_cli(["get", str(self.mat2.pk)]).returncode, 4)

        res_res = self._run_cli(["restore", str(self.mat2.pk), "--json"])
        self.assertEqual(res_res.returncode, 0, res_res.stderr)
        self.assertEqual(json.loads(res_res.stdout)["id"], self.mat2.pk)

        # 404 concealment for unauthorized outsider material -> exit 4
        self.assertEqual(self._run_cli(["get", str(self.secret_mat.pk)]).returncode, 4)

        # 403 missing scope (read-only token performing write) -> exit 3
        self.assertEqual(self._run_cli(["star", str(self.mat1.pk)], token=self.alice_ro_token).returncode, 3)

        # 429 rate limit -> exit 6
        with override_settings(AGENT_API_RATE_LIMIT=1, AGENT_API_RATE_WINDOW_SECONDS=60):
            cache.clear()
            with mock.patch("library.api.auth.time.time", return_value=1_700_000_000.0):
                self.assertEqual(self._run_cli(["me"]).returncode, 0)
                self.assertEqual(self._run_cli(["me"]).returncode, 6)
            with mock.patch("library.api.auth.time.time", return_value=1_700_000_061.0):
                self.assertEqual(self._run_cli(["me"]).returncode, 0)

        # Network connection failure -> exit 6
        dead_url = f"http://127.0.0.1:{_unused_local_port()}"
        self.assertEqual(self._run_cli(["me"], url=dead_url).returncode, 6)

    def test_token_flag_rejected_sanitized_and_no_abbrev(self):
        secret = "ti_pat_deadbeef_SUPER_SECRET_TOKEN_XYZ987"
        plain_cases = [
            ["--token", secret, "me"],
            ["me", "--token", secret],
            ["me", f"--token={secret}"],
            ["login", "--url", self.live_server_url, "--token", secret],
        ]
        for argv in plain_cases:
            res = self._run_cli(argv, use_env_creds=False)
            self.assertEqual(res.returncode, 2, f"argv={argv} stderr={res.stderr}")
            self.assertEqual(res.stdout, "")
            self.assertNotIn(secret, res.stderr)
            self.assertNotIn(secret, res.stdout)
            self.assertIn("forbidden", res.stderr)

        json_cases = [
            ["--json", "--token", secret, "me"],
            ["me", "--token", secret, "--json"],
            ["me", f"--token={secret}", "--json"],
            ["login", "--url", self.live_server_url, "--token", secret, "--json"],
        ]
        for argv in json_cases:
            res = self._run_cli(argv, use_env_creds=False)
            self.assertEqual(res.returncode, 2, f"argv={argv} stderr={res.stderr}")
            self.assertEqual(res.stdout, "")
            self.assertNotIn(secret, res.stderr)
            self.assertNotIn(secret, res.stdout)
            err_payload = json.loads(res.stderr)
            self.assertEqual(err_payload["error"]["code"], "CLI_USAGE_ERROR")
            self.assertEqual(err_payload["error"]["exit_code"], 2)

        # --token must never abbreviate to --token-stdin even without a value arg
        no_val_token = self._run_cli(
            ["login", "--url", self.live_server_url, "--token", "--json"],
            use_env_creds=False,
            stdin_text=f"{self.alice_rw_token}\n",
        )
        self.assertEqual(no_val_token.returncode, 2)
        self.assertEqual(no_val_token.stdout, "")
        self.assertEqual(json.loads(no_val_token.stderr)["error"]["code"], "CLI_USAGE_ERROR")

        # allow_abbrev=False must also reject other abbreviations like --tok
        abbrev_tok = self._run_cli(
            ["login", "--url", self.live_server_url, "--tok", "--json"],
            use_env_creds=False,
            stdin_text=f"{self.alice_rw_token}\n",
        )
        self.assertEqual(abbrev_tok.returncode, 2)
        self.assertEqual(abbrev_tok.stdout, "")
        self.assertEqual(json.loads(abbrev_tok.stderr)["error"]["code"], "CLI_USAGE_ERROR")

    def test_json_stderr_clean_on_failures_with_warnings(self):
        cfg_dir = self.xdg_dir / "teaminfo"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "active_profile": "default",
                    "profiles": {
                        "default": {
                            "url": self.live_server_url,
                            "token": "ti_pat_00000000_invalid_secret_value",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        os.chmod(cfg_path, 0o644)

        # Failing --json command with 0644 config must emit pure JSON on stderr (no WARNING: prefix)
        me_fail = self._run_cli(["me", "--json"], use_env_creds=False)
        self.assertEqual(me_fail.returncode, 3)
        self.assertEqual(me_fail.stdout, "")
        self.assertNotIn("WARNING:", me_fail.stderr)
        err_obj = json.loads(me_fail.stderr)
        self.assertEqual(err_obj["error"]["code"], "AUTH_INVALID")

        # Non-loopback http:// + failing doctor --json must emit pure JSON on stderr
        doc_fail = self._run_cli(
            ["doctor", "--allow-insecure-http", "--url", "http://teaminfo.internal:8000", "--json"]
        )
        self.assertEqual(doc_fail.returncode, 6)
        self.assertEqual(doc_fail.stdout, "")
        self.assertNotIn("WARNING:", doc_fail.stderr)
        doc_err = json.loads(doc_fail.stderr)
        self.assertEqual(doc_err["error"]["code"], "NETWORK_ERROR")

        # Non-loopback http:// without --json still emits WARNING on stderr
        doc_plain_fail = self._run_cli(["doctor", "--allow-insecure-http", "--url", "http://teaminfo.internal:8000"])
        self.assertEqual(doc_plain_fail.returncode, 6)
        self.assertIn("WARNING:", doc_plain_fail.stderr)
        self.assertIn("plain http://", doc_plain_fail.stderr)

    def test_upload_preserve_tree_keeps_dot_prefixed_paths(self):
        dot_sub = self.work_dir / ".hidden" / "sub"
        dot_sub.mkdir(parents=True, exist_ok=True)
        dot_file = dot_sub / "file.txt"
        dot_file.write_bytes(b"dot prefixed folder preserve tree payload 2026")

        res = self._run_cli(
            [
                "upload",
                ".hidden/sub/file.txt",
                "--group",
                str(self.group_a.pk),
                "--preserve-tree",
                "--json",
            ]
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["created_count"], 1)
        folder_id = payload["items"][0]["folder_id"]
        leaf_folder = Folder.objects.get(pk=folder_id)
        self.assertEqual(leaf_folder.name, "sub")
        self.assertIsNotNone(leaf_folder.parent)
        self.assertEqual(leaf_folder.parent.name, ".hidden")

        # Also test leading ./ before dot-prefixed directory
        dot_file2 = dot_sub / "file2.txt"
        dot_file2.write_bytes(b"dot prefixed with leading dot slash payload 2026")
        res2 = self._run_cli(
            [
                "upload",
                "./.hidden/sub/file2.txt",
                "--group",
                str(self.group_a.pk),
                "--preserve-tree",
                "--json",
            ]
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        payload2 = json.loads(res2.stdout)
        self.assertEqual(payload2["items"][0]["folder_id"], folder_id)

    def test_login_closed_stdin_exits_cleanly_without_traceback(self):
        res_plain = self._run_cli(
            ["login", "--url", self.live_server_url],
            use_env_creds=False,
            stdin_devnull=True,
            start_new_session=True,
        )
        self.assertEqual(res_plain.returncode, 2)
        self.assertEqual(res_plain.stdout, "")
        self.assertNotIn("Traceback", res_plain.stderr)
        self.assertIn("CLI_USAGE_ERROR", res_plain.stderr)

        res_json = self._run_cli(
            ["login", "--url", self.live_server_url, "--json"],
            use_env_creds=False,
            stdin_devnull=True,
            start_new_session=True,
        )
        self.assertEqual(res_json.returncode, 2)
        self.assertEqual(res_json.stdout, "")
        self.assertNotIn("Traceback", res_json.stderr)
        err_obj = json.loads(res_json.stderr)
        self.assertEqual(err_obj["error"]["code"], "CLI_USAGE_ERROR")

    def test_pat_redaction_on_case_variants_typos_and_unknown_flags(self):
        secret = "ti_pat_deadbeef_SECRET_LEAK_GUARD_999"
        flag_cases = [
            [f"--TOKEN={secret}", "me"],
            [f"--tok={secret}", "me"],
            [f"--token-extra={secret}", "me"],
            ["me", f"--TOKEN={secret}"],
            ["me", f"--tok={secret}"],
        ]
        for argv in flag_cases:
            for extra in ([], ["--json"]):
                full_argv = argv + extra
                res = self._run_cli(full_argv, use_env_creds=False)
                self.assertEqual(res.returncode, 2, f"argv={full_argv} stderr={res.stderr}")
                self.assertEqual(res.stdout, "")
                self.assertNotIn(secret, res.stderr)
                self.assertNotIn(secret, res.stdout)
                if extra:
                    payload = json.loads(res.stderr)
                    self.assertEqual(payload["error"]["code"], "CLI_USAGE_ERROR")
                    self.assertNotIn(secret, json.dumps(payload))

        unknown_cases = [
            ["me", f"--unknown={secret}"],
            ["me", "--unknown", secret],
            ["--json", "me", f"--unknown={secret}"],
            ["--json", "me", "--unknown", secret],
        ]
        for argv in unknown_cases:
            res = self._run_cli(argv, use_env_creds=False)
            self.assertEqual(res.returncode, 2, f"argv={argv} stderr={res.stderr}")
            self.assertEqual(res.stdout, "")
            self.assertNotIn(secret, res.stderr)
            self.assertNotIn(secret, res.stdout)
            self.assertIn("ti_pat_[REDACTED]", res.stderr)
            if "--json" in argv:
                payload = json.loads(res.stderr)
                self.assertEqual(payload["error"]["code"], "CLI_USAGE_ERROR")
                self.assertIn("ti_pat_[REDACTED]", payload["error"]["message"])

    def test_upload_chunks_check_hash_over_200_files_and_detects_late_duplicate(self):
        import importlib.util
        from unittest.mock import patch

        batch_dir = self.work_dir / "bulk_205"
        batch_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for idx in range(205):
            fpath = batch_dir / f"bulk_{idx:03d}.txt"
            fpath.write_bytes(f"unique-tier5-bulk-payload-{idx:03d}".encode())
            paths.append(fpath)

        # Unit check verifying exact chunk sizes [200, 5] and late duplicate index mapping
        spec = importlib.util.spec_from_file_location("teaminfo_cli_mod", CLI_PATH)
        assert spec is not None and spec.loader is not None
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)

        seen_hash_batches = []

        def fake_api_request_json(*, method, path, json_body=None, multipart=None, **_kwargs):
            if path == "/api/v1/materials/check-hash/":
                batch = list((json_body or {}).get("hashes") or [])
                seen_hash_batches.append(len(batch))
                batch_idx = len(seen_hash_batches) - 1
                results = []
                for pos, digest in enumerate(batch):
                    global_idx = batch_idx * 200 + pos
                    is_dup = global_idx == 203
                    results.append(
                        {
                            "sha256": digest,
                            "duplicate": is_dup,
                            "matches": [{"material_id": 999, "title": "Dup203"}] if is_dup else [],
                        }
                    )
                return {"results": results, "has_duplicates": any(r["duplicate"] for r in results)}
            raise AssertionError(f"Unexpected API call {method} {path}")

        args = cli_mod.build_parser().parse_args(
            ["upload", *[str(p) for p in paths], "--group", str(self.group_a.pk), "--json"]
        )
        with (
            patch.object(
                cli_mod,
                "_resolve_credentials",
                return_value={"base_url": self.live_server_url, "token": self.alice_rw_token},
            ),
            patch.object(cli_mod, "_api_request_json", side_effect=fake_api_request_json),
        ):
            with self.assertRaises(cli_mod.CLIError) as ctx:
                cli_mod._cmd_upload(args)
        self.assertEqual(seen_hash_batches, [200, 5])
        self.assertEqual(ctx.exception.code, "HASH_DUPLICATE")
        self.assertEqual(ctx.exception.exit_code, 5)
        self.assertEqual(len(ctx.exception.details["duplicates"]), 1)
        self.assertEqual(ctx.exception.details["duplicates"][0]["file"], str(paths[203]))

        # Live-server end-to-end 205-file upload succeeds cleanly against 200-hash server cap
        res_up = self._run_cli(
            ["upload", *[str(p) for p in paths], "--group", str(self.group_a.pk), "--json"],
        )
        self.assertEqual(res_up.returncode, 0, res_up.stderr)
        payload = json.loads(res_up.stdout)
        self.assertEqual(payload["created_count"], 205)

        # Re-uploading 205 files where index 203 is now a real duplicate fails with exit 5 on index 203
        unique_only = []
        for idx in range(205):
            if idx == 203:
                unique_only.append(paths[203])
            else:
                fp = batch_dir / f"fresh_{idx:03d}.txt"
                fp.write_bytes(f"fresh-tier5-bulk-payload-{idx:03d}".encode())
                unique_only.append(fp)
        res_dup = self._run_cli(
            ["upload", *[str(p) for p in unique_only], "--group", str(self.group_a.pk), "--json"],
        )
        self.assertEqual(res_dup.returncode, 5, res_dup.stderr)
        dup_err = json.loads(res_dup.stderr)
        self.assertEqual(dup_err["error"]["code"], "HASH_DUPLICATE")
        self.assertEqual(len(dup_err["error"]["details"]["duplicates"]), 1)
        self.assertEqual(dup_err["error"]["details"]["duplicates"][0]["file"], str(paths[203]))

    def test_login_profile_precedence_and_empty_url_rejection(self):
        # 1) TEAMINFO_PROFILE sets profile when --profile is omitted
        res_env_prof = self._run_cli(
            ["login", "--url", self.live_server_url, "--token-stdin", "--json"],
            use_env_creds=False,
            extra_env={"TEAMINFO_PROFILE": "lab"},
            stdin_text=f"{self.alice_rw_token}\n",
        )
        self.assertEqual(res_env_prof.returncode, 0, res_env_prof.stderr)
        self.assertEqual(json.loads(res_env_prof.stdout)["profile"], "lab")
        cfg_path = self.xdg_dir / "teaminfo" / "config.json"
        cfg_1 = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg_1["active_profile"], "lab")
        self.assertIn("lab", cfg_1["profiles"])

        # 2) Without --profile and TEAMINFO_PROFILE, login reuses config active_profile ("lab")
        res_active_prof = self._run_cli(
            ["login", "--url", self.live_server_url, "--token-stdin", "--json"],
            use_env_creds=False,
            stdin_text=f"{self.alice_ro_token}\n",
        )
        self.assertEqual(res_active_prof.returncode, 0, res_active_prof.stderr)
        self.assertEqual(json.loads(res_active_prof.stdout)["profile"], "lab")

        # 3) Explicit --profile overrides TEAMINFO_PROFILE and active_profile
        res_flag_prof = self._run_cli(
            ["--profile", "prod", "login", "--url", self.live_server_url, "--token-stdin", "--json"],
            use_env_creds=False,
            extra_env={"TEAMINFO_PROFILE": "lab"},
            stdin_text=f"{self.alice_rw_token}\n",
        )
        self.assertEqual(res_flag_prof.returncode, 0, res_flag_prof.stderr)
        self.assertEqual(json.loads(res_flag_prof.stdout)["profile"], "prod")
        cfg_2 = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg_2["active_profile"], "prod")
        self.assertIn("prod", cfg_2["profiles"])

        # 4) Explicit --url "" must fail with exit 2 (never silently fall back to TEAMINFO_URL)
        res_empty_login = self._run_cli(
            ["--url", "", "login", "--token-stdin", "--json"],
            use_env_creds=False,
            extra_env={"TEAMINFO_URL": self.live_server_url},
            stdin_text=f"{self.alice_rw_token}\n",
        )
        self.assertEqual(res_empty_login.returncode, 2, res_empty_login.stderr)
        self.assertEqual(json.loads(res_empty_login.stderr)["error"]["code"], "INVALID_URL")

        res_empty_me = self._run_cli(
            ["--url", "", "me", "--json"],
            use_env_creds=True,
        )
        self.assertEqual(res_empty_me.returncode, 2, res_empty_me.stderr)
        self.assertEqual(json.loads(res_empty_me.stderr)["error"]["code"], "INVALID_URL")

    def test_invalid_timeout_non_utf8_config_items_and_unreadable_local_files(self):
        # 1) Invalid --timeout values (-1, 0, nan, inf, -inf) exit 2 cleanly in plain and --json modes
        timeout_cases = [
            (["--timeout", "-1"], "INVALID_ARGUMENT"),
            (["--timeout", "0"], "INVALID_ARGUMENT"),
            (["--timeout", "nan"], "INVALID_ARGUMENT"),
            (["--timeout", "inf"], "INVALID_ARGUMENT"),
            (["--timeout=-inf"], "INVALID_ARGUMENT"),
        ]
        for timeout_args, expected_code in timeout_cases:
            for json_mode in (False, True):
                argv = [*timeout_args, "me"]
                if json_mode:
                    argv.append("--json")
                res = self._run_cli(argv, use_env_creds=True)
                self.assertEqual(res.returncode, 2, f"args={timeout_args} json={json_mode} stderr={res.stderr}")
                self.assertEqual(res.stdout, "")
                self.assertNotIn("Traceback", res.stderr)
                if json_mode:
                    err = json.loads(res.stderr)
                    self.assertEqual(err["error"]["code"], expected_code)
                    self.assertEqual(err["error"]["exit_code"], 2)
                else:
                    self.assertIn(expected_code, res.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 2) Non-UTF-8 config.json -> exit 2 INVALID_CONFIG (no traceback)
            bad_cfg = tmp_dir / "bad_config.json"
            bad_cfg.write_bytes(b"\xff\xfe\x00\x01")
            res_cfg = self._run_cli(
                ["me", "--json"],
                use_env_creds=False,
                extra_env={"TEAMINFO_CONFIG": str(bad_cfg)},
            )
            self.assertEqual(res_cfg.returncode, 2, res_cfg.stderr)
            self.assertNotIn("Traceback", res_cfg.stderr)
            self.assertEqual(json.loads(res_cfg.stderr)["error"]["code"], "INVALID_CONFIG")

            # 3) Non-UTF-8 --items-file -> exit 2 INVALID_JSON (no traceback)
            bad_items = tmp_dir / "bad_items.json"
            bad_items.write_bytes(b"\xff\xfe")
            res_items = self._run_cli(
                ["organize", "--items-file", str(bad_items), "--add-tags", "x", "--json"],
                use_env_creds=True,
            )
            self.assertEqual(res_items.returncode, 2, res_items.stderr)
            self.assertNotIn("Traceback", res_items.stderr)
            self.assertEqual(json.loads(res_items.stderr)["error"]["code"], "INVALID_JSON")

            # 4) Unreadable (chmod 000) local files in upload, replace, bib-import -> exit 2 FILE_READ_ERROR
            if os.name == "posix" and os.geteuid() != 0:
                unreadable_txt = tmp_dir / "unreadable.txt"
                unreadable_txt.write_text("locked content", encoding="utf-8")
                unreadable_bib = tmp_dir / "unreadable.bib"
                unreadable_bib.write_text("@article{k, title={T}}", encoding="utf-8")
                os.chmod(unreadable_txt, 0o000)
                os.chmod(unreadable_bib, 0o000)
                try:
                    res_up_plain = self._run_cli(
                        ["upload", str(unreadable_txt), "--group", str(self.group_a.pk)],
                        use_env_creds=True,
                    )
                    self.assertEqual(res_up_plain.returncode, 2, res_up_plain.stderr)
                    self.assertNotIn("Traceback", res_up_plain.stderr)
                    self.assertIn("FILE_READ_ERROR", res_up_plain.stderr)

                    res_up = self._run_cli(
                        ["upload", str(unreadable_txt), "--group", str(self.group_a.pk), "--json"],
                        use_env_creds=True,
                    )
                    self.assertEqual(res_up.returncode, 2, res_up.stderr)
                    self.assertNotIn("Traceback", res_up.stderr)
                    self.assertEqual(json.loads(res_up.stderr)["error"]["code"], "FILE_READ_ERROR")

                    res_rep = self._run_cli(
                        [
                            "replace",
                            str(self.mat1.pk),
                            str(unreadable_txt),
                            "--expected-updated-at",
                            "123",
                            "--json",
                        ],
                        use_env_creds=True,
                    )
                    self.assertEqual(res_rep.returncode, 2, res_rep.stderr)
                    self.assertNotIn("Traceback", res_rep.stderr)
                    self.assertEqual(json.loads(res_rep.stderr)["error"]["code"], "FILE_READ_ERROR")

                    res_bib = self._run_cli(
                        ["bib-import", str(unreadable_bib), "--group", str(self.group_a.pk), "--json"],
                        use_env_creds=True,
                    )
                    self.assertEqual(res_bib.returncode, 2, res_bib.stderr)
                    self.assertNotIn("Traceback", res_bib.stderr)
                    self.assertEqual(json.loads(res_bib.stderr)["error"]["code"], "FILE_READ_ERROR")
                finally:
                    os.chmod(unreadable_txt, 0o600)
                    os.chmod(unreadable_bib, 0o600)

    def test_non_utf8_stdin_returns_exit_2_without_traceback(self):
        import importlib.util
        import io
        from unittest.mock import patch

        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.home_dir),
            "XDG_CONFIG_HOME": str(self.xdg_dir),
            "PYTHONIOENCODING": "utf-8",
            "TEAMINFO_URL": self.live_server_url,
            "TEAMINFO_TOKEN": self.alice_rw_token,
        }
        raw_cases = [
            ["bib-import", "--bibtex-stdin", "--group", str(self.group_a.pk)],
            ["bib-import", "--bibtex-stdin", "--group", str(self.group_a.pk), "--json"],
            ["bib-import", "-", "--group", str(self.group_a.pk)],
            ["bib-import", "-", "--group", str(self.group_a.pk), "--json"],
            ["login", "--url", self.live_server_url, "--token-stdin"],
            ["login", "--url", self.live_server_url, "--token-stdin", "--json"],
        ]
        for argv in raw_cases:
            res = subprocess.run(
                [sys.executable, str(CLI_PATH), *argv],
                input=b"\xff\xfe\n",
                capture_output=True,
                env=env,
                cwd=str(self.work_dir),
                timeout=30,
            )
            stderr_text = res.stderr.decode("utf-8", errors="replace")
            self.assertEqual(res.returncode, 2, f"argv={argv} stderr={stderr_text}")
            self.assertEqual(res.stdout, b"")
            self.assertNotIn("Traceback", stderr_text)
            if "--json" in argv:
                err_obj = json.loads(stderr_text)
                self.assertEqual(err_obj["error"]["code"], "FILE_READ_ERROR")
                self.assertEqual(err_obj["error"]["exit_code"], 2)
            else:
                self.assertIn("FILE_READ_ERROR", stderr_text)

        # Fallback when sys.stdin lacks .buffer (e.g., io.StringIO) also rejects lone surrogates cleanly
        spec = importlib.util.spec_from_file_location("teaminfo_cli_stdin_mod", CLI_PATH)
        assert spec is not None and spec.loader is not None
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)

        with patch.object(cli_mod.sys, "stdin", io.StringIO("\udcff\udcfe\n")):
            with self.assertRaises(cli_mod.CLIError) as ctx_tok:
                cli_mod._read_stdin_utf8("token", encoding="utf-8")
            self.assertEqual(ctx_tok.exception.exit_code, 2)
            self.assertEqual(ctx_tok.exception.code, "FILE_READ_ERROR")

        with patch.object(cli_mod.sys, "stdin", io.StringIO("\udcff\udcfe\n")):
            with self.assertRaises(cli_mod.CLIError) as ctx_bib:
                cli_mod._read_stdin_utf8("BibTeX", encoding="utf-8-sig")
            self.assertEqual(ctx_bib.exception.exit_code, 2)
            self.assertEqual(ctx_bib.exception.code, "FILE_READ_ERROR")

        with patch.object(cli_mod.sys, "stdin", io.StringIO("\ufeff@article{k, title={T}}")):
            self.assertEqual(cli_mod._read_stdin_utf8("BibTeX", encoding="utf-8-sig"), "@article{k, title={T}}")

    def test_malformed_ipv6_url_returns_exit_2_json_without_traceback(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("teaminfo_cli_url_mod", CLI_PATH)
        assert spec is not None and spec.loader is not None
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)
        self.assertFalse(cli_mod._is_non_loopback_http("http://[::1"))

        bad_urls = ["http://[::1", "http://localhost:99999"]
        for bad_url in bad_urls:
            res_flag = self._run_cli(["--url", bad_url, "--json", "me"], use_env_creds=True)
            self.assertEqual(res_flag.returncode, 2, res_flag.stderr)
            self.assertEqual(res_flag.stdout, "")
            self.assertNotIn("Traceback", res_flag.stderr)
            err_flag = json.loads(res_flag.stderr)
            self.assertEqual(err_flag["error"]["code"], "INVALID_URL")
            self.assertEqual(err_flag["error"]["exit_code"], 2)

            res_env = self._run_cli(
                ["--json", "me"],
                use_env_creds=False,
                extra_env={"TEAMINFO_URL": bad_url, "TEAMINFO_TOKEN": self.alice_rw_token},
            )
            self.assertEqual(res_env.returncode, 2, res_env.stderr)
            self.assertEqual(res_env.stdout, "")
            self.assertNotIn("Traceback", res_env.stderr)
            err_env = json.loads(res_env.stderr)
            self.assertEqual(err_env["error"]["code"], "INVALID_URL")
            self.assertEqual(err_env["error"]["exit_code"], 2)

            res_login = self._run_cli(
                ["login", "--url", bad_url, "--token-stdin", "--json"],
                use_env_creds=False,
                stdin_text=f"{self.alice_rw_token}\n",
            )
            self.assertEqual(res_login.returncode, 2, res_login.stderr)
            self.assertEqual(res_login.stdout, "")
            self.assertNotIn("Traceback", res_login.stderr)
            err_login = json.loads(res_login.stderr)
            self.assertEqual(err_login["error"]["code"], "INVALID_URL")
            self.assertEqual(err_login["error"]["exit_code"], 2)

            res_plain = self._run_cli(["--url", bad_url, "me"], use_env_creds=True)
            self.assertEqual(res_plain.returncode, 2, res_plain.stderr)
            self.assertEqual(res_plain.stdout, "")
            self.assertNotIn("Traceback", res_plain.stderr)
            self.assertIn("INVALID_URL", res_plain.stderr)

    def test_bib_import_gb18030_file_decodes_cleanly_without_mojibake(self):
        from contextlib import redirect_stdout
        import importlib.util
        import io
        from unittest.mock import patch

        bib_text = (
            "@article{gb18030_2026,\n  title={中文测试},\n  author={张三},\n  journal={计算机学报},\n  year={2026}\n}\n"
        )
        gb_path = self.work_dir / "gb18030_refs.bib"
        gb_path.write_bytes(bib_text.encode("gb18030"))

        # Verify exact transmitted BibTeX string contains "中文测试" intact (no Latin-1 mojibake)
        spec = importlib.util.spec_from_file_location("teaminfo_cli_bib_mod", CLI_PATH)
        assert spec is not None and spec.loader is not None
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)

        captured_bodies: list[dict[str, object]] = []

        def fake_api_request_json(*, json_body=None, **_kwargs):
            captured_bodies.append(dict(json_body or {}))
            return {"dry_run": True, "total_count": 1, "entries": [{"title": "中文测试"}]}

        args = cli_mod.build_parser().parse_args(
            ["bib-import", str(gb_path), "--group", str(self.group_a.pk), "--dry-run", "--json"]
        )
        with (
            patch.object(
                cli_mod,
                "_resolve_credentials",
                return_value={"base_url": self.live_server_url, "token": self.alice_rw_token},
            ),
            patch.object(cli_mod, "_api_request_json", side_effect=fake_api_request_json),
            redirect_stdout(io.StringIO()),
        ):
            rc = cli_mod._cmd_bib_import(args)
        self.assertEqual(rc, 0)
        self.assertEqual(len(captured_bodies), 1)
        self.assertIn("中文测试", str(captured_bodies[0]["bibtex"]))
        self.assertNotIn("ÖÐÎÄ", str(captured_bodies[0]["bibtex"]))

        # Verify end-to-end live server dry-run parses Chinese title and authors cleanly
        res = self._run_cli(["bib-import", str(gb_path), "--group", str(self.group_a.pk), "--dry-run", "--json"])
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["total_count"], 1)
        self.assertEqual(payload["entries"][0]["title"], "中文测试")
        self.assertEqual(payload["entries"][0]["authors"], "张三")

    def test_config_parent_file_chmod_000_and_enametoolong_paths_exit_2_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1) Regular file as TEAMINFO_CONFIG parent -> login fails with exit 2 CONFIG_WRITE_ERROR
            regular_parent = tmp_dir / "not_a_dir"
            regular_parent.write_text("file", encoding="utf-8")
            bad_cfg_path = regular_parent / "config.json"
            for extra_flags in ([], ["--json"]):
                res_login = self._run_cli(
                    ["login", "--url", self.live_server_url, "--token-stdin", *extra_flags],
                    use_env_creds=False,
                    extra_env={"TEAMINFO_CONFIG": str(bad_cfg_path)},
                    stdin_text=f"{self.alice_rw_token}\n",
                )
                self.assertEqual(res_login.returncode, 2, res_login.stderr)
                self.assertEqual(res_login.stdout, "")
                self.assertNotIn("Traceback", res_login.stderr)
                if extra_flags:
                    err = json.loads(res_login.stderr)
                    self.assertEqual(err["error"]["code"], "CONFIG_WRITE_ERROR")
                    self.assertEqual(err["error"]["exit_code"], 2)
                else:
                    self.assertIn("CONFIG_WRITE_ERROR", res_login.stderr)

            # 2) ENAMETOOLONG paths across TEAMINFO_CONFIG, upload, download -o, replace, items-file, bib-import
            long_name = "a" * 5000
            long_cases = [
                (["me", "--json"], False, {"TEAMINFO_CONFIG": long_name}, "INVALID_CONFIG"),
                (["upload", long_name, "--group", str(self.group_a.pk), "--json"], True, None, "FILE_READ_ERROR"),
                (["download", str(self.mat1.pk), "-o", long_name, "--json"], True, None, "INVALID_OUTPUT_PATH"),
                (
                    ["replace", str(self.mat1.pk), long_name, "--expected-updated-at", "123", "--json"],
                    True,
                    None,
                    "FILE_READ_ERROR",
                ),
                (
                    ["organize", "--items-file", long_name, "--add-tags", "x", "--json"],
                    True,
                    None,
                    "FILE_READ_ERROR",
                ),
                (["bib-import", long_name, "--group", str(self.group_a.pk), "--json"], True, None, "FILE_READ_ERROR"),
            ]
            for argv, use_env, extra_env, expected_code in long_cases:
                res = self._run_cli(argv, use_env_creds=use_env, extra_env=extra_env)
                self.assertEqual(res.returncode, 2, f"argv={argv} stderr={res.stderr}")
                self.assertEqual(res.stdout, "")
                self.assertNotIn("Traceback", res.stderr)
                err = json.loads(res.stderr)
                self.assertEqual(err["error"]["code"], expected_code)
                self.assertEqual(err["error"]["exit_code"], 2)

            # 3) chmod 000 directory blocking stat/exists on config, upload, download -o, replace, bib-import
            if os.name == "posix" and os.geteuid() != 0:
                locked_dir = tmp_dir / "locked_000"
                locked_dir.mkdir()
                (locked_dir / "file.txt").write_text("payload", encoding="utf-8")
                (locked_dir / "refs.bib").write_text("@article{k, title={T}}", encoding="utf-8")
                (locked_dir / "items.json").write_text("[]", encoding="utf-8")
                (locked_dir / "config.json").write_text("{}", encoding="utf-8")
                os.chmod(locked_dir, 0o000)
                try:
                    locked_cases = [
                        (
                            ["me", "--json"],
                            True,
                            {"TEAMINFO_CONFIG": str(locked_dir / "config.json")},
                            "INVALID_CONFIG",
                        ),
                        (
                            ["doctor", "--json"],
                            True,
                            {"TEAMINFO_CONFIG": str(locked_dir / "config.json")},
                            "INVALID_CONFIG",
                        ),
                        (
                            ["upload", str(locked_dir / "file.txt"), "--group", str(self.group_a.pk), "--json"],
                            True,
                            None,
                            "FILE_READ_ERROR",
                        ),
                        (
                            ["download", str(self.mat1.pk), "-o", str(locked_dir / "sub" / "out.bin"), "--json"],
                            True,
                            None,
                            "INVALID_OUTPUT_PATH",
                        ),
                        (
                            [
                                "replace",
                                str(self.mat1.pk),
                                str(locked_dir / "file.txt"),
                                "--expected-updated-at",
                                "123",
                                "--json",
                            ],
                            True,
                            None,
                            "FILE_READ_ERROR",
                        ),
                        (
                            ["organize", "--items-file", str(locked_dir / "items.json"), "--add-tags", "x", "--json"],
                            True,
                            None,
                            "FILE_READ_ERROR",
                        ),
                        (
                            ["bib-import", str(locked_dir / "refs.bib"), "--group", str(self.group_a.pk), "--json"],
                            True,
                            None,
                            "FILE_READ_ERROR",
                        ),
                    ]
                    for argv, use_env, extra_env, expected_code in locked_cases:
                        res = self._run_cli(argv, use_env_creds=use_env, extra_env=extra_env)
                        self.assertEqual(res.returncode, 2, f"argv={argv} stderr={res.stderr}")
                        self.assertEqual(res.stdout, "")
                        self.assertNotIn("Traceback", res.stderr)
                        err = json.loads(res.stderr)
                        self.assertEqual(err["error"]["code"], expected_code)
                        self.assertEqual(err["error"]["exit_code"], 2)
                finally:
                    os.chmod(locked_dir, 0o700)

    def test_incomplete_read_network_errors_cleanup_temp_files_and_exit_6(self):
        import importlib.util
        from unittest.mock import patch

        class TruncatedHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/api/v1/materials/1/download/"):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    # Send chunk header claiming 500 bytes, send only 5, then close socket
                    self.wfile.write(b"1f4\r\nhello")
                    self.wfile.flush()
                    return
                if self.path == "/api/v1/me/error500":
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b'{"error":')
                    self.wfile.flush()
                    return
                # Truncated Content-Length for /api/v1/me/ and /api/v1/publications/
                self.send_response(200)
                self.send_header("Content-Type", "application/json" if "/me/" in self.path else "text/plain")
                self.send_header("Content-Length", "1000")
                self.end_headers()
                self.wfile.write(b"partial-body")
                self.wfile.flush()

            def log_message(self, format, *args):
                return

        class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        with ReusableTCPServer(("127.0.0.1", 0), TruncatedHandler) as srv:
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                # 1) _api_request_json IncompleteRead -> exit 6 NETWORK_ERROR
                res_me = self._run_cli(["me", "--json"], url=base_url)
                self.assertEqual(res_me.returncode, 6, res_me.stderr)
                self.assertEqual(res_me.stdout, "")
                self.assertNotIn("Traceback", res_me.stderr)
                self.assertEqual(json.loads(res_me.stderr)["error"]["code"], "NETWORK_ERROR")

                # 2) _api_request_text IncompleteRead -> exit 6 NETWORK_ERROR
                res_cite = self._run_cli(["cite", "1", "--format", "bibtex", "--json"], url=base_url)
                self.assertEqual(res_cite.returncode, 6, res_cite.stderr)
                self.assertEqual(res_cite.stdout, "")
                self.assertNotIn("Traceback", res_cite.stderr)
                self.assertEqual(json.loads(res_cite.stderr)["error"]["code"], "NETWORK_ERROR")

                # 3) download -o - IncompleteRead -> exit 6 NETWORK_ERROR
                res_dl_stdout = self._run_cli(["download", "1", "-o", "-", "--json"], url=base_url)
                self.assertEqual(res_dl_stdout.returncode, 6, res_dl_stdout.stderr)
                self.assertNotIn("Traceback", res_dl_stdout.stderr)
                self.assertEqual(json.loads(res_dl_stdout.stderr)["error"]["code"], "NETWORK_ERROR")

                # 4) download -o <file> IncompleteRead -> exit 6 NETWORK_ERROR and zero orphaned .teaminfo-dl-*.tmp
                with tempfile.TemporaryDirectory() as dl_tmp:
                    dl_dir = Path(dl_tmp)
                    out_file = dl_dir / "out.bin"
                    res_dl_file = self._run_cli(["download", "1", "-o", str(out_file), "--json"], url=base_url)
                    self.assertEqual(res_dl_file.returncode, 6, res_dl_file.stderr)
                    self.assertEqual(res_dl_file.stdout, "")
                    self.assertNotIn("Traceback", res_dl_file.stderr)
                    self.assertEqual(json.loads(res_dl_file.stderr)["error"]["code"], "NETWORK_ERROR")
                    self.assertFalse(out_file.exists())
                    self.assertEqual(list(dl_dir.glob(".teaminfo-dl-*.tmp")), [])

                # 5) _parse_http_error on truncated 500 response body -> exit 6 (no IncompleteRead crash)
                spec = importlib.util.spec_from_file_location("teaminfo_cli_http_err_mod", CLI_PATH)
                assert spec is not None and spec.loader is not None
                cli_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(cli_mod)
                with self.assertRaises(cli_mod.CLIError) as err_ctx:
                    cli_mod._api_request_json(
                        base_url=base_url,
                        token=self.alice_rw_token,
                        method="GET",
                        path="/api/v1/me/error500",
                        timeout=5.0,
                    )
                self.assertEqual(err_ctx.exception.exit_code, 6)
                self.assertEqual(err_ctx.exception.code, "HTTP_500")

                # 6) Local write OSError in download -o <file> -> exit 2 WRITE_ERROR and zero orphaned temp files
                with tempfile.TemporaryDirectory() as wr_tmp:
                    wr_dir = Path(wr_tmp)
                    target_dir_as_file = wr_dir / "existing_dir"
                    target_dir_as_file.mkdir()
                    fake_resp = type(
                        "FakeResp",
                        (),
                        {
                            "status": 200,
                            "headers": {},
                            "read": lambda _self, _n=-1: b"",
                            "__enter__": lambda self: self,
                            "__exit__": lambda *_a: False,
                        },
                    )()
                    # Force os.replace failure after writing temp file
                    args_dl = cli_mod.build_parser().parse_args(
                        ["download", "1", "-o", str(target_dir_as_file), "--force", "--json"]
                    )
                    with (
                        patch.object(
                            cli_mod,
                            "_resolve_credentials",
                            return_value={"base_url": base_url, "token": self.alice_rw_token},
                        ),
                        patch.object(cli_mod, "_open_request", return_value=fake_resp),
                    ):
                        with self.assertRaises(cli_mod.CLIError) as wr_ctx:
                            cli_mod._cmd_download(args_dl)
                    self.assertEqual(wr_ctx.exception.exit_code, 2)
                    self.assertEqual(wr_ctx.exception.code, "WRITE_ERROR")
                    self.assertEqual(list(wr_dir.glob(".teaminfo-dl-*.tmp")), [])
            finally:
                srv.shutdown()

    def test_unresolvable_tilde_user_and_surrogate_filename_exit_2_without_traceback(self):
        # 1) Unresolvable ~user in TEAMINFO_CONFIG / XDG_CONFIG_HOME -> exit 2 INVALID_PATH (no traceback)
        for env_key, env_val in (
            ("TEAMINFO_CONFIG", "~no_such_user_xyz_999/cfg.json"),
            ("XDG_CONFIG_HOME", "~no_such_user_xyz_999"),
        ):
            for extra_flags in ([], ["--json"]):
                res_tilde = self._run_cli(
                    ["me", *extra_flags],
                    use_env_creds=False,
                    extra_env={env_key: env_val},
                )
                self.assertEqual(res_tilde.returncode, 2, f"{env_key} stderr={res_tilde.stderr}")
                self.assertEqual(res_tilde.stdout, "")
                self.assertNotIn("Traceback", res_tilde.stderr)
                if extra_flags:
                    err_obj = json.loads(res_tilde.stderr)
                    self.assertEqual(err_obj["error"]["code"], "INVALID_PATH")
                    self.assertEqual(err_obj["error"]["exit_code"], 2)
                else:
                    self.assertIn("INVALID_PATH", res_tilde.stderr)

        # 2) Surrogate-escaped non-UTF-8 POSIX filename in upload --dry-run -> exit 2 INVALID_ENCODING
        if os.name == "posix":
            with tempfile.TemporaryDirectory() as sur_tmp:
                sur_path_bytes = os.fsencode(sur_tmp) + b"/paper_\xff_bad.txt"
                with open(sur_path_bytes, "wb") as fh:
                    fh.write(b"unique-surrogate-upload-probe-payload-2026")
                sur_path_str = os.fsdecode(sur_path_bytes)

                for extra_flags in ([], ["--json"]):
                    res_up = self._run_cli(
                        ["upload", sur_path_str, "--group", str(self.group_a.pk), "--dry-run", *extra_flags],
                    )
                    self.assertEqual(res_up.returncode, 2, res_up.stderr)
                    self.assertEqual(res_up.stdout, "")
                    self.assertNotIn("Traceback", res_up.stderr)
                    if extra_flags:
                        err_up = json.loads(res_up.stderr)
                        self.assertEqual(err_up["error"]["code"], "INVALID_ENCODING")
                        self.assertEqual(err_up["error"]["exit_code"], 2)
                    else:
                        self.assertIn("INVALID_ENCODING", res_up.stderr)

                # Surrogate-escaped CLI arg in JSON body (update --title) and query (search --q) -> exit 2 INVALID_ENCODING
                sur_str = os.fsdecode(b"bad_\xff_title")
                res_upd = self._run_cli(
                    ["update", str(self.mat1.pk), "--expected-updated-at", "123", "--title", sur_str, "--json"]
                )
                self.assertEqual(res_upd.returncode, 2, res_upd.stderr)
                self.assertNotIn("Traceback", res_upd.stderr)
                self.assertEqual(json.loads(res_upd.stderr)["error"]["code"], "INVALID_ENCODING")

                res_search = self._run_cli(["search", "--q", sur_str, "--json"])
                self.assertEqual(res_search.returncode, 2, res_search.stderr)
                self.assertNotIn("Traceback", res_search.stderr)
                self.assertEqual(json.loads(res_search.stderr)["error"]["code"], "INVALID_ENCODING")

    def test_login_and_credentials_surrogate_profile_exits_2_without_temp_leak(self):
        import importlib.util
        from unittest.mock import patch

        if os.name != "posix":
            return

        sur_profile = os.fsdecode(b"prof_\xff")
        with tempfile.TemporaryDirectory() as xdg_tmp:
            xdg_root = Path(xdg_tmp)
            cfg_dir = xdg_root / "teaminfo"
            for extra_flags in ([], ["--json"]):
                res_login = self._run_cli(
                    ["login", "--url", self.live_server_url, "--token-stdin", "--profile", sur_profile, *extra_flags],
                    use_env_creds=False,
                    stdin_text=self.alice_rw_token + "\n",
                    extra_env={"XDG_CONFIG_HOME": str(xdg_root)},
                )
                self.assertEqual(res_login.returncode, 2, res_login.stderr)
                self.assertEqual(res_login.stdout, "")
                self.assertNotIn("Traceback", res_login.stderr)
                if extra_flags:
                    self.assertEqual(json.loads(res_login.stderr)["error"]["code"], "INVALID_ENCODING")
                else:
                    self.assertIn("INVALID_ENCODING", res_login.stderr)
                if cfg_dir.exists():
                    self.assertEqual(list(cfg_dir.glob(".teaminfo-config-*.tmp")), [])
                    self.assertFalse((cfg_dir / "config.json").exists())

            res_me_flag = self._run_cli(
                ["me", "--profile", sur_profile, "--json"],
                extra_env={"XDG_CONFIG_HOME": str(xdg_root)},
            )
            self.assertEqual(res_me_flag.returncode, 2, res_me_flag.stderr)
            self.assertNotIn("Traceback", res_me_flag.stderr)
            self.assertEqual(json.loads(res_me_flag.stderr)["error"]["code"], "INVALID_ENCODING")

            res_me_env = self._run_cli(
                ["me", "--json"],
                extra_env={"XDG_CONFIG_HOME": str(xdg_root), "TEAMINFO_PROFILE": sur_profile},
            )
            self.assertEqual(res_me_env.returncode, 2, res_me_env.stderr)
            self.assertNotIn("Traceback", res_me_env.stderr)
            self.assertEqual(json.loads(res_me_env.stderr)["error"]["code"], "INVALID_ENCODING")

            # Also verify _save_config cleans up temp file if json.dump raises UnicodeEncodeError
            spec = importlib.util.spec_from_file_location("teaminfo_cli_save_cfg_mod", CLI_PATH)
            assert spec is not None and spec.loader is not None
            cli_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cli_mod)
            cfg_file = cfg_dir / "config.json"
            with self.assertRaises(cli_mod.CLIError) as direct_ctx:
                cli_mod._save_config(cfg_file, {"active_profile": sur_profile, "profiles": {}})
            self.assertEqual(direct_ctx.exception.exit_code, 2)
            self.assertEqual(direct_ctx.exception.code, "INVALID_ENCODING")
            if cfg_dir.exists():
                self.assertEqual(list(cfg_dir.glob(".teaminfo-config-*.tmp")), [])

            with patch.object(
                cli_mod.json, "dump", side_effect=UnicodeEncodeError("utf-8", "\udcff", 0, 1, "surrogate")
            ):
                with self.assertRaises(cli_mod.CLIError) as dump_ctx:
                    cli_mod._save_config(cfg_file, {"active_profile": "default", "profiles": {}})
            self.assertEqual(dump_ctx.exception.exit_code, 2)
            self.assertEqual(dump_ctx.exception.code, "CONFIG_WRITE_ERROR")
            self.assertEqual(list(cfg_dir.glob(".teaminfo-config-*.tmp")), [])

    def test_download_nul_and_traversal_content_disposition_falls_back_cleanly(self):
        import importlib.util

        class MockDownloadHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/v1/materials/42/download/":
                    cd_val = "attachment; filename*=UTF-8''bad%00name.pdf"
                elif self.path == "/api/v1/materials/43/download/":
                    cd_val = "attachment; filename*=UTF-8''.."
                elif self.path == "/api/v1/materials/44/download/":
                    cd_val = "attachment; filename*=UTF-8''ctrl%7Fname.pdf"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = b"pdf-payload-bytes"
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", cd_val)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        with ReusableTCPServer(("127.0.0.1", 0), MockDownloadHandler) as srv:
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                for mat_id in (42, 43, 44):
                    with tempfile.TemporaryDirectory() as dl_tmp:
                        dl_dir = Path(dl_tmp)
                        res = self._run_cli(["download", str(mat_id), "--json"], url=base_url, cwd=dl_dir)
                        self.assertEqual(res.returncode, 0, f"mat_id={mat_id} stderr={res.stderr}")
                        self.assertNotIn("Traceback", res.stderr)
                        payload = json.loads(res.stdout)
                        expected_path = dl_dir / f"material_{mat_id}.bin"
                        self.assertEqual(payload["output"], str(expected_path))
                        self.assertEqual(expected_path.read_bytes(), b"pdf-payload-bytes")
                        self.assertEqual(list(dl_dir.glob(".teaminfo-dl-*.tmp")), [])
            finally:
                srv.shutdown()

        # Also verify explicit -o path with embedded NUL fails cleanly via main() with INVALID_OUTPUT_PATH
        import contextlib
        import io

        spec = importlib.util.spec_from_file_location("teaminfo_cli_nul_out_mod", CLI_PATH)
        assert spec is not None and spec.loader is not None
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc = cli_mod.main(["download", "42", "-o", "bad\x00out.bin", "--json"])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(err_buf.getvalue())["error"]["code"], "INVALID_OUTPUT_PATH")

    def test_text_plain_mode_sanitizes_lone_surrogates(self):
        class MockSurrogateTextHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"text": "hello\\ud800world", "has_more": true, "offset": 0, "total_length": 15}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        with ReusableTCPServer(("127.0.0.1", 0), MockSurrogateTextHandler) as srv:
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                res = self._run_cli(["text", "1"], url=base_url)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertNotIn("Traceback", res.stderr)
                self.assertNotIn("UnicodeEncodeError", res.stderr)
                self.assertEqual(res.stdout, "hello\ufffdworld\n")
                self.assertIn("[has_more=true; total_length=15; next --offset 11]", res.stderr)

                res_json = self._run_cli(["text", "1", "--json"], url=base_url)
                self.assertEqual(res_json.returncode, 0, res_json.stderr)
                self.assertNotIn("Traceback", res_json.stderr)
                self.assertEqual(json.loads(res_json.stdout)["text"], "hello\ufffdworld")
            finally:
                srv.shutdown()


class Phase4CliP4HardeningTests(TestCase):
    """P4-1 regressions: connection-reset retry safety, Decision 3 plaintext HTTP rejection, and bib-import flags."""

    def _load_cli_module(self, name: str):
        spec = importlib.util.spec_from_file_location(name, CLI_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_p4_1_connection_reset_retries_get_only_never_post(self):
        cli_mod = self._load_cli_module("teaminfo_cli_p4_retry")
        token = "ti_pat_12345678_aaaaaaaaaaaaaaaaaaaaaaaa"

        def _run_stale_pool_server(accept_log: list[int]):
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            port = srv.getsockname()[1]

            def _serve():
                # Accept 1st connection: serve 1 request keep-alive, then immediately close on 2nd request
                conn1, _ = srv.accept()
                accept_log.append(1)
                conn1.recv(4096)
                conn1.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\n{}")
                # Wait briefly for client's 2nd request on pooled conn1, then drop socket without replying
                conn1.settimeout(2.0)
                try:
                    conn1.recv(4096)
                except OSError:
                    pass
                conn1.close()

                # Accept 2nd connection (only reached if client retries!)
                srv.settimeout(1.5)
                try:
                    conn2, _ = srv.accept()
                except OSError:
                    srv.close()
                    return
                accept_log.append(2)
                conn2.recv(4096)
                conn2.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}')
                conn2.close()
                srv.close()

            t = threading.Thread(target=_serve, daemon=True)
            t.start()
            return port, t

        # 1) GET on stale pooled connection retries ONCE and succeeds
        get_accepts: list[int] = []
        port_get, t_get = _run_stale_pool_server(get_accepts)
        base_get = f"http://127.0.0.1:{port_get}"
        try:
            with cli_mod._open_request(method="GET", url=f"{base_get}/api/v1/me/", token=token, timeout=5.0) as r1:
                self.assertEqual(r1.read(), b"{}")
            with cli_mod._open_request(method="GET", url=f"{base_get}/api/v1/me/", token=token, timeout=5.0) as r2:
                self.assertEqual(r2.read(), b'{"ok":true}')
            self.assertEqual(get_accepts, [1, 2])
        finally:
            t_get.join(timeout=3.0)

        # 2) POST with in-memory bytes body on stale pooled connection NEVER retries
        post_accepts: list[int] = []
        port_post, t_post = _run_stale_pool_server(post_accepts)
        base_post = f"http://127.0.0.1:{port_post}"
        try:
            with cli_mod._open_request(method="GET", url=f"{base_post}/api/v1/me/", token=token, timeout=5.0) as r1:
                self.assertEqual(r1.read(), b"{}")
            with self.assertRaises(cli_mod.CLIError) as ctx:
                cli_mod._open_request(
                    method="POST",
                    url=f"{base_post}/api/v1/materials/1/",
                    token=token,
                    timeout=5.0,
                    body=b'{"title":"no-retry"}',
                    headers={"Content-Type": "application/json"},
                )
            self.assertEqual(ctx.exception.code, "NETWORK_ERROR")
            self.assertEqual(post_accepts, [1], "POST must NEVER retry on connection reset")
        finally:
            t_post.join(timeout=3.0)

    def test_p4_1_plaintext_http_rejected_for_non_loopback_with_token_and_allow_override(self):
        token = "ti_pat_12345678_aaaaaaaaaaaaaaaaaaaaaaaa"
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["TEAMINFO_TOKEN"] = token
            env["TEAMINFO_CONFIG"] = str(Path(tmp) / "cfg.json")
            env["PYTHONIOENCODING"] = "utf-8"
            env.pop("TEAMINFO_ALLOW_INSECURE_HTTP", None)

            res = subprocess.run(
                [sys.executable, str(CLI_PATH), "me", "--url", "http://example.invalid", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertEqual(res.stdout, "")
            self.assertEqual(json.loads(res.stderr)["error"]["code"], "INSECURE_HTTP_WITH_TOKEN")

        cli_mod = self._load_cli_module("teaminfo_cli_p4_http")
        parser = cli_mod.build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = str(Path(tmp) / "cfg.json")
            with mock.patch.dict(
                os.environ,
                {"TEAMINFO_TOKEN": token, "TEAMINFO_CONFIG": cfg_path},
                clear=False,
            ):
                os.environ.pop("TEAMINFO_ALLOW_INSECURE_HTTP", None)
                # 1) --allow-insecure-http flag permits non-loopback http://
                args_flag = parser.parse_args(["--allow-insecure-http", "me", "--url", "http://example.invalid"])
                creds_flag = cli_mod._resolve_credentials(args_flag)
                self.assertEqual(creds_flag["base_url"], "http://example.invalid")

                # 2) Loopback http://127.0.0.1 and http://localhost are allowed without override
                for loop_url in ("http://127.0.0.1:8000", "http://localhost:8000"):
                    args_loop = parser.parse_args(["me", "--url", loop_url])
                    creds_loop = cli_mod._resolve_credentials(args_loop)
                    self.assertEqual(creds_loop["base_url"], loop_url)

            # 3) TEAMINFO_ALLOW_INSECURE_HTTP=1 env var permits non-loopback http://
            with mock.patch.dict(
                os.environ,
                {"TEAMINFO_TOKEN": token, "TEAMINFO_CONFIG": cfg_path, "TEAMINFO_ALLOW_INSECURE_HTTP": "1"},
                clear=False,
            ):
                args_env = parser.parse_args(["me", "--url", "http://example.invalid"])
                creds_env = cli_mod._resolve_credentials(args_env)
                self.assertEqual(creds_env["base_url"], "http://example.invalid")

    def test_p4_1_bib_import_new_flags_parsed_and_forwarded(self):
        captured: list[dict] = []

        class MockBibHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                captured.append(json.loads(raw.decode("utf-8")))
                resp = json.dumps({"dry_run": True, "entries": [], "created_count": 0}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, format, *args):
                return

        class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        with ReusableTCPServer(("127.0.0.1", 0), MockBibHandler) as srv:
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    env = os.environ.copy()
                    env["TEAMINFO_TOKEN"] = "ti_pat_12345678_aaaaaaaaaaaaaaaaaaaaaaaa"
                    env["TEAMINFO_CONFIG"] = str(Path(tmp) / "cfg.json")
                    env["PYTHONIOENCODING"] = "utf-8"
                    res = subprocess.run(
                        [
                            sys.executable,
                            str(CLI_PATH),
                            "bib-import",
                            "--bibtex-stdin",
                            "--dry-run",
                            "--author-role",
                            "corresponding",
                            "--corresponding-authors",
                            "Alice, Bob",
                            "--journal-abbreviation",
                            "IEEE IoT J",
                            "--entry-overrides-json",
                            '{"0":{"year":2024}}',
                            "--url",
                            base_url,
                            "--json",
                        ],
                        input="@article{k2024, title={Demo}, author={Alice and Bob}, journal={IEEE IoT}, year={2024}}\n",
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=15,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
            finally:
                srv.shutdown()

        self.assertEqual(len(captured), 1)
        payload = captured[0]
        self.assertEqual(payload.get("author_role"), "corresponding")
        self.assertEqual(payload.get("corresponding_authors"), "Alice, Bob")
        self.assertEqual(payload.get("journal_abbreviation"), "IEEE IoT J")
        self.assertEqual(payload.get("entry_overrides"), {"0": {"year": 2024}})
