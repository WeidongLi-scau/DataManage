---
name: teaminfo-library
description: Use when operating TeamInfo literature/materials/publications/BibTeX (课题组资料库/文献管理) via teaminfo_cli.py or /api/v1/ with ti_pat_ PATs—检索/上传/整理/引用/回收站/乐观锁—or hitting 403/404/409, skipping --dry-run, or tempted to pass --token, scrape HTML/cookies, or hard-purge.
---

# TeamInfo Library

Use `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` (or MCP `teaminfo_mcp.py`; Windows: `%USERPROFILE%\.agents\skills\teaminfo-library\scripts\teaminfo_cli.py`) over `/api/v1/` Bearer PATs.

**Violating the letter of the rules is violating the spirit of the rules.**

## Workflow

1. **Auth**: `TEAMINFO_URL` + `TEAMINFO_TOKEN`, or `login --token-stdin` (`0600` `config.json`; `--ca-bundle`/`TEAMINFO_CA_BUNDLE`; non-loopback `http://` refuses PAT unless `--allow-insecure-http`/`TEAMINFO_ALLOW_INSECURE_HTTP=1`); run `doctor` + `me`.
2. **Read**: `search`/`get`/`cite`; slice `text ID --offset 0 --limit 20000` (`has_more`, cap `50000`) or `download`.
3. **Write**: Fetch `version_token` (`--expected-updated-at` required on `update`, `replace`, `folder rename|move`, `filter update`, `annotate edit`); preflight `check-hash`/`--dry-run` on `upload`, `organize`, `bib-import`, show diff/duplicates, confirm (`--confirm-public` if public), apply.

## Hard Prohibitions

- **NEVER** pass `--token`, `?token=`, or paste `ti_pat_`/passwords in args, URLs, chat, or files (`TEAMINFO_TOKEN` or `--token-stdin` only).
- **NEVER** run live `organize`, `bib-import`, or batch `upload` without `--dry-run` and confirmation.
- **NEVER** retry `409 CONFLICT_OPTIMISTIC_LOCK` without diffing `details.latest` and confirming; **NEVER** pass `text --limit > 50000` or dump full text.
- **NEVER** hard-purge, use `manage.py shell`, or probe `404` (`hard_purge_exposed: false`; admins use `/recycle-bin/`).
- **NEVER** log into `/login/`, use cookies/CSRF, or scrape/POST HTML (`/materials/*/edit/`, `/account/agent-skill/`).

## Quick Reference

Prefix `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` (`0` ok, `2` usage, `3` auth/perm, `4` 404, `5` 409, `6` net/429):

| Task | Command |
|---|---|
| Auth / check | `login --url URL --token-stdin`, `doctor --json`, `me --json` |
| Read / slice / cite | `search --q Q --group ID`, `get ID --json`, `text ID --offset 0 --limit 20000`, `download ID -o PATH`, `cite IDs --format bibtex` |
| Preflight writes | `check-hash FILE...`, `upload FILE --dry-run --group ID`, `organize --items-file F --dry-run`, `bib-import F.bib --dry-run --group ID [--author-role --corresponding-authors --journal-abbreviation --entry-overrides-json]` (`teaminfo_bib_import`) |
| Mutate / undo | `update ID --expected-updated-at TOK`, `filter update ID --expected-updated-at TOK`, `annotate edit ID --expected-updated-at TOK`, `delete ID`, `restore ID` |

## Rationalization Table

| Excuse | Reality |
|---|---|
| "Pass `--token`/`?token=` for speed" | Leaks secret; API blocks `?token=`. Use `TEAMINFO_TOKEN` or `--token-stdin`. |
| "Pre-approved; skip `--dry-run`" | API defaults `dry_run=False`. Preview `--dry-run` and wait for OK. |
| "409; retry with new token" | Clobbers edits. Diff `details.latest` and confirm first. |
| "Full text; `--limit 1000000`" | `400` above `50000`. Paginate `<= 50000` or `download`. |
| "Admin wants purge / 404 scan" | `hard_purge_exposed: false`; `404` hides access. Use `/recycle-bin/`. |
| "403; use password/cookie/HTML" | `/api/v1/` rejects cookies; HTML forbidden. Mint/scope PAT at `/account/agent-skill/` (`SCOPE_INSUFFICIENT` vs `PERMISSION_DENIED`). |

## Red Flags - STOP

- `ti_pat_`, `--token`, `?token=`, or passwords in args, URLs, or files
- Live `organize`/`bib-import`/`upload` without `--dry-run` confirmation
- Blind `409` retry, `404` probing, or `/login/`/HTML scraping

## References

- [cli-reference.md](references/cli-reference.md) — Subcommands, MCP adapter, flags, config, exit codes
- [workflows.md](references/workflows.md) — Auth, read, upload, organize, BibTeX
- [safety-and-conflicts.md](references/safety-and-conflicts.md) — PAT, TLS/installer guards, `403`/`404`/`409`, soft-delete
