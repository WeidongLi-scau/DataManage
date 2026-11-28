#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/restore.sh --archive PATH [OPTIONS]

Verify and restore a DataManage (TeamInfo) backup archive created by scripts/backup.sh.

Options:
  --archive PATH       Path to teaminfo-backup-*.tar.gz (required)
  --mode MODE          auto | sqlite | postgres (default: auto, read from metadata.txt)
  --env-file PATH      Path to environment file (.env or .env.local)
  --data-root DIR      Override target DATA_ROOT / HOST_DATA_ROOT
  --sqlite-path PATH   Override target SQLITE_PATH (sqlite mode)
  --compose-file PATH  Docker Compose file (default: compose.yaml)
  --db-service NAME    Compose PostgreSQL service name (default: db)
  --yes                Confirm destructive replacement of target DB and files
  --dry-run            Verify archive checksums and payload without modifying targets
  -h, --help           Show this help message
EOF
}

ARCHIVE=""
MODE="auto"
ENV_FILE=""
CLI_DATA_ROOT=""
CLI_SQLITE_PATH=""
CLI_COMPOSE_FILE=""
CLI_DB_SERVICE=""
CONFIRMED="0"
DRY_RUN="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --archive)
      ARCHIVE="${2:?--archive requires a path}"
      shift 2
      ;;
    --mode)
      MODE="${2:?--mode requires a value}"
      shift 2
      ;;
    --env-file)
      ENV_FILE="${2:?--env-file requires a path}"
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
    --yes)
      CONFIRMED="1"
      shift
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

if [[ -z "$ARCHIVE" || ! -f "$ARCHIVE" ]]; then
  echo "Backup archive not found: ${ARCHIVE:-<missing>}" >&2
  exit 1
fi

if [[ -f "${ARCHIVE}.sha256" ]]; then
  EXPECTED_SHA="$(awk 'NR==1 {print $1}' "${ARCHIVE}.sha256")"
  ACTUAL_SHA="$(sha256sum "$ARCHIVE" | awk '{print $1}')"
  if [[ -z "$EXPECTED_SHA" || "$EXPECTED_SHA" != "$ACTUAL_SHA" ]]; then
    echo "Archive SHA-256 verification failed against ${ARCHIVE}.sha256" >&2
    exit 1
  fi
fi

check_tar_safety() {
  local tar_path="$1"
  local listing
  listing="$(tar -tzf "$tar_path")"
  while IFS= read -r entry; do
    if [[ "$entry" == /* || "$entry" == ../* || "$entry" == */../* || "$entry" == *"/.." || "$entry" == ".." ]]; then
      echo "Unsafe path detected inside archive $tar_path: $entry" >&2
      exit 1
    fi
  done <<< "$listing"
}

check_tar_safety "$ARCHIVE"

EXTRACT_DIR="$(mktemp -d -- "${TMPDIR:-/tmp}/teaminfo-restore.XXXXXX")"
chmod 700 "$EXTRACT_DIR"
trap 'rm -rf -- "$EXTRACT_DIR"' EXIT

tar -C "$EXTRACT_DIR" -xzf "$ARCHIVE"

BUNDLE_DIR=""
if [[ -f "$EXTRACT_DIR/SHA256SUMS" ]]; then
  BUNDLE_DIR="$EXTRACT_DIR"
else
  for candidate in "$EXTRACT_DIR"/*; do
    if [[ -d "$candidate" && -f "$candidate/SHA256SUMS" ]]; then
      BUNDLE_DIR="$candidate"
      break
    fi
  done
fi

if [[ -z "$BUNDLE_DIR" || ! -f "$BUNDLE_DIR/metadata.txt" ]]; then
  echo "Invalid backup bundle: missing SHA256SUMS or metadata.txt" >&2
  exit 1
fi

(
  cd "$BUNDLE_DIR"
  sha256sum -c SHA256SUMS
)

ARCHIVE_MODE="$(awk -F= '$1=="mode" {print $2}' "$BUNDLE_DIR/metadata.txt" | head -n 1)"
if [[ "$MODE" == "auto" ]]; then
  MODE="$ARCHIVE_MODE"
elif [[ -n "$ARCHIVE_MODE" && "$MODE" != "$ARCHIVE_MODE" ]]; then
  echo "Mode mismatch: --mode '$MODE' does not match archive metadata mode '$ARCHIVE_MODE'." >&2
  exit 1
fi

if [[ "$MODE" != "sqlite" && "$MODE" != "postgres" ]]; then
  echo "Could not determine valid restore mode (got '$MODE')." >&2
  exit 1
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
elif [[ "$MODE" == "postgres" && -f ".env" ]]; then
  set -a
  source ".env"
  set +a
elif [[ "$MODE" == "sqlite" && -f ".env.local" ]]; then
  set -a
  source ".env.local"
  set +a
fi

COMPOSE_FILE="${CLI_COMPOSE_FILE:-${COMPOSE_FILE:-compose.yaml}}"
DB_SERVICE="${CLI_DB_SERVICE:-${DB_SERVICE:-db}}"
COMPOSE_ARGS=(-f "$COMPOSE_FILE")
if [[ -n "$ENV_FILE" ]]; then
  COMPOSE_ARGS+=(--env-file "$ENV_FILE")
fi

if [[ "$MODE" == "sqlite" ]]; then
  if ! command -v sqlite3 >/dev/null 2>&1; then
    echo "sqlite3 command is required for sqlite restore." >&2
    exit 1
  fi
  if [[ ! -f "$BUNDLE_DIR/db.sqlite3" ]]; then
    echo "Backup bundle does not contain db.sqlite3." >&2
    exit 1
  fi
  INTEGRITY="$(sqlite3 "$BUNDLE_DIR/db.sqlite3" "PRAGMA integrity_check;")"
  if [[ "$INTEGRITY" != "ok" ]]; then
    echo "SQLite payload integrity_check failed: $INTEGRITY" >&2
    exit 1
  fi
  DATA_ROOT_RESOLVED="${CLI_DATA_ROOT:-${DATA_ROOT:-./data}}"
  SQLITE_PATH_RESOLVED="${CLI_SQLITE_PATH:-${SQLITE_PATH:-${DATA_ROOT_RESOLVED}/teaminfo.sqlite3}}"
else
  if [[ ! -s "$BUNDLE_DIR/db.dump" ]]; then
    echo "Backup bundle does not contain a non-empty db.dump." >&2
    exit 1
  fi
  DATA_ROOT_RESOLVED="${CLI_DATA_ROOT:-${HOST_DATA_ROOT:-/srv/teaminfo/data}}"
  SQLITE_PATH_RESOLVED=""
fi

if [[ ! -f "$BUNDLE_DIR/files.tar.gz" ]]; then
  echo "Backup bundle does not contain files.tar.gz." >&2
  exit 1
fi
check_tar_safety "$BUNDLE_DIR/files.tar.gz"

TARGET_MEDIA_DIR="${DATA_ROOT_RESOLVED%/}/files"

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[dry-run] verified archive=${ARCHIVE}"
  echo "[dry-run] mode=${MODE}"
  if [[ "$MODE" == "sqlite" ]]; then
    echo "[dry-run] target_sqlite=${SQLITE_PATH_RESOLVED}"
  else
    echo "[dry-run] compose_file=${COMPOSE_FILE} db_service=${DB_SERVICE} db=${DATABASE_NAME:-teaminfo} user=${DATABASE_USER:-teaminfo}"
  fi
  echo "[dry-run] target_media_dir=${TARGET_MEDIA_DIR}"
  exit 0
fi

if [[ "$CONFIRMED" != "1" ]]; then
  echo "Refusing destructive restore without --yes. Re-run with --dry-run to inspect or --yes to apply." >&2
  exit 2
fi

MEDIA_STAGE="$EXTRACT_DIR/media_stage"
mkdir -p "$MEDIA_STAGE"
tar -C "$MEDIA_STAGE" -xzf "$BUNDLE_DIR/files.tar.gz"
if [[ ! -d "$MEDIA_STAGE/files" ]]; then
  echo "Unexpected files.tar.gz layout: expected top-level 'files/' directory." >&2
  exit 1
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

if [[ "$MODE" == "sqlite" ]]; then
  mkdir -p "$(dirname "$SQLITE_PATH_RESOLVED")" "$DATA_ROOT_RESOLVED"
  if [[ -f "$SQLITE_PATH_RESOLVED" ]]; then
    sqlite3 "$SQLITE_PATH_RESOLVED" ".backup '${SQLITE_PATH_RESOLVED}.pre-restore-${STAMP}.bak'"
  fi
  rm -f "${SQLITE_PATH_RESOLVED}-wal" "${SQLITE_PATH_RESOLVED}-shm"
  sqlite3 "$SQLITE_PATH_RESOLVED" ".restore '$BUNDLE_DIR/db.sqlite3'"
  if [[ -d "$TARGET_MEDIA_DIR" ]]; then
    mv "$TARGET_MEDIA_DIR" "${TARGET_MEDIA_DIR}.pre-restore-${STAMP}"
  fi
  mv "$MEDIA_STAGE/files" "$TARGET_MEDIA_DIR"
  echo "SQLite restore complete: ${SQLITE_PATH_RESOLVED} and ${TARGET_MEDIA_DIR}"
else
  if ! command -v docker >/dev/null 2>&1; then
    echo "docker command is required for postgres restore." >&2
    exit 1
  fi
  if [[ ! -f "$COMPOSE_FILE" ]]; then
    echo "Compose file not found: $COMPOSE_FILE" >&2
    exit 1
  fi
  : "${DATABASE_PASSWORD:?DATABASE_PASSWORD must be set (via --env-file or environment) for postgres restore}"
  docker compose "${COMPOSE_ARGS[@]}" stop web worker >/dev/null 2>&1 || true
  docker compose "${COMPOSE_ARGS[@]}" exec -T \
    -e PGPASSWORD="$DATABASE_PASSWORD" \
    "$DB_SERVICE" \
    pg_restore -U "${DATABASE_USER:-teaminfo}" -d "${DATABASE_NAME:-teaminfo}" \
    --clean --if-exists --no-owner --no-privileges \
    < "$BUNDLE_DIR/db.dump"
  mkdir -p "$DATA_ROOT_RESOLVED"
  if [[ -d "$TARGET_MEDIA_DIR" ]]; then
    mv "$TARGET_MEDIA_DIR" "${TARGET_MEDIA_DIR}.pre-restore-${STAMP}"
  fi
  mv "$MEDIA_STAGE/files" "$TARGET_MEDIA_DIR"
  docker compose "${COMPOSE_ARGS[@]}" up -d
  echo "PostgreSQL restore complete."
  echo "Next steps:"
  echo "  1. Ensure container UID 10001 owns restored files: chown -R 10001:10001 \"${TARGET_MEDIA_DIR}\""
  echo "  2. Rebuild search index: docker compose -f \"${COMPOSE_FILE}\" exec web python manage.py rebuild_search_index"
fi
