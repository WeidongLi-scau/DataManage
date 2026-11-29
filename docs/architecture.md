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
  - `settings.py` — Environment-driven database (`SQLite` / `PostgreSQL`), storage, HTTPS/proxy security, upload/chunk limits, preview caps/rate limits, Meilisearch, RQ, and structured logging configuration.
  - `urls.py` — Mounts Django Admin at `/admin/` and `library.urls` at `/`.
- `library/`:
  - `models.py` — 18 domain models (`ArchiveGroup`, `MaterialCategory`, `Journal`, `MaterialCollection`, `UploadBatch`, `StoredFile`, `Folder`, `Material`, `MaterialVersion`, `UploadBatchItem`, `PublicationMetadata`, `UserAccountState`, `AuditLog`, `StarredMaterial`, `RecentMaterialAccess`, `SavedFilter`, `MaterialAnnotation`, `MaterialRelation`) across migrations `0001`–`0011` (including `0009` optimistic concurrency timestamps, `0010` collaboration & composite audit indexes, and `0011` conditional PostgreSQL `pg_trgm` / `SearchVector` GIN indexes).
  - `permissions.py` — `ArchiveGroup` access boundary predicates (`accessible_groups`, `accessible_materials`, `can_manage_material`, `manageable_groups`, `accessible_collections`) using `Exists(...)` subqueries on M2M through tables and deferring `current_version__extracted_text` by default.
  - `forms.py` — Login, upload, metadata, profile, password, batch BibTeX import, and management forms with `BoundedModelChoiceField` / `BoundedModelMultipleChoiceField` PK validation.
  - `middleware.py` & `context_processors.py` — `StrictCSPMiddleware` (per-request `request.csp_nonce`, `Content-Security-Policy` with `style-src 'self'` on normal responses and `'nonce-<nonce>'` on `500.html` only, `Referrer-Policy: same-origin`, `Permissions-Policy`, `Cross-Origin-Opener-Policy: same-origin`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`), `PasswordChangeRequiredMiddleware`, and `account_flags` (`must_change_password`, `undo_deleted_material`).
  - `views/` — Domain-split views:
    - `auth.py` — Login throttling, trusted proxy IP extraction, forced password change, logout, personal settings, password reset.
    - `search.py` — Main `/` search/filter/sort page (`home`) with XSS-safe snippet highlighting across Meilisearch & DB fallback, server-synced `SavedFilter` presets, and removable filter chips.
    - `workspace.py` — Personal & team knowledge workspace: star toggle (`POST /materials/<id>/star/`), `/workspace/starred/`, `/workspace/recent/`, and `SavedFilter` CRUD (`/filters/saved/`).
    - `uploads.py` — Unified file/folder batch upload (`upload`, with AJAX JSON queue & chunked submission support), batch detail with status filter & reupload entry, user upload history, and single/batch BibTeX parsing & import (`/publications/import-bib/`).
    - `materials.py` — Material detail (collaborative inline preview + `原始预览 / 已提取全文` switcher + resizable inspector + BibTeX/GB-T 7714/APA citations + version-bound annotations + bidirectional related materials), edit with optimistic concurrency (`expected_updated_at` → HTTP 409 + safe recovery), version replacement, retry processing, soft delete (with session Undo), and server-paginated/searchable recycle bin (`/recycle-bin/`) + two-step purge (`recycle_bin_batch`).
    - `files.py` — Authorized downloads and multi-format preview streaming (`.pdf`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.docx`, `.pptx`, `.xlsx`, `.md`, `.txt`, `.csv`, `.json`, `.yaml`, `.yml`, `.py`, `.tex`) supporting RFC 9110 `Range` (`206`/`416`/`Accept-Ranges`), `ETag`/`Last-Modified`/`304`, optional Nginx `X-Accel-Redirect` (`NGINX_X_ACCEL_REDIRECT_PREFIX`), and aligned `Cache-Control: private, no-store`, `nosniff`, and sandbox `CSP`.
    - `directories.py` — Project folder tree (`browse`), folder create/rename/move/delete (with optimistic concurrency), cross-project move, folder ZIP download, batch folder actions, folder restore.
    - `workflows.py` — Project spaces, version restore, bulk material operations/ZIP, publications catalog with overview strip, multi-select bulk copy, and XLSX/CSV/BibTeX exports.
    - `management.py` — Custom `/manage/` admin center (`management_home`, searchable/paginated users, groups, collections, categories, journals, and staff-only `/manage/audit/` audit log center with CSV formula-safe export).
    - `system.py` — `/health/`, `/system/` diagnostics (single-aggregate version counts, stale-processing detection, failed-version queue, Meilisearch index health & drift vs active versions, per-group storage share, orphan reclaimable estimate), `POST /system/recover-stale/`, and `POST /system/reindex/`.
    - `_helpers.py` — Shared audit helpers, decorators (`staff_view`, `collection_manager_view`), RQ enqueue dispatch with queue-depth backpressure (`RQ_MAX_QUEUE_DEPTH`) and job timeout (`RQ_PROCESS_TIMEOUT`).
  - `services/`:
    - `uploads.py` — Content-addressed SHA-256 `StoredFile` creation and `rollback_blob_cleanup`.
    - `preview.py` — Image magic/Pillow `verify()`, zip-bomb-guarded Office conversion (`.docx`/`.pptx`/`.xlsx`), Markdown `nh3` whitelist HTML sanitization, bounded CSV/code/text rendering, and preview rate limiting.
    - `storage_governance.py` — Offline grace-period orphan `StoredFile` / blob / preview cache GC and SHA-256 disk integrity verification (`gc_storage`, `verify_storage`).
    - `audit.py` — Structured `AuditLog` querying, filtering, and formula-safe CSV export.
    - `folders.py` — Path normalization (`clean_name`, `upload_parts`, max 2048 chars / 20 levels), `ancestors`, `descendants`, `get_or_create_folder`.
    - `exports.py` — Streaming ZIP assembly, XLSX/CSV/BibTeX export with CSV formula neutralization, and GB/T 7714 & APA citation formatters.
    - `bibliography.py` — Enhanced BibTeX parser (LaTeX brace/escape cleanup, `entry_type`, `citation_key`, multi-entry parsing, DOI/title duplicate warnings), journal catalog matcher, partial date/year validation.
    - `search.py` & `tasks.py` — Meilisearch indexing/search (50k `MEILI_MAX_TOTAL_HITS`, filter pushdown, DB re-verification, parity `highlight_text`/`build_search_snippet`) and hardened RQ worker processing (`process_version` idempotency guard, `recover_stale_processing_versions`, Office→PDF conversion, sanitized structured logs).
    - `validation.py` — `parse_ascii_int` (64-bit / 32-bit `MAX_DB_INT32` bounds) and `parse_safe_date`.
  - `management/commands/` — `bootstrap_admin`, `configure_search`, `rebuild_search_index`, `gc_storage`, `verify_storage`.
  - `search.py` & `tasks.py` — Thin backward-compatible shims preserving `library.tasks.*` RQ dotted job paths and test patch targets.
  - `tests/` — Unit & regression suites (`test_core.py`, `test_workflows.py`, `test_directories.py`, `test_m1_regressions.py`, `test_m2_frontend.py`, `test_m3_shims.py`, `test_tier5_adversarial.py`, `test_phase2_upgrades.py`, `test_phase3_models.py`, `test_phase3_workflows.py`, `test_phase3_preview.py`, `test_phase3_governance.py`, `test_phase3_scale.py`, `test_phase3_csp.py`).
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

- **日常系统管理中心：** `/manage/`（包含 `/manage/users/`、`/manage/groups/`、`/manage/collections/`、`/manage/categories/`、`/manage/journals/`、`/manage/audit/`）
- **底层 Django Admin：** `/admin/`（供管理员进行底层记录维护）
- **日常业务路由：** `/`, `/workspace/starred/`, `/workspace/recent/`, `/filters/saved/`, `/login/`, `/logout/`, `/password/change/`, `/account/`, `/upload/`, `/batches/<id>/`, `/my/uploads/`, `/projects/`, `/projects/<id>/`, `/projects/<id>/files/`, `/publications/`, `/publications/import-bib/`, `/recycle-bin/`

### 可观测性与运维端点

- `GET /health/` — Unauthenticated JSON endpoint checking database connectivity (`SELECT 1`); returns HTTP `200` (`{"status": "ok", "database": "ok"}`) or HTTP `503` on database failure.
- `GET /system/` — Staff/superuser-only diagnostics showing disk usage, `StoredFile` byte totals, per-group storage share, orphan reclaimable estimate, active/pending/failed counts (excluding soft-deleted materials and soft-deleted folders), Meilisearch `/health` status & index drift vs active versions, Redis/RQ worker availability, and `POST /system/recover-stale/` / `POST /system/reindex/` actions.

## 5. Performance & Capacity Baselines

- **SQL Query Budgets (`PERF-01`):** `home` executes `14` queries on the DB fallback path (`13` staff) and `13` queries on mocked Meilisearch hits (`12` staff); `manage_users` executes `6` queries; `manage_groups` executes `7`; `batch_folders` depth-5 preview executes `4`; `publications` export executes `6`. All list/admin endpoints (`/recycle-bin/`, `/manage/*`, `/manage/audit/`) enforce server-side keyword search and pagination (`benchmark_scale.py` validates 5,200+ record scale).
- **Measured Streaming/Export Capacity (`CAP-01`):** Streaming a 500-file (~500 MiB) folder ZIP completed in `2.47s–3.64s` at `~77–79 MiB` max RSS; exporting 2,000 publication rows completed in `1.62s–2.23s` (XLSX) and `0.57s–0.58s` (CSV).
- **Upload, Preview & Bulk Limits:** Single file `100 MB` (`MAX_UPLOAD_SIZE`), batch upload `1 GB` (`MAX_BATCH_UPLOAD_SIZE`), max `500` files per batch (`MAX_UPLOAD_FILES`), chunked queue guidance `50` files / `200 MB` per chunk (`UPLOAD_CHUNK_MAX_FILES` / `UPLOAD_CHUNK_MAX_SIZE_MB`), text preview cap `2 MB` (`PREVIEW_TEXT_MAX_BYTES`), CSV cap `500` rows / `100` cols (`PREVIEW_CSV_MAX_ROWS` / `PREVIEW_CSV_MAX_COLS`), preview rate limit `120` requests / `60s` (`PREVIEW_RATE_LIMIT` / `PREVIEW_RATE_WINDOW_SECONDS`), Meilisearch `MEILI_MAX_TOTAL_HITS=50000`, Django request caps `DATA_UPLOAD_MAX_NUMBER_FILES=1000` / `FIELDS=10000`, Nginx `client_max_body_size 1050m`, relative upload path `<= 2048` chars and `<= 20` nested levels, bulk material ZIP `200` materials / `1 GB`, folder download ZIP `2000` materials / `1 GB`, batch folder selection `100` folders.

## 6. Historical Specifications

Original Chinese requirement and design specifications from earlier phases are archived and indexed in [`docs/specs/README.md`](specs/README.md):

- [`docs/specs/需求说明书.md`](specs/需求说明书.md)
- [`docs/specs/技术方案与部署说明.md`](specs/技术方案与部署说明.md)
- [`docs/specs/功能优化需求说明书.md`](specs/功能优化需求说明书.md)
- [`docs/specs/功能优化技术方案.md`](specs/功能优化技术方案.md)
- [`docs/specs/目录管理实施说明.md`](specs/目录管理实施说明.md)
