# Vendored Accessibility Engine (`axe-core`)

- **Package**: `axe-core`
- **Version**: `4.14.1`
- **License**: `MPL-2.0` (see [`LICENSE`](./LICENSE) and [`LICENSE-3RD-PARTY.txt`](./LICENSE-3RD-PARTY.txt))
- **Source**: `/tmp/teaminfo-ui-tools/node_modules/axe-core` (npm `axe-core@4.14.1`, Deque Systems, Inc.)
- **SHA-256 (`axe.min.js`)**: `29348999450cdf2849a8e70b7912fc2da85a849da39c0d0d5394f51d4a9ed95c`

## Usage & Security Policy

- **Test-only asset**: Used exclusively by `/data/TeamInfo/tests/e2e/a11y_axe.py` during offline/self-hosted Playwright WCAG 2.2 AA E2E verification (zero external CDN requests).
- **Never served in production**: Must NEVER be copied into `library/static/` or referenced by Django templates.
- **Excluded from container images**: `.dockerignore` excludes `tests/e2e`, so these vendored files are not included in production Docker builds.
