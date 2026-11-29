# Changelog

All notable changes to **DataManage (TeamInfo)** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [2026-11-30] — Agent API, Cross-Platform Skill, Lab Handbook & CI Fixes (`feat/agent-api-and-skills`)

### AI Agent REST API (`/api/v1/`) & Personal Access Tokens (L1)
- Added `PersonalAccessToken` (`library/models.py`, migration `0012_personalaccesstoken`) storing only the short display prefix (`ti_pat_<8hex>`) and SHA-256 `token_hash`, with once-only plaintext display (`Cache-Control: private, no-store`) and fine-grained `read`/`write`/`delete` scopes (defaulting to `read`).
- Enforced strict Bearer-only authentication on `/api/v1/*` (`library/api/auth.py`): rejects URL query tokens and Session Cookie fallback, enforces `user.is_active=True` and `must_change_password=False`, validates optional `AGENT_API_ALLOWED_CIDRS` before database lookup, applies per-token rate limiting (`429 RATE_LIMITED` + `Retry-After`), preserves `ArchiveGroup` `404` concealment, and logs all write/delete/download actions to `AuditLog` with `source="agent_api"` and `token_prefix`.
- Delivered 28 `/api/v1/` routes (37 HTTP operations) covering discovery (`/capabilities/`, `/me/`, `/openapi.json`), search & `fields` projection, detail/citations, sliced full-text pagination (`offset`/`limit`), `Range`/`X-Accel-Redirect` downloads, project trees, workspace/saved filters, publications batch citations, SHA-256 hash pre-check, multipart uploads (`dry_run`), replace/PATCH with mandatory `expected_updated_at` (`409 CONFLICT_OPTIMISTIC_LOCK`), atomic `batch-organize`, folder management, stars/annotations/relations/`.bib` import, and soft-delete + restore (hard purge deliberately excluded).
- Added Strict-CSP, WCAG 2.2 AA PAT management UI in `/account/`, `/account/agent-skill/`, and admin token revocation in `/manage/users/`.

### Zero-Dependency CLI & Cross-Platform Agent Skill (L2 / L3)
- Built pure Python 3.9+ standard-library CLI [`skills/teaminfo-library/scripts/teaminfo_cli.py`](skills/teaminfo-library/scripts/teaminfo_cli.py) with `TEAMINFO_URL`/`TEAMINFO_TOKEN` > `0600` config precedence, `--token` flag rejection, SHA-256 duplicate pre-check, `--dry-run` previews, `--json`/`--table` output, and stable exit codes (`0/2/3/4/5/6`).
- Authored `agentskills.io`-compliant [`skills/teaminfo-library/SKILL.md`](skills/teaminfo-library/SKILL.md) (`< 500` words) and `references/` via RED → GREEN → REFACTOR TDD.
- Added three-channel distribution from a single source of truth: `npx skills`, self-hosted intranet archive bundles (`/account/agent-skill/bundle.{tar.gz,zip}` + `SHA256SUMS` + `install.{py,sh,ps1}`), and `.claude-plugin/marketplace.json`, plus a thin MCP stdio adapter specification in `docs/architecture.md`.

### Lab-Member Handbook & In-App Tutorial Center
- Added modular Chinese lab-member handbook under [`docs/guide/`](docs/guide/README.md) (`README.md` + 6 chapters covering onboarding, search/preview, upload/folders/versions, publications/collaboration, AI Agent/Skill setup, and admin/FAQ).
- Added in-app `/guide/` and `/guide/<slug>/` portal (`library/services/guide.py`, `library/views/guide.py`, `templates/library/guide.html`, `library/static/library/css/guide.css`) rendering `docs/guide/*.md` directly via `Markdown` + `nh3` sanitization with keyboard-focusable tables/code blocks, Strict CSP, dark/forced-colors themes, and WCAG 2.2 AA compliance.

### CI & Reliability Fixes
- Made Meilisearch `ensure_index()` idempotent against Meilisearch v1.x async `index_already_exists` task errors and fixed `taskUid == 0` checks across `search.py`, `configure_search`, and `rebuild_search_index`.
- Fixed unsatisfiable `Range` (`416`) handling in `library/views/files.py` to run before `X-Accel-Redirect` so `Cache-Control: private, no-store` is never dropped by Nginx error handling.
- Fixed stale `UploadBatch` keyword arguments in `tests/integration/test_topology.py`, eliminated CSS transition sampling races in `tests/e2e/a11y_axe.py`, fixed `timezone.localdate()` midnight alignment in `tests/e2e/test_phase3_tier4_workloads.py`, and upgraded GitHub Actions workflow steps to Node 24-native `@v7` actions.

## [2026-11-29] — Platform Evolution (Phases 2–3, `8427e91`)

- **Collaboration & Scholarly Workspace (`0009`–`0011`)**: Added `StarredMaterial`, `RecentMaterialAccess`, `SavedFilter`, version-bound `MaterialAnnotation`, bidirectional `MaterialRelation`, optimistic concurrency (`expected_updated_at` HTTP `409`), batch `.bib` import with duplicate warnings, GB/T 7714 / APA / BibTeX citations, and conditional PostgreSQL `pg_trgm`/`SearchVector` GIN indexes.
- **Multi-Format Safe Preview & Streaming**: Expanded inline preview to `.jpg`/`.jpeg`/`.webp`, `.pptx`/`.xlsx` (LibreOffice→PDF), `.md` (`nh3`-sanitized), `.csv`, and text/code files; added RFC 9110 `Range`, `ETag`/`304`, and Nginx `X-Accel-Redirect`.
- **Governance, Scale & Strict CSP**: Added `/manage/audit/` audit log center, `gc_storage` / `verify_storage`, `scripts/restore-check.sh`, `scripts/verify_topology.sh`, `scripts/benchmark_scale.py`, server-side pagination across `/recycle-bin/` & `/manage/*`, chunked upload queue, per-request nonce `StrictCSPMiddleware`, unified `css/` & `js/` assets, self-hosted `axe-core` WCAG 2.2 AA gate, and PostgreSQL/Redis/Meilisearch/Nginx topology tests (`tests/integration/test_topology.py`).

## [2026-11-27] — Audit, UX, Reliability & OSS Readiness

- Hardened role boundaries (`staff` vs `superuser`), login throttling (`TRUSTED_PROXY_CIDRS` + Nginx `limit_req`), `ENABLE_HTTPS=1` deploy settings, canonical `select_for_update` lock ordering (`ArchiveGroup` → `Folder` → `Material`), N+1 query elimination, `/health/` & `/system/` observability, light/dark/forced-colors theming, IME-safe shortcuts, modularized `library/views/`, `library/services/`, and `library/tests/`, and added host backup/restore scripts (`scripts/backup.sh`, `scripts/restore.sh`).

## Historical Milestones (`main`)

- **`0dde804` (`PR #2` — `codex/project-folder-library`):** Added hierarchical `Folder` spaces per `ArchiveGroup`, folder-preserving upload, cross-project move confirmation, batch folder operations/ZIP, folder recycle/restore, and folder tree search (`0007_project_folders`, `0008_archive_existing_materials`).
- **`c0783a2` (`PR #1` — `codex/team-library-workflows`):** Added multi-group `ArchiveGroup` authorization (`managers`), `MaterialCollection`, `MaterialCategory`, `Journal`, `PublicationMetadata`/BibTeX parsing & exports, `StoredFile` SHA-256 deduplication, `UploadBatch`/`UploadBatchItem`, custom `/manage/` center, `/system/` diagnostics, and SQLite local dev mode.
- **`59d6d25`:** Initial MVP implementation (Django 5.2, PostgreSQL 18, Meilisearch, Redis/RQ, LibreOffice preview, Nginx, Docker Compose).
