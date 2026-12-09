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
    for key, flag in (("year", "--year"), ("group", "--group"), ("page", "--page"), ("page_size", "--page-size")):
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
        ("title", "--title"),
        ("author", "--author"),
        ("author_role", "--author-role"),
        ("journal", "--journal"),
        ("q", "--q"),
        ("status", "--status"),
        ("output", "--output"),
    ):
        if args.get(key) is not None:
            cli.append(f"{flag}={args[key]}")
    for key, flag in (("year", "--year"), ("group", "--group")):
        if args.get(key) is not None:
            cli.append(f"{flag}={int(args[key])}")
    cli.extend(_str_list_arg("--tag", args.get("tags")))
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
    cli.extend(["--", str(int(args["group_id"])), str(int(args["template_id"]))])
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
    cli.extend(["--", str(int(args["folder_id"])), str(args["local_dir"])])
    return cli, None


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
        "description": "Compile filtered accessible publications into an annual/grant ZIP bundle (summary.xlsx, REPORT.md, references.bib, attachments).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}},
                "title": {"type": "string"},
                "year": {"type": "integer"},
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
        "description": "List members inside a ZIP material archive without extracting.",
        "inputSchema": {
            "type": "object",
            "required": ["material_id"],
            "properties": {"material_id": {"type": "integer"}},
            "additionalProperties": False,
        },
        "builder": _build_zip_entries_args,
    },
    "teaminfo_zip_member_download": {
        "description": "Download a single member from a ZIP material archive to a local path.",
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
        "description": "Apply a folder template into a project group or target parent folder.",
        "inputSchema": {
            "type": "object",
            "required": ["group_id", "template_id"],
            "properties": {
                "group_id": {"type": "integer"},
                "template_id": {"type": "integer"},
                "parent_folder_id": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        "builder": _build_folder_template_apply_args,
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
                "change_note": {"type": "string"},
                "on_conflict": {"type": "string", "enum": ["retry", "fail", "skip"]},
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
