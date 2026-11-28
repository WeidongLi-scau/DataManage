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
- [ ] `DJANGO_DEBUG=1 python manage.py check` and `makemigrations --check --dry-run` pass
- [ ] `python manage.py test -v 2` passes (134+ tests)
- [ ] `python tests/e2e/run_e2e.py -v` passes with 0 skips (including Chromium Playwright UI/a11y checks if UI/templates/CSS/JS changed)
- [ ] Documentation and `.env*.example` files are updated to match any config, CLI, or layout changes
- [ ] Confirmed no secrets, `.env`, `.env.local`, `.local-data/`, or private files are staged
