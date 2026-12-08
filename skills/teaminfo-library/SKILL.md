---
name: teaminfo-library
description: Use when operating TeamInfo literature/materials/publications/BibTeX (课题组资料库/文献管理) via teaminfo_cli.py or /api/v1/ with ti_pat_ PATs—检索/上传/同步/整理/引用/收藏夹/标签/回收站/乐观锁—or hitting 403/404/409, skipping --dry-run, or tempted to pass --token, scrape HTML/cookies, or hard-purge.
---

# TeamInfo Library

Use `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` (or MCP `teaminfo_mcp.py`) over `/api/v1/` Bearer PATs.

**Violating the letter of the rules is violating the spirit of the rules.**

## Workflow

1. **Auth**: `TEAMINFO_URL` + `TEAMINFO_TOKEN`, or `login --token-stdin` (`0600` `config.json`; `--ca-bundle`; non-loopback `http://` requires `--allow-insecure-http`); run `doctor` + `me`.
2. **Read**: `search`/`get`/`cite` (`--tag`, `--starred`, `--has-file`, `--status`, `--lifecycle-status`, `--legal-status`, `--project-stage`, `--degree-level`, `--semester`, `--include-facets`, `--sort`), `diff`, `zip-entries`/`zip-download`, `deleted-list`, `batch-status ID`; slice `text ID --offset 0 --limit 20000` (`cap 50000`) or `download`/`folder-download [--include-manifest --include-bib]`.
3. **Write & Sync**: Fetch `version_token` (`--expected-updated-at` on `update`, `replace`/`version-replace`, `version-restore`, `lifecycle`, `cross-group-move`, `folder-rename`/`move`, `filter update`, `annotate edit`); preflight `check-hash`/`--dry-run` on `upload`, `organize`, `bib-import`, `sync push`/`pull` (`.teaminfoignore`, SHA-256 diff, rejects symlinks), confirm (`--confirm-public` if public).
4. **Govern & Curate**: `lock`/`folder-lock`, `group` (`memberships`/`set-role`/`remove-member`/`settings`/`transfer-ownership`), `folder-template`, `extract-zip`, `collection`, `tag`, `annotation-resolve`.

## Hard Prohibitions

- **NEVER** pass `--token`, `?token=`, or paste `ti_pat_`/passwords (`TEAMINFO_TOKEN` or `--token-stdin` only).
- **NEVER** run live `organize`, `bib-import`, `sync`, or batch `upload` without `--dry-run` confirmation.
- **NEVER** retry `409 CONFLICT_OPTIMISTIC_LOCK` without diffing `details.latest`; **NEVER** pass `text --limit > 50000` or dump full text.
- **NEVER** hard-purge, use `manage.py shell`, or probe `404` (`hard_purge_exposed: false`; admins use `/recycle-bin/`).
- **NEVER** log into `/login/`, use cookies/CSRF, or scrape HTML (`/materials/*/edit/`, `/account/agent-skill/`).

## Quick Reference

Prefix `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` (`0` ok, `2` usage, `3` auth/perm, `4` 404, `5` 409, `6` net/429):

| Task | Command |
|---|---|
| Auth / read / diff | `login --url URL --token-stdin`, `doctor`, `me`, `search --q Q --include-facets`, `get ID`, `text ID`, `diff ID --v1 1 --v2 2` |
| Sync & ZIP | `sync push DIR --folder FID --dry-run`, `sync pull FID DIR --dry-run`, `zip-entries ID`, `zip-download ID --path P`, `extract-zip ID` |
| Preflight writes | `check-hash FILE...`, `upload FILE --dry-run --group ID`, `organize --items-file F --dry-run`, `bib-import F.bib --dry-run` |
| Mutate / locks | `update ID --expected-updated-at TOK`, `lifecycle ID STATUS --expected-updated-at TOK`, `lock ID --lock`, `cross-group-move ID GID --expected-updated-at TOK` |
| Collab / curate | `collection list\|create\|add-item\|reorder`, `tag list\|merge`, `group memberships\|set-role\|transfer-ownership`, `folder-template apply GID TID`, `annotate resolve AID` |

## Rationalization Table

| Excuse | Reality |
|---|---|
| `"Pass --token/?token= for speed"` | Leaks secret; API blocks `?token=`. Use `TEAMINFO_TOKEN` or `--token-stdin`. |
| `"Pre-approved; skip --dry-run"` | API defaults `dry_run=False`. Preview `--dry-run` first. |
| `"409; retry with new token"` | Clobbers edits. Diff `details.latest` and confirm. |
| `"Full text; --limit 1000000"` | `400` above `50000`. Paginate `<= 50000` or `download`. |
| `"Admin wants purge / 404 scan"` | `hard_purge_exposed: false`; `404` hides access. Use `/recycle-bin/`. |
| `"403; use password/cookie/HTML"` | `/api/v1/` rejects cookies; HTML forbidden. Scope PAT at `/account/agent-skill/`. |

## References

- [cli-reference.md](references/cli-reference.md) — Commands, MCP, flags, exit codes
- [workflows.md](references/workflows.md) — Auth, read, upload, organize, BibTeX
- [safety-and-conflicts.md](references/safety-and-conflicts.md) — PAT, TLS, `403`/`404`/`409`, recycle bin
