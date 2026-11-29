# Security Policy

## Scope & Threat Model

DataManage (TeamInfo) is designed for internal research-group deployments on trusted LANs or behind an authenticated HTTPS reverse proxy. Network isolation (`LAN_BIND_IP`, `AGENT_API_ALLOWED_CIDRS`, internal Docker `backend` network) complements—but never replaces—application-level authentication, `ArchiveGroup` authorization, and input validation.

## Supported Branches

| Branch / Release | Status | Notes |
|---|---|---|
| `main` | Supported | Production baseline |
| Active development (`feat/*`) | In development | Pending review before merge to `main` |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues or pull requests.

Instead, report vulnerabilities privately via GitHub Security Advisories at:
<https://github.com/WeidongLi-scau/DataManage/security/advisories/new>

When reporting, please include:

1. Affected endpoint, view, CLI command, or deployment component.
2. User role / privilege level or PAT scope required (unauthenticated, group member, group manager, `staff`, `superuser`, `read`/`write`/`delete` PAT).
3. Step-by-step reproduction instructions or proof of concept (without including real secrets, tokens, or confidential documents).
4. Impact assessment (data exposure, privilege escalation, DoS, integrity).

## Built-in Security Controls

- **Web Authentication & Password Lifecycle:**
  - Initial and admin-reset passwords are generated with `secrets.token_urlsafe(18)`, displayed once on a `Cache-Control: private, no-store` response, and never recorded in `AuditLog`.
  - `PasswordChangeRequiredMiddleware` restricts users with `UserAccountState.must_change_password=True` to `/password/change/`, `/logout/`, and `/health/`.
  - `staff` accounts cannot modify or reset `superuser` accounts, promote users to `is_staff`, or deactivate themselves.
  - Login throttling defaults to `LOGIN_THROTTLE_LIMIT=5` per username+client IP and `LOGIN_THROTTLE_IP_LIMIT=20` per client IP within `LOGIN_THROTTLE_WINDOW_SECONDS=300`, honoring only configured `TRUSTED_PROXY_CIDRS`, paired with Nginx rate limiting (`10r/m`) on `/login/`, `/password/change/`, `/account/`, and `/admin/`.
- **Agent REST API (`/api/v1/`) & Personal Access Tokens (PAT):**
  - Tokens follow `ti_pat_<8-hex-prefix>_<secret>`. The database stores only `prefix` and SHA-256 `token_hash` (verified with constant-time comparison); plaintext is displayed once on creation (`Cache-Control: private, no-store`).
  - `/api/v1/` accepts **only** `Authorization: Bearer <token>` headers, rejects query-string tokens (`?token=`, `?access_token=`, `?api_key=`), never falls back to Django Session cookies, and requires `user.is_active=True` and `must_change_password=False`.
  - Fine-grained scopes (`read`, `write`, `delete`; Web forms default to `read` only) are enforced on every route; missing scopes fail with `403 SCOPE_INSUFFICIENT`.
  - Optional `AGENT_API_ALLOWED_CIDRS` restricts client IPs (resolved via `TRUSTED_PROXY_CIDRS`) before token lookup, and per-token rate limiting enforces `AGENT_API_RATE_LIMIT` / `AGENT_API_RATE_WINDOW_SECONDS` (`429 RATE_LIMITED` + `Retry-After`).
  - Mutations require `expected_updated_at` optimistic concurrency (`409 CONFLICT_OPTIMISTIC_LOCK`), delete endpoints only soft-delete to the recycle bin (hard purge is never exposed on `/api/v1/`), and all write/delete/download actions are written to `AuditLog` with `source="agent_api"` and `token_prefix`.
  - Self-hosted Skill archives (`/account/agent-skill/bundle.{tar.gz,zip}`, `SHA256SUMS`) are deterministically packaged strictly from `skills/teaminfo-library/` and never contain user tokens or local config files. The CLI (`teaminfo_cli.py`) forbids passing secrets via CLI flags and writes POSIX credential files with mode `0600`.
- **Authorization & Concealment:**
  - `ArchiveGroup` (`is_active=True` with membership, manager status, or `is_public=True`) is the sole access boundary; `MaterialCollection` never grants access beyond `Material.groups`.
  - Unauthorized material, folder, batch, `/manage/`, `/system/`, and `/api/v1/` resources return `404` to prevent cross-group existence leakage; bidirectional relations are filtered through `accessible_materials(user)`.
- **Strict CSP, Markdown Sanitization & File Validation:**
  - `StrictCSPMiddleware` emits per-request nonces (`script-src 'self' 'nonce-...'`, `style-src 'self'`, `object-src 'none'`, `base-uri 'self'`) alongside `Referrer-Policy: same-origin`, `Permissions-Policy`, `Cross-Origin-Opener-Policy: same-origin`, `X-Content-Type-Options: nosniff`, and `X-Frame-Options: SAMEORIGIN`. Templates contain zero inline `on*=` handlers or `style="..."` attributes.
  - Uploaded blobs are stored outside the static web root under `MEDIA_ROOT/objects/<2>/<sha256>` and validated by magic bytes/structure (PDF, PNG/JPEG/WebP, DOCX/PPTX/XLSX zip-bomb guards).
  - Markdown previews (`.md`) and the in-app `/guide/` renderer sanitize HTML through `nh3` strict tag/attribute/URL-scheme allowlists.
  - Downloads and previews enforce `Cache-Control: private, no-store` and `X-Content-Type-Options: nosniff`; `preview_content` enforces sandbox CSP `default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'`.
  - LibreOffice Office→PDF conversion runs in an isolated temporary profile inside the non-root container (`appuser`, UID `10001`).
- **Production Configuration Guards:**
  - `DJANGO_DEBUG` defaults to `0`; production startup enforces a unique `DJANGO_SECRET_KEY` of at least 50 characters (`ImproperlyConfigured` otherwise).
  - Setting `ENABLE_HTTPS=1` activates `SECURE_PROXY_SSL_HEADER`, `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, and `SECURE_HSTS_SECONDS`.
  - CSV exports neutralize formula-injection prefixes (`=`, `+`, `-`, `@`, tab, CR).

## Operator Security Checklist

- Restrict `.env` permissions (`chmod 600 .env`) and never commit `.env` or `.env.local`.
- Keep `LAN_BIND_IP` bound to `127.0.0.1` or an internal LAN interface; do not expose PostgreSQL, Redis, or Meilisearch ports to hosts.
- When serving over untrusted networks, terminate TLS in front of Nginx, set `ENABLE_HTTPS=1`, and configure `CSRF_TRUSTED_ORIGINS` and `TRUSTED_PROXY_CIDRS`.
- Optionally restrict `/api/v1/` to lab subnets via `AGENT_API_ALLOWED_CIDRS` and configure Redis-backed `CACHES` in multi-worker deployments for shared cross-worker rate limiting.
- Revoke PATs immediately in `/manage/users/` when a member leaves or a workstation is lost.
- Periodically verify backups using `scripts/restore.sh --dry-run` or `scripts/restore-check.sh`.
