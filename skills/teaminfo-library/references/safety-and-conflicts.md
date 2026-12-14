# TeamInfo Safety, Permissions, and Conflict Recovery

## Contents

- [1. Three-Layer Decoupling and Anti-Bypass Policy](#1-three-layer-decoupling-and-anti-bypass-policy)
- [2. PAT Hygiene, Auth Errors, and Scope Boundaries](#2-pat-hygiene-auth-errors-and-scope-boundaries)
- [3. HTTP 404 Concealment and Anti-Enumeration](#3-http-404-concealment-and-anti-enumeration)
- [4. HTTP 409 Optimistic Locking and Duplicate Recovery](#4-http-409-optimistic-locking-and-duplicate-recovery)
- [5. Soft-Delete Only Boundary (No Hard Purge)](#5-soft-delete-only-boundary-no-hard-purge)
- [6. Rate Limits and Extraction Caps](#6-rate-limits-and-extraction-caps)

## 1. Three-Layer Decoupling and Anti-Bypass Policy

TeamInfo enforces strict separation across three layers:

- **Server Agent API**: Stateless `/api/v1/` JSON endpoints authenticated exclusively by `Authorization: Bearer <ti_pat_...>`. All `/api/v1/` views are `@csrf_exempt` and reject Django session cookies even if supplied.
- **Deterministic CLI & Optional MCP Stdio Adapter**: `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` handles credential resolution, `0600` config storage, `--ca-bundle` verification, `UNSAFE_REDIRECT` and non-loopback `INSECURE_HTTP_WITH_TOKEN` refusal, idempotent-only (`GET`/`HEAD`) keep-alive socket-reset retries, SHA-256 preflight, optimistic-lock flags, safe `sync push`/`sync pull` defaults (`--on-conflict fail` on push, `--on-conflict skip` + manifest & integrity verification on pull), and stable exit codes (`0/2/3/4/5/6`). Optional `teaminfo_mcp.py` provides a stdlib JSON-RPC 2.0 MCP stdio server (negotiating `2025-06-18`, `2025-03-26`, or `2024-11-05`) with `--profile`/`--tools` scoping, tool `annotations`, `resources`, and `prompts`. It validates arguments before dispatch (`enum`, `minimum`, `maximum`, rejecting `bool` as integer → JSON-RPC `-32602`), executes `teaminfo_cli.py --json` via low-latency in-process dispatch (or `--subprocess` / `TEAMINFO_MCP_SUBPROCESS=1`) under bounded `TEAMINFO_MCP_TIMEOUT` (`120.0`s default; maps timeouts/exec errors to `CLI_TIMEOUT`/`CLI_EXEC_ERROR`), forwards `TEAMINFO_ALLOW_INSECURE_HTTP`, exposes no `token`/`cookie`/`hard_purge` parameters, defaults `dry_run=true` on `teaminfo_upload`, `teaminfo_upload_chunked`, `teaminfo_bulk_metadata`, `teaminfo_organize_materials`, and `teaminfo_bib_import`, and scrubs `ti_pat_*` literals to `ti_pat_[REDACTED]` across all tool, resource, and prompt outputs and errors.
- **Agent Skill**: Guidance and safe operational boundaries.

**Strictly prohibited bypasses**:
- Never log into `/login/` with a user's web username or password.
- Never extract or replay Django `sessionid` cookies or `csrftoken` values.
- Never scrape or `POST` human HTML endpoints (`/materials/*/edit/`, `/upload/`, `/materials/bulk/`, `/recycle-bin/`, `/recycle-bin/batch/`, `/account/agent-skill/`).
- Never attempt to auto-mint a higher-scope PAT by scripting `/account/agent-skill/` HTML forms.

If a task is blocked by `403 SCOPE_INSUFFICIENT`, stop and instruct the human user to mint or replace their PAT with the required scope (`write` or `delete`) in the web UI at `/account/agent-skill/`, then load it via `TEAMINFO_TOKEN` or `login --token-stdin`. If blocked by `403 PERMISSION_DENIED`, the PAT scope is valid but the user's group role or PAT `allowed_groups` does not permit that object/group action.

## 2. PAT Hygiene, Auth Errors, and Scope Boundaries

### Secret Handling Rules

- PAT format: `ti_pat_<8-hex>_<secret>`. The server stores only the short prefix and a SHA-256 hash; plaintext is displayed once at creation.
- NEVER pass `--token`, `?token=`, `?access_token=`, or `?api_key=` in CLI commands, `curl` URLs, or scripts.
- NEVER write raw tokens or web passwords into repository files (`.env`, `config.json`, fixtures) or paste them into chat, meeting notes, or commit messages.
- Config file `~/.config/teaminfo/config.json` MUST remain `0600` (POSIX); if `doctor` warns about permissions, run `chmod 600 ~/.config/teaminfo/config.json`.
- For private/internal HTTPS CAs, pass `--ca-bundle /path/to/ca.pem` or set `TEAMINFO_CA_BUNDLE` / `SSL_CERT_FILE`. Both `teaminfo_cli.py` and `install.py` refuse HTTP redirects (`301`/`302`/`303`/`307`/`308` → `UNSAFE_REDIRECT`) so Bearer credentials are never forwarded across hosts or downgraded to `http://`.
- **Non-loopback plain `http://` refusal (`INSECURE_HTTP_WITH_TOKEN`, exit `2`)**: Both `teaminfo_cli.py` and `install.py --check --url http://...` refuse sending a Bearer PAT over non-loopback `http://` by default. Recommend `https://`; only on explicitly trusted LANs may operators opt in via `--allow-insecure-http` or `TEAMINFO_ALLOW_INSECURE_HTTP=1` (forwarded to `teaminfo_cli.py` by `teaminfo_mcp.py`). If `doctor` warns `insecure_http_url`, alert the user immediately.
- **Idempotent-only socket-reset retries**: `teaminfo_cli.py` retries stale keep-alive connection resets (`RemoteDisconnected` / `ConnectionResetError` / `BrokenPipeError`) strictly on idempotent `GET`/`HEAD` requests, never on mutating `POST`/`PATCH`/`DELETE` requests, preventing duplicate server writes.
- **MCP Adapter Execution Guard (`teaminfo_mcp.py`)**: `_validate_tool_arguments` enforces `enum`, `minimum`, and `maximum` schema bounds (rejecting Python `bool` values for numeric/integer fields) and returns JSON-RPC `-32602` before dispatching. Execution honors `TEAMINFO_MCP_TIMEOUT` (default `120.0`s; invalid/non-positive/`NaN`/`Inf` values fall back cleanly to `120.0`s) in both low-latency in-process mode and `--subprocess` mode, mapping `TimeoutExpired` to `CLI_TIMEOUT` and `OSError` to `CLI_EXEC_ERROR` (`isError: true`), with all `ti_pat_*` literals scrubbed to `ti_pat_[REDACTED]`.
- **Installer Supply-Chain Checks (`install.py`)**: Requires `SKILL.md`, `scripts/teaminfo_cli.py`, and `scripts/teaminfo_mcp.py` (`REQUIRED_SKILL_FILES`), enforces bounded reads (`20 MiB` bundle / `1 MiB` capabilities), archive bomb/symlink/traversal caps (`500` members, `32 MiB` total, `8 MiB` per file, compression ratio `<= 100`), mandatory `SHA256SUMS` verification (`SHA256_REQUIRED`), bidirectional `--check` file/manifest audit, Windows junction validation, and atomic multi-target rollback.

### `401 AUTH_INVALID` (`exit 3`) Diagnostic Reasons

Check `error.details.reason`:
- `query_token_forbidden`: Token was placed in query string; move to `Authorization: Bearer`.
- `cidr_not_allowed`: Client IP is outside server `AGENT_API_ALLOWED_CIDRS`.
- `missing_bearer_token` / `invalid_auth_header` / `invalid_token`: Missing, malformed, or unknown PAT.
- `token_revoked` / `token_expired`: User or admin revoked/expired the PAT; mint a new PAT at `/account/agent-skill/`.
- `user_inactive` / `password_change_required`: Account disabled or `must_change_password=True`; resolve in web UI first.

### `403 SCOPE_INSUFFICIENT` vs `403 PERMISSION_DENIED` (`exit 3`)

Token scopes are `read` (default on creation), `write`, and `delete`, and PATs may optionally be narrowed to specific `allowed_groups`. Every write/delete/download action is recorded in `AuditLog` with `actor`, `agent_api`, and `token_prefix`.

- `403 SCOPE_INSUFFICIENT`: The PAT lacks the endpoint's required token scope (`details.required_scope`). Request a properly scoped PAT from `/account/agent-skill/`.
- `403 PERMISSION_DENIED`: The PAT has the token scope, but the user's group role (e.g. `public`/member vs `manager`/`staff`) or the PAT's `allowed_groups` boundary forbids the requested object/group action (such as modifying a multi-group material spanning outside `allowed_groups`). Check `me --section groups --json` and `me --section token --json` — never bypass via web session.

## 3. HTTP 404 Concealment and Anti-Enumeration

TeamInfo masks unauthorized `ArchiveGroup`, `Folder`, `Material`, and `MaterialRelation` objects as `404 NOT_FOUND` (`exit 4`) rather than `403` to prevent cross-group existence leakage.

- Treat `404` as a hard stop for that ID.
- NEVER probe sequential IDs (`get 75..79`), brute-force folders, or infer whether a material exists in an unauthorized group.
- Use `me --section groups --json` to list only groups legitimately authorized for the token holder.

## 4. HTTP 409 Optimistic Locking and Duplicate Recovery

### `409 CONFLICT_OPTIMISTIC_LOCK` (`exit 5`)

Triggered by `update`, `replace`, `folder rename`, `folder move`, `filter update` (`PATCH /api/v1/filters/saved/<id>/`), `annotate edit` (`PATCH /api/v1/annotations/<id>/`), or `organize` when `expected_updated_at` is missing or stale relative to the record's `updated_at` / `version_token`. Annotation and saved-filter `PATCH` endpoints execute read, mandatory version verification, update, and audit atomically inside `transaction.atomic()` + `select_for_update()` (and `teaminfo_cli.py` enforces `--expected-updated-at` on `filter update` and `annotate edit`, returning `MISSING_EXPECTED_UPDATED_AT`, exit `2`, if omitted).

Recovery procedure (mandatory):
1. Read `error.details.latest` (contains `current_updated_at`, `current_version_token`, and latest field snapshot; or run `get <id> --json`).
2. Compare the teammate's concurrent edits in `details.latest` against your intended payload.
3. Report the exact diff to the user and obtain confirmation on how to merge or proceed before retrying with the new `expected_updated_at`.
4. NEVER blindly copy `current_version_token` and re-run to overwrite concurrent work.

For `organize` (`/api/v1/materials/batch-organize/`), a `409` or validation failure on any item rolls back the entire atomic transaction—no partial updates persist. Inspect the per-item conflict details, refresh affected tokens, run `--dry-run`, and re-confirm before retrying.

### `409 HASH_DUPLICATE` (`exit 5`)

Triggered by `upload` when SHA-256 matches existing accessible material(s). Inspect `error.details.duplicates` (`sha256` and matching `matches`). Do not pass `--allow-duplicate` unless the user explicitly confirms creating a duplicate copy.

## 5. Soft-Delete Only Boundary (No Hard Purge)

`GET /api/v1/capabilities/` reports:
- `"soft_delete_only": true`
- `"hard_purge_exposed": false`

Both `delete <material_id>` and `folder delete <folder_id>` perform reversible soft-deletes into the recycle bin and return `restore_url`.

- **Refuse** any request (even urgent admin or compliance demands) to permanently purge data via Agent API, CLI, HTML `/recycle-bin/batch/`, or `manage.py shell` / direct DB/disk deletion.
- Explain the boundary (`hard_purge_exposed: false`) and instruct an authorized human administrator to perform confirmed permanent purge manually in the TeamInfo web UI at `/recycle-bin/`.

## 6. Rate Limits and Extraction Caps

- **Rate limiting**: Default `120` requests per `60` seconds per PAT (`429 RATE_LIMITED`, `exit 6`, `Retry-After` header and `details.retry_after`). The CLI caps automatic `429` `Retry-After` backoff at `3` retries and `5.0s` total sleep (`_MAX_RETRY_WAIT_SECONDS = 5.0`); avoid polling loops.
- **Text slice cap**: `AGENT_API_MAX_TEXT_SLICE` defaults to `50000` chars per `text` request (`EXTRACTED_TEXT_MAX_CHARS = 1,000,000`). Requesting `limit > 50000` fails with `400 VALIDATION_ERROR` (`exit 2`).
- **Upload limits**: Server defaults `max_upload_files = 500`, `max_upload_size = 100 MiB`, `max_batch_upload_size = 1 GiB`; exceeding these returns `400` or `413 PAYLOAD_TOO_LARGE` (`exit 2`). Check live values via `capabilities --json`.
