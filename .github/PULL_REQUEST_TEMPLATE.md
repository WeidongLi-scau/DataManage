## Summary

Describe what changed and why.

## Motivation / Related Issue

- Fixes #

## Type of Change

- [ ] Bug fix (`fix:`)
- [ ] Feature (`feat:`)
- [ ] Refactor (`refactor:`)
- [ ] Security / Reliability hardening (`fix:` / `ops:`)
- [ ] Documentation (`docs:`)
- [ ] CI / Tooling (`ci:` / `chore:`)

## Testing & Verification Checklist

- [ ] `ruff check .` and `ruff format --check .` pass
- [ ] `DJANGO_DEBUG=1 python manage.py check`, `ENABLE_HTTPS=1 manage.py check --deploy --fail-level WARNING`, and `makemigrations --check --dry-run` pass
- [ ] `python manage.py test -v 2` passes (all unit & Agent API/CLI/Skill integration tests, 0 skipped)
- [ ] `python tests/e2e/run_e2e.py -v` and `--debug -v` pass with 0 skips (including Playwright UI, Strict CSP, and `axe-core` WCAG 2.2 AA checks)
- [ ] `skills/teaminfo-library/SKILL.md` (< 500 words), CLI/installer checks, and `npx skills add . --list` pass
- [ ] Documentation (`README.md`, `docs/`, `docs/guide/`, `CHANGELOG.md`) and `.env*.example` files are updated to match changes
- [ ] Confirmed no secrets, `.env`, `.env.local`, `.local-data/`, or private files are staged
