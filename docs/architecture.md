# Architecture Overview

DataManage (TeamInfo) is a server-side rendered (SSR) Django 5.2 LTS monolith designed for research-group document archival, full-text search, and controlled internal sharing.

## 1. Runtime Topologies

### Production Topology (Docker Compose)

Defined in [`compose.yaml`](../compose.yaml) and [`deploy/nginx.conf`](../deploy/nginx.conf):

```text
Client Browser (LAN / HTTPS Reverse Proxy)
   │ HTTP :8080 (bound to LAN_BIND_IP, default 127.0.0.1)
   ▼
Nginx 1.28-alpine (edge + backend networks)
   ├── /static/ ──► static_data volume (ManifestStaticFilesStorage, gzip, 7d cache)
   └── /*       ──► gunicorn web:8000 (3 workers, 180s timeout, rate-limited auth routes)
                       ├── PostgreSQL 18-alpine (backend internal network)
                       ├── Meilisearch v1.56.2  (backend internal network)
                       ├── Redis 7.4-alpine     (backend internal network)
                       └── shared media volume  (HOST_DATA_ROOT/files -> /app/data/files)
                               ▲
worker (manage.py rqworker default, non-root appuser UID 10001)
   └── LibreOffice Writer (isolated temp profile) + pypdf + python-docx + Pillow
```

- **`backend` network** is `internal: true`; PostgreSQL, Redis, and Meilisearch never bind host ports.
- **`web` and `worker`** run as non-root `appuser` (UID `10001`).

### Local Development Topology

Defined in [`run-local.sh`](../run-local.sh) and [`.env.local.example`](../.env.local.example):

- Uses SQLite (`SQLITE_PATH`), synchronous in-process file extraction (`DEV_SYNC_FILE_PROCESSING=1`), and database fallback search (`MEILI_ENABLED=0`)—requiring only a Python 3.13 `.venv` (plus optional system `libreoffice` for DOCX→PDF preview).

## 2. Codebase Organization

- `config/`:
  - `settings.py` — Environment-driven database, storage, HTTPS/proxy security, upload limits, Meilisearch, RQ, and structured logging configuration.
  - `urls.py` — Mounts Django Admin at `/admin/` and `library.urls` at `/`.
- `library/`:
  - `models.py` — 13 domain models (`ArchiveGroup`, `MaterialCategory`, `Journal`, `MaterialCollection`, `UploadBatch`, `StoredFile`, `Folder`, `Material`, `MaterialVersion`, `UploadBatchItem`, `PublicationMetadata`, `UserAccountState`, `AuditLog`) with composite indexes (`0009_phase2_indexes_and_timestamps.py`) and `updated_at` optimistic concurrency timestamps on `Material`, `Folder`, and `MaterialVersion`.
  - `permissions.py` — `ArchiveGroup` access boundary predicates (`accessible_groups`, `accessible_materials`, `can_manage_material`, `manageable_groups`, `accessible_collections`) using `Exists(...)` subqueries on M2M through tables and deferring `current_version__extracted_text` by default.
  - `forms.py` — Login, upload, metadata, profile, password, and management forms with `BoundedModelChoiceField` / `BoundedModelMultipleChoiceField` PK validation.
  - `middleware.py` & `context_processors.py` — `PasswordChangeRequiredMiddleware` and `account_flags` (`must_change_password`, `undo_deleted_material`).
  - `views/` — Domain-split views:
    - `auth.py` — Login throttling, trusted proxy IP extraction, forced password change, logout, personal settings, password reset.
    - `search.py` — Main `/` search/filter/sort page (`home`) with XSS-safe snippet highlighting across Meilisearch & DB fallback and removable filter chips.
    - `uploads.py` — Unified file/folder batch upload (`upload`, with AJAX JSON queue mode for cancel/retry), batch detail with status filter & reupload entry, user upload history with annotated ready/failed/pending counts, and BibTeX parsing with preview warnings.
    - `materials.py` — Material detail (collaborative inline preview + inspector + BibTeX/GB-T 7714/APA citations), edit with optimistic concurrency (`expected_updated_at` → HTTP 409 + safe recovery), version replacement, retry processing, soft delete (with session Undo), recycle bin filtering & batch restore/two-step purge (`recycle_bin_batch`).
    - `files.py` — Authorized downloads and PDF/PNG/DOCX preview streaming supporting RFC 9110 `Range` (`206`/`416`/`Accept-Ranges`), `ETag`/`Last-Modified`/`304`, optional Nginx `X-Accel-Redirect` (`NGINX_X_ACCEL_REDIRECT_PREFIX`), and strict `Cache-Control: private, no-store`, `nosniff`, and `CSP`.
    - `directories.py` — Project folder tree (`browse`), folder create/rename/move/delete (with optimistic concurrency on rename/move), cross-project move, folder ZIP download, batch folder actions, folder restore.
    - `workflows.py` — Project spaces, version restore, bulk material operations/ZIP, publications catalog & XLSX/CSV/BibTeX exports.
    - `management.py` — Custom `/manage/` admin center (`management_home`, users, groups, collections, categories, journals).
    - `system.py` — `/health/`, `/system/` diagnostics (single-aggregate version counts, stale-processing detection, failed-version queue), and `POST /system/recover-stale/`.
    - `_helpers.py` — Shared audit helpers, decorators (`staff_view`, `collection_manager_view`), RQ enqueue dispatch with queue-depth backpressure (`RQ_MAX_QUEUE_DEPTH`) and job timeout (`RQ_PROCESS_TIMEOUT`).
  - `services/`:
    - `uploads.py` — Content-addressed SHA-256 `StoredFile` creation and `rollback_blob_cleanup`.
    - `folders.py` — Path normalization (`clean_name`, `upload_parts`, max 2048 chars / 20 levels), `ancestors`, `descendants`, `get_or_create_folder`.
    - `exports.py` — Streaming ZIP assembly, XLSX/CSV/BibTeX export with CSV formula neutralization, and GB/T 7714 & APA citation formatters.
    - `bibliography.py` — Enhanced BibTeX parser (LaTeX brace/escape cleanup, `entry_type`, `citation_key`, `warnings`), journal catalog matcher, partial date/year validation.
    - `search.py` & `tasks.py` — Meilisearch indexing/search (filter pushdown + DB re-verification + parity `highlight_text`/`build_search_snippet`) and hardened RQ worker processing (`process_version` idempotency guard, `recover_stale_processing_versions`, `_create_docx_preview`, sanitized structured logs).
    - `validation.py` — `parse_ascii_int` (64-bit / 32-bit `MAX_DB_INT32` bounds) and `parse_safe_date`.
  - `search.py` & `tasks.py` — Thin backward-compatible shims preserving `library.tasks.*` RQ dotted job paths and test patch targets.
  - `tests/` — Unit & regression suites (`test_core.py`, `test_workflows.py`, `test_directories.py`, `test_m1_regressions.py`, `test_m2_frontend.py`, `test_m3_shims.py`, `test_tier5_adversarial.py`, `test_phase2_upgrades.py`).
- `templates/` — `templates/403.html`, `404.html`, `500.html` (zero-dependency fallback) and `templates/library/*.html`.
- `tests/e2e/` — Opaque-box 5-tier + Phase 2 Playwright E2E test suite (`run_e2e.py`).

## 3. Core Domain & Storage Invariants

### Authorization & Concealment

- **`ArchiveGroup` is the sole authorization boundary:** Access requires `group.is_active=True` and `(user in members OR user in managers OR group.is_public=True)`.
- **`MaterialCollection` never grants access:** Collections only organize materials within/across authorized groups; queries always intersect with `accessible_materials(user)`.
- **Concealment:** Unauthorized material, folder, batch, `/manage/`, or `/system/` requests return `404` rather than `403` to avoid leaking record existence.
- **Role boundaries:** `staff` users can manage non-superuser accounts and groups, but cannot modify/reset `superuser` accounts, promote users to `is_staff`, or deactivate themselves.

### Storage Layout & Deduplication

Under `DATA_ROOT/files` (`MEDIA_ROOT`):

- `objects/<sha256[:2]>/<sha256>` — Content-addressed deduplicated binary blobs tracked by `StoredFile`. Deleting or soft-deleting a `Material` never deletes a blob referenced by other `MaterialVersion`s; only uncommitted rolled-back uploads clean up unreferenced files (`rollback_blob_cleanup`).
- `previews/<material_id>/<version_number>/<uuid>.pdf` — Generated PDF previews for DOCX uploads.

### Concurrency & Lock Ordering

To prevent deadlocks across concurrent requests and workers, database transactions follow canonical `select_for_update()` ordering:

`ArchiveGroup` → `Folder` (parent/ancestor before child) → `Material` → `MaterialVersion`

`Folder` enforces partial unique constraints on active root folders (`group, lower(name)` where `parent IS NULL AND deleted_at IS NULL`) and active child folders (`group, parent, lower(name)` where `deleted_at IS NULL`).

## 4. Key Routes

### 权限与管理路由

- **日常系统管理中心：** `/manage/`（包含 `/manage/users/`、`/manage/groups/`、`/manage/collections/`、`/manage/categories/`、`/manage/journals/`）
- **底层 Django Admin：** `/admin/`（供管理员进行底层记录维护）
- **日常业务路由：** `/`, `/login/`, `/logout/`, `/password/change/`, `/account/`, `/upload/`, `/batches/<id>/`, `/my/uploads/`, `/projects/`, `/projects/<id>/`, `/projects/<id>/files/`, `/publications/`, `/recycle-bin/`

### 可观测性与运维端点

- `GET /health/` — Unauthenticated JSON endpoint checking database connectivity (`SELECT 1`); returns HTTP `200` (`{"status": "ok", "database": "ok"}`) or HTTP `503` on database failure.
- `GET /system/` — Staff/superuser-only diagnostics showing disk usage, `StoredFile` byte totals, active/pending/failed counts (excluding soft-deleted materials and soft-deleted folders), Meilisearch `/health` status, and Redis/RQ worker availability.

## 5. Performance & Capacity Baselines

- **SQL Query Budgets (`PERF-01`):** `home` executes `14` queries on the DB fallback path (`13` staff) and `13` queries on mocked Meilisearch hits (`12` staff); `manage_users` executes `6` queries; `manage_groups` executes `7`; `batch_folders` depth-5 preview executes `4`; `publications` export executes `6`.
- **Measured Streaming/Export Capacity (`CAP-01`):** Streaming a 500-file (~500 MiB) folder ZIP completed in `2.47s–3.64s` at `~77–79 MiB` max RSS; exporting 2,000 publication rows completed in `1.62s–2.23s` (XLSX) and `0.57s–0.58s` (CSV).
- **Upload & Bulk Limits:** Single file `100 MB` (`MAX_UPLOAD_SIZE`), batch upload `1 GB` (`MAX_BATCH_UPLOAD_SIZE`), max `500` files per batch (`MAX_UPLOAD_FILES`), Django request caps `DATA_UPLOAD_MAX_NUMBER_FILES=1000` / `FIELDS=10000`, Nginx `client_max_body_size 1050m`, relative upload path `<= 2048` chars and `<= 20` nested levels, bulk material ZIP `200` materials / `1 GB`, folder download ZIP `2000` materials / `1 GB`, batch folder selection `100` folders.

## 6. Historical Specifications

Original Chinese requirement and design specifications from earlier phases are archived and indexed in [`docs/specs/README.md`](specs/README.md):

- [`docs/specs/需求说明书.md`](specs/需求说明书.md)
- [`docs/specs/技术方案与部署说明.md`](specs/技术方案与部署说明.md)
- [`docs/specs/功能优化需求说明书.md`](specs/功能优化需求说明书.md)
- [`docs/specs/功能优化技术方案.md`](specs/功能优化技术方案.md)
- [`docs/specs/目录管理实施说明.md`](specs/目录管理实施说明.md)
