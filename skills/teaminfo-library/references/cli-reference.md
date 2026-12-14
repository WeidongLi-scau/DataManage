# TeamInfo CLI Reference (`teaminfo_cli.py`)

## Contents

- [Invocation and Global Options](#invocation-and-global-options)
- [Configuration and Credential Precedence](#configuration-and-credential-precedence)
- [Exit Codes and Error Envelope](#exit-codes-and-error-envelope)
- [Authentication and Discovery Commands](#authentication-and-discovery-commands)
- [Search, Read, and Citation Commands](#search-read-and-citation-commands)
- [Upload, Update, and Batch Commands](#upload-update-and-batch-commands)
- [Folders, Stars, Filters, Annotations, and Relations](#folders-stars-filters-annotations-and-relations)
- [Soft Delete and Restore Commands](#soft-delete-and-restore-commands)
- [MCP Stdio Adapter (`teaminfo_mcp.py`)](#mcp-stdio-adapter-teaminfo_mcp.py)
- [Installer Options (`install.py`)](#installer-options-install.py)

## Invocation and Global Options

Always invoke the zero-dependency Python 3.9+ stdlib CLI through `python3` using the installed Skill path (`~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py`, or `%USERPROFILE%\.agents\skills\teaminfo-library\scripts\teaminfo_cli.py` on Windows):

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py [GLOBAL_OPTIONS] <command> [ARGS]
```

Global options (accepted before or after `<command>`):

- `--url URL`: TeamInfo base URL (`http://` or `https://`), overrides `TEAMINFO_URL` and config.
- `--profile PROFILE`: Credential profile name in `config.json`.
- `--timeout TIMEOUT`: HTTP timeout in seconds (default `30`).
- `--ca-bundle PATH`: Custom CA certificate bundle PEM path (overrides `TEAMINFO_CA_BUNDLE` and `SSL_CERT_FILE`).
- `--allow-insecure-http`: Explicitly allow sending a Bearer PAT over non-loopback plain `http://` (overrides default `INSECURE_HTTP_WITH_TOKEN` exit `2` refusal; also configurable via `TEAMINFO_ALLOW_INSECURE_HTTP=1`).
- `--json`: Output JSON to stdout (also formats errors as JSON to stderr).
- `--table`: Output aligned ASCII/UTF-8 table to stdout (mutually exclusive with `--json`).
- `--version`: Print `teaminfo_cli 1.0.0` and exit.

Transport guards: the CLI uses a bounded keep-alive pool (`_MAX_POOL_PER_HOST = 4`, `_MAX_POOL_KEYS = 16`), retries stale keep-alive socket resets strictly for idempotent `GET`/`HEAD`/`PUT` requests (never mutating `POST`/`PATCH`/`DELETE`), refuses HTTP `301`/`302`/`303`/`307`/`308` redirects (`UNSAFE_REDIRECT`, exit `6`) to prevent Authorization header leakage, refuses non-loopback plain `http://` PAT requests by default (`INSECURE_HTTP_WITH_TOKEN`, exit `2`), and caps `429 RATE_LIMITED` retries at `_MAX_RETRIES = 3` / `5.0s` total sleep.

## Configuration and Credential Precedence

1. **URL**: `--url` flag > `TEAMINFO_URL` env var > active profile `url` in config file.
2. **Token**: `TEAMINFO_TOKEN` env var > active profile `token` in config file. No `--token` CLI flag exists.
3. **Profile**: `--profile` flag > `TEAMINFO_PROFILE` env var > `active_profile` in config file > `"default"`.
4. **Config Path**: `TEAMINFO_CONFIG` env var > `$XDG_CONFIG_HOME/teaminfo/config.json` (POSIX) > `~/.config/teaminfo/config.json`.

`login` creates parent directories with `0700` and writes `config.json` with `0600` on POSIX. If an existing config file has group/other permissions (`mode & 0o077 != 0`), the CLI prints a `WARNING` to stderr and `doctor` flags `config_permissions_insecure`.

## Exit Codes and Error Envelope

| Exit Code | Constant | Meaning |
|---|---|---|
| `0` | `EXIT_OK` | Command succeeded |
| `2` | `EXIT_USAGE` | CLI usage/flag error, missing local file, `400`/`405`/`413`/`416`, `SKILL_VERSION_INCOMPATIBLE` |
| `3` | `EXIT_AUTH` | Missing credentials, `401 AUTH_INVALID`, `403 SCOPE_INSUFFICIENT`, `403 PERMISSION_DENIED` |
| `4` | `EXIT_NOT_FOUND` | `404 NOT_FOUND` |
| `5` | `EXIT_CONFLICT` | `409 CONFLICT_OPTIMISTIC_LOCK` or `409 HASH_DUPLICATE` |
| `6` | `EXIT_NETWORK` | `429 RATE_LIMITED`, `5xx`, TLS/network/JSON response errors |

Errors always write to `stderr`:

- Human mode: `ERROR [<CODE>]: <message>` plus `Details: {...}` when present.
- `--json` mode: `{"error": {"code": "...", "message": "...", "details": {...}, "exit_code": N}}`.

## Authentication and Discovery Commands

### `login`

Validate a PAT against `/api/v1/me/` and store it in `config.json` (`0600`). Requires `--url` or `TEAMINFO_URL`.

- `--token-stdin`: Read PAT from `stdin` (use this in headless/non-TTY environments instead of interactive `getpass`).

### `whoami`

Show resolved credential source, active profile, masked token (`ti_pat_xxxxxxxx_***`), user summary, token scopes, and token group-scoping (`is_group_scoped`, `allowed_group_ids`).

### `doctor`

Check `config.json` permissions (`0600`), warn on non-loopback `http://` URLs (`insecure_http_url`), verify `/api/v1/me/` and `/api/v1/capabilities/`, enforce `CLI_VERSION >= min_skill_version`, and warn on `skill_version_drift`.

### `me`

Fetch `/api/v1/me/` user info, token metadata (`scopes`, `is_group_scoped`, `allowed_group_ids`), accessible groups (including per-group `role`, `can_create`, `can_manage_folders`), collections, categories, and journals.

- `--section {all,user,token,groups,collections,categories,journals}`: Print a single subset (default `all`).

### `capabilities`

Fetch `/api/v1/capabilities/`: `server_version`, `skill_version`, `min_skill_version`, `limits` (`max_text_slice_limit`, `max_upload_size`, `max_batch_upload_size`, `max_upload_files`, `rate_limit_requests`), `supported_formats`, and `features` (`optimistic_locking`, `soft_delete_only`, `hard_purge_exposed: false`).

## Search, Read, and Citation Commands

### `search`

Query `GET /api/v1/materials/` (Meilisearch with DB fallback).

- Query & scope: `--q Q`, `--group GROUP`, `--folder FOLDER`, `--no-recursive`, `--category CATEGORY`, `--collection COLLECTION`, `--uploader UPLOADER`, `--tag TAG` (repeatable, AND-matched).
- Type & dates: `--record-type {material,publication,patent,project,thesis,code_data,teaching}`, `--type TYPE` (file extension), `--year YEAR`, `--after YYYY-MM-DD`, `--before YYYY-MM-DD`, `--document-after YYYY-MM-DD`, `--document-before YYYY-MM-DD`.
- Publication filters: `--author AUTHOR`, `--author-role {first,corresponding,first_corresponding,co_first,first_or_corresponding}`, `--journal JOURNAL`, `--volume VOLUME`, `--issue ISSUE`, `--doi DOI`.
- Star & output: `--starred` / `--no-starred`, `--sort {-created_at,created_at,-updated_at,updated_at,-document_date,document_date,title,-title}`, `--page PAGE`, `--page-size PAGE_SIZE` (`1..100`), `--fields FIELDS`.

### `get`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py get <material_id> [--ann-version ANN_VERSION]`

Returns full material metadata, `updated_at`, `version_token`, version history, citations, annotations, and accessible bidirectional relations.

### `text`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py text <material_id> [--offset OFFSET] [--limit LIMIT] [--version-id VERSION_ID]`

Reads sliced extracted full text (`offset >= 0`; server caps `limit <= 50000`, `400 VALIDATION_ERROR` if exceeded). Plain mode prints `text` to stdout and `[has_more=true; total_length=...; next --offset ...]` to stderr; `--json` returns full JSON metadata including `has_more`, `total_length`, and `truncated_at_extraction`.

### `download`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py download <material_id> [-o/--output OUTPUT] [--version-id VERSION_ID] [--force] [--range RANGE]`

Downloads binary content atomically via temp file + `os.replace`. Pass `-o -` for raw stdout or `--range bytes=0-1023` for partial reads; refuses to overwrite existing files unless `--force` is passed.

### `tree`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py tree <group_id> [--folder-id FOLDER_ID]`

Fetches the folder hierarchy (with `version_token` and `material_count`) for an `ArchiveGroup`.

### `starred` and `recent`

- `starred [--q Q] [--page PAGE] [--page-size PAGE_SIZE] [--fields FIELDS]`
- `recent [--tab {all,personal,team}] [--limit LIMIT] [--page PAGE] [--page-size PAGE_SIZE] [--fields FIELDS]` (`--limit` `1..50` when `--tab all`)

### `cite`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py cite [pos_ids ...] [--ids IDS] [--format {gbt7714,apa,bibtex,json,ris,csljson,ieee,csv,xlsx}] [--year YEAR] [--author AUTHOR] [--author-role ROLE] [--journal JOURNAL] [--group GROUP] [--q Q] [--page PAGE] [--page-size PAGE_SIZE] [--fields FIELDS] [-o/--output OUTPUT]`

Exports publication citations or tables (`bibtex` default, or `json` when `--json` is passed without `--format`).

### `stats-research`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py stats-research [--group GROUP] [--year-from YYYY] [--year-to YYYY]`

Queries `GET /api/v1/stats/research/` for publication totals, CAS/CCF tier distributions, author-role summaries, folder template deliverable completion, and review SLA metrics (`--group >= 1`, `--year-from`/`--year-to` in `1900..2100`).

### Discovery, Export & Graph Commands

- `search-passages [--q Q] [--group GROUP] [--record-type TYPE] [--material-id ID] [--page PAGE] [--page-size PAGE_SIZE]`: Search chunked OCR/extracted text passages with page numbers and character offsets (single-page PDFs, OCR images, and PDF-previewed Office documents such as `.docx`/`.pptx`/`.doc`/`.ppt`/`.xls` report `page_number: 1` or `1..N`, while unpaginated text/Markdown/code/`.xlsx` emit `page_number: null`).
- `page-matches <material_id> --q <query> [--version-id ID]`: Return matched PDF/document page numbers and snippets inside a material version.
- `zip-entries <material_id>` & `zip-download <material_id> --path MEMBER [-o OUTPUT] [--force]`: Inspect or download a single member from `.zip`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tar.xz`, `.7z`, or `.rar` archive materials.
- `share list <material_id>` | `share create <material_id> [--ttl-hours H | --ttl-days D | --expires-at ISO] [--max-views N] [--passcode CODE] [--no-download] [--label TEXT]` | `share revoke <material_id> <share_id>`: Manage external share links on manageable materials.
- `similar-materials <material_id> [--limit 1..20]`: Recommend ACL-filtered similar materials.
- `material-graph <material_id> [--hops {1,2}]`: Inspect 1-hop or 2-hop typed relation graph around a material.
- `notifications [--unread-only] [--page PAGE] [--page-size PAGE_SIZE]` & `notification-read [notification_id | --all]`: List or mark ACL-sanitized notifications as read.
- `materials-export [--q Q] [--group GROUP] [--format {csv,xlsx}] [-o/--output OUTPUT]`: Export ACL-filtered search results as CSV or Excel.
- `publications-compile [pos_ids ...] [--ids IDS] [--title TITLE] [--year YEAR] ... [-o/--output OUTPUT]`: Compile filtered publications into a ZIP report bundle (`REPORT.md` + `references.bib`).
- `collection-export <collection_id> [-o/--output OUTPUT]`: Export an accessible collection as an ACL-filtered ZIP.
- `batch-status <batch_id>`, `deleted-list`, `diff <material_id> [--v1 ID] [--v2 ID]`, `version-retry <material_id> [--version-id ID]`, `version-restore <material_id> <version_id> --expected-updated-at TOKEN`.
- `sync push <local_dir> --folder FOLDER_ID [--dry-run] [--confirm-public] [--change-note TEXT] [--on-conflict {fail,skip,retry}]`: Incrementally push local files (ignoring `.git`, `.teaminfoignore`, and `.teaminfo-sync-manifest.json`, skipping watermarked downloads tracked in `.teaminfo-sync-manifest.json`, auto-routing files `> max_upload_size` through chunked upload, and recovering from concurrent folder creation `409` via tree re-query; `--on-conflict` defaults to `fail`).
- `sync pull <folder_id> <local_dir> [--dry-run] [--on-conflict {skip,backup,overwrite}]`: Incrementally pull remote materials with `Content-Length` + SHA-256 verification (bypassing SHA comparison when `X-Watermark-Applied: 1` or `X-TeamInfo-Watermarked: 1` is present), writing `.teaminfo-sync-manifest.json` atomically (`--on-conflict` defaults to `skip`).

## Upload, Update, and Batch Commands

### `check-hash`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py check-hash [paths...] [--sha256 DIGEST]`

Computes local SHA-256 digests and/or checks explicit 64-char hex digests (chunked at 200 per request) against `POST /api/v1/materials/check-hash/` (`write` scope). Returns accessible duplicate matches only.

### `upload`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py upload <paths...> [OPTIONS]`

Automatically computes local SHA-256 hashes. With `--dry-run`, sends a metadata-only JSON pre-flight (`file_manifests` containing `filename`, `size`, and `sha256` — no file bytes transferred) to `POST /api/v1/materials/upload/`. Without `--dry-run`, calls `/api/v1/materials/check-hash/` first and exits `5` (`HASH_DUPLICATE`) if any hash already exists unless `--allow-duplicate` is passed.

- Safety & tree: `--dry-run`, `--allow-duplicate`, `--confirm-public`, `--preserve-tree`, `--relative-path RELATIVE_PATH` (repeatable, must match file count; mutually exclusive with `--preserve-tree`).
- Material metadata: `--group/--group-id GROUP_ID` (repeatable/CSV), `--folder/--folder-id FOLDER_ID`, `--category/--category-id CATEGORY_ID`, `--collection/--collection-id COLLECTION_ID` (repeatable/CSV), `--record-type {material,publication,patent,project,thesis,code_data,teaching}`, `--title TITLE`, `--description DESCRIPTION`, `--tags TAGS`, `--document-date YYYY-MM-DD`, `--extra-metadata-json JSON_OBJ`, `--chunked`, `--chunk-size BYTES`, `--resume-upload-id UUID`.
- Publication metadata: `--authors AUTHORS`, `--author-role {first,corresponding,first_corresponding,co_first}`, `--corresponding-authors AUTHORS`, `--journal-id ID`, `--journal-name NAME`, `--year YEAR`, `--month MONTH`, `--pub-date YYYY-MM-DD`, `--volume VOLUME`, `--issue ISSUE`, `--pages PAGES`, `--doi DOI`, `--pub-url URL`, `--bibtex-raw BIBTEX`.

### `upload-chunked`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py upload-chunked <file> [--dry-run] [--chunk-size BYTES] [--resume-upload-id UUID] [--material-id ID] [--expected-updated-at TOKEN] [--allow-duplicate] [--confirm-public] [--duplicate-resolution {separate,new_version}] [--duplicate-target-material-id ID] [METADATA_OPTIONS]`

Resumable chunked upload for large files (up to 2 GiB) using `init` -> `PUT chunk` (with `X-Chunk-Sha256`) -> `complete`, or `--resume-upload-id` to upload only `missing_chunks`.

### `replace`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py replace <material_id> <file> --expected-updated-at TOKEN`

Uploads a replacement file creating a new material version. `--expected-updated-at` is required.

### `update`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py update <material_id> --expected-updated-at TOKEN [OPTIONS]`

Updates metadata (`PATCH /api/v1/materials/<id>/`). `--expected-updated-at` is required.

- Fields: `--title TITLE`, `--description DESCRIPTION`, `--category/--category-id ID | --clear-category`, `--tags TAGS` (replaces existing tags), `--record-type {material,publication,patent,project,thesis,code_data,teaching}`, `--document-date YYYY-MM-DD | --clear-document-date`, `--group/--group-id ID` (repeatable/CSV), `--collection/--collection-id ID | --clear-collections`, `--publication-json JSON_OBJ`, `--extra-metadata-json JSON_OBJ`, `--confirm-public`.

### `review`, `lifecycle`, `bulk-lifecycle`, `adopt-metadata`, `convert-to-zip`, `bulk-metadata`, `lock`

- `review <material_id> (--due-date YYYY-MM-DD | --clear-due-date) (--due-note TEXT | --clear-due-note) (--assigned-reviewer USER | --clear-reviewer) [--expected-updated-at TOKEN]`: Assign or clear review deadline, note, and reviewer.
- `lifecycle <material_id> <status> --expected-updated-at TOKEN` & `bulk-lifecycle <status> (--material-ids IDS | --items-file PATH)`: Transition `draft` / `in_review` / `approved` / `final` / `archived`.
- `adopt-metadata <material_id> --expected-updated-at TOKEN [--fields FIELD] [--overwrite] [--mode {fill_empty,overwrite}]`: Adopt extracted metadata fields.
- `convert-to-zip <material_id> --expected-updated-at TOKEN`: Safely convert `.tar.gz`/`.tgz`/`.7z`/`.rar` into a sanitized `.zip` version.
- `bulk-metadata (--file PATH | --rows-json JSON) [--dry-run]`: Batch-update structured metadata rows.
- `lock <material_id> (--lock | --unlock) [--expected-updated-at TOKEN]` & `folder-lock <folder_id> (--lock | --unlock)`: Lock or unlock materials and folders.

### `organize`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py organize [TARGET_SELECTOR] [OPERATIONS] [--dry-run] [--confirm-cross-group] [--confirm-public]`

Executes `POST /api/v1/materials/batch-organize/` atomically (max 200 items, per-item optimistic lock).

- Target items (one or more):
  - `--item ID:TOKEN` (repeatable)
  - `--items-file PATH` (JSON list `[{"material_id": 1, "expected_updated_at": "..."}]` or JSON object `{"1": "token"}`)
  - `--ids IDS` + `--expected-updated-at TOKEN_OR_JSON_MAP`
- Operations: `--folder/--folder-id ID`, `--category/--category-id ID | --clear-category`, `--group/--add-groups/--add-group-id IDS`, `--remove-groups/--remove-group-id IDS`, `--set-groups/--set-group-id IDS`, `--add-collections/--add-collection-id IDS`, `--remove-collections/--remove-collection-id IDS`, `--add-tags TAGS`, `--remove-tags TAGS`, `--set-tags TAGS`.
- Safety: `--dry-run`, `--confirm-cross-group` (alias `--authorization-confirmed`, staff/superuser only when changing group authorization), `--confirm-public`.

### `bib-import`

`python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py bib-import [source | -] [--bibtex-stdin] [OPTIONS]`

Calls `POST /api/v1/publications/import-bib/`.

- `--dry-run`: Parse BibTeX and annotate `has_duplicate` / `index` without writing.
- Target metadata: `--group/--group-id ID`, `--category/--category-id ID`, `--collection/--collection-id ID`.
- Publication defaults & overrides: `--author-role {first,corresponding,first_corresponding,co_first}`, `--corresponding-authors AUTHORS`, `--journal-abbreviation ABBR`, `--entry-overrides-json JSON` (JSON array or index-keyed object mapped to `entry_overrides`).
- Selection & safety: `--selected-indices INDICES` (0-based repeatable/CSV), `--no-skip-duplicates`, `--confirm-public`.

## Folders, Stars, Filters, Annotations, and Relations

- `folder create <group_id> <name> [--parent-id ID] [--description TEXT]`
- `folder rename <folder_id> <name> --expected-updated-at TOKEN [--description TEXT]`
- `folder move <folder_id> (--parent-id ID | --to-root) --expected-updated-at TOKEN [--confirm-cross-group]`
- `folder delete <folder_id>` (soft-delete subtree into recycle bin)
- `folder restore <folder_id> [--parent-id ID | --to-root] [--name NAME]`
- `star <material_id>` / `unstar <material_id>`
- `filter list` / `filter save <name> (--query-string STR | --query-params-json JSON)` / `filter update <filter_id> --expected-updated-at TOKEN [--name NAME] [--query-string STR | --query-params-json JSON]` / `filter delete <filter_id>`
- `annotate list <material_id> [--version-number N]` / `annotate add <material_id> <body> [--version-id ID] [--version-number N]` / `annotate edit <annotation_id> --expected-updated-at TOKEN [--body TEXT] [--version-id ID] [--version-number N]` / `annotate delete <annotation_id>`
- `relate list <material_id>` / `relate add <material_id> <target_material_id> [--type {paper_dataset,paper_code,paper_slides,thesis_code,thesis_slides,project_doc,patent_paper,patent_transfer,course_material,related}]` / `relate remove <material_id> <relation_id>`

Both `filter update` and `annotate edit` require `--expected-updated-at` (missing/blank returns `MISSING_EXPECTED_UPDATED_AT`, exit `2`; stale/missing lock on `/api/v1/filters/saved/<id>/` or `/api/v1/annotations/<id>/` returns `409 CONFLICT_OPTIMISTIC_LOCK`, exit `5`).

## Soft Delete and Restore Commands

- `delete <material_id> [--expected-updated-at TOKEN]`: Soft-deletes material into the recycle bin and returns `restore_url`. Permanent purge is NOT exposed in the CLI or `/api/v1/`.
- `restore <material_id>`: Restores a soft-deleted material from the recycle bin.

## MCP Stdio Adapter (`teaminfo_mcp.py`)

Zero-dependency Python 3.9+ stdlib MCP server (`JSON-RPC 2.0`, negotiating protocol versions `2025-06-18`, `2025-03-26`, and `2024-11-05`) communicating strictly over `stdin`/`stdout` (diagnostics only to `stderr`), delegating every tool/resource action to `teaminfo_cli.py --json` via low-latency in-process dispatch (or subprocess mode when `--subprocess` / `TEAMINFO_MCP_SUBPROCESS=1` is set):

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_mcp.py [--profile core|read|research|collab|admin|all] [--tools TOOL1,TOOL2] [--subprocess]
```

- **Context Filtering & Profiles**: `--profile` (`TEAMINFO_MCP_PROFILE`, default `all`) narrows exposed tools to `core` (19 high-frequency read/research/audit tools under 15 KB schema budget), `read`, `research`, `collab`, `admin`, or `all`. `--tools` (`TEAMINFO_MCP_TOOLS`) filters by explicit comma-separated tool names (unknown names exit `2`). Every tool includes MCP `annotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint: false`).
- **Resources & Prompts**: Advertises `capabilities: {"tools": {}, "resources": {}, "prompts": {}}`, exposes `resources/templates/list` & `resources/read` (`teaminfo://materials/{id}` and `teaminfo://materials/{id}/text`), `resources/list` (recent accessible materials), and `prompts/list` & `prompts/get` (`literature-review`, `citation-compile`, `paper-triage`, `sync-preflight`).
- **Credential & Secret Boundary**: Inherits `TEAMINFO_URL`, `TEAMINFO_TOKEN`, `TEAMINFO_CA_BUNDLE`, `TEAMINFO_ALLOW_INSECURE_HTTP`, or `~/.config/teaminfo/config.json` (`0600`). No tool schema defines `token`, `cookie`, or `hard_purge` (`additionalProperties: false`), and any `ti_pat_*` literals are scrubbed to `ti_pat_[REDACTED]` across tool/resource/prompt outputs, timeouts, and error payloads.
- **Pre-Dispatch Validation & Timeout**: `_validate_tool_arguments` enforces `enum`, `minimum`, and `maximum` constraints (explicitly rejecting `bool` for integer fields) and returns JSON-RPC `-32602` before dispatching. Execution enforces `TEAMINFO_MCP_TIMEOUT` (default `120.0` seconds; invalid/non-positive/`NaN`/`Inf` values fall back to `120.0`), mapping timeouts to `CLI_TIMEOUT` and spawn failures to `CLI_EXEC_ERROR` (`isError: true`, PAT-scrubbed).
- **Error Mapping**: Non-zero CLI exits (`2`/`3`/`4`/`5`/`6`) return MCP `isError: true` with JSON text `{"code", "message", "details", "exit_code"}`.
- **Exposed Tools (91)**:
  - Discovery, read, synthesis & graph: `teaminfo_whoami`, `teaminfo_capabilities`, `teaminfo_search`, `teaminfo_search_passages`, `teaminfo_preview_page_matches`, `teaminfo_get_material`, `teaminfo_read_text`, `teaminfo_list_tree`, `teaminfo_cite`, `teaminfo_stats_research`, `teaminfo_synthesize_evidence` (composite: passages + exact pages + formatted citations), `teaminfo_governance_audit` (composite: stats + pending suggested metadata + unclassified journals), `teaminfo_recent`, `teaminfo_starred`, `teaminfo_similar_materials`, `teaminfo_material_graph`, `teaminfo_diff_versions`, `teaminfo_zip_entries`, `teaminfo_batch_status`, `teaminfo_deleted_list`, `teaminfo_notifications`, `teaminfo_notification_read`, `teaminfo_share_list`, `teaminfo_journals_list`, `teaminfo_suggested_metadata_list`
  - Write, upload & organize: `teaminfo_check_hash`, `teaminfo_upload` (`dry_run` defaults `true`), `teaminfo_upload_chunked` (`dry_run` defaults `true`), `teaminfo_version_replace`, `teaminfo_update_material`, `teaminfo_review`, `teaminfo_bulk_review` (`dry_run` defaults `true`), `teaminfo_lifecycle_transition`, `teaminfo_bulk_lifecycle`, `teaminfo_cross_group_move`, `teaminfo_adopt_metadata`, `teaminfo_suggested_metadata_review`, `teaminfo_material_reextract`, `teaminfo_convert_to_zip`, `teaminfo_bulk_metadata` (`dry_run` defaults `true`), `teaminfo_organize_materials` (`dry_run` defaults `true`), `teaminfo_bib_import` (`dry_run` defaults `true`; accepts `author_role`, `corresponding_authors`, `journal_abbreviation`, `entry_overrides_json`), `teaminfo_extract_zip`, `teaminfo_version_retry`, `teaminfo_version_restore`, `teaminfo_sync_push` (`on_conflict` defaults `fail`, `confirm_public`), `teaminfo_sync_pull` (`on_conflict` defaults `skip`)
  - Governance, sharing, collaboration & export: `teaminfo_download`, `teaminfo_zip_member_download`, `teaminfo_folder_download`, `teaminfo_materials_export`, `teaminfo_publications_compile`, `teaminfo_collection_export`, `teaminfo_share_create`, `teaminfo_share_revoke`, `teaminfo_star`, `teaminfo_unstar`, `teaminfo_material_lock`, `teaminfo_folder_create`, `teaminfo_folder_rename`, `teaminfo_folder_move`, `teaminfo_folder_delete`, `teaminfo_folder_restore`, `teaminfo_folder_lock`, `teaminfo_annotate_add`, `teaminfo_annotate_resolve`, `teaminfo_annotate_delete`, `teaminfo_relate_add`, `teaminfo_relate_delete`, `teaminfo_collection_list`, `teaminfo_collection_create`, `teaminfo_collection_get`, `teaminfo_collection_add_item`, `teaminfo_collection_reorder`, `teaminfo_collection_remove_item`, `teaminfo_collection_delete`, `teaminfo_tag_list`, `teaminfo_tag_merge`, `teaminfo_group_memberships`, `teaminfo_group_set_role`, `teaminfo_group_remove_member`, `teaminfo_group_settings`, `teaminfo_group_transfer_ownership`, `teaminfo_folder_template_list`, `teaminfo_folder_template_create`, `teaminfo_folder_template_apply`, `teaminfo_folder_template_backfill`, `teaminfo_journals_sync` (`dry_run` defaults `true`), `teaminfo_journals_merge`
  - Soft-delete & restore: `teaminfo_soft_delete`, `teaminfo_restore`

## Installer Options (`install.py`)

`python3 scripts/install.py` installs/checks/updates/uninstalls `teaminfo-library` in `~/.agents/skills/` and links selected agent directories (`REQUIRED_SKILL_FILES` requires `SKILL.md`, `scripts/teaminfo_cli.py`, and `scripts/teaminfo_mcp.py`):

- `--source DIR` | `--bundle ARCHIVE` | `--bundle-url URL`: Install source. Local `--bundle` checks sibling `SHA256SUMS` in the bundle's directory by default (or an external checksum file via `--sha256-file`), `--expected-sha256`, or explicit `--no-verify-sha256`.
- `--ca-bundle PEM` / `--allow-insecure-http`: Custom CA (overrides `TEAMINFO_CA_BUNDLE` / `SSL_CERT_FILE`) and explicit opt-in if `--check --url http://...` would send a stored token over non-loopback HTTP.
- `--check [--url URL] [--strict]` / `--update` / `--uninstall` / `--json` / `--agents LIST` / `--copy` / `--force` / `--home DIR`: `--check` enforces bidirectional file integrity (`unexpected:<rel>` and `sha256sums_missing` against `SHA256SUMS`) and optionally verifies `/api/v1/capabilities/`.
