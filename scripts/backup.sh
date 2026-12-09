#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/backup.sh [OPTIONS]

Create a consistent backup bundle (database dump + MEDIA_ROOT files + SHA-256 manifest)
for DataManage (TeamInfo).

Options:
  --mode MODE          auto | sqlite | postgres (default: auto)
  --env-file PATH      Path to environment file (.env or .env.local)
  --output-dir DIR     Directory to store backup tarballs (default: ./backups)
  --data-root DIR      Override DATA_ROOT / HOST_DATA_ROOT (expects <DIR>/files)
  --sqlite-path PATH   Override SQLITE_PATH (sqlite mode)
  --compose-file PATH  Docker Compose file (default: compose.yaml)
  --db-service NAME    Compose PostgreSQL service name (default: db)
  --exclude-previews   Exclude rebuildable files/previews/ from the media archive
  --keep-count N       Retain only the newest N backups for this mode (default: 0 = keep all)
  --dry-run            Validate inputs and print planned paths without writing
  -h, --help           Show this help message
EOF
}

MODE="auto"
ENV_FILE=""
OUTPUT_DIR="./backups"
CLI_DATA_ROOT=""
CLI_SQLITE_PATH=""
CLI_COMPOSE_FILE=""
CLI_DB_SERVICE=""
EXCLUDE_PREVIEWS="0"
KEEP_COUNT="0"
DRY_RUN="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      MODE="${2:?--mode requires a value}"
      shift 2
      ;;
    --env-file)
      ENV_FILE="${2:?--env-file requires a path}"
      shift 2
      ;;
    --output-dir)
      OUTPUT_DIR="${2:?--output-dir requires a path}"
      shift 2
      ;;
    --data-root)
      CLI_DATA_ROOT="${2:?--data-root requires a path}"
      shift 2
      ;;
    --sqlite-path)
      CLI_SQLITE_PATH="${2:?--sqlite-path requires a path}"
      shift 2
      ;;
    --compose-file)
      CLI_COMPOSE_FILE="${2:?--compose-file requires a path}"
      shift 2
      ;;
    --db-service)
      CLI_DB_SERVICE="${2:?--db-service requires a name}"
      shift 2
      ;;
    --exclude-previews)
      EXCLUDE_PREVIEWS="1"
      shift
      ;;
    --keep-count)
      KEEP_COUNT="${2:?--keep-count requires a number}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN="1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$MODE" in
  auto|sqlite|postgres) ;;
  *)
    echo "Invalid --mode '$MODE' (expected auto, sqlite, or postgres)." >&2
    exit 2
    ;;
esac

if [[ ! "$KEEP_COUNT" =~ ^[0-9]+$ ]]; then
  echo "Invalid --keep-count '$KEEP_COUNT' (expected a non-negative integer)." >&2
  exit 2
fi

if [[ -n "$ENV_FILE" ]]; then
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "Environment file not found: $ENV_FILE" >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
else
  if [[ "$MODE" == "postgres" && -f ".env" ]]; then
    set -a
    source ".env"
    set +a
  elif [[ "$MODE" == "sqlite" && -f ".env.local" ]]; then
    set -a
    source ".env.local"
    set +a
  elif [[ "$MODE" == "auto" ]]; then
    if [[ -z "${DB_ENGINE:-}" && -f ".env.local" ]]; then
      set -a
      source ".env.local"
      set +a
    elif [[ -z "${DB_ENGINE:-}" && -f ".env" ]]; then
      set -a
      source ".env"
      set +a
    fi
  fi
fi

if [[ "$MODE" == "auto" ]]; then
  if [[ "${DB_ENGINE:-sqlite}" == "postgres" ]]; then
    MODE="postgres"
  else
    MODE="sqlite"
  fi
fi

COMPOSE_FILE="${CLI_COMPOSE_FILE:-${COMPOSE_FILE:-compose.yaml}}"
DB_SERVICE="${CLI_DB_SERVICE:-${DB_SERVICE:-db}}"
COMPOSE_ARGS=(-f "$COMPOSE_FILE")
if [[ -n "$ENV_FILE" ]]; then
  COMPOSE_ARGS+=(--env-file "$ENV_FILE")
fi

if [[ "$MODE" == "postgres" ]]; then
  DATA_ROOT_RESOLVED="${CLI_DATA_ROOT:-${HOST_DATA_ROOT:-/srv/teaminfo/data}}"
  SQLITE_PATH_RESOLVED=""
else
  DATA_ROOT_RESOLVED="${CLI_DATA_ROOT:-${DATA_ROOT:-./data}}"
  SQLITE_PATH_RESOLVED="${CLI_SQLITE_PATH:-${SQLITE_PATH:-${DATA_ROOT_RESOLVED}/teaminfo.sqlite3}}"
fi

MEDIA_DIR="${DATA_ROOT_RESOLVED%/}/files"
if [[ ! -d "$MEDIA_DIR" ]]; then
  echo "Media directory not found: $MEDIA_DIR" >&2
  exit 1
fi

if [[ "$MODE" == "sqlite" ]]; then
  if ! command -v sqlite3 >/dev/null 2>&1; then
    echo "sqlite3 command is required for sqlite backup." >&2
    exit 1
  fi
  if [[ ! -f "$SQLITE_PATH_RESOLVED" ]]; then
    echo "SQLite database file not found: $SQLITE_PATH_RESOLVED" >&2
    exit 1
  fi
else
  if ! command -v docker >/dev/null 2>&1; then
    echo "docker command is required for postgres backup." >&2
    exit 1
  fi
  if [[ ! -f "$COMPOSE_FILE" ]]; then
    echo "Compose file not found: $COMPOSE_FILE" >&2
    exit 1
  fi
  : "${DATABASE_PASSWORD:?DATABASE_PASSWORD must be set (via --env-file or environment) for postgres backup}"
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
UTC_ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
BUNDLE_NAME="teaminfo-backup-${MODE}-${STAMP}"
OUT_ARCHIVE="${OUTPUT_DIR%/}/${BUNDLE_NAME}.tar.gz"

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[dry-run] mode=${MODE}"
  if [[ "$MODE" == "sqlite" ]]; then
    echo "[dry-run] sqlite_path=${SQLITE_PATH_RESOLVED}"
  else
    echo "[dry-run] compose_file=${COMPOSE_FILE} db_service=${DB_SERVICE} db=${DATABASE_NAME:-teaminfo} user=${DATABASE_USER:-teaminfo}"
  fi
  echo "[dry-run] media_dir=${MEDIA_DIR}"
  echo "[dry-run] exclude_previews=${EXCLUDE_PREVIEWS}"
  echo "[dry-run] keep_count=${KEEP_COUNT}"
  echo "[dry-run] output_archive=${OUT_ARCHIVE}"
  exit 0
fi

umask 077

STAGE_PARENT=""
TMP_ARCHIVE=""
TMP_SHA256=""
TMP_STATUS=""
trap 'rm -rf -- "${STAGE_PARENT:-}" "${TMP_ARCHIVE:-}" "${TMP_SHA256:-}" "${TMP_STATUS:-}"' EXIT

STAGE_PARENT="$(mktemp -d -- "${TMPDIR:-/tmp}/teaminfo-backup.XXXXXX")"
chmod 700 "$STAGE_PARENT"

sqlite_quote_dot_arg() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '"%s"' "$value"
}

STAGE="${STAGE_PARENT}/${BUNDLE_NAME}"
mkdir -p "$STAGE"

GIT_SHA="unknown"
if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  GIT_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
fi

cat > "$STAGE/metadata.txt" <<EOF
format=2
created_at=${UTC_ISO}
mode=${MODE}
exclude_previews=${EXCLUDE_PREVIEWS}
git_sha=${GIT_SHA}
EOF

if [[ "$MODE" == "sqlite" ]]; then
  sqlite3 "$SQLITE_PATH_RESOLVED" ".timeout 15000" ".backup $(sqlite_quote_dot_arg "$STAGE/db.sqlite3")"
  INTEGRITY="$(sqlite3 "$STAGE/db.sqlite3" "PRAGMA integrity_check;")"
  if [[ "$INTEGRITY" != "ok" ]]; then
    echo "SQLite backup integrity_check failed: $INTEGRITY" >&2
    exit 1
  fi
else
  PGPASSWORD="$DATABASE_PASSWORD" docker compose "${COMPOSE_ARGS[@]}" exec -T \
    -e PGPASSWORD \
    "$DB_SERVICE" \
    pg_dump -U "${DATABASE_USER:-teaminfo}" -d "${DATABASE_NAME:-teaminfo}" -Fc \
    > "$STAGE/db.dump"
  if [[ ! -s "$STAGE/db.dump" ]]; then
    echo "PostgreSQL pg_dump produced an empty archive." >&2
    exit 1
  fi
fi

TAR_MEDIA_ARGS=(-C "$(dirname "$MEDIA_DIR")")
if [[ "$EXCLUDE_PREVIEWS" == "1" ]]; then
  TAR_MEDIA_ARGS+=(--exclude="$(basename "$MEDIA_DIR")/previews")
fi
tar "${TAR_MEDIA_ARGS[@]}" -cf "$STAGE/files.tar" "$(basename "$MEDIA_DIR")"

(
  cd "$STAGE"
  sha256sum metadata.txt db.* files.tar > SHA256SUMS
)

mkdir -p "$OUTPUT_DIR"
chmod 700 "$OUTPUT_DIR" || true
TMP_ARCHIVE="${OUT_ARCHIVE}.$$.tmp"
TMP_SHA256="${OUT_ARCHIVE}.sha256.$$.tmp"
tar -C "$STAGE_PARENT" -czf "$TMP_ARCHIVE" "$BUNDLE_NAME"
chmod 600 "$TMP_ARCHIVE"
ARCHIVE_SHA="$(sha256sum "$TMP_ARCHIVE" | awk '{print $1}')"
ARCHIVE_BYTES="$(wc -c < "$TMP_ARCHIVE" | tr -d ' ')"
printf '%s  %s\n' "$ARCHIVE_SHA" "$(basename "$OUT_ARCHIVE")" > "$TMP_SHA256"
chmod 600 "$TMP_SHA256"
mv -f -- "$TMP_ARCHIVE" "$OUT_ARCHIVE"
TMP_ARCHIVE=""
mv -f -- "$TMP_SHA256" "${OUT_ARCHIVE}.sha256"
TMP_SHA256=""
chmod 600 "$OUT_ARCHIVE" "${OUT_ARCHIVE}.sha256"

STATUS_DIR="${BACKUP_STATUS_DIR:-${DATA_ROOT_RESOLVED%/}/backup-status}"
if mkdir -p "$STATUS_DIR" 2>/dev/null; then
  chmod 755 "$STATUS_DIR" 2>/dev/null || true
  TMP_STATUS="${STATUS_DIR}/status.json.$$.tmp"
  cat > "$TMP_STATUS" <<EOF
{
  "ok": true,
  "timestamp": "${UTC_ISO}",
  "mode": "${MODE}",
  "sha256": "${ARCHIVE_SHA}",
  "bytes": ${ARCHIVE_BYTES},
  "archive_name": "$(basename "$OUT_ARCHIVE")"
}
EOF
  chmod 644 "$TMP_STATUS"
  mv -f -- "$TMP_STATUS" "${STATUS_DIR}/status.json"
  TMP_STATUS=""
fi

if [[ "$KEEP_COUNT" -gt 0 ]]; then
  mapfile -t MODE_ARCHIVES < <(
    find "${OUTPUT_DIR%/}" -maxdepth 1 -type f -name "teaminfo-backup-${MODE}-*.tar.gz" -printf '%f\n' | sort -r
  )
  if [[ "${#MODE_ARCHIVES[@]}" -gt "$KEEP_COUNT" ]]; then
    for old_name in "${MODE_ARCHIVES[@]:$KEEP_COUNT}"; do
      old_path="${OUTPUT_DIR%/}/${old_name}"
      rm -f -- "$old_path" "${old_path}.sha256"
    done
  fi
fi

echo "Backup created: ${OUT_ARCHIVE}"
echo "Checksum file:  ${OUT_ARCHIVE}.sha256"
