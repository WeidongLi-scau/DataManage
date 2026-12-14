#!/usr/bin/env python3
"""Zero-dependency MCP stdio adapter (JSON-RPC 2.0) delegating strictly to teaminfo_cli.py."""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Any

CLI_VERSION = "1.0.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
PROTOCOL_VERSION = "2025-06-18"
CLI_PATH = Path(__file__).resolve().with_name("teaminfo_cli.py")
PAT_LITERAL_RE = re.compile(r"ti_pat_[A-Za-z0-9_\-\u0080-\uffff]+")
_RESOURCE_URI_RE = re.compile(r"^teaminfo://materials/(\d+)(/text)?$")
_DEFAULT_MCP_TIMEOUT = 120.0
_ORIG_SUBPROCESS_RUN = subprocess.run
_CLI_EXEC_LOCK = threading.RLock()
_CACHED_CLI_MODULE: Any = None
_FORCE_SUBPROCESS = False
_ACTIVE_TOOL_NAMES: set[str] | None = None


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
        ("cas_partition", "--cas-partition"),
        ("ccf_rank", "--ccf-rank"),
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
        ("lifecycle_status", "--lifecycle-status"),
        ("legal_status", "--legal-status"),
        ("project_stage", "--project-stage"),
        ("degree_level", "--degree-level"),
        ("semester", "--semester"),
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
        ("year_from", "--year-from"),
        ("year_to", "--year-to"),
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
    if args.get("include_facets"):
        cli.append("--include-facets")
    for tag in args.get("tag") or []:
        cli.append(f"--tag={tag}")
    return cli, None


def _build_get_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["get"]
    if args.get("ann_version") is not None:
        cli.append(f"--ann-version={int(args['ann_version'])}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_adopt_metadata_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["adopt-metadata", f"--expected-updated-at={args['expected_updated_at']}"]
    for fkey in args.get("fields") or []:
        cli.append(f"--fields={fkey}")
    if args.get("overwrite"):
        cli.append("--overwrite")
    if args.get("mode") is not None:
        cli.append(f"--mode={args['mode']}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_convert_to_zip_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = [
        "convert-to-zip",
        f"--expected-updated-at={args['expected_updated_at']}",
        "--",
        str(int(args["material_id"])),
    ]
    return cli, None


def _build_bulk_metadata_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    has_file = bool(args.get("file"))
    has_rows = bool(args.get("rows_json"))
    if has_file == has_rows:
        raise ValueError("Provide either 'file' or 'rows_json', not both.")
    cli = ["bulk-metadata"]
    dry_run = True if args.get("dry_run") is None else bool(args.get("dry_run"))
    if dry_run:
        cli.append("--dry-run")
    if args.get("atomic"):
        cli.append("--atomic")
    if has_file:
        cli.append(f"--file={args['file']}")
    else:
        cli.append(f"--rows-json={args['rows_json']}")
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
    output = args.get("output")
    if output == "-":
        raise ValueError("output cannot be '-' in MCP mode; provide a file path.")
    cli = ["cite"]
    cli.extend(_csv_int_arg("--ids", args.get("ids")))
    for key, flag in (
        ("format", "--format"),
        ("cas_partition", "--cas-partition"),
        ("ccf_rank", "--ccf-rank"),
        ("author", "--author"),
        ("author_role", "--author-role"),
        ("journal", "--journal"),
        ("q", "--q"),
        ("fields", "--fields"),
        ("output", "--output"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    if args.get("force"):
        cli.append("--force")
    for key, flag in (
        ("year", "--year"),
        ("year_from", "--year-from"),
        ("year_to", "--year-to"),
        ("group", "--group"),
        ("page", "--page"),
        ("page_size", "--page-size"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    return cli, None


def _build_publications_compile_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    output = args.get("output")
    if output == "-":
        raise ValueError("output cannot be '-' in MCP mode; provide a file path.")
    cli = ["publications-compile"]
    cli.extend(_csv_int_arg("--ids", args.get("ids")))
    for key, flag in (
        ("bundle_title", "--bundle-title"),
        ("title", "--title"),
        ("format", "--format"),
        ("cas_partition", "--cas-partition"),
        ("ccf_rank", "--ccf-rank"),
        ("author", "--author"),
        ("author_role", "--author-role"),
        ("journal", "--journal"),
        ("q", "--q"),
        ("status", "--status"),
        ("output", "--output"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    for key, flag in (
        ("year", "--year"),
        ("year_from", "--year-from"),
        ("year_to", "--year-to"),
        ("group", "--group"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    cli.extend(_str_list_arg("--tag", args.get("tags")))
    if args.get("include_pdfs") is False:
        cli.append("--no-pdfs")
    if args.get("include_notes"):
        cli.append("--include-notes")
    if args.get("include_stats_sheet") is True:
        cli.append("--include-stats-sheet")
    elif args.get("include_stats_sheet") is False:
        cli.append("--no-stats-sheet")
    if args.get("starred") is True:
        cli.append("--starred")
    elif args.get("starred") is False:
        cli.append("--no-starred")
    if args.get("has_file") is True:
        cli.append("--has-file")
    elif args.get("has_file") is False:
        cli.append("--no-has-file")
    if args.get("force"):
        cli.append("--force")
    return cli, None


def _build_materials_export_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    output = args.get("output")
    if output == "-":
        raise ValueError("output cannot be '-' in MCP mode; provide a file path.")
    cli = ["materials-export"]
    for key, flag in (
        ("format", "--format"),
        ("q", "--q"),
        ("record_type", "--record-type"),
        ("type", "--type"),
        ("cas_partition", "--cas-partition"),
        ("ccf_rank", "--ccf-rank"),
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
        ("lifecycle_status", "--lifecycle-status"),
        ("legal_status", "--legal-status"),
        ("project_stage", "--project-stage"),
        ("degree_level", "--degree-level"),
        ("semester", "--semester"),
        ("sort", "--sort"),
        ("output", "--output"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    for key, flag in (
        ("group", "--group"),
        ("folder", "--folder"),
        ("category", "--category"),
        ("collection", "--collection"),
        ("uploader", "--uploader"),
        ("year", "--year"),
        ("year_from", "--year-from"),
        ("year_to", "--year-to"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    cli.extend(_str_list_arg("--tag", args.get("tags")))
    if args.get("recursive") is False:
        cli.append("--no-recursive")
    if args.get("starred") is True:
        cli.append("--starred")
    elif args.get("starred") is False:
        cli.append("--no-starred")
    if args.get("has_file") is True:
        cli.append("--has-file")
    elif args.get("has_file") is False:
        cli.append("--no-has-file")
    if args.get("force"):
        cli.append("--force")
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
    if args.get("chunked"):
        cli.append("--chunked")
    if args.get("chunk_size") is not None:
        cli.append(f"--chunk-size={int(args['chunk_size'])}")
    cli.extend(_str_list_arg("--relative-path", args.get("relative_paths")))
    cli.append("--")
    cli.extend(str(p) for p in paths)
    return cli, None


def _build_upload_chunked_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    file_path = str(args.get("file") or "").strip()
    if not file_path:
        raise ValueError("file must be a non-empty string.")
    cli = ["upload-chunked"]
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
        ("chunk_size", "--chunk-size"),
        ("material_id", "--material-id"),
        ("folder_id", "--folder"),
        ("category_id", "--category"),
        ("duplicate_target_material_id", "--duplicate-target-material-id"),
        ("journal_id", "--journal-id"),
        ("year", "--year"),
        ("month", "--month"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    for key, flag in (
        ("resume_upload_id", "--resume-upload-id"),
        ("expected_updated_at", "--expected-updated-at"),
        ("duplicate_resolution", "--duplicate-resolution"),
        ("record_type", "--record-type"),
        ("title", "--title"),
        ("description", "--description"),
        ("tags", "--tags"),
        ("document_date", "--document-date"),
        ("change_note", "--change-note"),
        ("version_label", "--version-label"),
        ("extra_metadata_json", "--extra-metadata-json"),
        ("relative_path", "--relative-path"),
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
    cli.extend(["--", file_path])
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
    if args.get("lifecycle_status") is not None:
        cli.append(f"--lifecycle-status={args['lifecycle_status']}")
    if args.get("clear_assigned_reviewer"):
        cli.append("--clear-assigned-reviewer")
    elif args.get("assigned_reviewer") is not None:
        cli.append(f"--assigned-reviewer={args['assigned_reviewer']}")
    if args.get("clear_due_date"):
        cli.append("--clear-due-date")
    elif args.get("due_date") is not None:
        cli.append(f"--due-date={args['due_date']}")
    if args.get("clear_due_note"):
        cli.append("--clear-due-note")
    elif args.get("due_note") is not None:
        cli.append(f"--due-note={args['due_note']}")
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
    if args.get("folder_id") is not None:
        cli.append(f"--folder={int(args['folder_id'])}")
    if args.get("category_id") is not None:
        cli.append(f"--category={int(args['category_id'])}")
    cli.extend(_csv_int_arg("--collection", args.get("collection_ids")))
    for pdf_path in args.get("pdf_files") or []:
        cli.append(f"--pdf={pdf_path}")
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
    if args.get("parent_id") is not None:
        cli.append(f"--parent-id={int(args['parent_id'])}")
    if args.get("location_hint") is not None:
        cli.append(f"--location-hint={args['location_hint']}")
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
    if args.get("include_manifest"):
        cli.append("--include-manifest")
    if args.get("include_bib"):
        cli.append("--include-bib")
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


def _build_folder_lock_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["folder", "lock", "--lock" if args["is_locked"] else "--unlock"]
    if args.get("expected_updated_at") is not None:
        cli.append(f"--expected-updated-at={args['expected_updated_at']}")
    cli.extend(["--", str(int(args["folder_id"]))])
    return cli, None


def _build_material_lock_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["lock", "--lock" if args["is_locked"] else "--unlock"]
    if args.get("expected_updated_at") is not None:
        cli.append(f"--expected-updated-at={args['expected_updated_at']}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_review_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["review"]
    if args.get("clear_due_date"):
        cli.append("--clear-due-date")
    elif args.get("due_date") is not None:
        cli.append(f"--due-date={args['due_date']}")
    if args.get("clear_due_note"):
        cli.append("--clear-due-note")
    elif args.get("due_note") is not None:
        cli.append(f"--due-note={args['due_note']}")
    if args.get("clear_reviewer"):
        cli.append("--clear-reviewer")
    elif args.get("assigned_reviewer") is not None:
        cli.append(f"--assigned-reviewer={args['assigned_reviewer']}")
    if len(cli) == 1:
        raise ValueError(
            "At least one of due_date/clear_due_date, due_note/clear_due_note, or assigned_reviewer/clear_reviewer must be provided."
        )
    if args.get("expected_updated_at") is not None:
        cli.append(f"--expected-updated-at={args['expected_updated_at']}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_lifecycle_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = [
        "lifecycle",
        f"--expected-updated-at={args['expected_updated_at']}",
        "--",
        str(int(args["material_id"])),
        str(args["lifecycle_status"]),
    ]
    return cli, None


def _build_cross_group_move_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["cross-group-move", f"--expected-updated-at={args['expected_updated_at']}"]
    if args.get("target_folder_id") is not None:
        cli.append(f"--target-folder-id={int(args['target_folder_id'])}")
    if args.get("shared_group_mode") is not None:
        cli.append(f"--shared-group-mode={args['shared_group_mode']}")
    if args.get("confirm_public"):
        cli.append("--confirm-public")
    cli.extend(["--", str(int(args["material_id"])), str(int(args["target_group_id"]))])
    return cli, None


def _build_diff_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["diff"]
    if args.get("v1") is not None:
        cli.append(f"--v1={int(args['v1'])}")
    if args.get("v2") is not None:
        cli.append(f"--v2={int(args['v2'])}")
    if args.get("context") is not None:
        cli.append(f"--context={int(args['context'])}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_zip_entries_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["zip-entries", "--", str(int(args["material_id"]))], None


def _build_zip_download_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    output = args.get("output")
    if output == "-":
        raise ValueError("output cannot be '-' in MCP mode; provide a file path.")
    cli = ["zip-download", f"--path={args['member_path']}"]
    if output is not None:
        cli.append(f"--output={output}")
    if args.get("force"):
        cli.append("--force")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_extract_zip_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["extract-zip"]
    for key, flag in (
        ("tags", "--tags"),
        ("record_type", "--record-type"),
        ("lifecycle_status", "--lifecycle-status"),
        ("title_prefix", "--title-prefix"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    for key, flag in (
        ("group_id", "--group-id"),
        ("target_folder_id", "--target-folder-id"),
        ("category_id", "--category-id"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_annotate_resolve_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["annotate", "resolve"]
    if args.get("reopen"):
        cli.append("--reopen")
    if args.get("expected_updated_at") is not None:
        cli.append(f"--expected-updated-at={args['expected_updated_at']}")
    cli.extend(["--", str(int(args["annotation_id"]))])
    return cli, None


def _build_folder_template_list_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["folder-template", "list"]
    if args.get("group") is not None:
        cli.append(f"--group={int(args['group'])}")
    return cli, None


def _build_folder_template_create_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["folder-template", "create", f"--structure-json={args['structure_json']}"]
    if args.get("description") is not None:
        cli.append(f"--description={args['description']}")
    if args.get("group_id") is not None:
        cli.append(f"--group-id={int(args['group_id'])}")
    cli.extend(["--", str(args["name"])])
    return cli, None


def _build_folder_template_apply_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["folder-template", "apply"]
    if args.get("parent_folder_id") is not None:
        cli.append(f"--parent-folder-id={int(args['parent_folder_id'])}")
    if args.get("dry_run"):
        cli.append("--dry-run")
    cli.extend(["--", str(int(args["group_id"])), str(int(args["template_id"]))])
    return cli, None


def _build_folder_template_backfill_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["folder-template", "backfill"]
    if args.get("template_id") is not None:
        cli.append(f"--template-id={int(args['template_id'])}")
    if args.get("parent_folder_id") is not None:
        cli.append(f"--parent-folder-id={int(args['parent_folder_id'])}")
    if args.get("dry_run"):
        cli.append("--dry-run")
    cli.extend(["--", str(int(args["group_id"]))])
    return cli, None


def _build_collection_create_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["collection", "create"]
    if args.get("description") is not None:
        cli.append(f"--description={args['description']}")
    for gid in args.get("group_ids") or []:
        cli.append(f"--group-id={int(gid)}")
    cli.extend(["--", str(args["name"])])
    return cli, None


def _build_collection_get_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["collection", "get", "--", str(int(args["collection_id"]))], None


def _build_collection_add_item_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["collection", "add-item"]
    if args.get("position") is not None:
        cli.append(f"--position={int(args['position'])}")
    if args.get("curator_note") is not None:
        cli.append(f"--curator-note={args['curator_note']}")
    cli.extend(["--", str(int(args["collection_id"])), str(int(args["material_id"]))])
    return cli, None


def _build_collection_reorder_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = [
        "collection",
        "reorder",
        *_csv_int_arg("--material-ids", args["material_ids"]),
        "--",
        str(int(args["collection_id"])),
    ]
    return cli, None


def _build_collection_remove_item_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["collection", "remove-item", "--", str(int(args["collection_id"])), str(int(args["material_id"]))], None


def _build_collection_delete_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["collection", "delete", "--", str(int(args["collection_id"]))], None


def _build_collection_export_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    output = args.get("output")
    if output == "-":
        raise ValueError("output cannot be '-' in MCP mode; provide a file path.")
    cli = ["collection-export"]
    if output is not None:
        cli.append(f"--output={output}")
    if args.get("force"):
        cli.append("--force")
    cli.extend(["--", str(int(args["collection_id"]))])
    return cli, None


def _build_tag_list_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["tag", "list"]
    if args.get("q") is not None:
        cli.append(f"--q={args['q']}")
    if args.get("limit") is not None:
        cli.append(f"--limit={int(args['limit'])}")
    if args.get("group") is not None:
        cli.append(f"--group={int(args['group'])}")
    return cli, None


def _build_tag_merge_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["tag", "merge", "--", str(args["source"]), str(args["target_name"])], None


def _build_group_memberships_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["group", "memberships", "--", str(int(args["group_id"]))], None


def _build_group_set_role_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    if args.get("user_id") is None and not args.get("username"):
        raise ValueError("Provide either user_id or username.")
    if args.get("user_id") is not None and args.get("username"):
        raise ValueError("Provide either user_id or username, not both.")
    cli = ["group", "set-role", f"--role={args['role']}"]
    if args.get("user_id") is not None:
        cli.append(f"--user-id={int(args['user_id'])}")
    else:
        cli.append(f"--username={args['username']}")
    cli.extend(["--", str(int(args["group_id"]))])
    return cli, None


def _build_group_remove_member_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    if args.get("user_id") is None and not args.get("username"):
        raise ValueError("Provide either user_id or username.")
    if args.get("user_id") is not None and args.get("username"):
        raise ValueError("Provide either user_id or username, not both.")
    cli = ["group", "remove-member"]
    if args.get("user_id") is not None:
        cli.append(f"--user-id={int(args['user_id'])}")
    else:
        cli.append(f"--username={args['username']}")
    cli.extend(["--", str(int(args["group_id"]))])
    return cli, None


def _build_group_settings_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    if args.get("allow_public_write") is None and args.get("description") is None:
        raise ValueError("Provide allow_public_write or description.")
    cli = ["group", "settings"]
    if args.get("allow_public_write") is True:
        cli.append("--allow-public-write")
    elif args.get("allow_public_write") is False:
        cli.append("--no-allow-public-write")
    if args.get("description") is not None:
        cli.append(f"--description={args['description']}")
    cli.extend(["--", str(int(args["group_id"]))])
    return cli, None


def _build_group_transfer_ownership_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    if args.get("from_user_id") is None and not args.get("from_username"):
        raise ValueError("Provide from_user_id or from_username.")
    if args.get("to_user_id") is None and not args.get("to_username"):
        raise ValueError("Provide to_user_id or to_username.")
    cli = ["group", "transfer-ownership"]
    if args.get("from_user_id") is not None:
        cli.append(f"--from-user-id={int(args['from_user_id'])}")
    else:
        cli.append(f"--from-username={args['from_username']}")
    if args.get("to_user_id") is not None:
        cli.append(f"--to-user-id={int(args['to_user_id'])}")
    else:
        cli.append(f"--to-username={args['to_username']}")
    if args.get("material_ids"):
        cli.extend(_csv_int_arg("--material-ids", args["material_ids"]))
    cli.extend(["--", str(int(args["group_id"]))])
    return cli, None


def _build_sync_push_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["sync", "push", f"--folder={int(args['folder_id'])}"]
    if args.get("dry_run"):
        cli.append("--dry-run")
    if args.get("confirm_public"):
        cli.append("--confirm-public")
    if args.get("change_note") is not None:
        cli.append(f"--change-note={args['change_note']}")
    if args.get("on_conflict") is not None:
        cli.append(f"--on-conflict={args['on_conflict']}")
    cli.extend(["--", str(args["local_dir"])])
    return cli, None


def _build_sync_pull_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["sync", "pull"]
    if args.get("dry_run"):
        cli.append("--dry-run")
    if args.get("on_conflict") is not None:
        cli.append(f"--on-conflict={args['on_conflict']}")
    cli.extend(["--", str(int(args["folder_id"])), str(args["local_dir"])])
    return cli, None


def _build_preview_page_matches_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["page-matches", f"--q={args['q']}"]
    if args.get("version_id") is not None:
        cli.append(f"--version-id={int(args['version_id'])}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_share_list_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["share", "list", "--", str(int(args["material_id"]))], None


def _build_share_create_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["share", "create"]
    for key, flag in (("ttl_hours", "--ttl-hours"), ("ttl_days", "--ttl-days"), ("max_views", "--max-views")):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    for key, flag in (("expires_at", "--expires-at"), ("passcode", "--passcode"), ("label", "--label")):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    if args.get("allow_download") is False:
        cli.append("--no-download")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_share_revoke_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    return ["share", "revoke", "--", str(int(args["material_id"])), str(int(args["share_id"]))], None


def _build_search_passages_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["search-passages"]
    if args.get("q") is not None:
        cli.append(f"--q={args['q']}")
    if args.get("group") is not None:
        cli.append(f"--group={int(args['group'])}")
    if args.get("record_type") is not None:
        cli.append(f"--record-type={args['record_type']}")
    if args.get("material_id") is not None:
        cli.append(f"--material-id={int(args['material_id'])}")
    if args.get("page") is not None:
        cli.append(f"--page={int(args['page'])}")
    if args.get("page_size") is not None:
        cli.append(f"--page-size={int(args['page_size'])}")
    return cli, None


def _build_notifications_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["notifications"]
    if args.get("unread_only"):
        cli.append("--unread-only")
    if args.get("page") is not None:
        cli.append(f"--page={int(args['page'])}")
    if args.get("page_size") is not None:
        cli.append(f"--page-size={int(args['page_size'])}")
    return cli, None


def _build_notification_read_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["notification-read"]
    if args.get("mark_all"):
        cli.append("--all")
    elif args.get("notification_id") is not None:
        cli.extend(["--", str(int(args["notification_id"]))])
    else:
        raise ValueError("Either notification_id or mark_all=true is required.")
    return cli, None


def _build_similar_materials_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["similar-materials"]
    if args.get("limit") is not None:
        cli.append(f"--limit={int(args['limit'])}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_material_graph_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["material-graph"]
    if args.get("hops") is not None:
        cli.append(f"--hops={int(args['hops'])}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_bulk_lifecycle_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["bulk-lifecycle", str(args["lifecycle_status"])]
    cli.extend(_csv_int_arg("--material-ids", args.get("material_ids")))
    if args.get("items_file") is not None:
        cli.append(f"--items-file={args['items_file']}")
    return cli, None


def _build_journals_list_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["journals", "list"]
    for key, flag in (
        ("q", "--q"),
        ("filter", "--filter"),
        ("cas_partition", "--cas-partition"),
        ("ccf_rank", "--ccf-rank"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    if args.get("is_top") is True:
        cli.append("--is-top")
    elif args.get("is_top") is False:
        cli.append("--no-is-top")
    if args.get("include_inactive"):
        cli.append("--include-inactive")
    for key, flag in (("page", "--page"), ("page_size", "--page-size")):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    return cli, None


def _build_journals_sync_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["journals", "sync"]
    dry_run = True if args.get("dry_run") is None else bool(args.get("dry_run"))
    cli.append("--dry-run" if dry_run else "--apply")
    if args.get("overwrite"):
        cli.append("--overwrite")
    if args.get("merge_conferences"):
        cli.append("--merge-conferences")
    if args.get("create_missing") is False:
        cli.append("--no-create-missing")
    return cli, None


def _build_journals_merge_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    source_ids = args.get("source_ids") or []
    if not source_ids:
        raise ValueError("source_ids must be a non-empty list of integers.")
    cli = ["journals", "merge"]
    cli.extend(_csv_int_arg("--source-ids", source_ids))
    cli.extend(["--", str(int(args["target_id"]))])
    return cli, None


def _build_suggested_metadata_list_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["suggested-metadata", "list"]
    if args.get("group") is not None:
        cli.append(f"--group={int(args['group'])}")
    if args.get("q") is not None:
        cli.append(f"--q={args['q']}")
    for key, flag in (("page", "--page"), ("page_size", "--page-size")):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    return cli, None


def _build_suggested_metadata_review_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    action = str(args["action"]).strip().lower()
    if action not in {"accept", "dismiss"}:
        raise ValueError("action must be 'accept' or 'dismiss'.")
    cli = ["suggested-metadata", action]
    ids: list[int] = []
    if args.get("material_id") is not None:
        ids.append(int(args["material_id"]))
    for mid in args.get("material_ids") or []:
        ids.append(int(mid))
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise ValueError("Provide material_id or material_ids.")
    cli.extend(_csv_int_arg("--material-ids", ids))
    if action == "accept" and args.get("fields"):
        cli.extend(_str_list_arg("--fields", args.get("fields")))
    if args.get("expected_updated_at") is not None:
        cli.append(f"--expected-updated-at={args['expected_updated_at']}")
    return cli, None


def _build_material_reextract_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["reextract"]
    if args.get("expected_updated_at") is not None:
        cli.append(f"--expected-updated-at={args['expected_updated_at']}")
    cli.extend(["--", str(int(args["material_id"]))])
    return cli, None


def _build_bulk_review_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["bulk-review"]
    cli.extend(_csv_int_arg("--ids", args.get("ids")))
    if args.get("expected_updated_at") is not None:
        cli.append(f"--expected-updated-at={args['expected_updated_at']}")
    if args.get("lifecycle_status") is not None:
        cli.append(f"--lifecycle-status={args['lifecycle_status']}")
    if args.get("clear_assigned_reviewer"):
        cli.append("--clear-assigned-reviewer")
    elif args.get("assigned_reviewer") is not None:
        cli.append(f"--assigned-reviewer={args['assigned_reviewer']}")
    if args.get("clear_due_date"):
        cli.append("--clear-due-date")
    elif args.get("due_date") is not None:
        cli.append(f"--due-date={args['due_date']}")
    if args.get("clear_due_note"):
        cli.append("--clear-due-note")
    elif args.get("due_note") is not None:
        cli.append(f"--due-note={args['due_note']}")
    dry_run = True if args.get("dry_run") is None else bool(args.get("dry_run"))
    if dry_run:
        cli.append("--dry-run")
    return cli, None


def _build_stats_research_args(args: dict[str, Any]) -> tuple[list[str], str | None]:
    cli = ["stats-research"]
    if args.get("group") is not None:
        cli.append(f"--group={int(args['group'])}")
    year_from = args.get("year_from")
    year_to = args.get("year_to")
    if year_from is not None:
        cli.append(f"--year-from={int(year_from)}")
    if year_to is not None:
        cli.append(f"--year-to={int(year_to)}")
    if year_from is not None and year_to is not None and int(year_from) > int(year_to):
        raise ValueError("year_from cannot exceed year_to.")
    return cli, None


def _validate_synthesize_evidence_args(args: dict[str, Any]) -> None:
    if not str(args.get("query") or "").strip():
        raise ValueError("query must not be blank.")


def _validate_governance_audit_args(args: dict[str, Any]) -> None:
    year_from = args.get("year_from")
    year_to = args.get("year_to")
    if year_from is not None and year_to is not None and int(year_from) > int(year_to):
        raise ValueError("year_from cannot exceed year_to.")


def _exec_cli_json(
    cli_args: list[str],
    *,
    force_subprocess: bool = False,
) -> tuple[bool, Any]:
    rc, out_text, err_text = _exec_cli(cli_args, None, force_subprocess=force_subprocess)
    if rc != 0:
        return False, _format_cli_error_payload(rc, err_text)
    cleaned = _scrub_pat_literals((out_text or "").strip())
    if not cleaned:
        return True, {}
    try:
        return True, _scrub_pat_literals(json.loads(cleaned))
    except json.JSONDecodeError:
        return True, {"raw": cleaned}


def _handle_synthesize_evidence(
    args: dict[str, Any],
    *,
    force_subprocess: bool = False,
) -> tuple[bool, dict[str, Any]]:
    query = str(args["query"]).strip()
    citation_format = str(args.get("citation_format") or "bibtex")
    max_materials = int(args.get("max_materials") or 5)
    passages_per_material = int(args.get("passages_per_material") or 3)

    sp_cli = [
        "search-passages",
        f"--q={query}",
        "--page=1",
        f"--page-size={min(100, max(10, max_materials * passages_per_material * 3))}",
    ]
    if args.get("group") is not None:
        sp_cli.append(f"--group={int(args['group'])}")
    if args.get("record_type") is not None:
        sp_cli.append(f"--record-type={args['record_type']}")
    if args.get("material_id") is not None:
        sp_cli.append(f"--material-id={int(args['material_id'])}")

    ok, sp_data = _exec_cli_json(sp_cli, force_subprocess=force_subprocess)
    if not ok:
        return True, sp_data
    sp_dict = sp_data if isinstance(sp_data, dict) else {}
    sp_items = sp_dict.get("items") or []

    grouped_passages: dict[int, list[dict[str, Any]]] = {}
    ordered_ids: list[int] = []
    for hit in sp_items:
        if not isinstance(hit, dict):
            continue
        mid = hit.get("material_id")
        if isinstance(mid, bool) or not isinstance(mid, int):
            continue
        if mid not in grouped_passages:
            if len(ordered_ids) >= max_materials:
                continue
            ordered_ids.append(mid)
            grouped_passages[mid] = []
        if len(grouped_passages[mid]) < passages_per_material:
            grouped_passages[mid].append(hit)

    if not ordered_ids:
        if args.get("material_id") is not None:
            mid = int(args["material_id"])
            ordered_ids = [mid]
            grouped_passages[mid] = []
        else:
            search_cli = ["search", f"--q={query}", "--page=1", f"--page-size={max_materials}"]
            if args.get("group") is not None:
                search_cli.append(f"--group={int(args['group'])}")
            if args.get("record_type") is not None:
                search_cli.append(f"--record-type={args['record_type']}")
            s_ok, s_data = _exec_cli_json(search_cli, force_subprocess=force_subprocess)
            if s_ok and isinstance(s_data, dict):
                for mat_item in s_data.get("items") or []:
                    if not isinstance(mat_item, dict):
                        continue
                    mid = mat_item.get("id")
                    if isinstance(mid, bool) or not isinstance(mid, int):
                        continue
                    if mid not in grouped_passages and len(ordered_ids) < max_materials:
                        ordered_ids.append(mid)
                        grouped_passages[mid] = []

    evidence: list[dict[str, Any]] = []
    combined_text_citations: list[str] = []
    combined_csl_citations: list[Any] = []

    for mid in ordered_ids:
        hits = grouped_passages.get(mid, [])
        g_ok, mat_data = _exec_cli_json(["get", "--", str(mid)], force_subprocess=force_subprocess)
        if not g_ok:
            if args.get("material_id") is not None and len(ordered_ids) == 1:
                return True, mat_data
            mat_dict: dict[str, Any] = {}
        else:
            mat_dict = mat_data if isinstance(mat_data, dict) else {}

        matched_pages = sorted(
            {
                h["page_number"]
                for h in hits
                if isinstance(h.get("page_number"), int) and not isinstance(h.get("page_number"), bool)
            }
        )
        pm_matches: list[dict[str, Any]] = []
        if not matched_pages:
            pm_ok, pm_data = _exec_cli_json(
                ["page-matches", f"--q={query}", "--", str(mid)],
                force_subprocess=force_subprocess,
            )
            if pm_ok and isinstance(pm_data, dict):
                pm_matches = [m for m in (pm_data.get("matches") or []) if isinstance(m, dict)]
                matched_pages = sorted(
                    {
                        m["page_number"]
                        for m in pm_matches
                        if isinstance(m.get("page_number"), int) and not isinstance(m.get("page_number"), bool)
                    }
                )

        passage_entries: list[dict[str, Any]] = []
        for h in hits:
            passage_entries.append(
                {
                    "page_number": h.get("page_number"),
                    "score": h.get("score"),
                    "snippet": h.get("snippet", ""),
                    "char_start": h.get("char_start"),
                    "char_end": h.get("char_end"),
                }
            )
        if not passage_entries and pm_matches:
            for m in pm_matches[:passages_per_material]:
                passage_entries.append(
                    {
                        "page_number": m.get("page_number"),
                        "score": m.get("score"),
                        "snippet": m.get("snippet", ""),
                    }
                )

        citations = mat_dict.get("citations") if isinstance(mat_dict.get("citations"), dict) else {}
        pub = mat_dict.get("publication") if isinstance(mat_dict.get("publication"), dict) else {}
        selected_cit = citations.get(citation_format)
        if selected_cit:
            if citation_format == "csljson":
                combined_csl_citations.append(selected_cit)
            else:
                combined_text_citations.append(str(selected_cit))

        fallback_title = hits[0].get("title", "") if hits else ""
        evidence.append(
            {
                "material_id": mid,
                "title": mat_dict.get("title") or fallback_title,
                "record_type": mat_dict.get("record_type") or "",
                "authors": pub.get("authors", ""),
                "publication_year": pub.get("publication_year"),
                "journal_name": pub.get("journal_name", ""),
                "doi": pub.get("doi", ""),
                "matched_pages": matched_pages,
                "passages": passage_entries,
                "citation": selected_cit,
                "citations": citations,
            }
        )

    combined: Any = combined_csl_citations if citation_format == "csljson" else "\n\n".join(combined_text_citations)
    return False, {
        "query": query,
        "citation_format": citation_format,
        "total_passage_hits": int(sp_dict.get("total_items") or len(sp_items)),
        "material_count": len(evidence),
        "evidence": evidence,
        "combined_citations": combined,
    }


def _handle_governance_audit(
    args: dict[str, Any],
    *,
    force_subprocess: bool = False,
) -> tuple[bool, dict[str, Any]]:
    sample_limit = int(args.get("sample_limit") or 10)
    stats_cli, _ = _build_stats_research_args(args)
    stats_ok, stats_data = _exec_cli_json(stats_cli, force_subprocess=force_subprocess)
    if not stats_ok:
        return True, stats_data
    stats_dict = stats_data if isinstance(stats_data, dict) else {}

    sm_cli = ["suggested-metadata", "list", "--page=1", f"--page-size={sample_limit}"]
    if args.get("group") is not None:
        sm_cli.append(f"--group={int(args['group'])}")
    sm_ok, sm_data = _exec_cli_json(sm_cli, force_subprocess=force_subprocess)
    if sm_ok and isinstance(sm_data, dict):
        sm_items = sm_data.get("items") or []
        sm_pag = sm_data.get("pagination") if isinstance(sm_data.get("pagination"), dict) else {}
        sm_summary: dict[str, Any] = {
            "pending_count": int(sm_pag.get("total_items") if sm_pag.get("total_items") is not None else len(sm_items)),
            "sample_items": [
                {
                    "material_id": item.get("material_id"),
                    "title": item.get("title"),
                    "record_type": item.get("record_type"),
                    "is_locked": bool(item.get("is_locked", False)),
                    "blank_fields": [f.get("key") for f in (item.get("blank_fields") or []) if isinstance(f, dict)],
                }
                for item in sm_items[:sample_limit]
                if isinstance(item, dict)
            ],
        }
    else:
        sm_summary = {"pending_count": None, "sample_items": [], "error": sm_data}

    j_cli = ["journals", "list", "--filter=unclassified", "--page=1", f"--page-size={sample_limit}"]
    j_ok, j_data = _exec_cli_json(j_cli, force_subprocess=force_subprocess)
    if j_ok and isinstance(j_data, dict):
        j_items = j_data.get("items") or []
        j_pag = j_data.get("pagination") if isinstance(j_data.get("pagination"), dict) else {}
        j_summary: dict[str, Any] = {
            "unclassified_count": int(
                j_pag.get("total_items") if j_pag.get("total_items") is not None else len(j_items)
            ),
            "sample_items": [
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "abbreviation": item.get("abbreviation"),
                    "cas_partition": item.get("cas_partition", ""),
                    "ccf_rank": item.get("ccf_rank", ""),
                    "publication_count": item.get("publication_count", 0),
                }
                for item in j_items[:sample_limit]
                if isinstance(item, dict)
            ],
        }
    else:
        j_summary = {"unclassified_count": None, "sample_items": [], "error": j_data}

    overview = stats_dict.get("overview") if isinstance(stats_dict.get("overview"), dict) else {}
    review_sla = stats_dict.get("review_sla") if isinstance(stats_dict.get("review_sla"), dict) else {}
    tpl_comp = (
        stats_dict.get("template_completeness") if isinstance(stats_dict.get("template_completeness"), dict) else {}
    )

    action_items: list[str] = []
    if (sm_summary.get("pending_count") or 0) > 0:
        action_items.append(f"{sm_summary['pending_count']} material(s) have pending suggested metadata.")
    if (j_summary.get("unclassified_count") or 0) > 0:
        action_items.append(f"{j_summary['unclassified_count']} active journal(s) lack CAS/CCF classification.")
    if (overview.get("unclassified_cas_count") or 0) > 0 or (overview.get("unclassified_ccf_count") or 0) > 0:
        action_items.append(
            f"Publications missing tiers: CAS={overview.get('unclassified_cas_count', 0)}, "
            f"CCF={overview.get('unclassified_ccf_count', 0)}."
        )
    if (review_sla.get("overdue_count") or 0) > 0 or (review_sla.get("unassigned_in_review_count") or 0) > 0:
        action_items.append(
            f"Review attention: overdue={review_sla.get('overdue_count', 0)}, "
            f"unassigned_in_review={review_sla.get('unassigned_in_review_count', 0)}."
        )
    if (tpl_comp.get("total_required") or 0) > (tpl_comp.get("completed_required") or 0):
        action_items.append(
            f"Template deliverables: {tpl_comp.get('completed_required', 0)}/{tpl_comp.get('total_required', 0)} completed."
        )

    return False, {
        "filters": stats_dict.get("filters")
        or {
            "group_id": args.get("group"),
            "year_from": args.get("year_from"),
            "year_to": args.get("year_to"),
        },
        "overview": overview,
        "review_sla": review_sla,
        "template_completeness": tpl_comp,
        "suggested_metadata_queue": sm_summary,
        "unclassified_journals": j_summary,
        "action_items": action_items,
    }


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
                "year_from": {"type": "integer"},
                "year_to": {"type": "integer"},
                "cas_partition": {"type": "string"},
                "ccf_rank": {"type": "string"},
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
                "lifecycle_status": {
                    "type": "string",
                    "enum": ["draft", "in_review", "approved", "final", "archived"],
                },
                "legal_status": {"type": "string"},
                "project_stage": {"type": "string"},
                "degree_level": {"type": "string"},
                "semester": {"type": "string"},
                "include_facets": {"type": "boolean"},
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
        "description": "Export publication citations/tables (json, bibtex, gbt7714, apa, ris, csljson, ieee, csv, xlsx) or query publications.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}},
                "format": {
                    "type": "string",
                    "enum": ["gbt7714", "apa", "bibtex", "json", "ris", "csljson", "ieee", "csv", "xlsx"],
                },
                "year": {"type": "integer"},
                "year_from": {"type": "integer"},
                "year_to": {"type": "integer"},
                "cas_partition": {"type": "string"},
                "ccf_rank": {"type": "string"},
                "author": {"type": "string"},
                "author_role": {"type": "string"},
                "journal": {"type": "string"},
                "group": {"type": "integer"},
                "q": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                "fields": {"type": "string"},
                "output": {"type": "string"},
                "force": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_cite_args,
    },
    "teaminfo_publications_compile": {
        "description": "Compile filtered accessible publications into an annual/grant ZIP bundle (summary.xlsx, REPORT.md, references.bib, optional NOTES.md, attachments).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}},
                "bundle_title": {"type": "string"},
                "title": {"type": "string"},
                "include_pdfs": {"type": "boolean", "default": True},
                "include_notes": {"type": "boolean", "default": False},
                "include_stats_sheet": {"type": "boolean", "default": True},
                "format": {
                    "type": "string",
                    "enum": ["bibtex", "gbt7714", "apa", "ieee", "ris", "csljson"],
                },
                "year": {"type": "integer"},
                "year_from": {"type": "integer"},
                "year_to": {"type": "integer"},
                "cas_partition": {"type": "string"},
                "ccf_rank": {"type": "string"},
                "author": {"type": "string"},
                "author_role": {"type": "string"},
                "journal": {"type": "string"},
                "group": {"type": "integer"},
                "q": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "starred": {"type": "boolean"},
                "has_file": {"type": "boolean"},
                "status": {"type": "string"},
                "output": {"type": "string"},
                "force": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_publications_compile_args,
    },
    "teaminfo_materials_export": {
        "description": "Export filtered global search results to a local CSV or XLSX file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {"type": "string", "enum": ["csv", "xlsx"], "default": "csv"},
                "q": {"type": "string"},
                "group": {"type": "integer"},
                "folder": {"type": "integer"},
                "recursive": {"type": "boolean"},
                "category": {"type": "integer"},
                "collection": {"type": "integer"},
                "uploader": {"type": "integer"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "record_type": {"type": "string"},
                "type": {"type": "string"},
                "year": {"type": "integer"},
                "year_from": {"type": "integer"},
                "year_to": {"type": "integer"},
                "cas_partition": {"type": "string"},
                "ccf_rank": {"type": "string"},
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
                "status": {"type": "string"},
                "lifecycle_status": {"type": "string"},
                "legal_status": {"type": "string"},
                "project_stage": {"type": "string"},
                "degree_level": {"type": "string"},
                "semester": {"type": "string"},
                "sort": {"type": "string"},
                "output": {"type": "string"},
                "force": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_materials_export_args,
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
                "chunked": {"type": "boolean"},
                "chunk_size": {"type": "integer", "minimum": 1},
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
                "lifecycle_status": {
                    "type": "string",
                    "enum": ["draft", "in_review", "approved", "final", "archived"],
                },
                "assigned_reviewer": {"type": "string"},
                "clear_assigned_reviewer": {"type": "boolean"},
                "due_date": {"type": "string"},
                "clear_due_date": {"type": "boolean"},
                "due_note": {"type": "string"},
                "clear_due_note": {"type": "boolean"},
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
                "folder_id": {"type": "integer"},
                "category_id": {"type": "integer"},
                "collection_ids": {"type": "array", "items": {"type": "integer"}},
                "pdf_files": {"type": "array", "items": {"type": "string"}},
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
                "parent_id": {"type": "integer"},
                "location_hint": {"type": "string"},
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
                "relation_type": {
                    "type": "string",
                    "enum": [
                        "paper_dataset",
                        "paper_code",
                        "paper_slides",
                        "thesis_code",
                        "thesis_slides",
                        "project_doc",
                        "patent_paper",
                        "patent_transfer",
                        "course_material",
                        "cites",
                        "extends",
                        "rebuttal",
                        "supersedes",
                        "related",
                    ],
                },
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
                "include_manifest": {"type": "boolean"},
                "include_bib": {"type": "boolean"},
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
    "teaminfo_folder_lock": {
        "description": "Lock or unlock a folder (group managers or staff).",
        "inputSchema": {
            "type": "object",
            "required": ["folder_id", "is_locked"],
            "properties": {
                "folder_id": {"type": "integer"},
                "is_locked": {"type": "boolean"},
                "expected_updated_at": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_lock_args,
    },
    "teaminfo_material_lock": {
        "description": "Lock or unlock a material (group managers or staff).",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "is_locked"],
            "properties": {
                "material_id": {"type": "integer"},
                "is_locked": {"type": "boolean"},
                "expected_updated_at": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_material_lock_args,
    },
    "teaminfo_review": {
        "description": "Assign or clear review due_date, due_note, and assigned_reviewer on a material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "due_date": {"type": "string"},
                "clear_due_date": {"type": "boolean"},
                "due_note": {"type": "string"},
                "clear_due_note": {"type": "boolean"},
                "assigned_reviewer": {"type": "string"},
                "clear_reviewer": {"type": "boolean"},
                "expected_updated_at": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_review_args,
    },
    "teaminfo_lifecycle_transition": {
        "description": "Transition a material lifecycle_status with mandatory optimistic lock.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "lifecycle_status", "expected_updated_at"],
            "properties": {
                "material_id": {"type": "integer"},
                "lifecycle_status": {
                    "type": "string",
                    "enum": ["draft", "in_review", "approved", "final", "archived"],
                },
                "expected_updated_at": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_lifecycle_args,
    },
    "teaminfo_cross_group_move": {
        "description": "Move a material across project groups with mandatory optimistic lock.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "target_group_id", "expected_updated_at"],
            "properties": {
                "material_id": {"type": "integer"},
                "target_group_id": {"type": "integer"},
                "expected_updated_at": {"type": "string"},
                "target_folder_id": {"type": "integer"},
                "shared_group_mode": {"type": "string", "enum": ["replace", "preserve", "append_source"]},
                "confirm_public": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_cross_group_move_args,
    },
    "teaminfo_diff_versions": {
        "description": "Compute unified and side-by-side text diff between two versions of a material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "v1": {"type": "integer"},
                "v2": {"type": "integer"},
                "context": {"type": "integer", "minimum": 0, "maximum": 20},
            },
            "additionalProperties": False,
        },
        "builder": _build_diff_args,
    },
    "teaminfo_zip_entries": {
        "description": "List members inside an archive material (.zip, .tar*, .7z, .rar) without extracting.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {"material_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_zip_entries_args,
    },
    "teaminfo_zip_member_download": {
        "description": "Download a single member from an archive material (.zip, .tar*, .7z, .rar) to a local path.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "member_path"],
            "properties": {
                "material_id": {"type": "integer"},
                "member_path": {"type": "string"},
                "output": {"type": "string"},
                "force": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_zip_download_args,
    },
    "teaminfo_extract_zip": {
        "description": "Atomically preflight and extract a ZIP/TAR.GZ/TGZ/7Z material into a folder tree.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "group_id": {"type": "integer"},
                "target_folder_id": {"type": "integer"},
                "tags": {"type": "string"},
                "category_id": {"type": "integer"},
                "record_type": {"type": "string"},
                "lifecycle_status": {"type": "string"},
                "title_prefix": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_extract_zip_args,
    },
    "teaminfo_adopt_metadata": {
        "description": "Adopt extracted suggested metadata fields on a material with mandatory optimistic lock.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "expected_updated_at"],
            "properties": {
                "material_id": {"type": "integer"},
                "expected_updated_at": {"type": "string"},
                "fields": {"type": "array", "items": {"type": "string"}},
                "overwrite": {"type": "boolean"},
                "mode": {"type": "string", "enum": ["blank_only", "selected"]},
            },
            "additionalProperties": False,
        },
        "builder": _build_adopt_metadata_args,
    },
    "teaminfo_convert_to_zip": {
        "description": "Losslessly convert a .rar/.7z/.tar* archive material into a standard .zip new version with optimistic lock.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "expected_updated_at"],
            "properties": {
                "material_id": {"type": "integer"},
                "expected_updated_at": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_convert_to_zip_args,
    },
    "teaminfo_bulk_metadata": {
        "description": "Preview (dry_run=true default) or apply bulk metadata updates via CSV/XLSX file or JSON rows.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string"},
                "rows_json": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "atomic": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        "builder": _build_bulk_metadata_args,
    },
    "teaminfo_annotate_resolve": {
        "description": "Resolve or reopen a material annotation thread.",
        "inputSchema": {
            "type": "object",
            "required": ["annotation_id"],
            "properties": {
                "annotation_id": {"type": "integer"},
                "reopen": {"type": "boolean"},
                "expected_updated_at": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_annotate_resolve_args,
    },
    "teaminfo_folder_template_list": {
        "description": "List active folder templates (global and accessible group templates).",
        "inputSchema": {
            "type": "object",
            "properties": {"group": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_folder_template_list_args,
    },
    "teaminfo_folder_template_create": {
        "description": "Create a folder structure template from a JSON node list.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "structure_json"],
            "properties": {
                "name": {"type": "string"},
                "structure_json": {"type": "string"},
                "description": {"type": "string"},
                "group_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_template_create_args,
    },
    "teaminfo_folder_template_apply": {
        "description": "Apply (or preview via dry_run) a folder template into a project group or target parent folder.",
        "inputSchema": {
            "type": "object",
            "required": ["group_id", "template_id"],
            "properties": {
                "group_id": {"type": "integer"},
                "template_id": {"type": "integer"},
                "parent_folder_id": {"type": "integer"},
                "dry_run": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_template_apply_args,
    },
    "teaminfo_folder_template_backfill": {
        "description": "Backfill missing required template folders on an existing project group.",
        "inputSchema": {
            "type": "object",
            "required": ["group_id"],
            "properties": {
                "group_id": {"type": "integer"},
                "template_id": {"type": "integer"},
                "parent_folder_id": {"type": "integer"},
                "dry_run": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_template_backfill_args,
    },
    "teaminfo_collection_list": {
        "description": "List accessible personal and group reading lists / collections.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "builder": lambda _args: (["collection", "list"], None),
    },
    "teaminfo_collection_create": {
        "description": "Create a personal or group-scoped reading list / collection.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string"},
                "group_ids": {"type": "array", "items": {"type": "integer"}},
            },
            "additionalProperties": False,
        },
        "builder": _build_collection_create_args,
    },
    "teaminfo_collection_get": {
        "description": "Get collection details and ordered reading list items.",
        "inputSchema": {
            "type": "object",
            "required": ["collection_id"],
            "properties": {"collection_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_collection_get_args,
    },
    "teaminfo_collection_add_item": {
        "description": "Upsert a material into a reading list / collection.",
        "inputSchema": {
            "type": "object",
            "required": ["collection_id", "material_id"],
            "properties": {
                "collection_id": {"type": "integer"},
                "material_id": {"type": "integer"},
                "position": {"type": "integer", "minimum": 0},
                "curator_note": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_collection_add_item_args,
    },
    "teaminfo_collection_reorder": {
        "description": "Reorder materials inside a reading list / collection.",
        "inputSchema": {
            "type": "object",
            "required": ["collection_id", "material_ids"],
            "properties": {
                "collection_id": {"type": "integer"},
                "material_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
            },
            "additionalProperties": False,
        },
        "builder": _build_collection_reorder_args,
    },
    "teaminfo_collection_remove_item": {
        "description": "Remove a material from a reading list / collection.",
        "inputSchema": {
            "type": "object",
            "required": ["collection_id", "material_id"],
            "properties": {
                "collection_id": {"type": "integer"},
                "material_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_collection_remove_item_args,
    },
    "teaminfo_collection_delete": {
        "description": "Delete/deactivate a reading list / collection.",
        "inputSchema": {
            "type": "object",
            "required": ["collection_id"],
            "properties": {"collection_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_collection_delete_args,
    },
    "teaminfo_collection_export": {
        "description": "Export an accessible collection as an ACL-filtered ZIP bundle with MANIFEST.json and references.bib.",
        "inputSchema": {
            "type": "object",
            "required": ["collection_id"],
            "properties": {
                "collection_id": {"type": "integer"},
                "output": {"type": "string"},
                "force": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_collection_export_args,
    },
    "teaminfo_tag_list": {
        "description": "List normalized tags and accessible material counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "group": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_tag_list_args,
    },
    "teaminfo_tag_merge": {
        "description": "Rename or merge a tag across manageable materials (managers/staff).",
        "inputSchema": {
            "type": "object",
            "required": ["source", "target_name"],
            "properties": {
                "source": {"type": "string"},
                "target_name": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_tag_merge_args,
    },
    "teaminfo_group_memberships": {
        "description": "List role memberships and allow_public_write for a project group.",
        "inputSchema": {
            "type": "object",
            "required": ["group_id"],
            "properties": {"group_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_group_memberships_args,
    },
    "teaminfo_group_set_role": {
        "description": "Assign or update a user role in a project group.",
        "inputSchema": {
            "type": "object",
            "required": ["group_id", "role"],
            "properties": {
                "group_id": {"type": "integer"},
                "user_id": {"type": "integer"},
                "username": {"type": "string"},
                "role": {"type": "string", "enum": ["viewer", "contributor", "editor", "manager"]},
            },
            "additionalProperties": False,
        },
        "builder": _build_group_set_role_args,
    },
    "teaminfo_group_remove_member": {
        "description": "Remove a member from a project group.",
        "inputSchema": {
            "type": "object",
            "required": ["group_id"],
            "properties": {
                "group_id": {"type": "integer"},
                "user_id": {"type": "integer"},
                "username": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_group_remove_member_args,
    },
    "teaminfo_group_settings": {
        "description": "Update project group settings (allow_public_write, description).",
        "inputSchema": {
            "type": "object",
            "required": ["group_id"],
            "properties": {
                "group_id": {"type": "integer"},
                "allow_public_write": {"type": "boolean"},
                "description": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_group_settings_args,
    },
    "teaminfo_group_transfer_ownership": {
        "description": "Batch transfer material ownership inside a project group.",
        "inputSchema": {
            "type": "object",
            "required": ["group_id"],
            "properties": {
                "group_id": {"type": "integer"},
                "from_user_id": {"type": "integer"},
                "from_username": {"type": "string"},
                "to_user_id": {"type": "integer"},
                "to_username": {"type": "string"},
                "material_ids": {"type": "array", "items": {"type": "integer"}},
            },
            "additionalProperties": False,
        },
        "builder": _build_group_transfer_ownership_args,
    },
    "teaminfo_sync_push": {
        "description": "Incrementally push a local directory into a TeamInfo folder using SHA-256 diffing (supports dry_run).",
        "inputSchema": {
            "type": "object",
            "required": ["local_dir", "folder_id"],
            "properties": {
                "local_dir": {"type": "string"},
                "folder_id": {"type": "integer"},
                "dry_run": {"type": "boolean"},
                "confirm_public": {"type": "boolean"},
                "change_note": {"type": "string"},
                "on_conflict": {"type": "string", "enum": ["fail", "skip", "retry"]},
            },
            "additionalProperties": False,
        },
        "builder": _build_sync_push_args,
    },
    "teaminfo_sync_pull": {
        "description": "Incrementally pull a TeamInfo folder tree into a local directory using SHA-256 diffing (supports dry_run).",
        "inputSchema": {
            "type": "object",
            "required": ["folder_id", "local_dir"],
            "properties": {
                "folder_id": {"type": "integer"},
                "local_dir": {"type": "string"},
                "dry_run": {"type": "boolean"},
                "on_conflict": {"type": "string", "enum": ["skip", "backup", "overwrite"]},
            },
            "additionalProperties": False,
        },
        "builder": _build_sync_pull_args,
    },
    "teaminfo_search_passages": {
        "description": "Search document passages/chunks with page numbers, character offsets, and bilingual synonyms.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "group": {"type": "integer"},
                "record_type": {"type": "string"},
                "material_id": {"type": "integer"},
                "page": {"type": "integer"},
                "page_size": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_search_passages_args,
    },
    "teaminfo_notifications": {
        "description": "List ACL-sanitized notifications and unread count for the current user.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "unread_only": {"type": "boolean"},
                "page": {"type": "integer"},
                "page_size": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_notifications_args,
    },
    "teaminfo_notification_read": {
        "description": "Mark one accessible notification or all unread notifications as read.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "notification_id": {"type": "integer"},
                "mark_all": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "builder": _build_notification_read_args,
    },
    "teaminfo_similar_materials": {
        "description": "Recommend ACL-filtered similar materials for a given material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "limit": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_similar_materials_args,
    },
    "teaminfo_material_graph": {
        "description": "Inspect 1-hop or 2-hop ACL-filtered typed relation graph around a material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "hops": {"type": "integer", "enum": [1, 2]},
            },
            "additionalProperties": False,
        },
        "builder": _build_material_graph_args,
    },
    "teaminfo_bulk_lifecycle": {
        "description": "Bulk transition lifecycle_status across accessible materials.",
        "inputSchema": {
            "type": "object",
            "required": ["lifecycle_status"],
            "properties": {
                "lifecycle_status": {
                    "type": "string",
                    "enum": ["draft", "in_review", "approved", "final", "archived"],
                },
                "material_ids": {"type": "array", "items": {"type": "integer"}},
                "items_file": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_bulk_lifecycle_args,
    },
    "teaminfo_upload_chunked": {
        "description": "Resumable chunked upload for a large local file (defaults to dry_run=true pre-flight).",
        "inputSchema": {
            "type": "object",
            "required": ["file"],
            "properties": {
                "file": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "chunk_size": {"type": "integer", "minimum": 1},
                "resume_upload_id": {"type": "string"},
                "allow_duplicate": {"type": "boolean"},
                "confirm_public": {"type": "boolean"},
                "duplicate_resolution": {"type": "string", "enum": ["separate", "new_version"]},
                "duplicate_target_material_id": {"type": "integer"},
                "material_id": {"type": "integer"},
                "expected_updated_at": {"type": "string"},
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
                "relative_path": {"type": "string"},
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
        "builder": _build_upload_chunked_args,
    },
    "teaminfo_preview_page_matches": {
        "description": "Find PDF/document page numbers matching a search query inside an accessible material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "q"],
            "properties": {
                "material_id": {"type": "integer"},
                "q": {"type": "string"},
                "version_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_preview_page_matches_args,
    },
    "teaminfo_share_list": {
        "description": "List external share links for a manageable material (redacted metadata only).",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {"material_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_share_list_args,
    },
    "teaminfo_share_create": {
        "description": "Create an external share link for a manageable material with optional TTL, max views, or passcode.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "ttl_hours": {"type": "integer", "minimum": 1},
                "ttl_days": {"type": "integer", "minimum": 1, "maximum": 365},
                "expires_at": {"type": "string"},
                "max_views": {"type": "integer", "minimum": 1},
                "passcode": {"type": "string"},
                "allow_download": {"type": "boolean"},
                "label": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_share_create_args,
    },
    "teaminfo_share_revoke": {
        "description": "Revoke an active external share link on a manageable material.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id", "share_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "share_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_share_revoke_args,
    },
    "teaminfo_journals_list": {
        "description": "List and filter journal rankings (CAS partition, Top status, CCF rank, aliases, or unclassified).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "filter": {"type": "string", "enum": ["unclassified"]},
                "cas_partition": {"type": "string"},
                "ccf_rank": {"type": "string"},
                "is_top": {"type": "boolean"},
                "include_inactive": {"type": "boolean"},
                "page": {"type": "integer", "minimum": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
        "builder": _build_journals_list_args,
    },
    "teaminfo_journals_sync": {
        "description": "Preview (dry_run=true default) or sync journal rankings from built-in offline CCF/CAS dictionary.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "default": True},
                "overwrite": {"type": "boolean", "default": False},
                "merge_conferences": {"type": "boolean", "default": False},
                "create_missing": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
        "builder": _build_journals_sync_args,
    },
    "teaminfo_journals_merge": {
        "description": "Merge duplicate journal/conference records into a canonical target journal (staff only).",
        "inputSchema": {
            "type": "object",
            "required": ["target_id", "source_ids"],
            "properties": {
                "target_id": {"type": "integer"},
                "source_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
            },
            "additionalProperties": False,
        },
        "builder": _build_journals_merge_args,
    },
    "teaminfo_suggested_metadata_list": {
        "description": "List pending suggested_metadata candidates across editable materials.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "integer"},
                "q": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
        "builder": _build_suggested_metadata_list_args,
    },
    "teaminfo_suggested_metadata_review": {
        "description": "Accept (fill-blanks-only) or dismiss pending suggested_metadata for editable materials.",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["accept", "dismiss"]},
                "material_id": {"type": "integer"},
                "material_ids": {"type": "array", "items": {"type": "integer"}},
                "fields": {"type": "array", "items": {"type": "string"}},
                "expected_updated_at": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_suggested_metadata_review_args,
    },
    "teaminfo_material_reextract": {
        "description": "Trigger single-file PDF text re-extraction and forced OCR across all pages.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {
                "material_id": {"type": "integer"},
                "expected_updated_at": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "builder": _build_material_reextract_args,
    },
    "teaminfo_bulk_review": {
        "description": "Batch assign review metadata (lifecycle_status, assigned_reviewer, due_date, due_note) atomically (defaults to dry_run=true).",
        "inputSchema": {
            "type": "object",
            "required": ["ids"],
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
                "expected_updated_at": {"type": "string"},
                "lifecycle_status": {
                    "type": "string",
                    "enum": ["draft", "in_review", "approved", "final", "archived"],
                },
                "assigned_reviewer": {"type": "string"},
                "clear_assigned_reviewer": {"type": "boolean"},
                "due_date": {"type": "string"},
                "clear_due_date": {"type": "boolean"},
                "due_note": {"type": "string"},
                "clear_due_note": {"type": "boolean"},
                "dry_run": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
        "builder": _build_bulk_review_args,
    },
    "teaminfo_stats_research": {
        "description": "Summarize research publication stats, CAS/CCF tiers, template completeness, and review SLA.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "integer", "minimum": 1},
                "year_from": {"type": "integer", "minimum": 1900, "maximum": 2100},
                "year_to": {"type": "integer", "minimum": 1900, "maximum": 2100},
            },
            "additionalProperties": False,
        },
        "builder": _build_stats_research_args,
    },
    "teaminfo_synthesize_evidence": {
        "description": "Aggregate matched passages, exact page numbers, and formatted citations for a research query.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "group": {"type": "integer", "minimum": 1},
                "record_type": {"type": "string"},
                "material_id": {"type": "integer", "minimum": 1},
                "citation_format": {
                    "type": "string",
                    "enum": ["bibtex", "gbt7714", "apa", "ieee", "ris", "csljson"],
                    "default": "bibtex",
                },
                "max_materials": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                "passages_per_material": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
            },
            "additionalProperties": False,
        },
        "validator": _validate_synthesize_evidence_args,
        "handler": _handle_synthesize_evidence,
    },
    "teaminfo_governance_audit": {
        "description": "Audit research stats, pending suggested metadata queue, and unclassified journals.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "integer", "minimum": 1},
                "year_from": {"type": "integer", "minimum": 1900, "maximum": 2100},
                "year_to": {"type": "integer", "minimum": 1900, "maximum": 2100},
                "sample_limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "additionalProperties": False,
        },
        "validator": _validate_governance_audit_args,
        "handler": _handle_governance_audit,
    },
}

_READ_ONLY_TOOLS = frozenset(
    {
        "teaminfo_whoami",
        "teaminfo_capabilities",
        "teaminfo_search",
        "teaminfo_search_passages",
        "teaminfo_get_material",
        "teaminfo_read_text",
        "teaminfo_download",
        "teaminfo_preview_page_matches",
        "teaminfo_cite",
        "teaminfo_similar_materials",
        "teaminfo_material_graph",
        "teaminfo_diff_versions",
        "teaminfo_zip_entries",
        "teaminfo_zip_member_download",
        "teaminfo_list_tree",
        "teaminfo_folder_download",
        "teaminfo_recent",
        "teaminfo_starred",
        "teaminfo_notifications",
        "teaminfo_check_hash",
        "teaminfo_batch_status",
        "teaminfo_deleted_list",
        "teaminfo_share_list",
        "teaminfo_collection_list",
        "teaminfo_collection_get",
        "teaminfo_collection_export",
        "teaminfo_tag_list",
        "teaminfo_folder_template_list",
        "teaminfo_group_memberships",
        "teaminfo_materials_export",
        "teaminfo_publications_compile",
        "teaminfo_journals_list",
        "teaminfo_suggested_metadata_list",
        "teaminfo_stats_research",
        "teaminfo_synthesize_evidence",
        "teaminfo_governance_audit",
    }
)

_DESTRUCTIVE_TOOLS = frozenset(
    {
        "teaminfo_soft_delete",
        "teaminfo_folder_delete",
        "teaminfo_annotate_delete",
        "teaminfo_relate_delete",
        "teaminfo_collection_remove_item",
        "teaminfo_collection_delete",
        "teaminfo_tag_merge",
        "teaminfo_group_remove_member",
        "teaminfo_share_revoke",
        "teaminfo_journals_merge",
    }
)

_IDEMPOTENT_MUTATIONS = frozenset(
    {
        "teaminfo_star",
        "teaminfo_unstar",
        "teaminfo_material_lock",
        "teaminfo_folder_lock",
        "teaminfo_notification_read",
        "teaminfo_review",
        "teaminfo_bulk_review",
        "teaminfo_update_material",
        "teaminfo_folder_rename",
        "teaminfo_folder_move",
        "teaminfo_folder_restore",
        "teaminfo_folder_template_apply",
        "teaminfo_folder_template_backfill",
        "teaminfo_restore",
        "teaminfo_version_restore",
        "teaminfo_version_retry",
        "teaminfo_material_reextract",
        "teaminfo_lifecycle_transition",
        "teaminfo_bulk_lifecycle",
        "teaminfo_bulk_metadata",
        "teaminfo_adopt_metadata",
        "teaminfo_suggested_metadata_review",
        "teaminfo_journals_sync",
        "teaminfo_collection_add_item",
        "teaminfo_collection_reorder",
        "teaminfo_group_set_role",
        "teaminfo_group_settings",
        "teaminfo_annotate_resolve",
        "teaminfo_cross_group_move",
        "teaminfo_sync_push",
        "teaminfo_sync_pull",
        "teaminfo_soft_delete",
        "teaminfo_folder_delete",
        "teaminfo_annotate_delete",
        "teaminfo_relate_delete",
        "teaminfo_collection_remove_item",
        "teaminfo_collection_delete",
        "teaminfo_group_remove_member",
        "teaminfo_share_revoke",
    }
)


def _tool_annotations(name: str) -> dict[str, bool]:
    read_only = name in _READ_ONLY_TOOLS
    destructive = name in _DESTRUCTIVE_TOOLS
    idempotent = True if read_only else (name in _IDEMPOTENT_MUTATIONS)
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": False,
    }


for _tname, _tspec in TOOL_SPECS.items():
    _tspec["annotations"] = _tool_annotations(_tname)

_PROFILE_READ = frozenset(
    {
        "teaminfo_whoami",
        "teaminfo_capabilities",
        "teaminfo_search",
        "teaminfo_search_passages",
        "teaminfo_get_material",
        "teaminfo_read_text",
        "teaminfo_download",
        "teaminfo_preview_page_matches",
        "teaminfo_cite",
        "teaminfo_similar_materials",
        "teaminfo_material_graph",
        "teaminfo_diff_versions",
        "teaminfo_zip_entries",
        "teaminfo_zip_member_download",
        "teaminfo_list_tree",
        "teaminfo_folder_download",
        "teaminfo_recent",
        "teaminfo_starred",
        "teaminfo_notifications",
        "teaminfo_check_hash",
        "teaminfo_batch_status",
        "teaminfo_deleted_list",
        "teaminfo_share_list",
        "teaminfo_collection_list",
        "teaminfo_collection_get",
        "teaminfo_collection_export",
        "teaminfo_tag_list",
        "teaminfo_folder_template_list",
        "teaminfo_journals_list",
        "teaminfo_suggested_metadata_list",
        "teaminfo_stats_research",
        "teaminfo_synthesize_evidence",
        "teaminfo_governance_audit",
    }
)

_PROFILE_CORE = frozenset(
    {
        "teaminfo_whoami",
        "teaminfo_search",
        "teaminfo_search_passages",
        "teaminfo_preview_page_matches",
        "teaminfo_get_material",
        "teaminfo_read_text",
        "teaminfo_download",
        "teaminfo_cite",
        "teaminfo_stats_research",
        "teaminfo_synthesize_evidence",
        "teaminfo_governance_audit",
        "teaminfo_similar_materials",
        "teaminfo_material_graph",
        "teaminfo_list_tree",
        "teaminfo_upload",
        "teaminfo_update_material",
        "teaminfo_annotate_add",
        "teaminfo_bib_import",
        "teaminfo_suggested_metadata_list",
    }
)

TOOL_PROFILES: dict[str, frozenset[str]] = {
    "core": _PROFILE_CORE,
    "read": _PROFILE_READ,
    "research": _PROFILE_READ
    | frozenset(
        {
            "teaminfo_upload",
            "teaminfo_upload_chunked",
            "teaminfo_update_material",
            "teaminfo_version_replace",
            "teaminfo_adopt_metadata",
            "teaminfo_suggested_metadata_review",
            "teaminfo_material_reextract",
            "teaminfo_convert_to_zip",
            "teaminfo_publications_compile",
            "teaminfo_materials_export",
            "teaminfo_bib_import",
            "teaminfo_annotate_add",
            "teaminfo_relate_add",
            "teaminfo_star",
            "teaminfo_unstar",
            "teaminfo_collection_create",
            "teaminfo_collection_add_item",
            "teaminfo_collection_reorder",
            "teaminfo_collection_remove_item",
            "teaminfo_sync_push",
            "teaminfo_sync_pull",
            "teaminfo_share_create",
            "teaminfo_share_revoke",
        }
    ),
    "collab": _PROFILE_READ
    | frozenset(
        {
            "teaminfo_annotate_add",
            "teaminfo_annotate_resolve",
            "teaminfo_annotate_delete",
            "teaminfo_relate_add",
            "teaminfo_relate_delete",
            "teaminfo_collection_create",
            "teaminfo_collection_add_item",
            "teaminfo_collection_reorder",
            "teaminfo_collection_remove_item",
            "teaminfo_collection_delete",
            "teaminfo_notification_read",
            "teaminfo_star",
            "teaminfo_unstar",
            "teaminfo_review",
            "teaminfo_bulk_review",
            "teaminfo_suggested_metadata_review",
            "teaminfo_lifecycle_transition",
            "teaminfo_share_create",
            "teaminfo_share_revoke",
        }
    ),
    "admin": _PROFILE_READ
    | frozenset(
        {
            "teaminfo_organize_materials",
            "teaminfo_bulk_review",
            "teaminfo_folder_create",
            "teaminfo_folder_rename",
            "teaminfo_folder_move",
            "teaminfo_folder_delete",
            "teaminfo_folder_restore",
            "teaminfo_folder_lock",
            "teaminfo_folder_template_create",
            "teaminfo_folder_template_apply",
            "teaminfo_folder_template_backfill",
            "teaminfo_journals_sync",
            "teaminfo_journals_merge",
            "teaminfo_material_lock",
            "teaminfo_material_reextract",
            "teaminfo_suggested_metadata_review",
            "teaminfo_soft_delete",
            "teaminfo_restore",
            "teaminfo_version_restore",
            "teaminfo_version_retry",
            "teaminfo_cross_group_move",
            "teaminfo_extract_zip",
            "teaminfo_bulk_metadata",
            "teaminfo_bulk_lifecycle",
            "teaminfo_tag_merge",
            "teaminfo_group_memberships",
            "teaminfo_group_set_role",
            "teaminfo_group_remove_member",
            "teaminfo_group_settings",
            "teaminfo_group_transfer_ownership",
            "teaminfo_share_create",
            "teaminfo_share_revoke",
        }
    ),
    "all": frozenset(TOOL_SPECS.keys()),
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": name,
        "description": spec["description"],
        "inputSchema": spec["inputSchema"],
        "annotations": spec["annotations"],
    }
    for name, spec in TOOL_SPECS.items()
]

RESOURCE_TEMPLATES: list[dict[str, Any]] = [
    {
        "uriTemplate": "teaminfo://materials/{id}",
        "name": "Material Metadata",
        "description": "JSON metadata, version tokens, citations, annotations, and relations for a TeamInfo material.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "teaminfo://materials/{id}/text",
        "name": "Material Extracted Text",
        "description": "Bounded extracted text slice (up to 50000 chars) for a TeamInfo material.",
        "mimeType": "text/plain",
    },
]

MCP_PROMPTS: dict[str, dict[str, Any]] = {
    "literature-review": {
        "name": "literature-review",
        "description": "Search TeamInfo materials, inspect matching passages/pages, and synthesize findings with citations.",
        "arguments": [
            {"name": "topic", "description": "Research topic or query keywords", "required": True},
            {"name": "group_id", "description": "Optional ArchiveGroup ID to scope search", "required": False},
        ],
    },
    "citation-compile": {
        "name": "citation-compile",
        "description": "Filter accessible publications and export formatted citations or compile a grant bundle.",
        "arguments": [
            {"name": "query", "description": "Author, journal, year, or keyword filter", "required": False},
            {
                "name": "format",
                "description": "Citation format (bibtex, gbt7714, apa, ieee, ris, csljson)",
                "required": False,
            },
        ],
    },
    "paper-triage": {
        "name": "paper-triage",
        "description": "Inspect material metadata, extracted text slice, page matches, and review/lifecycle status.",
        "arguments": [
            {"name": "material_id", "description": "Target Material ID", "required": True},
        ],
    },
    "sync-preflight": {
        "name": "sync-preflight",
        "description": "Run a safe dry-run preflight before pushing or pulling a local folder tree.",
        "arguments": [
            {"name": "direction", "description": "Sync direction ('push' or 'pull')", "required": True},
            {"name": "folder_id", "description": "Remote TeamInfo Folder ID", "required": True},
            {"name": "local_dir", "description": "Local directory path", "required": True},
        ],
    },
}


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


def _resolve_active_tool_names(
    *,
    profile: str | None = None,
    tools_csv: str | None = None,
) -> set[str]:
    eff_profile = (
        profile if profile is not None else os.environ.get("TEAMINFO_MCP_PROFILE", "")
    ).strip().lower() or "all"
    if eff_profile not in TOOL_PROFILES:
        valid = ", ".join(sorted(TOOL_PROFILES))
        raise ValueError(f"Unknown MCP profile {eff_profile!r}; expected one of: {valid}.")
    allowed = set(TOOL_PROFILES[eff_profile])

    raw_tools = tools_csv if tools_csv is not None else os.environ.get("TEAMINFO_MCP_TOOLS", "")
    cleaned_tools = [t.strip() for t in str(raw_tools or "").split(",") if t.strip()]
    if cleaned_tools:
        unknown = sorted(set(cleaned_tools) - set(TOOL_SPECS.keys()))
        if unknown:
            raise ValueError(f"Unknown MCP tool(s) in --tools/TEAMINFO_MCP_TOOLS: {', '.join(unknown)}.")
        allowed &= set(cleaned_tools)
    return allowed


def _get_active_tool_names(allowed_tools: set[str] | None = None) -> set[str]:
    if allowed_tools is not None:
        return allowed_tools
    if _ACTIVE_TOOL_NAMES is not None:
        return _ACTIVE_TOOL_NAMES
    if os.environ.get("TEAMINFO_MCP_PROFILE", "").strip() or os.environ.get("TEAMINFO_MCP_TOOLS", "").strip():
        return _resolve_active_tool_names()
    return set(TOOL_SPECS.keys())


def _should_use_subprocess(force_subprocess: bool = False) -> bool:
    if force_subprocess or _FORCE_SUBPROCESS:
        return True
    env_flag = os.environ.get("TEAMINFO_MCP_SUBPROCESS", "").strip().lower()
    if env_flag in ("1", "true", "yes"):
        return True
    return subprocess.run is not _ORIG_SUBPROCESS_RUN


def _get_cli_module() -> Any:
    global _CACHED_CLI_MODULE
    with _CLI_EXEC_LOCK:
        if _CACHED_CLI_MODULE is None:
            spec = importlib.util.spec_from_file_location("teaminfo_mcp_cli", CLI_PATH)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"Cannot load CLI module from {CLI_PATH}")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _CACHED_CLI_MODULE = mod
        return _CACHED_CLI_MODULE


def _insert_flag_before_sep(cli_args: list[str], flag: str) -> list[str]:
    if "--" in cli_args:
        sep_idx = cli_args.index("--")
        return [*cli_args[:sep_idx], flag, *cli_args[sep_idx:]]
    return [*cli_args, flag]


def _exec_cli(
    cli_args: list[str],
    stdin_text: str | None = None,
    *,
    force_subprocess: bool = False,
) -> tuple[int, str, str]:
    final_args = _insert_flag_before_sep(cli_args, "--json") if "--json" not in cli_args else list(cli_args)
    timeout = _resolve_mcp_timeout()

    if _should_use_subprocess(force_subprocess):
        cmd = [sys.executable, str(CLI_PATH), *final_args]
        sub_env = os.environ.copy()
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=sub_env,
        )
        return (
            int(proc.returncode),
            _scrub_pat_literals(proc.stdout or ""),
            _scrub_pat_literals(proc.stderr or ""),
        )

    inproc_args = _insert_flag_before_sep(final_args, f"--timeout={timeout}")
    with _CLI_EXEC_LOCK:
        cli_mod = _get_cli_module()
        orig_stdin, orig_stdout, orig_stderr = sys.stdin, sys.stdout, sys.stderr
        out_buf = io.BytesIO()
        err_buf = io.BytesIO()
        out_wrap = io.TextIOWrapper(out_buf, encoding="utf-8", errors="replace", write_through=True)
        err_wrap = io.TextIOWrapper(err_buf, encoding="utf-8", errors="replace", write_through=True)
        sys.stdin = io.StringIO(stdin_text or "")
        sys.stdout = out_wrap
        sys.stderr = err_wrap
        rc = 0
        try:
            try:
                rc = int(cli_mod.main(inproc_args))
            except SystemExit as exc:
                if isinstance(exc.code, int):
                    rc = exc.code
                elif exc.code is None:
                    rc = 0
                else:
                    rc = 1
        finally:
            try:
                out_wrap.flush()
            except OSError:
                pass
            try:
                err_wrap.flush()
            except OSError:
                pass
            sys.stdin = orig_stdin
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr
            try:
                out_wrap.detach()
            except Exception:
                pass
            try:
                err_wrap.detach()
            except Exception:
                pass
        return (
            rc,
            _scrub_pat_literals(out_buf.getvalue().decode("utf-8", errors="replace")),
            _scrub_pat_literals(err_buf.getvalue().decode("utf-8", errors="replace")),
        )


def _format_cli_error_payload(returncode: int, raw_stderr: str) -> dict[str, Any]:
    cleaned_stderr = _scrub_pat_literals((raw_stderr or "").strip())
    err_payload: dict[str, Any] = {
        "code": "CLI_ERROR",
        "message": cleaned_stderr or f"CLI exited with code {returncode}",
        "details": {},
        "exit_code": returncode,
    }
    if cleaned_stderr:
        try:
            parsed = json.loads(cleaned_stderr)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                err_obj = _scrub_pat_literals(parsed["error"])
                err_payload = {
                    "code": err_obj.get("code", "CLI_ERROR"),
                    "message": err_obj.get("message", err_payload["message"]),
                    "details": err_obj.get("details") if isinstance(err_obj.get("details"), dict) else {},
                    "exit_code": err_obj.get("exit_code", returncode),
                }
        except json.JSONDecodeError:
            pass
    return err_payload


def _call_tool(
    name: str,
    arguments: Any,
    *,
    force_subprocess: bool = False,
) -> dict[str, Any]:
    spec = TOOL_SPECS.get(name)
    if spec is None:
        raise KeyError(name)
    _validate_tool_arguments(spec, arguments)
    validator = spec.get("validator")
    if validator is not None:
        validator(arguments)
    timeout = _resolve_mcp_timeout()
    handler = spec.get("handler")
    if handler is not None:
        try:
            is_err, payload = handler(arguments, force_subprocess=force_subprocess)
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
        except Exception as exc:
            err_payload = {
                "code": "CLI_EXEC_ERROR",
                "message": _scrub_pat_literals(f"Failed to execute CLI command: {exc}"),
                "details": {},
            }
            return {
                "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
                "isError": True,
            }
        return {
            "content": [{"type": "text", "text": json.dumps(_scrub_pat_literals(payload), ensure_ascii=False)}],
            "isError": bool(is_err),
        }

    cli_args, stdin_text = spec["builder"](arguments)
    try:
        rc, out_text, err_text = _exec_cli(cli_args, stdin_text, force_subprocess=force_subprocess)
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
    except Exception as exc:
        err_payload = {
            "code": "CLI_EXEC_ERROR",
            "message": _scrub_pat_literals(f"Failed to execute CLI command: {exc}"),
            "details": {},
        }
        return {
            "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
            "isError": True,
        }

    if rc == 0:
        cleaned_out = _scrub_pat_literals((out_text or "").strip() or "{}")
        return {"content": [{"type": "text", "text": cleaned_out}], "isError": False}

    err_payload = _format_cli_error_payload(rc, err_text)
    return {
        "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
        "isError": True,
    }


def _list_recent_resources(*, force_subprocess: bool = False) -> list[dict[str, Any]]:
    try:
        rc, out_text, _ = _exec_cli(["recent", "--limit=20"], None, force_subprocess=force_subprocess)
    except (subprocess.TimeoutExpired, OSError, Exception):
        return []
    if rc != 0 or not out_text.strip():
        return []
    try:
        data = json.loads(out_text)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []

    seen_ids: set[int] = set()
    resources: list[dict[str, Any]] = []

    def _add_mat(mat_obj: Any) -> None:
        if not isinstance(mat_obj, dict):
            return
        mid = mat_obj.get("id")
        if not isinstance(mid, int) or isinstance(mid, bool) or mid in seen_ids:
            return
        seen_ids.add(mid)
        title = _scrub_pat_literals(str(mat_obj.get("title") or f"Material {mid}"))
        resources.append(
            {
                "uri": f"teaminfo://materials/{mid}",
                "name": title,
                "mimeType": "application/json",
            }
        )

    for entry in data.get("personal_items") or []:
        if isinstance(entry, dict):
            _add_mat(entry.get("material"))
    for entry in data.get("team_accesses") or []:
        if isinstance(entry, dict):
            _add_mat(entry.get("material"))
    for mat in data.get("team_updates") or []:
        _add_mat(mat)
    return resources


def _read_resource(uri: Any, *, force_subprocess: bool = False) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
    if not isinstance(uri, str):
        return None, (-32602, "Invalid params: 'uri' must be a string.")
    match = _RESOURCE_URI_RE.match(uri.strip())
    if not match:
        return None, (-32602, f"Invalid or unsupported resource URI: {uri!r}")
    material_id = int(match.group(1))
    is_text = bool(match.group(2))
    cli_args = ["text", "--limit=50000", "--", str(material_id)] if is_text else ["get", "--", str(material_id)]
    try:
        rc, out_text, err_text = _exec_cli(cli_args, None, force_subprocess=force_subprocess)
    except (subprocess.TimeoutExpired, OSError, Exception) as exc:
        return None, (-32002, _scrub_pat_literals(f"Failed to read resource {uri}: {exc}"))
    if rc != 0:
        err_obj = _format_cli_error_payload(rc, err_text)
        return None, (-32002, _scrub_pat_literals(f"{err_obj['code']}: {err_obj['message']}"))

    cleaned_out = _scrub_pat_literals((out_text or "").strip())
    if is_text:
        text_body = cleaned_out
        if cleaned_out:
            try:
                parsed = json.loads(cleaned_out)
                if isinstance(parsed, dict) and "text" in parsed:
                    text_body = _scrub_pat_literals(str(parsed.get("text") or ""))
            except json.JSONDecodeError:
                pass
        return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": text_body}]}, None

    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": cleaned_out or "{}"}]}, None


def _get_prompt_result(name: Any, arguments: Any) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
    if not isinstance(name, str) or name not in MCP_PROMPTS:
        return None, (-32602, f"Unknown prompt: {name!r}")
    if arguments is None:
        args_dict: dict[str, Any] = {}
    elif isinstance(arguments, dict):
        args_dict = {str(k): _scrub_pat_literals(str(v)) for k, v in arguments.items() if v is not None}
    else:
        return None, (-32602, "Invalid params: 'arguments' must be an object.")

    prompt_meta = MCP_PROMPTS[name]
    for arg_spec in prompt_meta["arguments"]:
        if arg_spec.get("required") and not args_dict.get(arg_spec["name"], "").strip():
            return None, (-32602, f"Missing required prompt argument: {arg_spec['name']}")

    safety_note = (
        "Safety constraints: never log or pass raw ti_pat_* tokens in commands/outputs; "
        "always run --dry-run before live writes/sync; verify version_token before mutations."
    )
    if name == "literature-review":
        topic = args_dict["topic"]
        group_part = f" scoped to group_id={args_dict['group_id']}" if args_dict.get("group_id") else ""
        text = (
            f"Conduct a literature review on '{topic}'{group_part}.\n"
            "1. Call teaminfo_search and teaminfo_search_passages to find matching materials and page hits.\n"
            "2. Use teaminfo_preview_page_matches and teaminfo_read_text (limit <= 50000) to inspect key passages.\n"
            "3. Call teaminfo_cite and teaminfo_material_graph to compile formatted citations and related works.\n"
            + safety_note
        )
    elif name == "citation-compile":
        query = args_dict.get("query", "")
        fmt = args_dict.get("format", "bibtex")
        text = (
            f"Compile citations (format={fmt}) for accessible publications"
            + (f" matching '{query}'" if query else "")
            + ".\n1. Call teaminfo_cite to preview matching publication metadata.\n"
            "2. Use teaminfo_publications_compile when generating an archive bundle.\n" + safety_note
        )
    elif name == "paper-triage":
        mid = args_dict["material_id"]
        text = (
            f"Triage material_id={mid}.\n"
            "1. Read teaminfo_get_material for metadata, version_token, and suggested metadata.\n"
            "2. Inspect teaminfo_read_text (offset=0, limit=20000) and teaminfo_annotate_list.\n"
            "3. Recommend lifecycle or metadata adoption actions only after user confirmation.\n" + safety_note
        )
    else:  # sync-preflight
        direction = args_dict["direction"]
        fid = args_dict["folder_id"]
        local_dir = args_dict["local_dir"]
        text = (
            f"Run sync preflight ({direction}) between folder_id={fid} and '{local_dir}'.\n"
            f"1. Invoke teaminfo_sync_{'push' if direction == 'push' else 'pull'} with dry_run=true.\n"
            "2. Review planned uploads/replacements/downloads, conflicts, and manifest watermark skips with the user before executing live sync.\n"
            + safety_note
        )

    return {
        "description": prompt_meta["description"],
        "messages": [
            {
                "role": "user",
                "content": {"type": "text", "text": _scrub_pat_literals(text)},
            }
        ],
    }, None


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": _scrub_pat_literals(message)}}


def handle_jsonrpc_line(
    raw_line: str,
    *,
    allowed_tools: set[str] | None = None,
    force_subprocess: bool = False,
) -> dict[str, Any] | None:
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
        req_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        if req_ver in SUPPORTED_PROTOCOL_VERSIONS:
            negotiated = req_ver
        elif req_ver is None:
            negotiated = "2024-11-05"
        else:
            negotiated = PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "teaminfo-library", "version": CLI_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        active_names = _get_active_tool_names(allowed_tools)
        tools = [t for t in TOOL_DEFINITIONS if t["name"] in active_names]
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
    if method == "tools/call":
        if not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: expected object")
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        active_names = _get_active_tool_names(allowed_tools)
        if not isinstance(tool_name, str) or tool_name not in TOOL_SPECS or tool_name not in active_names:
            return _error_response(req_id, -32602, f"Unknown tool: {tool_name!r}")
        try:
            result = _call_tool(tool_name, arguments, force_subprocess=force_subprocess)
        except ValueError as exc:
            return _error_response(req_id, -32602, f"Invalid params: {exc}")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    if method == "resources/templates/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": RESOURCE_TEMPLATES}}
    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"resources": _list_recent_resources(force_subprocess=force_subprocess)},
        }
    if method == "resources/read":
        if not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: expected object")
        res_payload, err_info = _read_resource(params.get("uri"), force_subprocess=force_subprocess)
        if err_info is not None:
            return _error_response(req_id, err_info[0], err_info[1])
        return {"jsonrpc": "2.0", "id": req_id, "result": res_payload}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": list(MCP_PROMPTS.values())}}
    if method == "prompts/get":
        if not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: expected object")
        prompt_res, err_info = _get_prompt_result(params.get("name"), params.get("arguments"))
        if err_info is not None:
            return _error_response(req_id, err_info[0], err_info[1])
        return {"jsonrpc": "2.0", "id": req_id, "result": prompt_res}

    return _error_response(req_id, -32601, f"Method not found: {method}")


def main(argv: list[str] | None = None) -> int:
    global _ACTIVE_TOOL_NAMES, _FORCE_SUBPROCESS
    parser = argparse.ArgumentParser(
        prog="teaminfo_mcp.py",
        description="Zero-dependency MCP stdio JSON-RPC 2.0 server wrapping teaminfo_cli.py.",
    )
    parser.add_argument("--version", action="version", version=f"teaminfo_mcp {CLI_VERSION}")
    parser.add_argument(
        "--profile",
        choices=("core", "read", "research", "collab", "admin", "all"),
        default=None,
        help="Expose a curated subset of tools (default: TEAMINFO_MCP_PROFILE or 'all')",
    )
    parser.add_argument(
        "--tools",
        default=None,
        help="Comma-separated list of MCP tool names to expose (overrides/narrows profile; env TEAMINFO_MCP_TOOLS)",
    )
    parser.add_argument(
        "--subprocess",
        action="store_true",
        help="Force subprocess-per-call execution instead of low-latency in-process dispatch",
    )
    parsed = parser.parse_args(argv)

    try:
        allowed_tools = _resolve_active_tool_names(profile=parsed.profile, tools_csv=parsed.tools)
    except ValueError as exc:
        sys.stderr.write(f"ERROR: {_scrub_pat_literals(str(exc))}\n")
        return 2

    prev_tools = _ACTIVE_TOOL_NAMES
    prev_sub = _FORCE_SUBPROCESS
    _ACTIVE_TOOL_NAMES = allowed_tools
    _FORCE_SUBPROCESS = bool(parsed.subprocess)
    try:
        for raw_line in sys.stdin:
            if not raw_line.strip():
                continue
            resp = handle_jsonrpc_line(
                raw_line,
                allowed_tools=allowed_tools,
                force_subprocess=bool(parsed.subprocess),
            )
            if resp is not None:
                _emit(resp)
    finally:
        _ACTIVE_TOOL_NAMES = prev_tools
        _FORCE_SUBPROCESS = prev_sub
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
