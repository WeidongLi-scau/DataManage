# Contributing to DataManage (TeamInfo)

Thank you for your interest in contributing to DataManage (TeamInfo). All contributors are expected to follow our [Code of Conduct](CODE_OF_CONDUCT.md).

> **License Notice:** `License: Pending maintainer selection.` This repository does not currently include a `LICENSE` file; a formal open-source license awaits maintainer selection. Please check with the maintainers before submitting substantial contributions if explicit licensing terms are required for your organization.

## Repository Layout

- `config/` — Django settings, root URL routing (`config/urls.py`), and WSGI entrypoint.
- `library/` — Core Django application:
  - `api/` — Versioned Agent REST API (`/api/v1/`): PAT Bearer auth, CIDR/rate limiting (`auth.py`), serializers, discovery/read/write views, and OpenAPI 3.1 schema (`openapi.py`).
  - `views/` — Domain-split view modules (`auth.py`, `search.py`, `uploads.py`, `materials.py`, `files.py`, `directories.py`, `workspace.py`, `workflows.py`, `management.py`, `system.py`, `guide.py`, `_helpers.py`), re-exported via `library/views/__init__.py`.
  - `services/` — Domain logic (`uploads.py`, `folders.py`, `exports.py`, `bibliography.py`, `search.py`, `tasks.py`, `validation.py`, `preview.py`, `storage_governance.py`, `audit.py`, `skill_bundle.py`, `guide.py`).
  - `templatetags/` — Template tags and filters (`directory_tags.py`, `library_extras.py`).
  - `management/commands/` — `bootstrap_admin`, `configure_search`, `rebuild_search_index`, `gc_storage`, `verify_storage`.
  - `migrations/` — Schema and data migrations (`0001`–`0012`).
  - `static/library/` — CSS design tokens (`css/app.css` + page stylesheets in `css/`) and vanilla JS modules (`js/*.js`).
  - `tests/` — Django unit and integration suites covering core workflows, directories, Phase 2/3 governance/preview/CSP/scale, Agent PAT/API/CLI/Skill distribution, and `/guide/`.
  - `search.py` & `tasks.py` — Thin backward-compatible shims preserving `library.tasks.*` RQ dotted job paths and test patch targets.
- `skills/teaminfo-library/` — Single source of truth for the `agentskills.io`-compliant Skill (`SKILL.md`, `references/*.md`), zero-dependency CLI (`scripts/teaminfo_cli.py`), and cross-platform installer (`scripts/install.{py,sh,ps1}`).
- `.claude-plugin/` — Claude Code plugin marketplace manifest (`marketplace.json`) referencing `./skills/teaminfo-library`.
- `templates/` — Django HTML templates (`templates/library/*.html` and `templates/{403,404,500}.html`).
- `tests/`:
  - `tests/e2e/` — Opaque-box 5-tier Playwright + self-hosted `axe-core` E2E test suite (`run_e2e.py`).
  - `tests/integration/` — PostgreSQL 18 + Redis + Meilisearch + Nginx edge topology tests (`test_topology.py`).
- `scripts/` — Operational CLI scripts (`backup.sh`, `restore.sh`, `restore-check.sh`, `verify_topology.sh`, `benchmark_scale.py`).
- `deploy/` — Nginx configuration (`nginx.conf`).
- `docs/` — Lab-member handbook (`docs/guide/`), architecture, deployment, Agent Skill guide, design system, and historical specifications (`docs/specs/`).

### Compatibility Invariants

- Do **not** rename existing URL names in `library/urls.py` or template paths under `templates/library/`.
- Preserve `library/tasks.py` and `library/search.py` backward-compatible re-exports unless all RQ worker queues and tests are migrated together.
- Keep `skills/teaminfo-library/scripts/teaminfo_cli.py` and `install.py` strictly Python 3.9+ standard-library only (zero third-party imports) and never accept raw tokens via CLI flags.
- Keep `tests/e2e/` strictly opaque-box (interact only via HTTP, Playwright, CLI subprocesses, and `library.models` test setup/assertions; do not import `library.views`, `library.services`, `library.forms`, or `library.permissions`).

## Development Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
cp .env.local.example .env.local
bash run-local.sh
```

Never commit `.env`, `.env.local`, `.local-data/`, `data/`, `backups/`, database files, PAT tokens, or private test files.

## Coding, UI & Security Standards

- **Python / Django:** Follow `pyproject.toml` Ruff rules (`E`, `F`, `W`, `I`, `UP`, `B`, `DJ`, line length 120). Ensure `python manage.py makemigrations --check --dry-run` passes with no pending migrations.
- **Security & Isolation:** Always enforce `ArchiveGroup` permissions server-side (return `404` for unauthorized records), keep `Cache-Control: private, no-store` on sensitive/API responses, maintain Bearer-only auth without Hard Purge on `/api/v1/`, and preserve `select_for_update` lock ordering (`ArchiveGroup` → `Folder` → `Material`).
- **Frontend & Accessibility:** Follow [docs/design-system.md](docs/design-system.md) — zero inline `on*=`/`style=` attributes (Strict CSP), semantic CSS tokens supporting light/dark/forced-colors, WCAG 2.2 AA contrast, keyboard-accessible scrollable regions, non-JS fallbacks, and IME composition `Enter` guards.
- **Shell Scripts:** Validate changes to `run-local.sh`, `scripts/*.sh`, and `skills/teaminfo-library/scripts/install.sh` with `bash -n` (and `sh -n` for POSIX scripts).

## Verification Before Opening a PR

Run all checks in an isolated temporary directory so `.local-data/` and any running local server on `127.0.0.1:8000` remain untouched:

```bash
TMP_TEST=$(mktemp -d) && trap 'rm -rf "$TMP_TEST"' EXIT
export SQLITE_PATH="$TMP_TEST/test.sqlite3" DATA_ROOT="$TMP_TEST/data" STATIC_ROOT="$TMP_TEST/static"

# Static, syntax, and Skill gates (requires requirements-dev.txt)
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python -m compileall -q config library tests skills
bash -n run-local.sh scripts/backup.sh scripts/restore.sh scripts/restore-check.sh scripts/verify_topology.sh skills/teaminfo-library/scripts/install.sh
sh -n skills/teaminfo-library/scripts/install.sh

# Django system, deploy, migration, and static checks
DJANGO_DEBUG=1 .venv/bin/python manage.py check
DJANGO_DEBUG=0 ENABLE_HTTPS=1 DJANGO_SECRET_KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(64))')" \
  .venv/bin/python manage.py check --deploy --fail-level WARNING
DJANGO_DEBUG=1 .venv/bin/python manage.py makemigrations --check --dry-run
DJANGO_DEBUG=0 DJANGO_SECRET_KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(64))')" \
  .venv/bin/python manage.py collectstatic --noinput --clear

# Unit, E2E (both modes), and Skill discovery checks
.venv/bin/python manage.py test -v 2
.venv/bin/python tests/e2e/run_e2e.py -v
.venv/bin/python tests/e2e/run_e2e.py --debug -v
npx --yes skills add . --list
```

## Commit & Pull Request Guidelines

- Use English **Conventional Commits** (`feat(scope): ...`, `fix(scope): ...`, `refactor(scope): ...`, `docs: ...`, `test(scope): ...`, `ci(scope): ...`, `chore(scope): ...`).
- Keep commits focused and verifiable; fill out [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) when submitting a PR.
- Use [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/config.yml) for bug reports and feature requests (never post security issues publicly).
