#!/usr/bin/env python3
"""Zero-dependency MCP stdio adapter (JSON-RPC 2.0) delegating strictly to teaminfo_cli.py."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

CLI_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"
CLI_PATH = Path(__file__).resolve().with_name("teaminfo_cli.py")
PAT_LITERAL_RE = re.compile(r"ti_pat_[A-Za-z0-9_\-\u0080-\uffff]+")
_DEFAULT_MCP_TIMEOUT = 120.0


def _scrub_pat_literals(value: Any) -> Any:
    if isinstance(value, str):
        return PAT_LITERAL_RE.sub("ti_pat_[REDACTED]", value)
    if isinstance(value, list):
        return [_scrub_pat_literals(item) for item in value]
    if isinstance(value, tuple):
        return [_scrub_pat_literals(item) for item in value]
    if isinstance(value, dict):
        return {_scrub_pat_literals(k): _scrub_pat_literals(v) for k, v in value.items()}
    return value


def _str_list_arg(flag: str, value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [f"{flag}={item}" for item in value]
    return [f"{flag}={value}"]


def _csv_int_arg(flag: str, value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        if not value:
            return []
        return [f"{flag}={','.join(str(int(v)) for v in value)}"]
    return [f"{flag}={int(value)}"]


def _build_search_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli: list[str] = ["search"]
    str_flags = (
        ("q", "--q"),
        ("record_type", "--record-type"),
        ("type", "--type"),
        ("after", "--after"),
        ("before", "--before"),
        ("document_after", "--document-after"),
        ("document_before", "--document-before"),
        ("author", "--author"),
        ("author_role", "--author-role"),
        ("journal", "--journal"),
        ("volume", "--volume"),
        ("issue", "--issue"),
        ("doi", "--doi"),
        ("status", "--status"),
        ("sort", "--sort"),
        ("fields", "--fields"),
    )
    int_flags = (
        ("group", "--group"),
        ("folder", "--folder"),
        ("category", "--category"),
        ("collection", "--collection"),
        ("uploader", "--uploader"),
        ("year", "--year"),
        ("page", "--page"),
        ("page_size", "--page-size"),
    )
    for key, flag in str_flags:
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    for key, flag in int_flags:
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    if args.get("no_recursive"):
        cli.append("--no-recursive")
    if args.get("starred") is True:
        cli.append("--starred")
    elif args.get("starred") is False:
        cli.append("--no-starred")
    if args.get("has_file") is True:
        cli.append("--has-file")
    elif args.get("has_file") is False:
        cli.append("--no-has-file")
    for tag in args.get("tag") or []:
        cli.append(f"--tag={tag}")
    return cli, None


def _build_get_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["get"]
    if args.get("ann_version") is not None:
        cli.append(f"--ann-version={int(args['ann_version'])}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_read_text_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["text"]
    if args.get("offset") is not None:
        cli.append(f"--offset={int(args['offset'])}")
    if args.get("limit") is not None:
        cli.append(f"--limit={int(args['limit'])}")
    if args.get("version_id") is not None:
        cli.append(f"--version-id={int(args['version_id'])}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_list_tree_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["tree"]
    if args.get("folder_id") is not None:
        cli.append(f"--folder-id={int(args['folder_id'])}")
    cli.extend(["--", str(int(args["group_id"]))])
    return cli, None


def _build_cite_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["cite"]
    cli.extend(_csv_int_arg("--ids", args.get("ids")))
    for key, flag in (
        ("format", "--format"),
        ("author", "--author"),
        ("author_role", "--author-role"),
        ("journal", "--journal"),
        ("q", "--q"),
        ("fields", "--fields"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    for key, flag in (("year", "--year"), ("group", "--group"), ("page", "--page"), ("page_size", "--page-size")):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    return cli, None


def _build_recent_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["recent"]
    for key, flag in (("tab", "--tab"), ("fields", "--fields")):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    for key, flag in (("limit", "--limit"), ("page", "--page"), ("page_size", "--page-size")):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    return cli, None


def _build_starred_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["starred"]
    for key, flag in (("q", "--q"), ("fields", "--fields")):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    for key, flag in (("page", "--page"), ("page_size", "--page-size")):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    return cli, None


def _build_check_hash_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    paths = list(args.get("paths") or [])
    sha256_vals = list(args.get("sha256") or [])
    if not paths and not sha256_vals:
        raise ValueError("Provide at least one path or sha256 digest.")
    cli = ["check-hash"]
    for digest in sha256_vals:
        cli.append(f"--sha256={digest}")
    if paths:
        cli.append("--")
        cli.extend(str(p) for p in paths)
    return cli, None


def _build_upload_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    paths = list(args.get("paths") or [])
    if not paths:
        raise ValueError("paths must be a non-empty list.")
    cli = ["upload"]
    dry_run = True if args.get("dry_run") is None else bool(args.get("dry_run"))
    if dry_run:
        cli.append("--dry-run")
    if args.get("allow_duplicate"):
        cli.append("--allow-duplicate")
    if args.get("confirm_public"):
        cli.append("--confirm-public")
    cli.extend(_csv_int_arg("--group", args.get("group_ids")))
    cli.extend(_csv_int_arg("--collection", args.get("collection_ids")))
    for key, flag in (
        ("folder_id", "--folder"),
        ("category_id", "--category"),
        ("journal_id", "--journal-id"),
        ("year", "--year"),
        ("month", "--month"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    for key, flag in (
        ("record_type", "--record-type"),
        ("title", "--title"),
        ("description", "--description"),
        ("tags", "--tags"),
        ("document_date", "--document-date"),
        ("change_note", "--change-note"),
        ("version_label", "--version-label"),
        ("extra_metadata_json", "--extra-metadata-json"),
        ("authors", "--authors"),
        ("author_role", "--author-role"),
        ("corresponding_authors", "--corresponding-authors"),
        ("journal_name", "--journal-name"),
        ("pub_date", "--pub-date"),
        ("volume", "--volume"),
        ("issue", "--issue"),
        ("pages", "--pages"),
        ("doi", "--doi"),
        ("pub_url", "--pub-url"),
        ("bibtex_raw", "--bibtex-raw"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    if args.get("preserve_tree"):
        cli.append("--preserve-tree")
    cli.extend(_str_list_arg("--relative-path", args.get("relative_paths")))
    cli.append("--")
    cli.extend(str(p) for p in paths)
    return cli, None


def _build_update_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["update", f"--expected-updated-at={args['expected_updated_at']}"]
    for key, flag in (
        ("title", "--title"),
        ("description", "--description"),
        ("tags", "--tags"),
        ("record_type", "--record-type"),
        ("document_date", "--document-date"),
        ("publication_json", "--publication-json"),
        ("extra_metadata_json", "--extra-metadata-json"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    if args.get("category_id") is not None:
        cli.append(f"--category={int(args['category_id'])}")
    if args.get("clear_category"):
        cli.append("--clear-category")
    if args.get("clear_document_date"):
        cli.append("--clear-document-date")
    cli.extend(_csv_int_arg("--group", args.get("group_ids")))
    cli.extend(_csv_int_arg("--collection", args.get("collection_ids")))
    if args.get("clear_collections"):
        cli.append("--clear-collections")
    if args.get("confirm_public"):
        cli.append("--confirm-public")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_organize_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["organize"]
    cli.extend(_csv_int_arg("--ids", args.get("ids")))
    if args.get("expected_updated_at") is not None:
        cli.append(f"--expected-updated-at={args['expected_updated_at']}")
    if args.get("folder_id") is not None:
        cli.append(f"--folder={int(args['folder_id'])}")
    if args.get("category_id") is not None:
        cli.append(f"--category={int(args['category_id'])}")
    if args.get("clear_category"):
        cli.append("--clear-category")
    cli.extend(_csv_int_arg("--add-groups", args.get("add_groups")))
    cli.extend(_csv_int_arg("--remove-groups", args.get("remove_groups")))
    cli.extend(_csv_int_arg("--set-groups", args.get("set_groups")))
    cli.extend(_csv_int_arg("--add-collections", args.get("add_collections")))
    cli.extend(_csv_int_arg("--remove-collections", args.get("remove_collections")))
    cli.extend(_str_list_arg("--add-tags", args.get("add_tags")))
    cli.extend(_str_list_arg("--remove-tags", args.get("remove_tags")))
    cli.extend(_str_list_arg("--set-tags", args.get("set_tags")))
    if args.get("tags_mode") is not None:
        cli.append(f"--tags-mode={args['tags_mode']}")
    cli.extend(_str_list_arg("--tags", args.get("tags")))
    if args.get("record_type") is not None:
        cli.append(f"--record-type={args['record_type']}")
    if args.get("clear_document_date"):
        cli.append("--clear-document-date")
    elif args.get("document_date") is not None:
        cli.append(f"--document-date={args['document_date']}")
    dry_run = True if args.get("dry_run") is None else bool(args.get("dry_run"))
    if dry_run:
        cli.append("--dry-run")
    if args.get("authorization_confirmed"):
        cli.append("--confirm-cross-group")
    if args.get("confirm_public"):
        cli.append("--confirm-public")
    return cli, None


def _build_bib_import_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    source = args.get("source")
    bibtex = args.get("bibtex")
    if not source and not bibtex:
        raise ValueError("Provide either 'source' or 'bibtex'.")
    if source and bibtex:
        raise ValueError("Provide either 'source' or 'bibtex', not both.")
    cli = ["bib-import"]
    dry_run = True if args.get("dry_run") is None else bool(args.get("dry_run"))
    if dry_run:
        cli.append("--dry-run")
    cli.extend(_csv_int_arg("--group", args.get("group_ids")))
    if args.get("category_id") is not None:
        cli.append(f"--category={int(args['category_id'])}")
    cli.extend(_csv_int_arg("--collection", args.get("collection_ids")))
    if args.get("skip_duplicates") is False:
        cli.append("--no-skip-duplicates")
    cli.extend(_csv_int_arg("--selected-indices", args.get("selected_indices")))
    if args.get("confirm_public"):
        cli.append("--confirm-public")
    for key, flag in (
        ("author_role", "--author-role"),
        ("corresponding_authors", "--corresponding-authors"),
        ("journal_abbreviation", "--journal-abbreviation"),
        ("entry_overrides_json", "--entry-overrides-json"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    if bibtex is not None:
        cli.append("--bibtex-stdin")
        return cli, str(bibtex)
    cli.extend(["--", str(source)])
    return cli, None


def _build_annotate_add_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["annotate", "add"]
    if args.get("version_id") is not None:
        cli.append(f"--version-id={int(args['version_id'])}")
    if args.get("version_number") is not None:
        cli.append(f"--version-number={int(args['version_number'])}")
    cli.extend(["--", str(int(args["material_id"])), str(args["body"])])
    return cli, None


def _build_relate_add_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["relate", "add"]
    if args.get("relation_type") is not None:
        cli.append(f"--type={args['relation_type']}")
    cli.extend(["--", str(int(args["material_id"])), str(int(args["target_material_id"]))])
    return cli, None


def _build_soft_delete_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["delete"]
    if args.get("expected_updated_at") is not None:
        cli.append(f"--expected-updated-at={args['expected_updated_at']}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_restore_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["restore", "--", str(int(args["material_id"]))], None


def _build_download_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    output = args.get("output")
    if output == "-":
        raise ValueError("output cannot be '-' in MCP mode; provide a file path.")
    cli = ["download"]
    if output is not None:
        cli.append(f"--output={output}")
    if args.get("version_id") is not None:
        cli.append(f"--version-id={int(args['version_id'])}")
    if args.get("force"):
        cli.append("--force")
    if args.get("range") is not None:
        cli.append(f"--range={args['range']}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_star_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["star", "--", str(int(args["material_id"]))], None


def _build_unstar_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["unstar", "--", str(int(args["material_id"]))], None


def _build_folder_create_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["folder", "create"]
    if args.get("parent_id") is not None:
        cli.append(f"--parent-id={int(args['parent_id'])}")
    if args.get("description") is not None:
        cli.append(f"--description={args['description']}")
    cli.extend(["--", str(int(args["group_id"])), str(args["name"])])
    return cli, None


def _build_folder_rename_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["folder", "rename", f"--expected-updated-at={args['expected_updated_at']}"]
    if args.get("description") is not None:
        cli.append(f"--description={args['description']}")
    cli.extend(["--", str(int(args["folder_id"])), str(args["name"])])
    return cli, None


def _build_folder_move_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    to_root = bool(args.get("to_root"))
    parent_id = args.get("parent_id")
    if not to_root and parent_id is None:
        raise ValueError("Provide parent_id or to_root=true.")
    if to_root and parent_id is not None:
        raise ValueError("Specify either parent_id or to_root=true, not both.")
    cli = ["folder", "move", f"--expected-updated-at={args['expected_updated_at']}"]
    if to_root:
        cli.append("--to-root")
    elif parent_id is not None:
        cli.append(f"--parent-id={int(parent_id)}")
    if args.get("authorization_confirmed"):
        cli.append("--confirm-cross-group")
    cli.extend(["--", str(int(args["folder_id"]))])
    return cli, None


def _build_folder_delete_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["folder", "delete", "--", str(int(args["folder_id"]))], None


def _build_folder_restore_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["folder", "restore"]
    if args.get("to_root"):
        cli.append("--to-root")
    elif args.get("parent_id") is not None:
        cli.append(f"--parent-id={int(args['parent_id'])}")
    if args.get("name") is not None:
        cli.append(f"--name={args['name']}")
    cli.extend(["--", str(int(args["folder_id"]))])
    return cli, None


def _build_folder_download_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    output = args.get("output")
    if output == "-":
        raise ValueError("output cannot be '-' in MCP mode; provide a file path.")
    cli = ["folder", "download"]
    if output is not None:
        cli.append(f"--output={output}")
    if args.get("force"):
        cli.append("--force")
    cli.extend(["--", str(int(args["folder_id"]))])
    return cli, None


def _build_version_replace_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["replace", f"--expected-updated-at={args['expected_updated_at']}"]
    if args.get("change_note") is not None:
        cli.append(f"--change-note={args['change_note']}")
    if args.get("version_label") is not None:
        cli.append(f"--version-label={args['version_label']}")
    cli.extend(["--", str(int(args["material_id"])), str(args["file"])])
    return cli, None


def _build_version_restore_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["version-restore", f"--expected-updated-at={args['expected_updated_at']}"]
    if args.get("change_note") is not None:
        cli.append(f"--change-note={args['change_note']}")
    if args.get("version_label") is not None:
        cli.append(f"--version-label={args['version_label']}")
    cli.extend(["--", str(int(args["material_id"])), str(int(args["version_id"]))])
    return cli, None


def _build_version_retry_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["version-retry", "--", str(int(args["material_id"])), str(int(args["version_id"]))], None


def _build_batch_status_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["batch-status", "--", str(int(args["batch_id"]))], None


def _build_deleted_list_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["deleted-list"]
    for key, flag in (("q", "--q"), ("fields", "--fields")):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    for key, flag in (("page", "--page"), ("page_size", "--page-size")):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    return cli, None


def _build_annotate_delete_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["annotate", "delete", "--", str(int(args["annotation_id"]))], None


def _build_relate_delete_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["relate", "remove", "--", str(int(args["material_id"])), str(int(args["relation_id"]))], None


TOOL_SPECS: dict[str, dict[str, Any]] = {
    "teaminfo_whoami": {
        "description": "Show active profile, server URL, current user, and token scopes via /api/v1/me/.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "builder": lambda _args: (["whoami"], None),
    },
    "teaminfo_capabilities": {
        "description": "Fetch /api/v1/capabilities/ limits, extra_metadata schemas, and author roles.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "builder": lambda _args: (["capabilities"], None),
    },
    "teaminfo_search": {
        "description": "Search and filter accessible TeamInfo materials and publications.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "group": {"type": "integer"},
                "folder": {"type": "integer"},
                "no_recursive": {"type": "boolean"},
                "category": {"type": "integer"},
                "collection": {"type": "integer"},
                "uploader": {"type": "integer"},
                "tag": {"type": "array", "items": {"type": "string"}},
                "record_type": {"type": "string"},
                "type": {"type": "string"},
                "year": {"type": "integer"},
                "after": {"type": "string"},
                "before": {"type": "string"},
                "document_after": {"type": "string"},
                "document_before": {"type": "string"},
                "author": {"type": "string"},
                "author_role": {"type": "string"},
                "journal": {"type": "string"},
                "volume": {"type": "string"},
                "issue": {"type": "string"},
                "doi": {"type": "string"},
                "starred": {"type": "boolean"},
                "has_file": {"type": "boolean"},
                "status": {"type": "string", "enum": ["pending", "processing", "ready", "failed"]},
                "sort": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                "fields": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_search_args,
    },
    "teaminfo_get_material": {
        "description": "Get full metadata, version tokens, citations, annotations, and relations for a material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "ann_version": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_get_args,
    },
    "teaminfo_read_text": {
        "description": "Read a bounded slice of extracted full text (up to 50000 chars per call).",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50000},
                "version_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_read_text_args,
    },
    "teaminfo_list_tree": {
        "description": "List the folder hierarchy for an accessible ArchiveGroup.",
        "inputSchema": {
            "type": "object",
            "required": ["group_id"],
            "properties": {
                "group_id": {"type": "integer"},
                "folder_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_list_tree_args,
    },
    "teaminfo_cite": {
        "description": "Export publication citations (json, bibtex, gbt7714, apa) or query publications.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}},
                "format": {"type": "string", "enum": ["gbt7714", "apa", "bibtex", "json"]},
                "year": {"type": "integer"},
                "author": {"type": "string"},
                "author_role": {"type": "string"},
                "journal": {"type": "string"},
                "group": {"type": "integer"},
                "q": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                "fields": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_cite_args,
    },
    "teaminfo_recent": {
        "description": "List recent personal and team material activity.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab": {"type": "string", "enum": ["all", "personal", "team"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "page": {"type": "integer", "minimum": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                "fields": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_recent_args,
    },
    "teaminfo_starred": {
        "description": "List materials starred by the current user.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                "fields": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_starred_args,
    },
    "teaminfo_check_hash": {
        "description": "Check SHA-256 digests of local files or explicit hashes against accessible materials.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}},
                "sha256": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
        "builder": _build_check_hash_args,
    },
    "teaminfo_upload": {
        "description": "Upload local files with duplicate check (defaults to metadata-only dry_run=true).",
        "inputSchema": {
            "type": "object",
            "required": ["paths"],
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "dry_run": {"type": "boolean", "default": True},
                "allow_duplicate": {"type": "boolean"},
                "confirm_public": {"type": "boolean"},
                "group_ids": {"type": "array", "items": {"type": "integer"}},
                "folder_id": {"type": "integer"},
                "category_id": {"type": "integer"},
                "collection_ids": {"type": "array", "items": {"type": "integer"}},
                "record_type": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "tags": {"type": "string"},
                "document_date": {"type": "string"},
                "change_note": {"type": "string"},
                "version_label": {"type": "string"},
                "extra_metadata_json": {"type": "string"},
                "preserve_tree": {"type": "boolean"},
                "relative_paths": {"type": "array", "items": {"type": "string"}},
                "authors": {"type": "string"},
                "author_role": {"type": "string"},
                "corresponding_authors": {"type": "string"},
                "journal_id": {"type": "integer"},
                "journal_name": {"type": "string"},
                "year": {"type": "integer"},
                "month": {"type": "integer"},
                "pub_date": {"type": "string"},
                "volume": {"type": "string"},
                "issue": {"type": "string"},
                "pages": {"type": "string"},
                "doi": {"type": "string"},
                "pub_url": {"type": "string"},
                "bibtex_raw": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_upload_args,
    },
    "teaminfo_update_material": {
        "description": "Update material metadata with mandatory optimistic lock expected_updated_at.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "expected_updated_at"],
            "properties": {
                "material_id": {"type": "integer"},
                "expected_updated_at": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "category_id": {"type": "integer"},
                "clear_category": {"type": "boolean"},
                "tags": {"type": "string"},
                "record_type": {"type": "string"},
                "document_date": {"type": "string"},
                "clear_document_date": {"type": "boolean"},
                "group_ids": {"type": "array", "items": {"type": "integer"}},
                "collection_ids": {"type": "array", "items": {"type": "integer"}},
                "clear_collections": {"type": "boolean"},
                "publication_json": {"type": "string"},
                "extra_metadata_json": {"type": "string"},
                "confirm_public": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_update_args,
    },
    "teaminfo_organize_materials": {
        "description": "Batch organize materials atomically (defaults to dry_run=true).",
        "inputSchema": {
            "type": "object",
            "required": ["ids"],
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
                "expected_updated_at": {"type": "string"},
                "folder_id": {"type": "integer"},
                "category_id": {"type": "integer"},
                "clear_category": {"type": "boolean"},
                "add_groups": {"type": "array", "items": {"type": "integer"}},
                "remove_groups": {"type": "array", "items": {"type": "integer"}},
                "set_groups": {"type": "array", "items": {"type": "integer"}},
                "add_collections": {"type": "array", "items": {"type": "integer"}},
                "remove_collections": {"type": "array", "items": {"type": "integer"}},
                "add_tags": {"type": "array", "items": {"type": "string"}},
                "remove_tags": {"type": "array", "items": {"type": "string"}},
                "set_tags": {"type": "array", "items": {"type": "string"}},
                "tags_mode": {"type": "string", "enum": ["add", "remove", "overwrite"]},
                "tags": {"type": "array", "items": {"type": "string"}},
                "record_type": {"type": "string"},
                "document_date": {"type": "string"},
                "clear_document_date": {"type": "boolean"},
                "dry_run": {"type": "boolean", "default": True},
                "authorization_confirmed": {"type": "boolean"},
                "confirm_public": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_organize_args,
    },
    "teaminfo_bib_import": {
        "description": "Preview or import BibTeX entries into publications (defaults to dry_run=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "bibtex": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "group_ids": {"type": "array", "items": {"type": "integer"}},
                "category_id": {"type": "integer"},
                "collection_ids": {"type": "array", "items": {"type": "integer"}},
                "skip_duplicates": {"type": "boolean", "default": True},
                "selected_indices": {"type": "array", "items": {"type": "integer"}},
                "confirm_public": {"type": "boolean"},
                "author_role": {
                    "type": "string",
                    "enum": ["first", "corresponding", "first_corresponding", "co_first"],
                },
                "corresponding_authors": {"type": "string"},
                "journal_abbreviation": {"type": "string"},
                "entry_overrides_json": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_bib_import_args,
    },
    "teaminfo_annotate_add": {
        "description": "Add a version-bound annotation to an accessible material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "body"],
            "properties": {
                "material_id": {"type": "integer"},
                "body": {"type": "string"},
                "version_id": {"type": "integer"},
                "version_number": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_annotate_add_args,
    },
    "teaminfo_relate_add": {
        "description": "Create a typed relation between two accessible materials.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "target_material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "target_material_id": {"type": "integer"},
                "relation_type": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_relate_add_args,
    },
    "teaminfo_soft_delete": {
        "description": "Soft-delete a material into the recycle bin (recoverable; never hard-purges).",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "expected_updated_at": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_soft_delete_args,
    },
    "teaminfo_restore": {
        "description": "Restore a soft-deleted material from the recycle bin.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_restore_args,
    },
    "teaminfo_download": {
        "description": "Download a material or specific version binary to a local output path.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "output": {"type": "string"},
                "version_id": {"type": "integer"},
                "force": {"type": "boolean"},
                "range": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_download_args,
    },
    "teaminfo_star": {
        "description": "Star an accessible material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {"material_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_star_args,
    },
    "teaminfo_unstar": {
        "description": "Unstar an accessible material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {"material_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_unstar_args,
    },
    "teaminfo_folder_create": {
        "description": "Create a folder inside an ArchiveGroup.",
        "inputSchema": {
            "type": "object",
            "required": ["group_id", "name"],
            "properties": {
                "group_id": {"type": "integer"},
                "name": {"type": "string"},
                "parent_id": {"type": "integer"},
                "description": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_create_args,
    },
    "teaminfo_folder_rename": {
        "description": "Rename an existing folder with mandatory optimistic lock expected_updated_at.",
        "inputSchema": {
            "type": "object",
            "required": ["folder_id", "name", "expected_updated_at"],
            "properties": {
                "folder_id": {"type": "integer"},
                "name": {"type": "string"},
                "expected_updated_at": {"type": "string"},
                "description": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_rename_args,
    },
    "teaminfo_folder_move": {
        "description": "Move a folder to another parent folder or project root with optimistic lock.",
        "inputSchema": {
            "type": "object",
            "required": ["folder_id", "expected_updated_at"],
            "properties": {
                "folder_id": {"type": "integer"},
                "expected_updated_at": {"type": "string"},
                "parent_id": {"type": "integer"},
                "to_root": {"type": "boolean"},
                "authorization_confirmed": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_move_args,
    },
    "teaminfo_folder_delete": {
        "description": "Soft-delete a folder subtree into the recycle bin.",
        "inputSchema": {
            "type": "object",
            "required": ["folder_id"],
            "properties": {"folder_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_folder_delete_args,
    },
    "teaminfo_folder_restore": {
        "description": "Restore a soft-deleted folder subtree from the recycle bin.",
        "inputSchema": {
            "type": "object",
            "required": ["folder_id"],
            "properties": {
                "folder_id": {"type": "integer"},
                "parent_id": {"type": "integer"},
                "to_root": {"type": "boolean"},
                "name": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_restore_args,
    },
    "teaminfo_folder_download": {
        "description": "Download accessible materials in a folder and its descendants as a ZIP file.",
        "inputSchema": {
            "type": "object",
            "required": ["folder_id"],
            "properties": {
                "folder_id": {"type": "integer"},
                "output": {"type": "string"},
                "force": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_download_args,
    },
    "teaminfo_version_replace": {
        "description": "Upload a replacement file to create a new material version with optimistic lock.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "file", "expected_updated_at"],
            "properties": {
                "material_id": {"type": "integer"},
                "file": {"type": "string"},
                "expected_updated_at": {"type": "string"},
                "change_note": {"type": "string"},
                "version_label": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_version_replace_args,
    },
    "teaminfo_version_restore": {
        "description": "Restore an earlier material version as the new active version with optimistic lock.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "version_id", "expected_updated_at"],
            "properties": {
                "material_id": {"type": "integer"},
                "version_id": {"type": "integer"},
                "expected_updated_at": {"type": "string"},
                "change_note": {"type": "string"},
                "version_label": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_version_restore_args,
    },
    "teaminfo_version_retry": {
        "description": "Retry failed or stale file processing for a material version.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "version_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "version_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_version_retry_args,
    },
    "teaminfo_batch_status": {
        "description": "Poll upload batch status counts and per-item processing results.",
        "inputSchema": {
            "type": "object",
            "required": ["batch_id"],
            "properties": {"batch_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_batch_status_args,
    },
    "teaminfo_deleted_list": {
        "description": "List soft-deleted materials in the recycle bin accessible to the caller.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                "fields": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_deleted_list_args,
    },
    "teaminfo_annotate_delete": {
        "description": "Delete an annotation by ID.",
        "inputSchema": {
            "type": "object",
            "required": ["annotation_id"],
            "properties": {"annotation_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_annotate_delete_args,
    },
    "teaminfo_relate_delete": {
        "description": "Delete a material relation link by material_id and relation_id.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "relation_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "relation_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_relate_delete_args,
    },
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": name,
        "description": spec["description"],
        "inputSchema": spec["inputSchema"],
    }
    for name, spec in TOOL_SPECS.items()
]


def _validate_tool_arguments(spec: dict[str, Any], arguments: Any) -> None:
    if not isinstance(arguments, dict):
        raise ValueError("Tool 'arguments' must be a JSON object.")
    schema = spec["inputSchema"]
    props = schema.get("properties") or {}
    unknown = sorted(set(arguments.keys()) - set(props.keys()))
    if unknown:
        raise ValueError(f"Unknown tool argument(s): {', '.join(unknown)}")
    for req_key in schema.get("required") or ():
        if req_key not in arguments or arguments[req_key] is None:
            raise ValueError(f"Missing required argument: {req_key}")
    for key, val in arguments.items():
        if val is None:
            raise ValueError(f"Argument '{key}' must not be null.")
        prop_schema = props[key]
        expected_type = prop_schema.get("type")
        if expected_type == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"Argument '{key}' must be an integer.")
        elif expected_type == "boolean":
            if not isinstance(val, bool):
                raise ValueError(f"Argument '{key}' must be a boolean.")
        elif expected_type == "string":
            if not isinstance(val, str):
                raise ValueError(f"Argument '{key}' must be a string.")
        elif expected_type == "array":
            if not isinstance(val, list):
                raise ValueError(f"Argument '{key}' must be an array.")
            if prop_schema.get("minItems") and len(val) < prop_schema["minItems"]:
                raise ValueError(f"Argument '{key}' must contain at least {prop_schema['minItems']} item(s).")
            item_type = (prop_schema.get("items") or {}).get("type")
            if item_type == "integer":
                if any(isinstance(item, bool) or not isinstance(item, int) for item in val):
                    raise ValueError(f"Argument '{key}' items must be integers.")
            elif item_type == "string":
                if any(not isinstance(item, str) for item in val):
                    raise ValueError(f"Argument '{key}' items must be strings.")

        if "enum" in prop_schema and val not in prop_schema["enum"]:
            allowed = ", ".join(repr(x) for x in prop_schema["enum"])
            raise ValueError(f"Argument '{key}' must be one of: {allowed}.")
        if "minimum" in prop_schema:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"Argument '{key}' must be a number.")
            if val < prop_schema["minimum"]:
                raise ValueError(f"Argument '{key}' must be >= {prop_schema['minimum']}.")
        if "maximum" in prop_schema:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"Argument '{key}' must be a number.")
            if val > prop_schema["maximum"]:
                raise ValueError(f"Argument '{key}' must be <= {prop_schema['maximum']}.")


def _resolve_mcp_timeout() -> float:
    raw = os.environ.get("TEAMINFO_MCP_TIMEOUT", "").strip()
    if not raw:
        return _DEFAULT_MCP_TIMEOUT
    try:
        parsed = float(raw)
    except (TypeError, ValueError, OverflowError):
        return _DEFAULT_MCP_TIMEOUT
    if not math.isfinite(parsed) or parsed <= 0:
        return _DEFAULT_MCP_TIMEOUT
    return parsed


def _call_tool(name: str, arguments: Any) -> dict[str, Any]:
    spec = TOOL_SPECS.get(name)
    if spec is None:
        raise KeyError(name)
    _validate_tool_arguments(spec, arguments)
    cli_args, stdin_text = spec["builder"](arguments)
    if "--" in cli_args:
        sep_idx = cli_args.index("--")
        final_args = [*cli_args[:sep_idx], "--json", *cli_args[sep_idx:]]
    else:
        final_args = [*cli_args, "--json"]
    cmd = [sys.executable, str(CLI_PATH), *final_args]
    timeout = _resolve_mcp_timeout()
    sub_env = os.environ.copy()
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=sub_env,
        )
    except subprocess.TimeoutExpired as exc:
        err_msg = f"CLI command timed out after {timeout}s"
        raw_err = exc.stderr
        if isinstance(raw_err, bytes):
            raw_err = raw_err.decode("utf-8", errors="replace")
        if isinstance(raw_err, str) and raw_err.strip():
            err_msg = f"{err_msg}: {raw_err.strip()}"
        err_payload = {
            "code": "CLI_TIMEOUT",
            "message": _scrub_pat_literals(err_msg),
            "details": {"timeout_seconds": timeout},
        }
        return {
            "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
            "isError": True,
        }
    except OSError as exc:
        err_payload = {
            "code": "CLI_EXEC_ERROR",
            "message": _scrub_pat_literals(f"Failed to execute CLI command: {exc}"),
            "details": {},
        }
        return {
            "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
            "isError": True,
        }
    if proc.returncode == 0:
        out_text = _scrub_pat_literals((proc.stdout or "").strip() or "{}")
        return {"content": [{"type": "text", "text": out_text}], "isError": False}

    err_payload: dict[str, Any] = {
        "code": "CLI_ERROR",
        "message": _scrub_pat_literals((proc.stderr or "").strip() or f"CLI exited with code {proc.returncode}"),
        "details": {},
        "exit_code": proc.returncode,
    }
    raw_stderr = (proc.stderr or "").strip()
    if raw_stderr:
        try:
            parsed = json.loads(raw_stderr)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                err_obj = _scrub_pat_literals(parsed["error"])
                err_payload = {
                    "code": err_obj.get("code", "CLI_ERROR"),
                    "message": err_obj.get("message", err_payload["message"]),
                    "details": err_obj.get("details") if isinstance(err_obj.get("details"), dict) else {},
                    "exit_code": err_obj.get("exit_code", proc.returncode),
                }
        except json.JSONDecodeError:
            pass
    return {
        "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
        "isError": True,
    }


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": _scrub_pat_literals(message)}}


def handle_jsonrpc_line(raw_line: str) -> dict[str, Any] | None:
    try:
        req = json.loads(raw_line)
    except json.JSONDecodeError:
        return _error_response(None, -32700, "Parse error")

    if not isinstance(req, dict):
        return _error_response(None, -32600, "Invalid Request")

    has_id = "id" in req
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params")

    if not isinstance(method, str):
        return _error_response(req_id if has_id else None, -32600, "Invalid Request: missing method")

    if not has_id:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "teaminfo-library", "version": CLI_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}
    if method == "tools/call":
        if not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: expected object")
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(tool_name, str) or tool_name not in TOOL_SPECS:
            return _error_response(req_id, -32602, f"Unknown tool: {tool_name!r}")
        try:
            result = _call_tool(tool_name, arguments)
        except ValueError as exc:
            return _error_response(req_id, -32602, f"Invalid params: {exc}")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    return _error_response(req_id, -32601, f"Method not found: {method}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="teaminfo_mcp.py",
        description="Zero-dependency MCP stdio JSON-RPC 2.0 server wrapping teaminfo_cli.py.",
    )
    parser.add_argument("--version", action="version", version=f"teaminfo_mcp {CLI_VERSION}")
    parser.parse_args(argv)

    for raw_line in sys.stdin:
        if not raw_line.strip():
            continue
        resp = handle_jsonrpc_line(raw_line)
        if resp is not None:
            _emit(resp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
