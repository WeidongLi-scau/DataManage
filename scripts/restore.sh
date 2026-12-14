#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/_archive_verify.sh
source "${SCRIPT_DIR}/_archive_verify.sh"

sqlite_quote_dot_arg() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '"%s"' "$value"
}

usage() {
  cat <<'EOF'
Usage: scripts/restore.sh --archive PATH [OPTIONS]

Verify and restore a DataManage (TeamInfo) backup archive created by scripts/backup.sh.

Options:
  --archive PATH       Path to teaminfo-backup-*.tar.gz[.age|.gpg] (required)
  --mode MODE          auto | sqlite | postgres (default: auto, read from metadata.txt)
  --env-file PATH      Path to environment file (.env or .env.local)
  --data-root DIR      Override target DATA_ROOT / HOST_DATA_ROOT
  --sqlite-path PATH   Override target SQLITE_PATH (sqlite mode)
  --compose-file PATH  Docker Compose file (default: compose.yaml)
  --db-service NAME    Compose PostgreSQL service name (default: db)
  --stage-dir DIR      Staging directory for media/decryption (default: parent of target files dir)
  --decrypt [MODE]     Decrypt archive (auto | age | gpg | none; auto-detected by extension)
  --identity PATH      Private key / identity / passphrase file for decryption
  --reindex            In postgres mode, wait for healthy web and rebuild Meilisearch index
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
CLI_STAGE_DIR=""
DECRYPT_MODE="auto"
DECRYPT_REQUESTED="0"
IDENTITY_FILE=""
REINDEX="0"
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
    --stage-dir)
      CLI_STAGE_DIR="${2:?--stage-dir requires a path}"
      shift 2
      ;;
    --decrypt)
      DECRYPT_REQUESTED="1"
      case "${2:-}" in
        auto|age|gpg|none)
          DECRYPT_MODE="$2"
          shift 2
          ;;
        *)
          DECRYPT_MODE="auto"
          shift
          ;;
      esac
      ;;
    --identity)
      IDENTITY_FILE="${2:?--identity requires a path}"
      shift 2
      ;;
    --reindex)
      REINDEX="1"
      shift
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

verify_archive_sidecar_sha256 "$ARCHIVE"

EXTRACT_DIR="$(mktemp -d -- "${TMPDIR:-/tmp}/teaminfo-restore.XXXXXX")"
DECRYPT_STAGE=""
MEDIA_STAGE_ROOT=""
PRE_RESTORE_MEDIA=""
TARGET_MEDIA_DIR=""
TMP_PRE_DUMP=""
chmod 700 "$EXTRACT_DIR"
cleanup() {
  local exit_code=$?
  if [[ -n "${PRE_RESTORE_MEDIA:-}" && -d "${PRE_RESTORE_MEDIA:-}" && -n "${TARGET_MEDIA_DIR:-}" ]]; then
    if [[ -e "$TARGET_MEDIA_DIR" ]]; then
      rm -rf -- "$TARGET_MEDIA_DIR" || true
    fi
    mv -- "$PRE_RESTORE_MEDIA" "$TARGET_MEDIA_DIR" || true
  fi
  rm -rf -- "${EXTRACT_DIR:-}" ${DECRYPT_STAGE:+"$DECRYPT_STAGE"} ${MEDIA_STAGE_ROOT:+"$MEDIA_STAGE_ROOT"} ${TMP_PRE_DUMP:+"$TMP_PRE_DUMP"}
  exit "$exit_code"
}
trap cleanup EXIT

DECRYPT_WORK_DIR="$EXTRACT_DIR"
if [[ -n "$CLI_STAGE_DIR" ]]; then
  mkdir -p "$CLI_STAGE_DIR"
  DECRYPT_STAGE="$(mktemp -d -- "${CLI_STAGE_DIR%/}/teaminfo-restore-decrypt.XXXXXX")"
  chmod 700 "$DECRYPT_STAGE"
  DECRYPT_WORK_DIR="$DECRYPT_STAGE"
fi

decrypt_archive_if_needed "$ARCHIVE" "$DECRYPT_MODE" "$DECRYPT_REQUESTED" "$IDENTITY_FILE" "$DECRYPT_WORK_DIR"
ARCHIVE_TAR="$DECRYPTED_ARCHIVE_PATH"

check_tar_safety "$ARCHIVE_TAR" "gz"
discover_bundle_layout

META_EXTRACT_ENTRIES=("$META_TAR_ENTRY" "$SUMS_TAR_ENTRY")
if [[ -n "$DB_SQLITE_TAR_ENTRY" ]]; then
  META_EXTRACT_ENTRIES+=("$DB_SQLITE_TAR_ENTRY")
fi
if [[ -n "$DB_DUMP_TAR_ENTRY" ]]; then
  META_EXTRACT_ENTRIES+=("$DB_DUMP_TAR_ENTRY")
fi
tar -C "$EXTRACT_DIR" -xzf "$ARCHIVE_TAR" "${META_EXTRACT_ENTRIES[@]}"

BUNDLE_DIR="${EXTRACT_DIR}${BUNDLE_REL_PREFIX:+/${BUNDLE_REL_PREFIX}}"
if [[ ! -f "$BUNDLE_DIR/metadata.txt" || ! -f "$BUNDLE_DIR/SHA256SUMS" ]]; then
  echo "Invalid backup bundle: missing SHA256SUMS or metadata.txt" >&2
  exit 1
fi

ARCHIVE_MODE="$(awk -F= '$1=="mode" {print $2}' "$BUNDLE_DIR/metadata.txt" | head -n 1 | tr -d '\r')"
if [[ "$MODE" == "auto" ]]; then
  MODE="$ARCHIVE_MODE"
elif [[ -n "$ARCHIVE_MODE" && "$MODE" != "$ARCHIVE_MODE" ]]; then
  echo "Mode mismatch: --mode '$MODE' does not match archive metadata mode '$ARCHIVE_MODE'." >&2
  exit 1
fi

if [[ "$MODE" != "sqlite" && "$MODE" != "postgres" ]]; then
  echo "Could not determine valid restore mode (got '${MODE:-<empty>}')." >&2
  exit 1
fi

if [[ "$MODE" == "sqlite" ]]; then
  DB_MEMBER="db.sqlite3"
else
  DB_MEMBER="db.dump"
fi

ARCHIVE_FORMAT="$(awk -F= '$1=="format" {print $2}' "$BUNDLE_DIR/metadata.txt" | head -n 1 | tr -d '\r')"
ARCHIVE_FORMAT="${ARCHIVE_FORMAT:-1}"
MEDIA_MEMBER=""
MEDIA_COMPRESS=""
case "$ARCHIVE_FORMAT" in
  1)
    MEDIA_MEMBER="files.tar.gz"
    MEDIA_COMPRESS="gz"
    ;;
  2)
    MEDIA_MEMBER="files.tar"
    MEDIA_COMPRESS="raw"
    ;;
  3)
    ;;
  *)
    echo "Unsupported backup format: $ARCHIVE_FORMAT" >&2
    exit 1
    ;;
esac

if [[ -n "$ENV_FILE" ]]; then
  load_env_file_safe "$ENV_FILE"
elif [[ "$MODE" == "postgres" && -f ".env" ]]; then
  load_env_file_safe ".env"
elif [[ "$MODE" == "sqlite" && -f ".env.local" ]]; then
  load_env_file_safe ".env.local"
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
  DATA_ROOT_RESOLVED="${CLI_DATA_ROOT:-${DATA_ROOT:-./data}}"
  SQLITE_PATH_RESOLVED="${CLI_SQLITE_PATH:-${SQLITE_PATH:-${DATA_ROOT_RESOLVED}/teaminfo.sqlite3}}"
else
  DATA_ROOT_RESOLVED="${CLI_DATA_ROOT:-${HOST_DATA_ROOT:-/srv/teaminfo/data}}"
  SQLITE_PATH_RESOLVED=""
fi

TARGET_MEDIA_DIR="${DATA_ROOT_RESOLVED%/}/files"
STAGE_BASE="${CLI_STAGE_DIR:-$(dirname "$TARGET_MEDIA_DIR")}"

if [[ "$ARCHIVE_FORMAT" == "3" ]]; then
  verify_bundle_manifest "$BUNDLE_DIR" "$DB_MEMBER" "" "3" "" "$BUNDLE_REL_PREFIX"
else
  if ! MEDIA_TAR_ENTRY="$(find_bundle_member_tar_entry "$MEDIA_MEMBER")"; then
    echo "Backup bundle does not contain ${MEDIA_MEMBER}." >&2
    exit 1
  fi
  if [[ "$DRY_RUN" == "1" && -z "$CLI_STAGE_DIR" ]]; then
    MEDIA_STAGE_PARENT="$EXTRACT_DIR"
  else
    mkdir -p "$STAGE_BASE"
    MEDIA_STAGE_PARENT="$STAGE_BASE"
  fi
  MEDIA_STAGE_ROOT="$(mktemp -d -- "${MEDIA_STAGE_PARENT%/}/teaminfo-restore-media.XXXXXX")"
  chmod 700 "$MEDIA_STAGE_ROOT"

  MEDIA_EXTRACT_ARGS=(--no-same-owner --no-same-permissions)
  if [[ "$BUNDLE_STRIP_COMPONENTS" -gt 0 ]]; then
    MEDIA_EXTRACT_ARGS+=(--strip-components="$BUNDLE_STRIP_COMPONENTS")
  fi
  tar "${MEDIA_EXTRACT_ARGS[@]}" -C "$MEDIA_STAGE_ROOT" -xzf "$ARCHIVE_TAR" "$MEDIA_TAR_ENTRY"

  if [[ ! -f "$MEDIA_STAGE_ROOT/$MEDIA_MEMBER" ]]; then
    echo "Backup bundle does not contain ${MEDIA_MEMBER}." >&2
    exit 1
  fi
  verify_bundle_manifest "$BUNDLE_DIR" "$DB_MEMBER" "$MEDIA_MEMBER" "$ARCHIVE_FORMAT" "$MEDIA_STAGE_ROOT" "$BUNDLE_REL_PREFIX"
  check_tar_safety "$MEDIA_STAGE_ROOT/$MEDIA_MEMBER" "$MEDIA_COMPRESS"
  if ! tar_has_files_subtree ""; then
    echo "Unexpected ${MEDIA_MEMBER} layout: expected top-level 'files/' directory." >&2
    exit 1
  fi
fi

if [[ "$MODE" == "sqlite" ]]; then
  if [[ ! -f "$BUNDLE_DIR/db.sqlite3" ]]; then
    echo "Backup bundle does not contain db.sqlite3." >&2
    exit 1
  fi
  INTEGRITY="$(sqlite3 "$BUNDLE_DIR/db.sqlite3" "PRAGMA integrity_check;")"
  if [[ "$INTEGRITY" != "ok" ]]; then
    echo "SQLite payload integrity_check failed: $INTEGRITY" >&2
    exit 1
  fi
else
  if [[ ! -s "$BUNDLE_DIR/db.dump" ]]; then
    echo "Backup bundle does not contain a non-empty db.dump." >&2
    exit 1
  fi
fi

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[dry-run] verified archive=${ARCHIVE}"
  echo "[dry-run] mode=${MODE}"
  echo "[dry-run] format=${ARCHIVE_FORMAT}"
  if [[ "$MODE" == "sqlite" ]]; then
    echo "[dry-run] target_sqlite=${SQLITE_PATH_RESOLVED}"
  else
    echo "[dry-run] compose_file=${COMPOSE_FILE} db_service=${DB_SERVICE} db=${DATABASE_NAME:-teaminfo} user=${DATABASE_USER:-teaminfo}"
  fi
  echo "[dry-run] target_media_dir=${TARGET_MEDIA_DIR}"
  echo "[dry-run] stage_dir=${STAGE_BASE}"
  exit 0
fi

if [[ "$CONFIRMED" != "1" ]]; then
  echo "Refusing destructive restore without --yes. Re-run with --dry-run to inspect or --yes to apply." >&2
  exit 2
fi

if [[ "$ARCHIVE_FORMAT" == "3" ]]; then
  mkdir -p "$STAGE_BASE"
  MEDIA_STAGE_ROOT="$(mktemp -d -- "${STAGE_BASE%/}/teaminfo-restore-media.XXXXXX")"
  chmod 700 "$MEDIA_STAGE_ROOT"
  if ! find_files_subtree_arg "$BUNDLE_REL_PREFIX"; then
    echo "Backup bundle format=3 is missing files/ directory." >&2
    exit 1
  fi
  FILES_EXTRACT_ARGS=(--no-same-owner --no-same-permissions)
  if [[ "$FILES_STRIP_COMPONENTS" -gt 0 ]]; then
    FILES_EXTRACT_ARGS+=(--strip-components="$FILES_STRIP_COMPONENTS")
  fi
  tar "${FILES_EXTRACT_ARGS[@]}" -C "$MEDIA_STAGE_ROOT" -xzf "$ARCHIVE_TAR" "$FILES_TAR_ARG"
else
  if [[ "$ARCHIVE_FORMAT" == "1" ]]; then
    tar --no-same-owner --no-same-permissions -C "$MEDIA_STAGE_ROOT" -xzf "$MEDIA_STAGE_ROOT/$MEDIA_MEMBER"
  else
    tar --no-same-owner --no-same-permissions -C "$MEDIA_STAGE_ROOT" -xf "$MEDIA_STAGE_ROOT/$MEDIA_MEMBER"
  fi
  rm -f -- "$MEDIA_STAGE_ROOT/$MEDIA_MEMBER"
fi

if [[ ! -d "$MEDIA_STAGE_ROOT/files" ]]; then
  echo "Unexpected archive layout: expected top-level 'files/' directory." >&2
  exit 1
fi
if command -v setfacl >/dev/null 2>&1; then
  setfacl -b -R "$MEDIA_STAGE_ROOT/files" >/dev/null 2>&1 || true
fi
find "$MEDIA_STAGE_ROOT/files" -type d -exec chmod 755 {} +
find "$MEDIA_STAGE_ROOT/files" -type f -exec chmod 644 {} +

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

if [[ "$MODE" == "sqlite" ]]; then
  mkdir -p "$(dirname "$SQLITE_PATH_RESOLVED")" "$DATA_ROOT_RESOLVED"
  if [[ -f "$SQLITE_PATH_RESOLVED" ]]; then
    sqlite3 "$SQLITE_PATH_RESOLVED" ".timeout 15000" ".backup $(sqlite_quote_dot_arg "${SQLITE_PATH_RESOLVED}.pre-restore-${STAMP}.bak")"
  fi
  rm -f "${SQLITE_PATH_RESOLVED}-wal" "${SQLITE_PATH_RESOLVED}-shm"
  sqlite3 "$SQLITE_PATH_RESOLVED" ".timeout 15000" ".restore $(sqlite_quote_dot_arg "$BUNDLE_DIR/db.sqlite3")"
  if [[ -d "$TARGET_MEDIA_DIR" ]]; then
    PRE_RESTORE_MEDIA="${TARGET_MEDIA_DIR}.pre-restore-${STAMP}"
    mv "$TARGET_MEDIA_DIR" "$PRE_RESTORE_MEDIA"
  fi
  mv "$MEDIA_STAGE_ROOT/files" "$TARGET_MEDIA_DIR"
  PRE_RESTORE_MEDIA=""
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
  TARGET_DB="${DATABASE_NAME:-teaminfo}"
  if [[ ! "$TARGET_DB" =~ ^[A-Za-z0-9_-]+$ ]]; then
    echo "Invalid DATABASE_NAME '$TARGET_DB'" >&2
    exit 1
  fi

  docker compose "${COMPOSE_ARGS[@]}" stop web worker maintenance nginx >/dev/null 2>&1 || true

  mkdir -p "$DATA_ROOT_RESOLVED"
  PRE_RESTORE_DUMP="${DATA_ROOT_RESOLVED%/}/db.pre-restore-${STAMP}.dump"
  TMP_PRE_DUMP="${PRE_RESTORE_DUMP}.$$.tmp"
  PGPASSWORD="$DATABASE_PASSWORD" docker compose "${COMPOSE_ARGS[@]}" exec -T \
    -e PGPASSWORD \
    "$DB_SERVICE" \
    pg_dump -U "${DATABASE_USER:-teaminfo}" -d "$TARGET_DB" -Fc \
    > "$TMP_PRE_DUMP"
  chmod 600 "$TMP_PRE_DUMP"
  mv -f -- "$TMP_PRE_DUMP" "$PRE_RESTORE_DUMP"
  TMP_PRE_DUMP=""

  PGPASSWORD="$DATABASE_PASSWORD" docker compose "${COMPOSE_ARGS[@]}" exec -T \
    -e PGPASSWORD \
    "$DB_SERVICE" \
    psql -v ON_ERROR_STOP=1 -v dbname="$TARGET_DB" -U "${DATABASE_USER:-teaminfo}" -d postgres <<'SQL'
SELECT pg_terminate_backend(pid)
FROM pg_stat_activity
WHERE datname = :'dbname' AND pid <> pg_backend_pid();
SQL
  PGPASSWORD="$DATABASE_PASSWORD" docker compose "${COMPOSE_ARGS[@]}" exec -T \
    -e PGPASSWORD \
    "$DB_SERVICE" \
    pg_restore -U "${DATABASE_USER:-teaminfo}" -d "$TARGET_DB" \
    --clean --if-exists --no-owner --no-privileges --single-transaction --exit-on-error \
    < "$BUNDLE_DIR/db.dump"

  DATA_ROOT_CANONICAL="$(cd -P "$DATA_ROOT_RESOLVED" && pwd)"
  if [[ -d "$TARGET_MEDIA_DIR" ]]; then
    PRE_RESTORE_MEDIA="${TARGET_MEDIA_DIR}.pre-restore-${STAMP}"
    mv "$TARGET_MEDIA_DIR" "$PRE_RESTORE_MEDIA"
  fi
  mv "$MEDIA_STAGE_ROOT/files" "$TARGET_MEDIA_DIR"
  if [[ "$(id -u)" == "0" ]]; then
    chown -R 10001:10001 "$TARGET_MEDIA_DIR"
    chmod -R u+rwX,go+rX,go-w "$TARGET_MEDIA_DIR"
  else
    HOST_DATA_ROOT="$DATA_ROOT_CANONICAL" docker compose "${COMPOSE_ARGS[@]}" run --rm --no-deps -T --user 0:0 --entrypoint sh web -c 'chown -R 10001:10001 /app/data/files && chmod -R u+rwX,go+rX,go-w /app/data/files'
  fi
  PRE_RESTORE_MEDIA=""

  for redis_svc in redis redis-cache; do
    if [[ -n "${REDIS_PASSWORD:-}" ]]; then
      REDISCLI_AUTH="$REDIS_PASSWORD" docker compose "${COMPOSE_ARGS[@]}" exec -T \
        -e REDISCLI_AUTH \
        "$redis_svc" \
        redis-cli FLUSHALL >/dev/null 2>&1 || true
    else
      docker compose "${COMPOSE_ARGS[@]}" exec -T \
        "$redis_svc" \
        redis-cli FLUSHALL >/dev/null 2>&1 || true
    fi
  done

  if [[ "$REINDEX" == "1" ]]; then
    docker compose "${COMPOSE_ARGS[@]}" up -d --wait
    docker compose "${COMPOSE_ARGS[@]}" exec -T web python manage.py configure_search
    docker compose "${COMPOSE_ARGS[@]}" exec -T web python manage.py rebuild_search_index
  else
    docker compose "${COMPOSE_ARGS[@]}" up -d
  fi

  echo "PostgreSQL restore complete (pre-restore dump saved at ${PRE_RESTORE_DUMP})."
  if [[ "$REINDEX" != "1" ]]; then
    echo "Next steps:"
    echo "  1. Rebuild search index: docker compose -f \"${COMPOSE_FILE}\" exec web python manage.py rebuild_search_index"
  fi
fi
