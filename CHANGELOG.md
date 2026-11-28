# Changelog

All notable changes to **DataManage (TeamInfo)** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

Changes on `feat/audit-ux-reliability-oss` (audit, UX, reliability, refactoring, and OSS readiness):

### Security & Authentication
- Prevented `staff` accounts from editing/resetting `superuser` accounts, elevating users to `is_staff`, or self-deactivating (`BE-02`).
- Hardened login throttling (`LOGIN_THROTTLE_LIMIT`, `LOGIN_THROTTLE_IP_LIMIT`, `LOGIN_THROTTLE_WINDOW_SECONDS`) with strict `TRUSTED_PROXY_CIDRS` IP parsing (`SEC-01`).
- Enforced `Cache-Control: private, no-store` and `X-Content-Type-Options: nosniff` on download and preview responses (`SEC-02`), and enabled `DJANGO_DEBUG="0"` default plus LibreOffice headless temp-profile isolation (`SEC-03`).
- Added optional `ENABLE_HTTPS=1` toggle in `config/settings.py` (enabling `SECURE_PROXY_SSL_HEADER`, `SECURE_SSL_REDIRECT`, secure cookies, and HSTS), Nginx rate limiting on `/login/`, `/password/change/`, `/account/`, and `/admin/`, and `ManifestStaticFilesStorage` + Nginx gzip (`FE-24`).
- Added 64-bit / 32-bit `AutoField` bounds in `parse_ascii_int` and `BoundedModelChoiceField` / `BoundedModelMultipleChoiceField`, and rejected 5-digit BibTeX years (`bibliography.py`).

### Reliability, Data Integrity & Performance
- Fixed collection group-removal validation by staff (`BE-01`), preserved deactivated categories/journals on existing records (`BE-03`), enforced per-file title/tags limits (`BE-05`), normalized Windows backslash upload paths (`BE-08`), and preserved filename fallback + `update_fields` (`F-11`).
- Standardized `select_for_update` canonical lock ordering (`ArchiveGroup` → `Folder` → `Material`) across upload, edit, replace, restore, move, folder actions, and batch folder operations (`BE-04`), atomic `get_or_create_folder` (`F-03`), retry locking + stale job recovery (`BE-07`), and rolled-back `StoredFile` blob cleanup (`REL-02`).
- Raised `DATA_UPLOAD_MAX_NUMBER_FILES=1000` / `DATA_UPLOAD_MAX_NUMBER_FIELDS=10000` with explicit validation errors instead of HTTP 400 crashes (`F-01`) and handled missing storage blobs gracefully in `download_material` (`REL-01`).
- Eliminated N+1 queries on `home` (`~114` → `14` DB queries; `89` → `13` Meilisearch queries), `manage_users` (`6`), `manage_groups` (`7`), `batch_folders` (`4`), and `publications` export (`6`) (`PERF-01`/`F-02`), batched async Meilisearch indexing (`PERF-02`), pushed filters down (`limit=5000`, `PERF-03`), and fixed `nulls_last` + `record_type` gating (`BE-06`/`F-04`).
- Added DB connectivity check in `/health/` (`503` on failure), Redis/RQ worker inspection in `/system/` (`F-05`/`OPS-01`), and filtered soft-deleted materials/folders from `/system/` `failed_count`.

### Frontend, Accessibility & Design System
- Implemented automatic light/dark theming (`color-scheme: light dark`, `@media (prefers-color-scheme: dark)` tokens, paired `theme-color` meta tags, `@media (forced-colors: active)`) and WCAG AA contrast compliance (`FE-01`, `FE-14`).
- Converted typography to `rem` with OS `text-scale` support (`FE-05`), deduplicated `status.css` (`FE-04`), converted management/batch tables to `@container`-responsive stacked cards (`FE-02`), added scroll-fade hints and keyboard-accessible unwrapped folder names in the directory tree (`FE-03`), and enforced `>= 24px` desktop / `>= 44px` touch target sizes (`FE-16`).
- Hardened accessibility, forms, and IME input (`FE-06`..`FE-25`): skip-link to `#main-content`, scoped `prefers-reduced-motion`, `autocomplete` + `aria-pressed` password visibility toggles, dynamic `aria-describedby`, IME composition `Enter` guards (`isComposing || keyCode === 229`), native `<dialog>` delete confirmation with non-JS `<details>` fallback, unified upload queue with XHR `<progress>` and 1 GB cap checks, plain-HTTP copy fallback with live region status, CJK `display_name`, `<time datetime>`, custom `403`/`404`/`500` pages, and `fitTitles()` rAF batching.

### Testing, Refactoring & Open-Source Tooling
- Added 33 M1 regression tests (`library/tests/test_m1_regressions.py`), 18 M2 frontend/system tests (`library/tests/test_m2_frontend.py`), 9 M3 shim compatibility tests (`library/tests/test_m3_shims.py`), 11 Tier 5 adversarial regression tests (`library/tests/test_tier5_adversarial.py`), and a 107-test 5-tier opaque-box E2E suite (`tests/e2e/run_e2e.py`).
- Fixed Tier 5 adversarial findings: disabled hidden form controls in `updateRecordFields()` (`upload.js`), handled PNG `DecompressionBombError` and truncated/malformed images cleanly in `_preview_asset()`, filtered soft-deleted materials/folders from `/system/` `pending_count`, added case-insensitive `clean_username` validation to `ManagedUserEditForm`, aligned Meili list-path `sort=document_date` tie-breaking with ORM `-created_at`, and redirected non-staff uploaders to `home` when `restore_material` hits a soft-deleted folder.
- Modularized `library/views.py`, `directory_views.py`, `workflow_views.py`, and `management_views.py` into `library/views/`, moved `search.py` and `tasks.py` into `library/services/` with backward-compatible shims, moved unit tests into `library/tests/`, and formatted single-line HTML templates.
- Added `pyproject.toml` (Ruff + Coverage), `requirements-dev.txt`, GitHub Actions CI (`.github/workflows/ci.yml`), PR & YAML issue templates, `scripts/backup.sh` & `scripts/restore.sh`, parameterized `Dockerfile` (`APT_MIRROR`, `PIP_INDEX_URL`), synced `.env.local.example` & `run-local.sh`, and restructured documentation (`docs/architecture.md`, `docs/deployment.md`, `docs/design-system.md`, `docs/specs/README.md`, `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`).

## Historical Milestones (`main`)

- **`0dde804` (`PR #2` — `codex/project-folder-library`):** Added hierarchical `Folder` spaces per `ArchiveGroup`, folder-preserving upload, cross-project move confirmation, batch folder operations/ZIP, folder recycle/restore, and folder tree search (`0007_project_folders`, `0008_archive_existing_materials`).
- **`c0783a2` (`PR #1` — `codex/team-library-workflows`):** Added multi-group `ArchiveGroup` authorization (`managers`), `MaterialCollection`, `MaterialCategory`, `Journal`, `PublicationMetadata`/BibTeX parsing & exports, `StoredFile` SHA-256 deduplication, `UploadBatch`/`UploadBatchItem`, custom `/manage/` center, `/system/` diagnostics, and SQLite local dev mode.
- **`59d6d25`:** Initial MVP implementation (Django 5.2, PostgreSQL 18, Meilisearch, Redis/RQ, LibreOffice preview, Nginx, Docker Compose).
