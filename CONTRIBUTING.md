# Contributing to DataManage (TeamInfo)

Thank you for your interest in contributing to DataManage (TeamInfo). All contributors are expected to follow our [Code of Conduct](CODE_OF_CONDUCT.md).

> **License Notice:** `License: Pending maintainer selection.` This repository does not currently include a `LICENSE` file; a formal open-source license awaits maintainer selection. Please check with the maintainers before submitting substantial contributions if explicit licensing terms are required for your organization.

## Repository Layout

- `config/` — Django settings, root URL routing (`config/urls.py`), and WSGI entrypoint.
- `library/` — Core Django application:
  - `views/` — Domain-split view modules (`auth.py`, `search.py`, `uploads.py`, `materials.py`, `files.py`, `directories.py`, `workflows.py`, `management.py`, `system.py`, `_helpers.py`), re-exported via `library/views/__init__.py`.
  - `services/` — Domain logic (`uploads.py`, `folders.py`, `exports.py`, `bibliography.py`, `search.py`, `tasks.py`, `validation.py`).
  - `templatetags/` — Template tags and filters (`directory_tags.py`, `library_extras.py`).
  - `management/commands/` — `bootstrap_admin`, `configure_search`, `rebuild_search_index`.
  - `migrations/` — Schema and data migrations (`0001`–`0008`).
  - `static/library/` — CSS design tokens (`css/app.css` + page stylesheets in `css/`) and vanilla JS modules (`js/*.js`).
  - `tests/` — Unit and regression tests (`test_core.py`, `test_workflows.py`, `test_directories.py`, `test_m1_regressions.py`, `test_m2_frontend.py`, `test_m3_shims.py`, `test_tier5_adversarial.py`).
  - `search.py` & `tasks.py` — Thin backward-compatible shims preserving `library.tasks.*` RQ dotted job paths and test patch targets.
- `templates/` — Django HTML templates (`templates/library/*.html` and `templates/{403,404,500}.html`).
- `tests/e2e/` — Opaque-box 5-tier E2E test suite (`run_e2e.py`, including `test_tier5_adversarial.py`).
- `scripts/` — Operational CLI scripts (`backup.sh`, `restore.sh`).
- `deploy/` — Nginx configuration (`nginx.conf`).
- `docs/` — Architecture, deployment, design system, and historical specifications (`docs/specs/`).

### Compatibility Invariants

- Do **not** rename existing URL names in `library/urls.py` or template paths under `templates/library/`.
- Preserve `library/tasks.py` and `library/search.py` backward-compatible re-exports unless all RQ worker queues and tests are migrated together.
- Keep `tests/e2e/` strictly opaque-box (interact only via HTTP, Playwright, and `library.models` test setup/assertions; do not import `library.views`, `library.services`, `library.forms`, or `library.permissions`).

## Development Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
cp .env.local.example .env.local
bash run-local.sh
```

Never commit `.env`, `.env.local`, `.local-data/`, `backups/`, database files, or private test files.

## Coding, UI & Security Standards

- **Python / Django:** Follow `pyproject.toml` Ruff rules (`E`, `F`, `W`, `I`, `UP`, `B`, `DJ`, line length 120). Ensure `python manage.py makemigrations --check --dry-run` passes with no pending migrations.
- **Security & Isolation:** Always enforce `ArchiveGroup` permissions server-side (return `404` for unauthorized records), keep `Cache-Control: private, no-store` on sensitive endpoints, and preserve `select_for_update` lock ordering (`ArchiveGroup` → `Folder` → `Material`).
- **Frontend & Accessibility:** Follow [docs/design-system.md](docs/design-system.md) — use semantic CSS tokens supporting both light and dark color schemes, keep WCAG AA contrast, preserve mobile `@container` tables, non-JS fallbacks, and IME composition `Enter` guards.
- **Shell Scripts:** Validate changes to `run-local.sh` and `scripts/*.sh` with `bash -n` (and `shellcheck` where available).

## Verification Before Opening a PR

Run all checks in an isolated temporary directory so `.local-data/` and any running local server on `127.0.0.1:8000` remain untouched:

```bash
TMP_TEST=$(mktemp -d) && trap 'rm -rf "$TMP_TEST"' EXIT
export SQLITE_PATH="$TMP_TEST/test.sqlite3" DATA_ROOT="$TMP_TEST/data" STATIC_ROOT="$TMP_TEST/static"

# Requires dev tooling from requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python -m compileall -q config library tests
DJANGO_DEBUG=1 .venv/bin/python manage.py check
DJANGO_DEBUG=0 ENABLE_HTTPS=1 DJANGO_SECRET_KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(64))')" \
  .venv/bin/python manage.py check --deploy --fail-level WARNING
DJANGO_DEBUG=1 .venv/bin/python manage.py makemigrations --check --dry-run
.venv/bin/python manage.py test -v 2
.venv/bin/python tests/e2e/run_e2e.py -v
.venv/bin/python tests/e2e/run_e2e.py --debug -v
```

## Commit & Pull Request Guidelines

- Use English **Conventional Commits** (`feat(scope): ...`, `fix(scope): ...`, `refactor(scope): ...`, `docs: ...`, `test(scope): ...`, `ci(scope): ...`, `chore(scope): ...`).
- Keep commits focused and verifiable; fill out [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) when submitting a PR.
- Use [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/config.yml) for bug reports and feature requests (never post security issues publicly).
