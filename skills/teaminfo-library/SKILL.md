---
name: teaminfo-library
description: Use when operating TeamInfo literature/materials/publications/BibTeX (课题组资料库/文献管理) via teaminfo_cli.py or /api/v1/ with ti_pat_ PATs—检索/上传/同步/分享/整理/引用/收藏夹/标签/回收站/乐观锁—or hitting 403/404/409, skipping --dry-run, or tempted to pass --token, scrape HTML/cookies, or hard-purge.
---

# TeamInfo Library

Use `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` (or MCP `teaminfo_mcp.py --profile read|research|collab|admin|all`) over `/api/v1/` Bearer PATs.

**Violating the letter of the rules is violating the spirit of the rules.**

## Workflow

1. **Auth**: `TEAMINFO_URL` + `TEAMINFO_TOKEN`, or `login --token-stdin` (`0600` `config.json`; `--ca-bundle`; non-loopback `http://` needs `--allow-insecure-http`); run `doctor` + `me`.
2. **Read & Export**: `search`/`search-passages`/`page-matches`/`get`/`cite` (`gbt7714|apa|bibtex|json|ris|csljson|ieee|csv|xlsx`), `similar-materials`/`material-graph`, `notifications`/`notification-read`, `publications-compile`, `materials-export`, `collection-export`, `diff`, `zip-entries`/`zip-download` (`.zip`/`.tar*`/`.7z`/`.rar`), `deleted-list`, `batch-status ID`; slice `text ID --offset 0 --limit 20000` (`cap 50000`) or `download`.
3. **Write & Sync**: Pass `version_token` (`--expected-updated-at` on `update`, `replace`, `version-restore`, `lifecycle`, `cross-group-move`, `adopt-metadata`, `convert-to-zip`, `folder`, `filter`, `annotate`); preflight `--dry-run` on `upload`, `upload-chunked`, `organize`, `bulk-metadata`, `bib-import`, `sync push` (`--confirm-public`, `--on-conflict fail|skip|retry`, auto-chunks `>max_upload_size`), `sync pull` (`--on-conflict skip|backup|overwrite`, `.teaminfo-sync-manifest.json`), then confirm. Use `upload-chunked` for large files (<= 2 GiB).
4. **Govern & Share**: `lock`/`folder-lock`, `bulk-lifecycle`, `relate add --type cites|extends|rebuttal|supersedes`, `share list|create|revoke`, `group`, `folder-template`, `extract-zip`, `collection`, `tag`, `annotation-resolve`.

## Hard Prohibitions

- **NEVER** pass `--token`, `?token=`, or paste `ti_pat_` (`TEAMINFO_TOKEN` or `--token-stdin` only).
- **NEVER** run live `organize`, `bib-import`, `sync`, or `upload` without `--dry-run` confirmation.
- **NEVER** retry `409 CONFLICT_OPTIMISTIC_LOCK` without diffing `details.latest`; **NEVER** pass `text --limit > 50000`.
- **NEVER** hard-purge, use `manage.py shell`, or probe `404` (`hard_purge_exposed: false`; use `/recycle-bin/`).
- **NEVER** log into `/login/`, use cookies/CSRF, or scrape HTML (`/materials/*/edit/`, `/account/agent-skill/`).

## Quick Reference

Prefix `python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` (`0` ok, `2` usage, `3` auth, `4` 404, `5` 409, `6` net/429):

| Task | Command |
|---|---|
| Read | `doctor`, `me`, `search --q Q`, `search-passages --q Q`, `page-matches ID --q Q`, `similar-materials ID`, `material-graph ID --hops 2` |
| Sync & archive | `sync push DIR --folder FID --dry-run`, `sync pull FID DIR --dry-run`, `zip-entries ID`, `zip-download ID --path P`, `extract-zip ID`, `materials-export`, `publications-compile`, `collection-export CID` |
| Preflight | `check-hash FILE...`, `upload FILE --dry-run --group ID`, `upload-chunked FILE --dry-run`, `organize --items-file F --dry-run`, `bulk-metadata --file F --dry-run`, `bib-import F.bib --dry-run` |
| Mutate | `update ID --expected-updated-at TOK`, `adopt-metadata ID --expected-updated-at TOK`, `lifecycle ID STATUS --expected-updated-at TOK`, `bulk-lifecycle STATUS --material-ids 1,2`, `lock ID --lock` |
| Share & collab | `notifications --unread-only`, `notification-read --all`, `share list\|create\|revoke ID`, `relate add --type cites -- ID1 ID2`, `collection list\|create\|add-item`, `tag merge`, `annotate resolve AID` |

## Rationalization Table

| Excuse | Reality |
|---|---|
| `"Pass --token/?token="` | Leaks secret; use `TEAMINFO_TOKEN` or `--token-stdin`. |
| `"Skip --dry-run"` | Defaults `dry_run=False`; preview `--dry-run` first. |
| `"409; force retry"` | Clobbers edits; diff `details.latest` first. |
| `"--limit 1000000"` | `400` above `50000`; paginate or `download`. |
| `"Purge / 404 scan"` | `hard_purge_exposed: false`; `404` hides ACL. |
| `"Use cookie/HTML"` | `/api/v1/` rejects cookies; mint PAT at `/account/agent-skill/`. |

## References

- [cli-reference.md](references/cli-reference.md) — Commands, MCP (`--profile`, resources, prompts), flags
- [workflows.md](references/workflows.md) — Auth, read, upload, sync, organize, BibTeX
- [safety-and-conflicts.md](references/safety-and-conflicts.md) — PAT, TLS, `403`/`404`/`409`, recycle bin
