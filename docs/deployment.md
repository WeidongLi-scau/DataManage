# Deployment & Operations Guide

## 1. Prerequisites & Host Sizing

- **Production (Docker Compose):** Linux host with Docker Engine + Docker Compose v2 plugin; recommended minimum **4 vCPU**, **8 GB RAM**, and **10 GB+ free disk** on the data volume.
- **Included Image Packages:** [`Dockerfile`](../Dockerfile) builds on `python:3.13-slim-bookworm` with `libreoffice-writer`, `libreoffice-impress`, `libreoffice-calc`, and `fonts-noto-cjk` for DOCX/PPTX/XLSX→PDF preview and CJK text rendering, running as non-root `appuser` (UID `10001`). Both `skills/teaminfo-library/` (for self-hosted Skill bundles) and `docs/guide/` (for `/guide/`) are packaged into the image.

### Optional Mirror Build Arguments

`Dockerfile` defaults to upstream Debian (`APT_MIRROR=""`) and PyPI (`PIP_INDEX_URL="https://pypi.org/simple"`) so CI and international hosts build cleanly without modification. To build using domestic mirrors, pass `--build-arg` (note: `APT_MIRROR` is the mirror hostname only, e.g. `mirrors.aliyun.com`, without `/debian` or scheme) or set `APT_MIRROR` / `PIP_INDEX_URL` in `.env` (forwarded automatically by [`compose.yaml`](../compose.yaml)):

```bash
docker compose build \
  --build-arg APT_MIRROR=mirrors.aliyun.com \
  --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple
```

## 2. Host Directories & Permissions

Persistent production data lives under `HOST_DATA_ROOT` (default `/srv/teaminfo/data`):

```text
/srv/teaminfo/data/
├── postgres/      # PostgreSQL 18 data directory
├── meilisearch/   # Rebuildable Meilisearch v1.56.2 index
└── files/         # StoredFile objects/<2>/<sha256> and previews/ (owned by UID 10001)
```

Before first startup:

```bash
sudo mkdir -p /srv/teaminfo/data/{postgres,meilisearch,files}
sudo chown -R 10001:10001 /srv/teaminfo/data/files
```

> **Important:** Never delete `HOST_DATA_ROOT` when upgrading the application.

## 3. Environment Variables

### Production (`.env` from [`.env.example`](../.env.example))

| Variable | Default | Description |
|---|---|---|
| `DJANGO_SECRET_KEY` | *(required)* | Unique random key (`>= 50` chars, must not contain `replace-with`) when `DJANGO_DEBUG=0` |
| `DJANGO_DEBUG` | `0` | Must remain `0` in production |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | Comma-separated hostnames / LAN IP |
| `LAN_BIND_IP` | `127.0.0.1` | Host IP where Nginx publishes port `8080` (`${LAN_BIND_IP}:8080:80`) |
| `ENABLE_HTTPS` | `0` | Set `1` behind a TLS-terminating reverse proxy (enables HSTS, secure cookies, `SECURE_SSL_REDIRECT`, `X-Forwarded-Proto`) |
| `CSRF_TRUSTED_ORIGINS` | `""` | Comma-separated origins (e.g. `https://docs.lab.local`) when using HTTPS/reverse proxy |
| `SECURE_HSTS_SECONDS` | `31536000` | HSTS max-age when `ENABLE_HTTPS=1` |
| `SECURE_HSTS_INCLUDE_SUBDOMAINS` | `0` | Set `1` to include subdomains in HSTS |
| `SECURE_HSTS_PRELOAD` | `0` | Set `1` for HSTS preload |
| `TRUSTED_PROXY_CIDRS` | `127.0.0.1/32,172.16.0.0/12` | CIDRs trusted for `X-Forwarded-For` client IP extraction (`compose.yaml` sets `127.0.0.1/32,172.16.0.0/12`) |
| `DATABASE_NAME` / `DATABASE_USER` | `teaminfo` | PostgreSQL database & user |
| `DATABASE_PASSWORD` | *(required)* | PostgreSQL password |
| `MEILI_MASTER_KEY` | *(required)* | Meilisearch master key |
| `HOST_DATA_ROOT` | `/srv/teaminfo/data` | Host mount root for `postgres`, `meilisearch`, and `files` |
| `MAX_UPLOAD_SIZE` | `104857600` | Per-file upload cap (100 MB) |
| `MAX_BATCH_UPLOAD_SIZE` | `1073741824` | Per-batch upload cap (1 GB) |
| `MAX_UPLOAD_FILES` | `500` | Max files per batch upload |
| `DATA_UPLOAD_MAX_NUMBER_FILES` | `1000` | Django multipart file cap |
| `DATA_UPLOAD_MAX_NUMBER_FIELDS` | `10000` | Django multipart field cap |
| `LOGIN_THROTTLE_LIMIT` / `IP_LIMIT` / `WINDOW_SECONDS` | `5` / `20` / `300` | Login rate limits |
| `AGENT_API_ALLOWED_CIDRS` | `""` | Optional comma-separated intranet CIDRs permitted to call `/api/v1/` (evaluated via `TRUSTED_PROXY_CIDRS`) |
| `AGENT_API_RATE_LIMIT` / `WINDOW_SECONDS` | `120` / `60` | Per-PAT `/api/v1/` request cap per window (`<= 0` disables throttling) |
| `AGENT_API_MAX_TEXT_SLICE` | `50000` | Max character slice per `/api/v1/materials/<id>/text/` call |
| `TEAMINFO_SERVER_VERSION` | `1.0.0` | Server version reported by `GET /api/v1/capabilities/` |
| `TEAMINFO_SKILL_VERSION` / `MIN_SKILL_VERSION` | `1.0.0` / `1.0.0` | Target and minimum compatible `teaminfo-library` Skill/CLI version |
| `DJANGO_LOG_LEVEL` | `INFO` | Root Python logging level |

> **Multi-Worker PAT Rate-Limiting Note:** `compose.yaml` launches Gunicorn with `--workers 3` while Django's default `CACHES` uses process-local `LocMemCache`. For strict cross-worker per-token rate limiting in production, configure `CACHES["default"]` in `config/settings.py` to use `django.core.cache.backends.redis.RedisCache` backed by `REDIS_URL`.

### Local Development (`.env.local` from [`.env.local.example`](../.env.local.example))

| Variable | Default | Description |
|---|---|---|
| `DJANGO_DEBUG` | `1` | Enables Django debug mode & `StaticFilesStorage` |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | Allowed hosts for local server |
| `DB_ENGINE` | `sqlite` | Local SQLite mode |
| `SQLITE_PATH` | `.local-data/db.sqlite3` | Local SQLite file path |
| `DATA_ROOT` | `.local-data` | Local storage root (`${DATA_ROOT}/files`) |
| `DEV_SYNC_FILE_PROCESSING` | `1` | Runs text extraction & indexing synchronously without RQ |
| `MEILI_ENABLED` | `0` | Uses database fallback search when `0` |
| `MEILI_URL` / `REDIS_URL` | `127.0.0.1:7700` / `6379` | Optional local services |
| `LOCAL_BIND_ADDRESS` | `127.0.0.1:8000` | Bind address read by `run-local.sh` (distinct from Compose `LAN_BIND_IP`) |
| `ENABLE_HTTPS` | `0` | Keep `0` for plain HTTP local `runserver` |

## 4. First-Time Production Launch

```bash
cp .env.example .env
# Edit .env with strong secrets, LAN_BIND_IP, and DJANGO_ALLOWED_HOSTS
docker compose up -d --build
docker compose ps
docker compose exec web python manage.py bootstrap_admin
```

- Access `http://<LAN_BIND_IP>:8080` (first login requires password change).
- Use **`/manage/`** for routine administration of users, `ArchiveGroup`s, `MaterialCollection`s, categories, and journals. `/admin/` remains available for superuser/staff low-level Django Admin inspection.

## 5. HTTPS / TLS Reverse Proxy (`ENABLE_HTTPS=1`)

Nginx inside `compose.yaml` serves HTTP on port `80` (mapped to `${LAN_BIND_IP}:8080`). To expose TeamInfo over HTTPS:

1. Place a TLS-terminating reverse proxy (Nginx / Caddy / Traefik) in front of `${LAN_BIND_IP}:8080` forwarding `Host` and `X-Forwarded-Proto: https`.
2. In `.env`, set:
   ```dotenv
   ENABLE_HTTPS=1
   CSRF_TRUSTED_ORIGINS=https://docs.example.org
   DJANGO_ALLOWED_HOSTS=docs.example.org
   TRUSTED_PROXY_CIDRS=127.0.0.1/32,172.16.0.0/12,<proxy-ip>/32
   ```
3. Run pre-flight verification:
   ```bash
   docker compose exec web python manage.py check --deploy --fail-level WARNING
   ```

## 6. Operations & Search Maintenance

- **Health checks:** `curl -fsS http://${LAN_BIND_IP:-127.0.0.1}:8080/health/` and `/nginx-health`.
- **System diagnostics:** Visit `/system/` as staff/superuser to inspect disk capacity, `StoredFile` bytes, processing failures, Meilisearch health, and RQ worker count.
- **Rebuild Meilisearch index:** `configure_search` runs automatically when `web` starts. To rebuild all indexed documents after upgrades or recovery:
  ```bash
  docker compose exec web python manage.py configure_search
  docker compose exec web python manage.py rebuild_search_index
  ```
- **Storage garbage collection & integrity check:** After hard-purging items from the recycle bin, preview and reclaim unreferenced `StoredFile` objects and verify on-disk SHA-256 hashes:
  ```bash
  docker compose exec web python manage.py gc_storage --dry-run --grace-hours 24
  docker compose exec web python manage.py gc_storage --grace-hours 24
  docker compose exec web python manage.py verify_storage
  ```
- **Topology & restore verification scripts:** [`scripts/verify_topology.sh`](../scripts/verify_topology.sh) validates the full PostgreSQL + Redis + Meilisearch + Nginx edge stack, and [`scripts/restore-check.sh`](../scripts/restore-check.sh) performs non-destructive restore verification drills.

## 7. Backup & Restore

TeamInfo provides host CLI scripts [`scripts/backup.sh`](../scripts/backup.sh) and [`scripts/restore.sh`](../scripts/restore.sh) (there is no web-UI scheduled backup). Both scripts verify SHA-256 checksums (`SHA256SUMS` inside the bundle plus an adjacent `.tar.gz.sha256` sidecar) and support `--dry-run` and `--help`.

### PostgreSQL + Docker Compose Backup & Restore

```bash
# Create backup (reads .env, dumps PostgreSQL with pg_dump -Fc, tars HOST_DATA_ROOT/files)
bash scripts/backup.sh --mode postgres --env-file .env --output-dir ./backups

# Verify archive integrity without modifying anything
bash scripts/restore.sh --mode postgres --archive ./backups/teaminfo-backup-postgres-<timestamp>.tar.gz --env-file .env --dry-run

# Restore (stops web/worker, runs pg_restore --clean, restores files/, restarts Compose)
bash scripts/restore.sh --mode postgres --archive ./backups/teaminfo-backup-postgres-<timestamp>.tar.gz --env-file .env --yes
sudo chown -R 10001:10001 /srv/teaminfo/data/files
docker compose exec web python manage.py rebuild_search_index
```

### Local SQLite Backup & Restore

```bash
# WAL-safe snapshot via sqlite3 .backup + files.tar.gz
bash scripts/backup.sh --mode sqlite --env-file .env.local --output-dir ./backups

# Restore (saves .pre-restore-* backups before replacing target DB and files/)
bash scripts/restore.sh --mode sqlite --archive ./backups/teaminfo-backup-sqlite-<timestamp>.tar.gz --env-file .env.local --yes
```

> **Note:** Redis (transient queue) and Meilisearch (rebuildable via `rebuild_search_index`) are excluded from backups; PostgreSQL + `files/` constitute the complete source of truth.
