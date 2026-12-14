# TeamInfo Workflows

## Contents

- [1. Headless Authentication and Health Check](#1-headless-authentication-and-health-check)
- [2. Search, Detail Inspection, Sliced Text, and Citations](#2-search-detail-inspection-sliced-text-and-citations)
- [3. SHA-256 Preflight and Batch Upload](#3-sha-256-preflight-and-batch-upload)
- [4. Atomic Batch Organize with Dry-Run Gate](#4-atomic-batch-organize-with-dry-run-gate)
- [5. Two-Stage BibTeX Import](#5-two-stage-bibtex-import)
- [6. Optimistic-Lock Updates, File Replace, Annotations, and Relations](#6-optimistic-lock-updates-file-replace-annotations-and-relations)
- [7. Soft Delete and Recycle-Bin Restoration](#7-soft-delete-and-recycle-bin-restoration)
- [8. Bidirectional Folder Sync and External Shares](#8-bidirectional-folder-sync-and-external-shares)

## 1. Headless Authentication and Health Check

In CI, containers, or headless agent shells (no TTY), never run bare `login` interactively and never pass secrets on CLI arguments or URLs.

Option A — environment variables (recommended for ephemeral sessions; on Windows use `%USERPROFILE%\.agents\skills\teaminfo-library\scripts\teaminfo_cli.py`):

```bash
export TEAMINFO_URL="https://teaminfo.example.edu"
# Read TEAMINFO_TOKEN from secret store or environment without echoing it
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py doctor --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py me --json
```

Option B — store into `0600` `~/.config/teaminfo/config.json` via `stdin`:

```bash
printenv TEAMINFO_PAT | python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py login --url https://teaminfo.example.edu --token-stdin
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py doctor --json
```

Inspect `doctor --json` and `me --json` for:
- `scopes`, `is_group_scoped`, `allowed_group_ids`, and per-group `role` / `can_create` / `can_manage_folders`.
- `warnings`: fix `config_permissions_insecure` (`chmod 600 ~/.config/teaminfo/config.json`), heed `insecure_http_url` on non-loopback hosts, and upgrade if `version_drift` or `SKILL_VERSION_INCOMPATIBLE` appears.
- For private/internal HTTPS CAs, pass `--ca-bundle /path/to/ca.pem` or export `TEAMINFO_CA_BUNDLE` (overrides `SSL_CERT_FILE`).

Optional MCP stdio server (`teaminfo_mcp.py`, JSON-RPC 2.0 negotiating `2025-06-18`, `2025-03-26`, or `2024-11-05` over `stdin`/`stdout`, logs to `stderr`): configure MCP clients to launch `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_mcp.py [--profile core|read|research|collab|admin|all]` with the same environment variables or `0600` config file (`--profile core` exposes 19 high-frequency research/audit tools within a compact < 15 KB schema). All 91 MCP tools include `annotations`, disallow `token`/`cookie`/`hard_purge` args, default `dry_run=true` on `teaminfo_upload`, `teaminfo_upload_chunked`, `teaminfo_bulk_metadata`, `teaminfo_organize_materials`, and `teaminfo_bib_import`, and execute via low-latency in-process dispatch (or `--subprocess` / `TEAMINFO_MCP_SUBPROCESS=1`), alongside MCP `resources` (`teaminfo://materials/{id}[/text]`) and workflow `prompts`.

## 2. Search, Detail Inspection, Sliced Text, and Citations

Always discover accessible group IDs and entity IDs with `me` and `tree` before querying:

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py me --section groups --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py tree 3 --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py search --q "transformer" --group 3 --type pdf --fields id,title,updated_at,version_token --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py get 108 --json
```

### Bounded Text Extraction vs Binary Download

`/api/v1/materials/<id>/text/` enforces `limit <= 50000` (`400 VALIDATION_ERROR` if higher) and caps extraction at `1,000,000` characters (`truncated_at_extraction`). Never request `limit > 50000` and never dump full extracted text into chat:

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py text 108 --offset 0 --limit 20000 --json
```

Check `has_more` and `total_length` in the response. To inspect the next window, advance `--offset` incrementally (`--offset 20000 --limit 20000`). If the user needs the complete original document locally, download the binary instead of looping text into conversation:

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py download 108 -o ./paper_108.pdf
```

### Citation Export & Research Stats

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py cite 42 55 --format bibtex
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py cite --ids 42,55 --format gbt7714
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py cite --group 3 --year 2025 --format apa
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py stats-research --group 3 --year-from 2023 --year-to 2026 --json
```

## 3. SHA-256 Preflight and Batch Upload

Use standalone `check-hash` to preflight files or hex digests before deciding whether to upload, or run `upload --dry-run` first. With `--dry-run`, `teaminfo_cli.py` submits metadata-only JSON `file_manifests` (`filename`, `size`, `sha256`) without transmitting file bytes, letting you verify duplicate matches, `public_exposure_confirmation_required`, and target placement before sending binaries. Because the live upload API defaults `dry_run=False`, ALWAYS run `--dry-run` first and wait for explicit user confirmation before uploading:

```bash
# Optional standalone duplicate preflight
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py check-hash ./papers/paper1.pdf ./papers/paper2.pdf --json

# Step 1: Metadata-only dry-run preview (includes SHA-256 duplicate check, zero file bytes sent)
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py upload ./papers/paper1.pdf ./papers/paper2.pdf --group 3 --folder 19 --tags "survey,llm" --dry-run --json

# Step 2: Wait for user confirmation; then execute live upload (add --confirm-public if dry-run flagged public exposure)
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py upload ./papers/paper1.pdf ./papers/paper2.pdf --group 3 --folder 19 --tags "survey,llm" --json
```

Use `--preserve-tree` to mirror relative subpaths under `--folder`, or `--relative-path` once per file. Only add `--allow-duplicate` if the user explicitly confirms creating a duplicate record after reviewing `check-hash` matches.

## 4. Atomic Batch Organize with Dry-Run Gate

`/api/v1/materials/batch-organize/` supports up to 200 items in an atomic transaction with per-item optimistic locks and defaults `dry_run=False`.

```bash
# Step 1: Collect id -> version_token mapping (e.g., from search --json / get --json) into items.json:
# {"101": "1764412799123456", "102": "1764412800654321"}

# Step 2: Mandatory dry-run preview
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py organize --items-file items.json --folder 19 --add-tags neurips-2026 --dry-run --json

# Step 3: Present planned moves, tag diffs, and any cross-group or public-exposure warnings to user; wait for explicit confirmation

# Step 4: Execute live batch organize (add --confirm-public if exposing private materials to a public group)
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py organize --items-file items.json --folder 19 --add-tags neurips-2026 --json
```

Alternative item selectors: repeatable `--item 101:1764412799123456 --item 102:1764412800654321`, or `--ids 101,102 --expected-updated-at '{"101":"...","102":"..."}'`. Cross-group moves require staff/superuser privileges AND explicit `--confirm-cross-group` after user approval.

## 5. Two-Stage BibTeX Import

`/api/v1/publications/import-bib/` defaults `dry_run=False` and `skip_duplicates=True`. Always run `--dry-run` first to inspect parsed entries and DOI/title duplicate flags (`has_duplicate`):

```bash
# Step 1: Preview parsed entries and duplicates
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py bib-import refs.bib --group 3 --dry-run --json

# Step 2: Show entry count, titles, and duplicate matches to user; wait for confirmation

# Step 3: Import approved entries (optionally filter with --selected-indices 0,2,5 or add --confirm-public)
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py bib-import refs.bib --group 3 --json
```

## 6. Optimistic-Lock Updates, File Replace, Annotations, and Relations

Fetch the latest `version_token` via `get <id> --json` immediately before editing metadata, replacing binaries, or renaming/moving folders:

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py get 108 --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py update 108 --expected-updated-at 1764412799123456 --title "Revised Title" --tags "nlp,benchmark" --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py replace 108 ./revised_v2.pdf --expected-updated-at 1764412799999999 --json
```

Version-bound annotations and bidirectional relations:

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py annotate add 108 "Verified Table 2 baseline numbers." --version-number 2 --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py relate add 108 205 --type paper_code --json
```

## 7. Soft Delete and Recycle-Bin Restoration

Deletion via the Agent API moves records to the recycle bin and returns `restore_url`; permanent deletion is intentionally absent:

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py delete 77 --expected-updated-at 1764412799123456 --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py restore 77 --json
```

Folder subtree soft-delete and restore:

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py folder delete 19 --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py folder restore 19 --to-root --json
```

## 8. Bidirectional Folder Sync and External Shares

Always preview `sync push` and `sync pull` with `--dry-run` before running live sync:

```bash
# Push local directory (auto-chunks files > max_upload_size; skips watermarked downloads tracked in .teaminfo-sync-manifest.json)
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync push ./local_papers --folder 19 --dry-run --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync push ./local_papers --folder 19 --on-conflict fail --json

# Pull remote folder tree (defaults to --on-conflict skip; verifies Content-Length and SHA-256)
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync pull 19 ./local_papers --dry-run --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync pull 19 ./local_papers --on-conflict backup --json
```

Manage external share links and inspect document page matches:

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py page-matches 108 --q "ablation" --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py share list 108 --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py share create 108 --ttl-days 7 --max-views 5 --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py share revoke 108 42 --json
```
