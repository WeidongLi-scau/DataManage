# Security Policy

## Scope & Threat Model

DataManage (TeamInfo) is designed for internal research-group deployments on trusted LANs or behind an authenticated HTTPS reverse proxy. Network isolation (`LAN_BIND_IP`, internal Docker `backend` network) complements—but never replaces—application-level authentication, `ArchiveGroup` authorization, and input validation.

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

1. Affected endpoint, view, or deployment component.
2. User role / privilege level required (unauthenticated, group member, group manager, `staff`, `superuser`).
3. Step-by-step reproduction instructions or proof of concept (without including real secrets or confidential documents).
4. Impact assessment (data exposure, privilege escalation, DoS, integrity).

## Built-in Security Controls

- **Authentication & Password Lifecycle:**
  - Initial and admin-reset passwords are generated with `secrets.token_urlsafe(18)`, displayed once on a `Cache-Control: private, no-store` response, and never recorded in `AuditLog`.
  - `PasswordChangeRequiredMiddleware` restricts users with `UserAccountState.must_change_password=True` to `/password/change/`, `/logout/`, and `/health/`.
  - `staff` accounts cannot modify or reset `superuser` accounts, promote users to `is_staff`, or deactivate themselves.
  - Login throttling defaults to `LOGIN_THROTTLE_LIMIT=5` per username+client IP and `LOGIN_THROTTLE_IP_LIMIT=20` per client IP within `LOGIN_THROTTLE_WINDOW_SECONDS=300`, honoring only configured `TRUSTED_PROXY_CIDRS`, paired with Nginx rate limiting (`10r/m`) on `/login/`, `/password/change/`, `/account/`, and `/admin/`.
- **Authorization & Concealment:**
  - `ArchiveGroup` (`is_active=True` with membership, manager status, or `is_public=True`) is the sole access boundary; `MaterialCollection` never grants access beyond `Material.groups`.
  - Unauthorized material, folder, batch, and `/manage/` / `/system/` resources return `404` to prevent cross-group existence leakage.
- **File Storage, Validation & Response Headers:**
  - Uploaded blobs are stored outside the static web root under `MEDIA_ROOT/objects/<2>/<sha256>` and validated by magic bytes/structure for PDF, PNG, and DOCX.
  - Downloads and previews enforce `Cache-Control: private, no-store` and `X-Content-Type-Options: nosniff`.
  - `preview_content` sends `Content-Security-Policy: default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'` and `X-Frame-Options: SAMEORIGIN`.
  - LibreOffice DOCX→PDF conversion runs in an isolated temporary profile inside the non-root container (`appuser`, UID `10001`).
- **Production Configuration Guards:**
  - `DJANGO_DEBUG` defaults to `0`; production startup enforces a unique `DJANGO_SECRET_KEY` of at least 50 characters (`ImproperlyConfigured` otherwise).
  - Setting `ENABLE_HTTPS=1` activates `SECURE_PROXY_SSL_HEADER`, `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, and `SECURE_HSTS_SECONDS`.
  - CSV exports neutralize formula-injection prefixes (`=`, `+`, `-`, `@`, tab, CR).

## Operator Security Checklist

- Restrict `.env` permissions (`chmod 600 .env`) and never commit `.env` or `.env.local`.
- Keep `LAN_BIND_IP` bound to `127.0.0.1` or an internal LAN interface; do not expose PostgreSQL, Redis, or Meilisearch ports to hosts.
- When serving over untrusted networks, terminate TLS in front of Nginx, set `ENABLE_HTTPS=1`, and configure `CSRF_TRUSTED_ORIGINS` and `TRUSTED_PROXY_CIDRS`.
- Periodically verify backups using `scripts/restore.sh --dry-run` or an isolated test restore.
