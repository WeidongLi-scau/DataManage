---
name: teaminfo-library
description: Use when operating TeamInfo literature/materials/publications/BibTeX (课题组资料库/文献管理) via teaminfo_cli.py or /api/v1/ with ti_pat_ PATs—检索/上传/整理/引用/回收站/乐观锁—or hitting 403/404/409, skipping --dry-run, or tempted to pass --token, scrape HTML/cookies, or hard-purge.
---

# TeamInfo Library

Use `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` (or MCP `teaminfo_mcp.py`) over `/api/v1/` Bearer PATs.

**Violating the letter of the rules is violating the spirit of the rules.**

## Workflow

1. **Auth**: `TEAMINFO_URL` + `TEAMINFO_TOKEN`, or `login --token-stdin` (`0600` `config.json`; `--ca-bundle`; non-loopback `http://` requires `--allow-insecure-http`); run `doctor` + `me`.
2. **Read**: `search`/`get`/`cite` (`--tag`, `--starred`, `--has-file`, `--status`, `--sort`), `deleted-list`, `batch-status ID`; slice `text ID --offset 0 --limit 20000` (`has_more`, cap `50000`) or `download`/`folder-download`.
3. **Write**: Fetch `version_token` (`--expected-updated-at` required on `update`, `replace`/`version-replace`, `version-restore`, `folder-rename`/`folder-move`, `filter update`, `annotate edit`); optional `--change-note`/`--version-label` on `upload`/`replace`/`version-restore`; preflight `check-hash`/`--dry-run` on `upload`, `organize`, `bib-import`, confirm (`--confirm-public` if public), apply.

## Hard Prohibitions

- **NEVER** pass `--token`, `?token=`, or paste `ti_pat_`/passwords (`TEAMINFO_TOKEN` or `--token-stdin` only).
- **NEVER** run live `organize`, `bib-import`, or batch `upload` without `--dry-run` confirmation.
- **NEVER** retry `409 CONFLICT_OPTIMISTIC_LOCK` without diffing `details.latest`; **NEVER** pass `text --limit > 50000` or dump full text.
- **NEVER** hard-purge, use `manage.py shell`, or probe `404` (`hard_purge_exposed: false`; admins use `/recycle-bin/`).
- **NEVER** log into `/login/`, use cookies/CSRF, or scrape HTML (`/materials/*/edit/`, `/account/agent-skill/`).

## Quick Reference

Prefix `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` (`0` ok, `2` usage, `3` auth/perm, `4` 404, `5` 409, `6` net/429):

| Task | Command |
|---|---|
| Auth / check | `login --url URL --token-stdin`, `doctor --json`, `me --json` |
| Read / slice / cite | `search --q Q --group ID [--status failed --has-file]`, `get ID --json`, `text ID --offset 0 --limit 20000`, `download ID -o PATH`, `cite IDs`, `batch-status ID`, `deleted-list` |
| Preflight writes | `check-hash FILE...`, `upload FILE --dry-run --group ID [--change-note N --version-label L]`, `organize --items-file F --dry-run [--record-type T --document-date D --tags-mode M --tags A,B]`, `bib-import F.bib --dry-run --group ID` |
| Mutate / versions | `update ID --expected-updated-at TOK`, `version-replace ID FILE --expected-updated-at TOK`, `version-restore ID VID --expected-updated-at TOK`, `version-retry ID VID`, `delete ID`, `restore ID`, `star`/`unstar ID` |
| Folders / links | `folder-create`/`rename`/`move`/`delete`/`restore`/`download`, `annotation-add`/`delete`, `relation-add`/`delete` |

## Rationalization Table

| Excuse | Reality |
|---|---|
| `"Pass --token/?token= for speed"` | Leaks secret; API blocks `?token=`. Use `TEAMINFO_TOKEN` or `--token-stdin`. |
| `"Pre-approved; skip --dry-run"` | API defaults `dry_run=False`. Preview `--dry-run` first. |
| `"409; retry with new token"` | Clobbers edits. Diff `details.latest` and confirm. |
| `"Full text; --limit 1000000"` | `400` above `50000`. Paginate `<= 50000` or `download`. |
| `"Admin wants purge / 404 scan"` | `hard_purge_exposed: false`; `404` hides access. Use `/recycle-bin/`. |
| `"403; use password/cookie/HTML"` | `/api/v1/` rejects cookies; HTML forbidden. Scope PAT at `/account/agent-skill/` (`SCOPE_INSUFFICIENT` vs `PERMISSION_DENIED`). |

## Red Flags - STOP

- `ti_pat_`, `--token`, `?token=`, or passwords in args/URLs/files; live writes without `--dry-run`; blind `409` retry, `404` probing, or HTML scraping.

## References

- [cli-reference.md](references/cli-reference.md) — Commands, MCP, flags, exit codes
- [workflows.md](references/workflows.md) — Auth, read, upload, organize, BibTeX
- [safety-and-conflicts.md](references/safety-and-conflicts.md) — PAT, TLS, `403`/`404`/`409`, recycle bin
