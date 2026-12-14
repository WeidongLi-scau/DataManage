import ast
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

CLI_PATH = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"
MCP_PATH = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "scripts" / "teaminfo_mcp.py"
SKILL_MD_PATH = Path(settings.BASE_DIR) / "skills" / "teaminfo-library" / "SKILL.md"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeDownloadResponse:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        headers: dict[str, str] | None = None,
        status: int = 200,
        length: int | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._idx = 0
        self.status = status
        self._raw_headers = headers or {}
        self.length = length

    @property
    def headers(self):
        lowered = {k.lower(): v for k, v in self._raw_headers.items()}

        class _Headers:
            def get(self, key: str, default=None):
                return lowered.get(key.lower(), default)

        return _Headers()

    def read(self, _amt: int | None = None) -> bytes:
        if self._idx >= len(self._chunks):
            return b""
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TrackFCliPackagingAndCommandsTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.cli = _load_mod("track_f_teaminfo_cli", CLI_PATH)
        self.parser = self.cli.build_parser()

    def test_single_file_stdlib_contract_and_skill_md_word_limit(self):
        words = len(SKILL_MD_PATH.read_text(encoding="utf-8").split())
        self.assertLess(words, 500)

        tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split(".")[0])
        self.assertNotIn("teaminfo_mcp", imported_modules)
        self.assertNotIn("install", imported_modules)
        self.assertNotIn("requests", imported_modules)
        self.assertNotIn("django", imported_modules)

        for required_symbol in (
            "CLI_VERSION",
            "CLIError",
            "_save_config",
            "_open_request",
            "_scan_local_sync_tree",
            "_safe_local_sync_target",
            "_load_teaminfo_ignore_rules",
            "_is_ignored_by_rules",
            "_run_chunked_upload",
            "_cmd_sync",
            "build_parser",
            "main",
        ):
            self.assertTrue(hasattr(self.cli, required_symbol), required_symbol)

    def test_new_cli_subcommands_page_matches_share_archive_help_and_query_params(self):
        help_ze = self.parser.format_help()
        self.assertIn("page-matches", help_ze)
        self.assertIn("share", help_ze)

        # Verify zip-entries & zip-download parser help mention .tar.gz/.7z/.rar
        sub_actions = [a for a in self.parser._actions if a.dest == "command"]
        choices = sub_actions[0].choices
        self.assertIn(".tar.gz", choices["zip-entries"].format_help())
        self.assertIn(".7z", choices["zip-entries"].format_help())
        self.assertIn(".rar", choices["zip-entries"].format_help())
        self.assertIn(".tar.gz", choices["zip-download"].format_help())

        calls: list[dict] = []

        def _fake_api(**kwargs):
            calls.append(kwargs)
            path = kwargs["path"]
            if path.endswith("/preview/page-matches/"):
                return {
                    "material_id": 12,
                    "version_id": 34,
                    "query": "transformer",
                    "total_matched_pages": 1,
                    "matches": [{"page_number": 3, "score": 0.9, "snippet": "transformer block"}],
                }
            if path.endswith("/shares/"):
                if kwargs["method"] == "GET":
                    return {
                        "material_id": 12,
                        "links": [
                            {
                                "id": 7,
                                "token_prefix": "sh_1234",
                                "label": "lab",
                                "view_count": 1,
                                "max_views": 5,
                                "allow_download": False,
                                "is_revoked": False,
                                "expires_at": "2026-12-31T00:00:00Z",
                            }
                        ],
                    }
                return {"id": 8, "material_id": 12, "token_prefix": "sh_5678"}
            if path.endswith("/revoke/"):
                return {"id": 8, "material_id": 12, "is_revoked": True}
            return {"items": [], "nodes": []}

        fake_creds = {"base_url": "http://127.0.0.1:8000", "token": "ti_pat_00000000_x"}
        out_buf = io.StringIO()
        with (
            mock.patch.object(self.cli, "_resolve_credentials", return_value=fake_creds),
            mock.patch.object(self.cli, "_api_request_json", side_effect=_fake_api),
            mock.patch.object(sys, "stdout", out_buf),
        ):
            rc = self.cli.main(["page-matches", "12", "--q", "transformer", "--version-id", "34", "--table"])
            self.assertEqual(rc, 0)
            rc = self.cli.main(["share", "list", "12", "--table"])
            self.assertEqual(rc, 0)
            rc = self.cli.main(
                [
                    "share",
                    "create",
                    "12",
                    "--ttl-days",
                    "7",
                    "--max-views",
                    "5",
                    "--passcode",
                    "sec123",
                    "--no-download",
                    "--label",
                    "lab",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            rc = self.cli.main(["share", "revoke", "12", "8", "--json"])
            self.assertEqual(rc, 0)
            # Also verify query_items fix on search-passages / notifications / similar-materials / material-graph
            self.assertEqual(self.cli.main(["search-passages", "--q", "attention", "--json"]), 0)
            self.assertEqual(self.cli.main(["notifications", "--unread-only", "--json"]), 0)
            self.assertEqual(self.cli.main(["similar-materials", "12", "--limit", "3", "--json"]), 0)
            self.assertEqual(self.cli.main(["material-graph", "12", "--hops", "2", "--json"]), 0)

        self.assertEqual(calls[0]["path"], "/api/v1/materials/12/preview/page-matches/")
        self.assertEqual(calls[0]["query_items"], [("q", "transformer"), ("version_id", "34")])
        self.assertEqual(calls[1]["path"], "/api/v1/materials/12/shares/")
        self.assertEqual(calls[1]["method"], "GET")
        self.assertEqual(calls[2]["method"], "POST")
        self.assertEqual(
            calls[2]["json_body"],
            {
                "ttl_days": 7,
                "max_views": 5,
                "passcode": "sec123",
                "allow_download": False,
                "label": "lab",
            },
        )
        self.assertEqual(calls[3]["path"], "/api/v1/materials/12/shares/8/revoke/")
        self.assertEqual(calls[3]["method"], "POST")
        self.assertIn("sh_1234", out_buf.getvalue())
        self.assertIn("transformer block", out_buf.getvalue())


class TrackFSyncPushTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.cli = _load_mod("track_f_sync_push_cli", CLI_PATH)
        self.parser = self.cli.build_parser()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.local_dir = Path(self.tmp.name)

    def test_sync_push_defaults_manifest_ignore_and_watermark_skip(self):
        # Default --on-conflict must be 'fail'
        parsed_default = self.parser.parse_args(["sync", "push", str(self.local_dir), "--folder", "10"])
        self.assertEqual(parsed_default.on_conflict, "fail")

        # .teaminfo-sync-manifest.json ignored by both _is_ignored_by_rules and _scan_local_sync_tree
        self.assertTrue(self.cli._is_ignored_by_rules(".teaminfo-sync-manifest.json", is_dir=False, rules=[]))
        self.assertTrue(self.cli._is_ignored_by_rules("sub/.teaminfo-sync-manifest.json", is_dir=False, rules=[]))

        watermarked_bytes = b"watermarked-pdf-bytes"
        watermarked_sha = hashlib.sha256(watermarked_bytes).hexdigest()
        clean_server_sha = "a" * 64
        (self.local_dir / "paper.pdf").write_bytes(watermarked_bytes)
        self.cli._save_sync_manifest(
            self.local_dir,
            10,
            {
                "paper.pdf": {
                    "material_id": 55,
                    "version_id": 9,
                    "remote_sha256": clean_server_sha,
                    "downloaded_sha256": watermarked_sha,
                    "updated_at": "2026-12-01T00:00:00Z",
                }
            },
        )
        scanned = self.cli._scan_local_sync_tree(self.local_dir, [])
        self.assertEqual([fname for _d, fname, _p, _s in scanned], ["paper.pdf"])

        fake_tree = (
            1,
            {"id": 10, "name": "Root", "display_path": "Root"},
            {10: ()},
            {(): 10},
            [
                {
                    "id": 55,
                    "folder_id": 10,
                    "updated_at": "2026-12-01T00:00:00Z",
                    "version_token": "tok55",
                    "has_file": True,
                    "current_version": {"id": 9, "original_name": "paper.pdf", "sha256": clean_server_sha},
                }
            ],
        )
        emitted: dict = {}
        args = self.parser.parse_args(["sync", "push", str(self.local_dir), "--folder", "10", "--json"])
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(self.cli, "_api_request_json", return_value={"limits": {"max_upload_size": 1024}}),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, d: emitted.update(d)),
        ):
            rc = self.cli._cmd_sync(args)
        self.assertEqual(rc, 0)
        self.assertEqual(emitted["skipped"], [{"path": "paper.pdf", "material_id": 55, "reason": "manifest_unchanged"}])
        self.assertEqual(emitted["replaced"], [])

    def test_sync_push_confirm_public_concurrent_folder_409_and_auto_chunked_upload_and_replace(self):
        (self.local_dir / "sub").mkdir()
        new_large = self.local_dir / "sub" / "large_new.bin"
        new_large.write_bytes(b"N" * 200)
        rep_large = self.local_dir / "large_rep.bin"
        rep_large.write_bytes(b"R" * 200)
        small_new = self.local_dir / "small.txt"
        small_new.write_bytes(b"hi")

        fake_tree = (
            1,
            {"id": 10, "name": "Root", "display_path": "Root"},
            {10: ()},
            {(): 10},
            [
                {
                    "id": 77,
                    "folder_id": 10,
                    "updated_at": "2026-12-01T00:00:00Z",
                    "version_token": "tok77",
                    "has_file": True,
                    "current_version": {"id": 7, "original_name": "large_rep.bin", "sha256": "b" * 64},
                }
            ],
        )

        api_calls: list[tuple[str, str, dict | None]] = []

        def _fake_api(**kwargs):
            method = kwargs["method"]
            path = kwargs["path"]
            body = kwargs.get("json_body")
            api_calls.append((method, path, body))
            if path == "/api/v1/capabilities/":
                return {"limits": {"max_upload_size": 100}}
            if path == "/api/v1/projects/1/folders/" and method == "POST":
                raise self.cli.CLIError(self.cli.EXIT_CONFLICT, "VALIDATION_ERROR", "Folder already exists")
            if path == "/api/v1/projects/1/tree/" and method == "GET":
                return {
                    "tree": [
                        {
                            "id": 10,
                            "name": "Root",
                            "children": [{"id": 22, "name": "sub", "children": []}],
                        }
                    ]
                }
            if path == "/api/v1/materials/upload/":
                # Confirm confirm_public=true was included in multipart fields
                stream = kwargs["streaming_body"]
                raw_fields = stream._field_bytes.decode("utf-8")
                self.assertIn('name="confirm_public"', raw_fields)
                return {"items": [{"id": 301}]}
            if path == "/api/v1/uploads/chunked/init/":
                return {"upload_id": "u-1", "status": "active", "chunk_size": 500, "missing_chunks": [0]}
            if "/chunk/" in path:
                return {"upload_id": "u-1", "status": "active", "missing_chunks": []}
            if path.endswith("/complete/"):
                # Determine whether this was replace or new upload from prior init
                last_init = [c[2] for c in api_calls if c[1] == "/api/v1/uploads/chunked/init/"][-1]
                if last_init.get("material_id") == 77:
                    return {"material_id": 77, "version_number": 3}
                return {"material_id": 302, "version_number": 1}
            raise AssertionError(f"Unexpected API call: {method} {path}")

        emitted: dict = {}
        args = self.parser.parse_args(
            ["sync", "push", str(self.local_dir), "--folder", "10", "--confirm-public", "--json"]
        )
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(self.cli, "_api_request_json", side_effect=_fake_api),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, d: emitted.update(d)),
        ):
            rc = self.cli._cmd_sync(args)

        self.assertEqual(rc, 0)
        self.assertEqual(emitted["folders_created"], [{"path": "sub", "folder_id": 22, "existing": True}])
        self.assertEqual(
            sorted((x["path"], x["material_id"]) for x in emitted["uploaded"]),
            [("small.txt", 301), ("sub/large_new.bin", 302)],
        )
        self.assertEqual(emitted["replaced"], [{"path": "large_rep.bin", "material_id": 77, "version_number": 3}])

        init_payloads = [c[2] for c in api_calls if c[1] == "/api/v1/uploads/chunked/init/"]
        self.assertEqual(len(init_payloads), 2)
        rep_init = next(p for p in init_payloads if p.get("material_id") == 77)
        self.assertNotIn("folder_id", rep_init)
        self.assertTrue(rep_init.get("confirm_public"))
        self.assertEqual(rep_init["metadata"]["expected_updated_at"], "tok77")
        new_init = next(p for p in init_payloads if p.get("folder_id") == 22)
        self.assertNotIn("material_id", new_init)
        self.assertTrue(new_init.get("confirm_public"))

    def test_sync_push_chunked_replace_409_conflict_policies(self):
        rep_large = self.local_dir / "big.bin"
        rep_large.write_bytes(b"Z" * 150)
        fake_tree = (
            1,
            {"id": 10, "name": "Root", "display_path": "Root"},
            {10: ()},
            {(): 10},
            [
                {
                    "id": 88,
                    "folder_id": 10,
                    "updated_at": "2026-12-01T00:00:00Z",
                    "version_token": "tok_old",
                    "has_file": True,
                    "current_version": {"id": 1, "original_name": "big.bin", "sha256": "c" * 64},
                }
            ],
        )

        # 1) --on-conflict fail (default) raises on 409 from chunked complete
        def _conflict_api(**kwargs):
            path = kwargs["path"]
            if path == "/api/v1/capabilities/":
                return {"limits": {"max_upload_size": 50}}
            if path == "/api/v1/uploads/chunked/init/":
                return {"upload_id": "u-409", "status": "active", "chunk_size": 500, "missing_chunks": []}
            if path.endswith("/complete/"):
                raise self.cli.CLIError(self.cli.EXIT_CONFLICT, "CONFLICT_OPTIMISTIC_LOCK", "stale")
            raise AssertionError(path)

        args_fail = self.parser.parse_args(["sync", "push", str(self.local_dir), "--folder", "10", "--json"])
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(self.cli, "_api_request_json", side_effect=_conflict_api),
        ):
            with self.assertRaises(self.cli.CLIError) as ctx:
                self.cli._cmd_sync(args_fail)
            self.assertEqual(ctx.exception.code, "CONFLICT_OPTIMISTIC_LOCK")

        # 2) --on-conflict skip skips cleanly
        emitted_skip: dict = {}
        args_skip = self.parser.parse_args(
            ["sync", "push", str(self.local_dir), "--folder", "10", "--on-conflict", "skip", "--json"]
        )
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(self.cli, "_api_request_json", side_effect=_conflict_api),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, d: emitted_skip.update(d)),
        ):
            self.assertEqual(self.cli._cmd_sync(args_skip), 0)
        self.assertEqual(
            emitted_skip["skipped"], [{"path": "big.bin", "material_id": 88, "reason": "conflict_skipped"}]
        )

        # 3) --on-conflict retry fetches latest token and succeeds on second attempt
        retry_calls = {"complete": 0}

        def _retry_api(**kwargs):
            path = kwargs["path"]
            if path == "/api/v1/capabilities/":
                return {"limits": {"max_upload_size": 50}}
            if path == "/api/v1/uploads/chunked/init/":
                tok = kwargs["json_body"]["metadata"]["expected_updated_at"]
                return {"upload_id": f"u-{tok}", "status": "active", "chunk_size": 500, "missing_chunks": []}
            if path.endswith("/complete/"):
                retry_calls["complete"] += 1
                if retry_calls["complete"] == 1:
                    raise self.cli.CLIError(self.cli.EXIT_CONFLICT, "CONFLICT_OPTIMISTIC_LOCK", "stale")
                return {"material_id": 88, "version_number": 4}
            if path == "/api/v1/materials/88/":
                return {"id": 88, "version_token": "tok_new", "current_version": {"sha256": "d" * 64}}
            raise AssertionError(path)

        emitted_retry: dict = {}
        args_retry = self.parser.parse_args(
            ["sync", "push", str(self.local_dir), "--folder", "10", "--on-conflict", "retry", "--json"]
        )
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(self.cli, "_api_request_json", side_effect=_retry_api),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, d: emitted_retry.update(d)),
            mock.patch.object(self.cli.time, "sleep"),
        ):
            self.assertEqual(self.cli._cmd_sync(args_retry), 0)
        self.assertEqual(emitted_retry["replaced"], [{"path": "big.bin", "material_id": 88, "version_number": 4}])


class TrackFSyncPullTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.cli = _load_mod("track_f_sync_pull_cli", CLI_PATH)
        self.parser = self.cli.build_parser()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.local_dir = Path(self.tmp.name)

    def test_sync_pull_conflict_modes_manifest_watermark_and_integrity_checks(self):
        parsed_default = self.parser.parse_args(["sync", "pull", "10", str(self.local_dir)])
        self.assertEqual(parsed_default.on_conflict, "skip")

        remote_bytes = b"clean-server-pdf"
        remote_sha = hashlib.sha256(remote_bytes).hexdigest()
        wm_bytes = b"watermarked-pdf-stream"
        wm_sha = hashlib.sha256(wm_bytes).hexdigest()

        fake_tree = (
            1,
            {"id": 10, "name": "Root", "display_path": "Root"},
            {10: ()},
            {(): 10},
            [
                {
                    "id": 91,
                    "folder_id": 10,
                    "updated_at": "2026-12-01T00:00:00Z",
                    "has_file": True,
                    "current_version": {"id": 11, "original_name": "secret.pdf", "sha256": remote_sha},
                }
            ],
        )

        # 1) Initial pull with X-Watermark-Applied: 1 succeeds despite downloaded_sha != remote_sha and writes manifest v1
        emitted1: dict = {}
        args1 = self.parser.parse_args(["sync", "pull", "10", str(self.local_dir), "--json"])
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(
                self.cli,
                "_open_request",
                return_value=_FakeDownloadResponse(
                    [wm_bytes],
                    headers={"Content-Length": str(len(wm_bytes)), "X-Watermark-Applied": "1"},
                ),
            ),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, d: emitted1.update(d)),
        ):
            self.assertEqual(self.cli._cmd_sync(args1), 0)

        self.assertEqual(emitted1["downloaded"], [{"path": "secret.pdf", "material_id": 91}])
        manifest = json.loads((self.local_dir / ".teaminfo-sync-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(manifest["folder_id"], 10)
        self.assertEqual(manifest["entries"]["secret.pdf"]["remote_sha256"], remote_sha)
        self.assertEqual(manifest["entries"]["secret.pdf"]["downloaded_sha256"], wm_sha)

        # 2) Second pull skips as manifest_unchanged without calling _open_request
        emitted2: dict = {}
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(self.cli, "_open_request", side_effect=AssertionError("should not download")),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, d: emitted2.update(d)),
        ):
            self.assertEqual(self.cli._cmd_sync(args1), 0)
        self.assertEqual(
            emitted2["skipped"], [{"path": "secret.pdf", "material_id": 91, "reason": "manifest_unchanged"}]
        )

        # 3) Remote updates to v12 while local is unmodified -> auto-downloads new version;
        #    also verify X-TeamInfo-Watermarked: 1 header works too
        v12_bytes = b"remote-v12-watermarked"
        v12_clean_sha = "e" * 64
        fake_tree_v12 = (
            1,
            {"id": 10, "name": "Root", "display_path": "Root"},
            {10: ()},
            {(): 10},
            [
                {
                    "id": 91,
                    "folder_id": 10,
                    "updated_at": "2026-12-02T00:00:00Z",
                    "has_file": True,
                    "current_version": {"id": 12, "original_name": "secret.pdf", "sha256": v12_clean_sha},
                }
            ],
        )
        emitted3: dict = {}
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree_v12),
            mock.patch.object(
                self.cli,
                "_open_request",
                return_value=_FakeDownloadResponse(
                    [v12_bytes],
                    headers={"Content-Length": str(len(v12_bytes)), "X-TeamInfo-Watermarked": "1"},
                ),
            ),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, d: emitted3.update(d)),
        ):
            self.assertEqual(self.cli._cmd_sync(args1), 0)
        self.assertEqual((self.local_dir / "secret.pdf").read_bytes(), v12_bytes)

        # 4) Researcher edits local file -> --on-conflict skip skips; backup saves .conflict-* and writes new; overwrite replaces
        (self.local_dir / "secret.pdf").write_bytes(b"researcher-local-edits")
        emitted_skip: dict = {}
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(self.cli, "_open_request", side_effect=AssertionError("should not download")),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, d: emitted_skip.update(d)),
        ):
            self.assertEqual(self.cli._cmd_sync(args1), 0)
        self.assertEqual(
            emitted_skip["skipped"], [{"path": "secret.pdf", "material_id": 91, "reason": "local_modified"}]
        )
        self.assertEqual((self.local_dir / "secret.pdf").read_bytes(), b"researcher-local-edits")

        # backup mode
        emitted_bak: dict = {}
        args_bak = self.parser.parse_args(
            ["sync", "pull", "10", str(self.local_dir), "--on-conflict", "backup", "--json"]
        )
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(
                self.cli,
                "_open_request",
                return_value=_FakeDownloadResponse([remote_bytes], headers={"Content-Length": str(len(remote_bytes))}),
            ),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, d: emitted_bak.update(d)),
        ):
            self.assertEqual(self.cli._cmd_sync(args_bak), 0)
        backed_up_to = Path(emitted_bak["downloaded"][0]["backed_up_to"])
        self.assertTrue(backed_up_to.exists())
        self.assertIn(".conflict-", backed_up_to.name)
        self.assertEqual(backed_up_to.read_bytes(), b"researcher-local-edits")
        self.assertEqual((self.local_dir / "secret.pdf").read_bytes(), remote_bytes)

        # overwrite mode + Content-Length truncation & SHA mismatch leave target untouched
        (self.local_dir / "secret.pdf").write_bytes(b"keep-intact-on-error")
        args_ow = self.parser.parse_args(
            ["sync", "pull", "10", str(self.local_dir), "--on-conflict", "overwrite", "--json"]
        )
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(
                self.cli,
                "_open_request",
                return_value=_FakeDownloadResponse([b"short"], headers={"Content-Length": "99"}),
            ),
        ):
            with self.assertRaises(self.cli.CLIError) as cl_err:
                self.cli._cmd_sync(args_ow)
            self.assertEqual(cl_err.exception.code, "DOWNLOAD_INCOMPLETE")
        self.assertEqual((self.local_dir / "secret.pdf").read_bytes(), b"keep-intact-on-error")

        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(
                self.cli,
                "_open_request",
                return_value=_FakeDownloadResponse([b"corrupt"], headers={"Content-Length": "7"}),
            ),
        ):
            with self.assertRaises(self.cli.CLIError) as sha_err:
                self.cli._cmd_sync(args_ow)
            self.assertEqual(sha_err.exception.code, "CHECKSUM_MISMATCH")
        self.assertEqual((self.local_dir / "secret.pdf").read_bytes(), b"keep-intact-on-error")

        # Valid overwrite succeeds
        with (
            mock.patch.object(
                self.cli, "_resolve_credentials", return_value={"base_url": "http://127.0.0.1:9", "token": "t"}
            ),
            mock.patch.object(self.cli, "_discover_folder_tree_and_materials", return_value=fake_tree),
            mock.patch.object(
                self.cli,
                "_open_request",
                return_value=_FakeDownloadResponse([remote_bytes], headers={"Content-Length": str(len(remote_bytes))}),
            ),
            mock.patch.object(self.cli, "_emit_output", side_effect=lambda _a, _c, _d: None),
        ):
            self.assertEqual(self.cli._cmd_sync(args_ow), 0)
        self.assertEqual((self.local_dir / "secret.pdf").read_bytes(), remote_bytes)


class TrackFMcpUpgradeTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.mcp = _load_mod("track_f_teaminfo_mcp", MCP_PATH)

    def test_profiles_tools_filtering_annotations_and_new_parity_tools(self):
        self.assertEqual(len(self.mcp.TOOL_SPECS), 88)
        for new_tool in (
            "teaminfo_share_list",
            "teaminfo_share_create",
            "teaminfo_share_revoke",
            "teaminfo_preview_page_matches",
        ):
            self.assertIn(new_tool, self.mcp.TOOL_SPECS)
            schema = self.mcp.TOOL_SPECS[new_tool]["inputSchema"]
            self.assertFalse(schema.get("additionalProperties", True))
            for forbidden in ("token", "cookie", "hard_purge"):
                self.assertNotIn(forbidden, schema.get("properties", {}))

        # Every tool has valid annotations with openWorldHint=False
        for tdef in self.mcp.TOOL_DEFINITIONS:
            ann = tdef.get("annotations")
            self.assertIsInstance(ann, dict, tdef["name"])
            self.assertIs(ann["openWorldHint"], False, tdef["name"])
            for k in ("readOnlyHint", "destructiveHint", "idempotentHint"):
                self.assertIsInstance(ann[k], bool, f"{tdef['name']}.{k}")

        # Read profile tools are all readOnlyHint=True and exclude write tools
        read_tools = self.mcp._resolve_active_tool_names(profile="read")
        self.assertLess(len(read_tools), len(self.mcp.TOOL_SPECS))
        for name in read_tools:
            self.assertTrue(self.mcp.TOOL_SPECS[name]["annotations"]["readOnlyHint"], name)
        self.assertNotIn("teaminfo_upload", read_tools)
        self.assertNotIn("teaminfo_share_create", read_tools)
        self.assertIn("teaminfo_share_list", read_tools)
        self.assertIn("teaminfo_preview_page_matches", read_tools)

        # Every tool belongs to at least one curated profile
        union = self.mcp.TOOL_PROFILES["research"] | self.mcp.TOOL_PROFILES["collab"] | self.mcp.TOOL_PROFILES["admin"]
        self.assertEqual(union, set(self.mcp.TOOL_SPECS.keys()))

        # --profile read via subprocess exits 0 and exposes only read tools; unknown --tools exits 2
        reqs = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
        proc_read = subprocess.run(
            [sys.executable, str(MCP_PATH), "--profile", "read"],
            input=reqs,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        tools_read = json.loads(proc_read.stdout.splitlines()[0])["result"]["tools"]
        self.assertEqual({t["name"] for t in tools_read}, set(read_tools))

        proc_bad = subprocess.run(
            [sys.executable, str(MCP_PATH), "--tools", "teaminfo_whoami,nonexistent_tool"],
            input="",
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc_bad.returncode, 2)

        # --tools narrows active tools & blocks non-listed tools in tools/call
        narrow_tools = self.mcp._resolve_active_tool_names(
            profile="all", tools_csv="teaminfo_whoami,teaminfo_share_list"
        )
        self.assertEqual(narrow_tools, {"teaminfo_whoami", "teaminfo_share_list"})
        blocked_call = self.mcp.handle_jsonrpc_line(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "teaminfo_search", "arguments": {}},
                }
            ),
            allowed_tools=narrow_tools,
        )
        self.assertEqual(blocked_call["error"]["code"], -32602)

    def test_protocol_negotiation_resources_prompts_and_pat_scrubbing(self):
        # Protocol negotiation
        for req_ver, expected_ver in [
            ("2025-06-18", "2025-06-18"),
            ("2025-03-26", "2025-03-26"),
            ("2024-11-05", "2024-11-05"),
            ("2099-01-01", "2025-06-18"),
            (None, "2024-11-05"),
        ]:
            params = {} if req_ver is None else {"protocolVersion": req_ver}
            resp = self.mcp.handle_jsonrpc_line(
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params})
            )
            self.assertEqual(resp["result"]["protocolVersion"], expected_ver)
            self.assertEqual(set(resp["result"]["capabilities"].keys()), {"tools", "resources", "prompts"})

        # resources/templates/list
        tpl_resp = self.mcp.handle_jsonrpc_line(
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "resources/templates/list"})
        )
        tpls = tpl_resp["result"]["resourceTemplates"]
        self.assertEqual(
            [t["uriTemplate"] for t in tpls],
            ["teaminfo://materials/{id}", "teaminfo://materials/{id}/text"],
        )

        # resources/list when unconfigured returns [] gracefully
        with mock.patch.object(self.mcp, "_exec_cli", return_value=(3, "", '{"error":{"code":"CREDENTIALS_MISSING"}}')):
            res_empty = self.mcp.handle_jsonrpc_line(
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
            )
            self.assertEqual(res_empty["result"], {"resources": []})

        # resources/list configured + ti_pat_ scrubbing
        secret = "ti_pat_12345678_secretvalue"
        recent_json = json.dumps(
            {
                "personal_items": [{"material": {"id": 10, "title": f"Paper {secret}"}}],
                "team_accesses": [{"material": {"id": 10, "title": "Dup"}}],
                "team_updates": [{"id": 11, "title": "Update Paper"}],
            }
        )
        with mock.patch.object(self.mcp, "_exec_cli", return_value=(0, recent_json, "")):
            res_list = self.mcp.handle_jsonrpc_line(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "resources/list"}))
            items = res_list["result"]["resources"]
            self.assertEqual([i["uri"] for i in items], ["teaminfo://materials/10", "teaminfo://materials/11"])
            self.assertNotIn(secret, items[0]["name"])
            self.assertIn("ti_pat_[REDACTED]", items[0]["name"])

        # resources/read metadata, text, invalid URI (-32602), missing (-32002)
        bad_uri = self.mcp.handle_jsonrpc_line(
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "file:///etc/passwd"}})
        )
        self.assertEqual(bad_uri["error"]["code"], -32602)

        with mock.patch.object(
            self.mcp,
            "_exec_cli",
            return_value=(4, "", f'{{"error":{{"code":"NOT_FOUND","message":"missing {secret}"}}}}'),
        ):
            not_found = self.mcp.handle_jsonrpc_line(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "resources/read",
                        "params": {"uri": "teaminfo://materials/999"},
                    }
                )
            )
            self.assertEqual(not_found["error"]["code"], -32002)
            self.assertNotIn(secret, not_found["error"]["message"])

        with mock.patch.object(self.mcp, "_exec_cli", return_value=(0, json.dumps({"text": f"hello {secret}"}), "")):
            txt_read = self.mcp.handle_jsonrpc_line(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "resources/read",
                        "params": {"uri": "teaminfo://materials/10/text"},
                    }
                )
            )
            contents = txt_read["result"]["contents"]
            self.assertEqual(contents[0]["mimeType"], "text/plain")
            self.assertEqual(contents[0]["text"], "hello ti_pat_[REDACTED]")

        # prompts/list and prompts/get
        plist = self.mcp.handle_jsonrpc_line(json.dumps({"jsonrpc": "2.0", "id": 8, "method": "prompts/list"}))
        pnames = [p["name"] for p in plist["result"]["prompts"]]
        self.assertEqual(pnames, ["literature-review", "citation-compile", "paper-triage", "sync-preflight"])

        for pname, pargs in [
            ("literature-review", {"topic": f"rag {secret}"}),
            ("citation-compile", {"query": "2026", "format": "bibtex"}),
            ("paper-triage", {"material_id": "42"}),
            ("sync-preflight", {"direction": "pull", "folder_id": "10", "local_dir": "/tmp/x"}),
        ]:
            pget = self.mcp.handle_jsonrpc_line(
                json.dumps(
                    {"jsonrpc": "2.0", "id": 9, "method": "prompts/get", "params": {"name": pname, "arguments": pargs}}
                )
            )
            msg_text = pget["result"]["messages"][0]["content"]["text"]
            self.assertNotIn(secret, msg_text)
            self.assertIn("ti_pat_", msg_text)

        bad_prompt = self.mcp.handle_jsonrpc_line(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "prompts/get",
                    "params": {"name": "paper-triage", "arguments": {}},
                }
            )
        )
        self.assertEqual(bad_prompt["error"]["code"], -32602)

    def test_inprocess_dispatch_binary_buffer_timeout_and_subprocess_fallback(self):
        # 1) In-process dispatch does NOT invoke subprocess.run, forwards --timeout, supports .buffer binary writes, and restores sys streams
        cli_mod = self.mcp._get_cli_module()
        orig_stdin, orig_stdout, orig_stderr = sys.stdin, sys.stdout, sys.stderr

        def _fake_cli_main(argv: list[str]) -> int:
            self.assertIn("--json", argv)
            self.assertIn("--timeout=12.5", argv)
            # Verify .buffer exists and supports binary writes alongside text writes
            sys.stdout.buffer.write(b'{"ok":true,"tok":"ti_pat_deadbeef_secret"}')
            return 0

        with (
            mock.patch.dict(os.environ, {"TEAMINFO_MCP_TIMEOUT": "12.5"}, clear=False),
            mock.patch.object(cli_mod, "main", side_effect=_fake_cli_main) as mock_main,
        ):
            res = self.mcp._call_tool("teaminfo_whoami", {})

        self.assertIs(sys.stdin, orig_stdin)
        self.assertIs(sys.stdout, orig_stdout)
        self.assertIs(sys.stderr, orig_stderr)
        mock_main.assert_called_once()
        self.assertFalse(res["isError"])
        self.assertIn("ti_pat_[REDACTED]", res["content"][0]["text"])
        self.assertNotIn("ti_pat_deadbeef_secret", res["content"][0]["text"])

        # 2) TEAMINFO_MCP_SUBPROCESS=1 forces subprocess mode
        self.assertFalse(self.mcp._should_use_subprocess(False))
        with mock.patch.dict(os.environ, {"TEAMINFO_MCP_SUBPROCESS": "1"}, clear=False):
            self.assertTrue(self.mcp._should_use_subprocess(False))

        # 3) Monkeypatching mcp.subprocess.run automatically routes to subprocess.run
        with mock.patch.object(
            self.mcp.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout='{"via":"subprocess"}', stderr=""),
        ) as mock_sub:
            res_sub = self.mcp._call_tool("teaminfo_whoami", {})
        mock_sub.assert_called_once()
        self.assertEqual(json.loads(res_sub["content"][0]["text"]), {"via": "subprocess"})
