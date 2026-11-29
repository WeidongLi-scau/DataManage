# Architecture Overview

DataManage (TeamInfo) is a server-side rendered (SSR) Django 5.2 LTS monolith designed for research-group document archival, collaborative scholarly workflows, full-text search, and controlled internal sharing.

## 1. Runtime Topologies

### Production Topology (Docker Compose)

Defined in [`compose.yaml`](../compose.yaml) and [`deploy/nginx.conf`](../deploy/nginx.conf):

```text
Client Browser (LAN / HTTPS Reverse Proxy)
   │ HTTP :8080 (bound to LAN_BIND_IP, default 127.0.0.1)
   ▼
Nginx 1.28-alpine (edge + backend networks)
   ├── /static/         ──► static_data volume (ManifestStaticFilesStorage, gzip, 7d cache)
   ├── /internal-files/ ──► internal X-Accel-Redirect media_data volume (RFC 9110 Range + aligned CSP/nosniff)
   └── /*               ──► gunicorn web:8000 (3 workers, 180s timeout, rate-limited auth routes)
                              ├── PostgreSQL 18-alpine (backend internal network)
                              ├── Meilisearch v1.56.2  (backend internal network)
                              ├── Redis 7.4-alpine     (backend internal network)
                              └── shared media volume  (HOST_DATA_ROOT/files -> /app/data/files)
                                      ▲
worker (manage.py rqworker default, non-root appuser UID 10001)
   └── LibreOffice Writer/Impress/Calc (isolated temp profile) + pypdf + python-docx + Pillow + nh3
```

- **`backend` network** is `internal: true`; PostgreSQL, Redis, and Meilisearch never bind host ports.
- **`web` and `worker`** run as non-root `appuser` (UID `10001`).

### Local Development Topology

Defined in [`run-local.sh`](../run-local.sh) and [`.env.local.example`](../.env.local.example):

- Uses SQLite (`SQLITE_PATH`), synchronous in-process file extraction (`DEV_SYNC_FILE_PROCESSING=1`), and database fallback search (`MEILI_ENABLED=0`)—requiring only a Python 3.13 `.venv` (plus optional system `libreoffice` for DOCX/PPTX/XLSX→PDF preview).

## 2. Codebase Organization

- `config/`:
  - `settings.py` — Environment-driven database (`SQLite` / `PostgreSQL`), storage, HTTPS/proxy security, upload/chunk limits, preview caps/rate limits, Agent API settings (`AGENT_API_ALLOWED_CIDRS`, `AGENT_API_RATE_LIMIT`, `AGENT_API_RATE_WINDOW_SECONDS`, `AGENT_API_MAX_TEXT_SLICE`, `TEAMINFO_SERVER_VERSION`, `TEAMINFO_SKILL_VERSION`, `TEAMINFO_MIN_SKILL_VERSION`), Meilisearch, RQ, and structured logging configuration.
  - `urls.py` — Mounts Django Admin at `/admin/`, Agent REST API at `/api/v1/` (`library.api.urls`), and `library.urls` at `/`.
- `library/`:
  - `models.py` — 19 domain models (`ArchiveGroup`, `MaterialCategory`, `Journal`, `MaterialCollection`, `UploadBatch`, `StoredFile`, `Folder`, `Material`, `MaterialVersion`, `UploadBatchItem`, `PublicationMetadata`, `UserAccountState`, `AuditLog`, `StarredMaterial`, `RecentMaterialAccess`, `SavedFilter`, `MaterialAnnotation`, `MaterialRelation`, `PersonalAccessToken`) across migrations `0001`–`0012` (including `0009` optimistic concurrency timestamps, `0010` collaboration & composite audit indexes, `0011` conditional PostgreSQL `pg_trgm` / `SearchVector` GIN indexes, and `0012` `PersonalAccessToken`).
  - `api/` — Versioned Agent REST API (`/api/v1/`):
    - `auth.py` — Bearer PAT parser (`ti_pat_<8>_<secret>`), query-token & session-fallback rejection, `AGENT_API_ALLOWED_CIDRS` check via `_get_client_ip`, per-token sliding/bucket rate limiter (`429 + Retry-After`), `agent_method_dispatch`, unified JSON error envelope.
    - `serializers.py` — JSON serializers for capabilities, user/token `/me/`, materials, folders, versions, annotations, relations, saved filters, and publications.
    - `views_discovery.py` — `GET /api/v1/capabilities/`, `GET /api/v1/me/`, `GET /api/v1/openapi.json`.
    - `views_read.py` — Read/search/slice/download/tree/workspace/saved-filters/publications endpoints.
    - `views_write.py` — Hash pre-check, upload (`dry_run`), replace/update (optimistic lock `409`), `batch-organize` (`dry_run` + atomic per-item lock), folders write, star/saved-filters/annotations/relations/BibTeX import, and soft-delete + restore (zero hard-purge routes).
    - `openapi.py` & `urls.py` — Lightweight OpenAPI 3.1 schema builder synchronized with all 28 `/api/v1/` URL patterns (37 HTTP operations).
  - `permissions.py` — `ArchiveGroup` access boundary predicates (`accessible_groups`, `accessible_materials`, `can_manage_material`, `manageable_groups`, `accessible_collections`) using `Exists(...)` subqueries on M2M through tables and deferring `current_version__extracted_text` by default.
  - `forms.py` — Login, upload, metadata, profile, password, `PersonalAccessTokenCreateForm`, batch BibTeX import, and management forms with `BoundedModelChoiceField` / `BoundedModelMultipleChoiceField` PK validation.
  - `middleware.py` & `context_processors.py` — `StrictCSPMiddleware` (per-request `request.csp_nonce`, `Content-Security-Policy` with `style-src 'self'` on normal responses and `'nonce-<nonce>'` on `500.html` only, `Referrer-Policy: same-origin`, `Permissions-Policy`, `Cross-Origin-Opener-Policy: same-origin`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`), `AgentAPIMiddleware` (normalizes `/api/v1/` error/404 responses and enforces API security headers), `PasswordChangeRequiredMiddleware` (safely exempts `/api/v1/` so Bearer auth returns `401` JSON rather than HTML redirects), and `account_flags` (`must_change_password`, `undo_deleted_material`).
  - `views/` — Domain-split views:
    - `auth.py` — Login throttling, trusted proxy IP extraction, forced password change, logout, personal settings + PAT self-service (`/account/`), Agent Skill onboarding & self-hosted bundle endpoints (`/account/agent-skill/`, `bundle.tar.gz`, `bundle.zip`, `SHA256SUMS`), password reset.
    - `search.py` — Main `/` search/filter/sort page (`home`) with XSS-safe snippet highlighting across Meilisearch & DB fallback, server-synced `SavedFilter` presets, and removable filter chips.
    - `workspace.py` — Personal & team knowledge workspace: star toggle (`POST /materials/<id>/star/`), `/workspace/starred/`, `/workspace/recent/`, and `SavedFilter` CRUD (`/filters/saved/`).
    - `uploads.py` — Unified file/folder batch upload (`upload`, with AJAX JSON queue & chunked submission support), batch detail with status filter & reupload entry, user upload history, and single/batch BibTeX parsing & import (`/publications/import-bib/`).
    - `materials.py` — Material detail (collaborative inline preview + `原始预览 / 已提取全文` switcher + resizable inspector + BibTeX/GB-T 7714/APA citations + version-bound annotations + bidirectional related materials), edit with optimistic concurrency (`expected_updated_at` → HTTP 409 + safe recovery), version replacement, retry processing, soft delete (with session Undo), and server-paginated/searchable recycle bin (`/recycle-bin/`) + two-step purge (`recycle_bin_batch`).
    - `files.py` — Authorized downloads and multi-format preview streaming (`.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.docx`, `.pptx`, `.xlsx`, `.md`, `.txt`, `.csv`, `.json`, `.yaml`, `.yml`, `.py`, `.tex`) supporting RFC 9110 `Range` (`206`/`416`/`Accept-Ranges`), `ETag`/`Last-Modified`/`304`, optional Nginx `X-Accel-Redirect` (`NGINX_X_ACCEL_REDIRECT_PREFIX`), and aligned `Cache-Control: private, no-store`, `nosniff`, and sandbox `CSP`.
    - `directories.py` — Project folder tree (`browse`), folder create/rename/move/delete (with optimistic concurrency), cross-project move, folder ZIP download, batch folder actions, folder restore.
    - `workflows.py` — Project spaces, version restore, bulk material operations/ZIP, publications catalog with overview strip, multi-select bulk copy, and XLSX/CSV/BibTeX exports.
    - `management.py` — Custom `/manage/` admin center (`management_home`, searchable/paginated users, groups, collections, categories, journals, and staff-only `/manage/audit/` audit log center with CSV formula-safe export).
    - `system.py` — `/health/`, `/system/` diagnostics (single-aggregate version counts, stale-processing detection, failed-version queue, Meilisearch index health & drift vs active versions, per-group storage share, orphan reclaimable estimate), `POST /system/recover-stale/`, and `POST /system/reindex/`.
    - `guide.py` — Login-protected in-app user handbook (`/guide/`, `/guide/<slug>/`) rendering whitelisted chapters directly from `docs/guide/`.
    - `_helpers.py` — Shared audit helpers, decorators (`staff_view`, `collection_manager_view`), RQ enqueue dispatch with queue-depth backpressure (`RQ_MAX_QUEUE_DEPTH`) and job timeout (`RQ_PROCESS_TIMEOUT`).
  - `services/`:
    - `uploads.py` — Content-addressed SHA-256 `StoredFile` creation and `rollback_blob_cleanup`.
    - `preview.py` — Image magic/Pillow `verify()`, zip-bomb-guarded Office conversion (`.docx`/`.pptx`/`.xlsx`), Markdown `nh3` whitelist HTML sanitization, bounded CSV/code/text rendering, and preview rate limiting.
    - `storage_governance.py` — Offline grace-period orphan `StoredFile` / blob / preview cache GC and SHA-256 disk integrity verification (`gc_storage`, `verify_storage`).
    - `audit.py` — Structured `AuditLog` querying, filtering, `agent_api` / `token_prefix` attribution, and formula-safe CSV export.
    - `skill_bundle.py` — Deterministic, secret-free `.tar.gz`, `.zip`, and GNU `SHA256SUMS` packaging of `skills/teaminfo-library/` with mtime-fingerprint caching.
    - `guide.py` — Static whitelist loader and `Markdown` + `nh3` sanitizer rendering `docs/guide/*.md` with chapter-link rewriting, sequential ASCII heading anchors, keyboard-focusable table/code wrappers, and `(path, mtime_ns, size)` caching.
    - `folders.py` — Path normalization (`clean_name`, `upload_parts`, max 2048 chars / 20 levels), `ancestors`, `descendants`, `get_or_create_folder`.
    - `exports.py` — Streaming ZIP assembly, XLSX/CSV/BibTeX export with CSV formula neutralization, and GB/T 7714 & APA citation formatters.
    - `bibliography.py` — Enhanced BibTeX parser (LaTeX brace/escape cleanup, `entry_type`, `citation_key`, multi-entry parsing, DOI/title duplicate warnings), journal catalog matcher, partial date/year validation.
    - `search.py` & `tasks.py` — Meilisearch indexing/search (50k `MEILI_MAX_TOTAL_HITS`, filter pushdown, DB re-verification, parity `highlight_text`/`build_search_snippet`) and hardened RQ worker processing (`process_version` idempotency guard, `recover_stale_processing_versions`, Office→PDF conversion, sanitized structured logs).
    - `validation.py` — `parse_ascii_int` (64-bit / 32-bit `MAX_DB_INT32` bounds) and `parse_safe_date`.
  - `management/commands/` — `bootstrap_admin`, `configure_search`, `rebuild_search_index`, `gc_storage`, `verify_storage`.
  - `search.py` & `tasks.py` — Thin backward-compatible shims preserving `library.tasks.*` RQ dotted job paths and test patch targets.
  - `tests/` — Unit & regression suites (`test_core.py`, `test_workflows.py`, `test_directories.py`, `test_m1_regressions.py`, `test_m2_frontend.py`, `test_m3_shims.py`, `test_tier5_adversarial.py`, `test_phase2_upgrades.py`, `test_phase3_models.py`, `test_phase3_workflows.py`, `test_phase3_preview.py`, `test_phase3_governance.py`, `test_phase3_scale.py`, `test_phase3_csp.py`, `test_agent_pat_auth.py`, `test_agent_api_read.py`, `test_agent_api_write.py`, `test_agent_cli_integration.py`, `test_agent_skill_dist.py`, `test_guide.py`).
- `skills/teaminfo-library/` — `agentskills.io`-compliant Single Source of Truth (`SKILL.md` `< 500` words, `references/*.md`, L2 `scripts/teaminfo_cli.py`, and cross-platform `scripts/install.{py,sh,ps1}`).
- `.claude-plugin/marketplace.json` — Channel 3 plugin marketplace manifest pointing to `./skills/teaminfo-library`.
- `docs/guide/` — Single Source of Truth for the 7-chapter Chinese lab-member handbook (shipped inside the Docker image via `.dockerignore` exception `!docs/guide` and rendered at `/guide/`).
- `templates/` — `templates/403.html`, `404.html`, `500.html` (zero-dependency fallback) and `templates/library/*.html` (zero inline `on*=`/`style=`).
- `scripts/` — `backup.sh`, `restore.sh`, `restore-check.sh`, `benchmark_scale.py`, `verify_topology.sh`.
- `tests/e2e/` — Opaque-box 5-tier + Phase 2/Phase 3 Playwright E2E + self-hosted `axe-core` (`vendor/axe.min.js`, `a11y_axe.py`, `test_phase3_a11y_axe.py`) suite (`run_e2e.py`).
- `tests/integration/` — Containerized PostgreSQL 18 + Redis 7 + Meilisearch + Nginx topology tests (`test_topology.py`).

## 3. Core Domain & Storage Invariants

### Authorization & Concealment

- **`ArchiveGroup` is the sole authorization boundary:** Access requires `group.is_active=True` and `(user in members OR user in managers OR group.is_public=True)`.
- **`MaterialCollection` never grants access:** Collections only organize materials within/across authorized groups; queries always intersect with `accessible_materials(user)`.
- **Concealment:** Unauthorized material, folder, batch, `/manage/`, `/manage/audit/`, or `/system/` requests return `404` rather than `403` to avoid leaking record existence; `MaterialRelation` renders only targets inside `accessible_materials(user)`.
- **Role boundaries:** `staff` users can manage non-superuser accounts and groups, but cannot modify/reset `superuser` accounts, promote users to `is_staff`, or deactivate themselves.

### Storage Layout & Deduplication

Under `DATA_ROOT/files` (`MEDIA_ROOT`):

- `objects/<sha256[:2]>/<sha256>` — Content-addressed deduplicated binary blobs tracked by `StoredFile`. Deleting or soft-deleting a `Material` never deletes a blob referenced by any `MaterialVersion` (including soft-deleted versions in the recycle bin). Uncommitted rolled-back uploads clean up unreferenced files (`rollback_blob_cleanup`), and offline `manage.py gc_storage [--dry-run] [--grace-hours 24]` reclaims expired unreferenced blobs with row locking to prevent upload TOCTOU races. `manage.py verify_storage` validates file presence and SHA-256 integrity across stored versions.
- `previews/<material_id>/<version_number>/<uuid>.pdf` — Generated PDF previews for `.docx`, `.pptx`, and `.xlsx` uploads.

### Concurrency & Lock Ordering

To prevent deadlocks across concurrent requests and workers, database transactions follow canonical `select_for_update()` ordering:

`ArchiveGroup` → `Folder` (parent/ancestor before child) → `Material` → `MaterialVersion`

`Folder` enforces partial unique constraints on active root folders (`group, lower(name)` where `parent IS NULL AND deleted_at IS NULL`) and active child folders (`group, parent, lower(name)` where `deleted_at IS NULL`).

## 4. Key Routes

### 权限与管理路由

- **日常系统管理中心：** `/manage/`（包含 `/manage/users/`、`/manage/users/<id>/revoke-tokens/`、`/manage/groups/`、`/manage/collections/`、`/manage/categories/`、`/manage/journals/`、`/manage/audit/`）
- **底层 Django Admin：** `/admin/`（供管理员进行底层记录维护）
- **日常业务路由：** `/`, `/workspace/starred/`, `/workspace/recent/`, `/filters/saved/`, `/login/`, `/logout/`, `/password/change/`, `/account/`, `/account/agent-skill/`（及 `bundle.tar.gz`, `bundle.zip`, `SHA256SUMS`）, `/guide/`, `/guide/<slug>/`, `/upload/`, `/batches/<id>/`, `/my/uploads/`, `/projects/`, `/projects/<id>/`, `/projects/<id>/files/`, `/publications/`, `/publications/import-bib/`, `/recycle-bin/`
- **Agent REST API：** `/api/v1/*`（无状态 Bearer PAT 鉴权；详见第 6 节）

### 可观测性与运维端点

- `GET /health/` — Unauthenticated JSON endpoint checking database connectivity (`SELECT 1`); returns HTTP `200` (`{"status": "ok", "database": "ok"}`) or HTTP `503` on database failure.
- `GET /system/` — Staff/superuser-only diagnostics showing disk usage, `StoredFile` byte totals, per-group storage share, orphan reclaimable estimate, active/pending/failed counts (excluding soft-deleted materials and soft-deleted folders), Meilisearch `/health` status & index drift vs active versions, Redis/RQ worker availability, and `POST /system/recover-stale/` / `POST /system/reindex/` actions.

## 5. Performance & Capacity Baselines

- **SQL Query Budgets (`PERF-01`):** `home` executes `14` queries on the DB fallback path (`13` staff) and `13` queries on mocked Meilisearch hits (`12` staff); `manage_users` executes `6` queries; `manage_groups` executes `7`; `batch_folders` depth-5 preview executes `4`; `publications` export executes `6`. All list/admin endpoints (`/recycle-bin/`, `/manage/*`, `/manage/audit/`) enforce server-side keyword search and pagination (`benchmark_scale.py` validates 5,200+ record scale).
- **Measured Streaming/Export Capacity (`CAP-01`):** Streaming a 500-file (~500 MiB) folder ZIP completed in `2.47s–3.64s` at `~77–79 MiB` max RSS; exporting 2,000 publication rows completed in `1.62s–2.23s` (XLSX) and `0.57s–0.58s` (CSV).
- **Upload, Preview & Bulk Limits:** Single file `100 MB` (`MAX_UPLOAD_SIZE`), batch upload `1 GB` (`MAX_BATCH_UPLOAD_SIZE`), max `500` files per batch (`MAX_UPLOAD_FILES`), chunked queue guidance `50` files / `200 MB` per chunk (`UPLOAD_CHUNK_MAX_FILES` / `UPLOAD_CHUNK_MAX_SIZE_MB`), text preview cap `2 MB` (`PREVIEW_TEXT_MAX_BYTES`), CSV cap `500` rows / `100` cols (`PREVIEW_CSV_MAX_ROWS` / `PREVIEW_CSV_MAX_COLS`), preview rate limit `120` requests / `60s` (`PREVIEW_RATE_LIMIT` / `PREVIEW_RATE_WINDOW_SECONDS`), Meilisearch `MEILI_MAX_TOTAL_HITS=50000`, Django request caps `DATA_UPLOAD_MAX_NUMBER_FILES=1000` / `FIELDS=10000`, Nginx `client_max_body_size 1050m`, relative upload path `<= 2048` chars and `<= 20` nested levels, bulk material ZIP `200` materials / `1 GB`, folder download ZIP `2000` materials / `1 GB`, batch folder selection `100` folders.

## 6. Agent Architecture (L1 / L2 / L3)

TeamInfo isolates AI Agent integrations behind a strict three-layer architecture so agents never scrape HTML UI, touch session cookies, or bypass `ArchiveGroup` boundaries:

```text
L3: Cross-Platform Agent Skill (skills/teaminfo-library/)
    ├── Channel 1: npx skills add ... -> ~/.agents/skills/teaminfo-library/
    ├── Channel 2: /account/agent-skill/bundle.{tar.gz,zip} + SHA256SUMS + install.{py,sh,ps1}
    └── Channel 3: .claude-plugin/marketplace.json (+ optional Thin MCP Stdio Adapter)
          │ invokes explicitly via python3
          ▼
L2: Zero-Dependency Python 3.9+ CLI (skills/teaminfo-library/scripts/teaminfo_cli.py)
    ├── Creds: TEAMINFO_URL / TEAMINFO_TOKEN > ~/.config/teaminfo/config.json (0600)
    ├── Guardrails: no --token flag, SHA-256 precheck, dry-run preview, text slice <= 50k
    └── Stable exit codes: 0 ok, 2 usage, 3 auth, 4 not_found, 5 conflict, 6 network/429
          │ HTTPS / Authorization: Bearer ti_pat_<prefix>_<secret>
          ▼
L1: Server Agent REST API (/api/v1/* in library/api/)
    ├── Auth: PersonalAccessToken SHA-256 hash, scopes (read/write/delete), must_change_password=False
    ├── Security: no ?token= query, no Session fallback, AGENT_API_ALLOWED_CIDRS, per-token 429
    ├── Domain: ArchiveGroup 404 concealment, _version_token 409 lock, soft-delete only
    └── Audit: AuditLog (source="agent_api", token_prefix, remote_ip)
```

### 6.1 PAT Security Model & L1 Invariants

- **Token format & storage (`PersonalAccessToken`)**: Tokens have shape `ti_pat_<8-hex-prefix>_<32+-char-urlsafe-secret>`. Only the short `prefix` (`ti_pat_<8>`) and `hashlib.sha256(raw_token)` digest are stored in the database; the plaintext is displayed once upon creation on `/account/` or `/account/agent-skill/` (`Cache-Control: private, no-store`).
- **Scope hygiene**: Valid scopes are `read`, `write`, `delete`. Web forms default to `["read"]` only. Missing scopes fail with HTTP `403` (`SCOPE_INSUFFICIENT`).
- **Strict Bearer boundary**: `library/api/auth.py` accepts **only** `Authorization: Bearer <token>`, explicitly rejects URL query tokens (`?token=`, `?access_token=`, `?api_key=`), never falls back to Django Session cookies, and verifies `user.is_active=True`, `UserAccountState.must_change_password=False`, `revoked_at IS NULL`, and `expires_at` not elapsed.
- **CIDR & Trusted Proxy Enforcement**: Client IP is resolved through `_get_client_ip(request)` honoring `TRUSTED_PROXY_CIDRS`. When `AGENT_API_ALLOWED_CIDRS` is non-empty, requests outside those CIDRs receive `401 AUTH_INVALID` (`details={"reason": "cidr_not_allowed"}`).
- **Per-Token Rate Limiting & Multi-Worker Gunicorn Caveat**: `_check_agent_rate_limit` (`library/api/auth.py`) enforces `AGENT_API_RATE_LIMIT` (default `120`) requests per `AGENT_API_RATE_WINDOW_SECONDS` (default `60s`) per token via `django.core.cache.cache` and returns `429 RATE_LIMITED` with `Retry-After`. Note that `config/settings.py` currently leaves `CACHES` unconfigured (defaulting to per-process `LocMemCache`), while `compose.yaml` runs Gunicorn with `--workers 3` alongside `redis:7.4-alpine` (`REDIS_URL`). For strict cross-worker rate limiting in multi-worker production deployments, configure `CACHES["default"]` in `config/settings.py` to use `django.core.cache.backends.redis.RedisCache` backed by `REDIS_URL`.
- **Unified JSON Error Envelope**: All `/api/v1/` errors return `{"error": {"code": "<CODE>", "message": "...", "details": {...}}}` with `Cache-Control: private, no-store` and `X-Content-Type-Options: nosniff`:
  `AUTH_INVALID` (`401`), `SCOPE_INSUFFICIENT` (`403`), `NOT_FOUND` (`404`), `VALIDATION_ERROR` (`400`), `CONFLICT_OPTIMISTIC_LOCK` (`409` with `details.latest`), `HASH_DUPLICATE` (`409`), `PAYLOAD_TOO_LARGE` (`413`), `RATE_LIMITED` (`429`).
- **Optimistic Concurrency & Soft-Delete Boundary**: `PATCH /api/v1/materials/<id>/`, `POST /api/v1/materials/<id>/replace/`, `PATCH /api/v1/folders/<id>/`, and every item in `POST /api/v1/materials/batch-organize/` require `expected_updated_at` (matching `_version_token(updated_at)` or exact ISO timestamp). Deletion endpoints move records to the recycle bin (`POST .../restore/` reverses them); **hard purge is never exposed** (`hard_purge_exposed: false`).

### 6.2 `/api/v1/` Endpoint Inventory (28 Routes, 37 Operations)

| Category | Route | Methods | Scope | Purpose |
|---|---|---|---|---|
| Discovery | `/api/v1/capabilities/` | `GET` | `read` | Server/skill versions, limits, formats, feature flags |
| Discovery | `/api/v1/me/` | `GET` | `read` | Current user, token metadata, accessible groups/collections/categories/journals |
| Discovery | `/api/v1/openapi.json` | `GET` | `read` | OpenAPI 3.1 contract synchronized with `library/api/urls.py` |
| Materials Read | `/api/v1/materials/` | `GET` | `read` | Meilisearch/DB-fallback search, filters, `recursive`, `starred`, `fields` projection |
| Materials Read | `/api/v1/materials/<id>/` | `GET` | `read` | Metadata, `version_token`, versions, citations, annotations, filtered relations |
| Materials Read | `/api/v1/materials/<id>/text/` | `GET` | `read` | Extracted text slice (`offset >= 0`, `limit <= AGENT_API_MAX_TEXT_SLICE`) |
| Materials Read | `/api/v1/materials/<id>/download/` | `GET` | `read` | Current version binary stream (`Range`, `ETag`, `X-Accel-Redirect`, audited) |
| Materials Read | `/api/v1/materials/<id>/versions/<vid>/download/` | `GET` | `read` | Historical version binary stream (`Range`, `ETag`, `X-Accel-Redirect`, audited) |
| Materials Write | `/api/v1/materials/check-hash/` | `POST` | `write` | SHA-256 duplicate pre-check across accessible versions |
| Materials Write | `/api/v1/materials/upload/` | `POST` | `write` | Multipart single/batch upload with `dry_run` & duplicate detection |
| Materials Write | `/api/v1/materials/<id>/` | `PATCH` | `write` | Metadata partial update with mandatory `expected_updated_at` (`409`) |
| Materials Write | `/api/v1/materials/<id>/replace/` | `POST` | `write` | New version file upload with mandatory `expected_updated_at` (`409`) |
| Materials Write | `/api/v1/materials/batch-organize/` | `POST` | `write` | Atomic batch move/tag/category/collection organize (`dry_run` + per-item lock) |
| Collaboration | `/api/v1/materials/<id>/star/` | `POST`, `DELETE` | `write` | Star / toggle / unstar material |
| Collaboration | `/api/v1/materials/<id>/annotations/` | `GET`, `POST` | `read` / `write` | List or create version-bound (`vN`) annotations |
| Collaboration | `/api/v1/annotations/<id>/` | `PATCH`, `DELETE` | `write` | Edit or delete annotation (author or staff) |
| Collaboration | `/api/v1/materials/<id>/relations/` | `GET`, `POST` | `read` / `write` | List or create bidirectional relations within `accessible_materials` |
| Collaboration | `/api/v1/materials/<id>/relations/<rid>/` | `DELETE` | `write` | Remove bidirectional relation |
| Folders | `/api/v1/projects/<group_id>/tree/` | `GET` | `read` | Folder hierarchy tree (optional `folder_id` subtree) |
| Folders | `/api/v1/projects/<group_id>/folders/` | `POST` | `write` | Create folder inside authorized project group |
| Folders | `/api/v1/folders/<id>/` | `PATCH` | `write` | Rename or move folder with mandatory `expected_updated_at` (`409`) |
| Workspace | `/api/v1/workspace/starred/` | `GET` | `read` | Current user's starred materials |
| Workspace | `/api/v1/workspace/recent/` | `GET` | `read` | Recent personal & team material activity |
| Workspace | `/api/v1/filters/saved/` | `GET`, `POST` | `read` / `write` | List or create user's saved search filters |
| Workspace | `/api/v1/filters/saved/<id>/` | `PATCH`, `DELETE` | `write` | Update or delete user's saved search filter |
| Publications | `/api/v1/publications/` | `GET` | `read` | List publications or export `json` / `bibtex` / `gbt7714` / `apa` |
| Publications | `/api/v1/publications/import-bib/` | `POST` | `write` | Parse & import BibTeX entries with duplicate warnings & `dry_run` |
| Soft Delete | `/api/v1/materials/<id>/` | `DELETE` | `delete` | Soft-delete material to recycle bin |
| Soft Delete | `/api/v1/materials/<id>/restore/` | `POST` | `delete` | Restore soft-deleted material from recycle bin |
| Soft Delete | `/api/v1/folders/<id>/` | `DELETE` | `delete` | Soft-delete folder subtree & contained materials |
| Soft Delete | `/api/v1/folders/<id>/restore/` | `POST` | `delete` | Restore soft-deleted folder batch |

### 6.3 L2 CLI, L3 Distribution & Thin MCP Stdio Adapter Specification

- **Deterministic L2 CLI (`skills/teaminfo-library/scripts/teaminfo_cli.py`)**: Pure Python 3.9+ stdlib (`allow_abbrev=False`, never accepts `--token <secret>` on argv). Resolves credentials as `TEAMINFO_URL`/`TEAMINFO_TOKEN` env > `~/.config/teaminfo/config.json` (`0600` POSIX mode). `doctor` verifies connectivity, HTTPS hygiene, `min_skill_version` compatibility, and `skill_version` drift.
- **L3 Three-Channel Distribution**:
  1. `npx skills` (`agentskills.io` universal layout `~/.agents/skills/teaminfo-library/`).
  2. Self-hosted zero-Git / zero-Node bundles at `/account/agent-skill/bundle.tar.gz`, `bundle.zip`, and `SHA256SUMS` built deterministically by `library/services/skill_bundle.py` (sorted paths, `mtime=0`, zero `__pycache__`/`.pyc`/`.env`/`config.json`/symlinks/PATs) paired with `scripts/install.{py,sh,ps1}` (symlinks on POSIX; symlink → NTFS junction `mklink /J` → `copytree` fallback on Windows; `--check`, `--update`, `--uninstall`).
  3. `.claude-plugin/marketplace.json` referencing `./skills/teaminfo-library` as the Single Source of Truth.
- **Thin MCP Stdio Adapter Extension Specification** *(design contract; zero MCP runtime packages added to `requirements.txt`)*:
  - **Transport & Process Boundary**: Future lightweight stdio server (`python3 scripts/teaminfo_mcp.py`) speaks newline-delimited JSON-RPC 2.0 over `stdin`/`stdout` and logs strictly to `stderr`.
  - **Credential Isolation**: Reads `TEAMINFO_URL` / `TEAMINFO_TOKEN` from environment or `~/.config/teaminfo/config.json` (`0600`); **no MCP tool schema may define a `token` input parameter**.
  - **L2 Delegation & Invariants**: Wraps `teaminfo_cli.py --json ...` (or shared L1 client) so every guard remains intact: `text` enforces `limit <= 50000`, `upload`/`organize`/`bib-import` expose explicit `dry_run` (defaulting `true` at the MCP layer), `update`/`replace`/`folder_manage` require `expected_updated_at`, `404` concealment is preserved, and **no `purge` tool is exposed**.
  - **Tool Surface**: Read (`teaminfo_doctor`, `teaminfo_me`, `teaminfo_capabilities`, `teaminfo_search`, `teaminfo_get`, `teaminfo_text`, `teaminfo_tree`, `teaminfo_cite`), Write (`teaminfo_upload`, `teaminfo_update`, `teaminfo_replace`, `teaminfo_organize`, `teaminfo_bib_import`, `teaminfo_folder_manage`, `teaminfo_annotate`, `teaminfo_relate`), Soft-Delete/Restore (`teaminfo_delete`, `teaminfo_restore`, `teaminfo_folder_delete`, `teaminfo_folder_restore`). CLI exit codes `2/3/4/5/6` map to structured MCP tool errors preserving `{code, message, details, exit_code}`.

## 7. Historical Specifications

Original Chinese requirement and design specifications from earlier phases are archived and indexed in [`docs/specs/README.md`](specs/README.md):

- [`docs/specs/需求说明书.md`](specs/需求说明书.md)
- [`docs/specs/技术方案与部署说明.md`](specs/技术方案与部署说明.md)
- [`docs/specs/功能优化需求说明书.md`](specs/功能优化需求说明书.md)
- [`docs/specs/功能优化技术方案.md`](specs/功能优化技术方案.md)
- [`docs/specs/目录管理实施说明.md`](specs/目录管理实施说明.md)
