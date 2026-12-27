#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/_archive_verify.sh
source "${SCRIPT_DIR}/_archive_verify.sh"

usage() {
  cat <<'EOF'
Usage: scripts/backup.sh [OPTIONS]

Create a consistent backup bundle (database dump + MEDIA_ROOT files + SHA-256 manifest)
for DataManage (TeamInfo).

Options:
  --mode MODE               auto | sqlite | postgres (default: auto)
  --format FORMAT           2 | 3 (default: 3; format 3 streams files/ directly into .tar.gz)
  --env-file PATH           Path to environment file (.env or .env.local)
  --output-dir DIR          Directory to store backup archives (default: ./backups)
  --data-root DIR           Override DATA_ROOT / HOST_DATA_ROOT (expects <DIR>/files)
  --sqlite-path PATH        Override SQLITE_PATH (sqlite mode)
  --compose-file PATH       Docker Compose file (default: compose.yaml)
  --db-service NAME         Compose PostgreSQL service name (default: db)
  --pg-direct               Connect directly with local pg_dump using DATABASE_HOST/PORT/USER/NAME
  --stage-dir DIR           Staging directory for temporary metadata/DB files (default: TMPDIR or /tmp)
  --exclude-previews        Exclude rebuildable previews/, thumbnails/, and tiff_pages/
  --keep-count N            Retain only the newest N backups for this mode (default: 0 = keep all)
  --encrypt TOOL            Optional encryption tool: age | gpg
  --encrypt-recipient VAL   Recipient key/ID for --encrypt (required when --encrypt is set)
  --dry-run                 Validate inputs and print planned paths without writing
  -h, --help                Show this help message
EOF
}

MODE="auto"
ARCHIVE_FORMAT="3"
ENV_FILE=""
OUTPUT_DIR="./backups"
CLI_DATA_ROOT=""
CLI_SQLITE_PATH=""
CLI_COMPOSE_FILE=""
CLI_DB_SERVICE=""
PG_DIRECT="0"
CLI_STAGE_DIR=""
EXCLUDE_PREVIEWS="0"
KEEP_COUNT="0"
ENCRYPT_TOOL=""
ENCRYPT_RECIPIENT=""
DRY_RUN="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      MODE="${2:?--mode requires a value}"
      shift 2
      ;;
    --format)
      ARCHIVE_FORMAT="${2:?--format requires a value}"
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
    --pg-direct)
      PG_DIRECT="1"
      shift
      ;;
    --stage-dir)
      CLI_STAGE_DIR="${2:?--stage-dir requires a path}"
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
    --encrypt)
      ENCRYPT_TOOL="${2:?--encrypt requires a tool (age or gpg)}"
      shift 2
      ;;
    --encrypt-recipient)
      ENCRYPT_RECIPIENT="${2:?--encrypt-recipient requires a value}"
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

case "$ARCHIVE_FORMAT" in
  2|3) ;;
  *)
    echo "Invalid --format '$ARCHIVE_FORMAT' (expected 2 or 3)." >&2
    exit 2
    ;;
esac

if [[ ! "$KEEP_COUNT" =~ ^[0-9]+$ ]]; then
  echo "Invalid --keep-count '$KEEP_COUNT' (expected a non-negative integer)." >&2
  exit 2
fi

ENCRYPTED_FLAG="0"
if [[ -n "$ENCRYPT_TOOL" ]]; then
  case "$ENCRYPT_TOOL" in
    age|gpg) ;;
    *)
      echo "Invalid --encrypt '$ENCRYPT_TOOL' (expected age or gpg)." >&2
      exit 2
      ;;
  esac
  if [[ -z "$ENCRYPT_RECIPIENT" ]]; then
    echo "--encrypt-recipient is required when --encrypt is specified." >&2
    exit 2
  fi
  if ! command -v "$ENCRYPT_TOOL" >/dev/null 2>&1; then
    echo "${ENCRYPT_TOOL} command is required when --encrypt ${ENCRYPT_TOOL} is specified." >&2
    exit 1
  fi
  ENCRYPTED_FLAG="1"
elif [[ -n "$ENCRYPT_RECIPIENT" ]]; then
  echo "--encrypt-recipient requires --encrypt age|gpg." >&2
  exit 2
fi

PROBE_COMPOSE_FILE="${CLI_COMPOSE_FILE:-${COMPOSE_FILE:-compose.yaml}}"
PROBE_DB_SERVICE="${CLI_DB_SERVICE:-${DB_SERVICE:-db}}"

probe_env_db_engine() {
  local env_path="$1"
  (
    load_env_file_safe "$env_path"
    printf '%s\n' "${DB_ENGINE:-}"
  )
}

has_running_db_container() {
  local compose_file="$1"
  local db_service="$2"
  local env_file="${3:-}"
  command -v docker >/dev/null 2>&1 || return 1
  [[ -f "$compose_file" ]] || return 1
  if [[ -z "$env_file" && -f ".env" ]]; then
    env_file=".env"
  fi
  local -a probe_args=(-f "$compose_file")
  if [[ -n "$env_file" ]]; then
    probe_args+=(--env-file "$env_file")
  fi
  local running_services=""
  running_services="$(docker compose "${probe_args[@]}" ps --status running --services 2>/dev/null || true)"
  if [[ -n "$running_services" ]] && printf '%s\n' "$running_services" | grep -Fxq "$db_service"; then
    return 0
  fi
  return 1
}

if [[ -n "$ENV_FILE" ]]; then
  load_env_file_safe "$ENV_FILE"
else
  if [[ "$MODE" == "postgres" && "$PG_DIRECT" != "1" && -z "${DATABASE_HOST:-}" && -f ".env" ]]; then
    load_env_file_safe ".env"
  elif [[ "$MODE" == "sqlite" && -f ".env.local" ]]; then
    load_env_file_safe ".env.local"
  elif [[ "$MODE" == "auto" && -z "${DB_ENGINE:-}" ]]; then
    DOTENV_DB_ENGINE=""
    if [[ -f ".env" ]]; then
      DOTENV_DB_ENGINE="$(probe_env_db_engine ".env")"
    fi
    if [[ "$DOTENV_DB_ENGINE" == "postgres" ]] || { [[ "$PG_DIRECT" != "1" && -z "${DATABASE_HOST:-}" ]] && has_running_db_container "$PROBE_COMPOSE_FILE" "$PROBE_DB_SERVICE"; }; then
      if [[ "$PG_DIRECT" != "1" && -z "${DATABASE_HOST:-}" && -f ".env" ]]; then
        load_env_file_safe ".env"
      elif [[ "$DOTENV_DB_ENGINE" == "postgres" ]]; then
        DB_ENGINE="postgres"
      fi
    elif [[ -f ".env.local" ]]; then
      load_env_file_safe ".env.local"
    elif [[ "$PG_DIRECT" != "1" && -z "${DATABASE_HOST:-}" && -f ".env" ]]; then
      load_env_file_safe ".env"
    fi
  fi
fi

if [[ "$MODE" == "auto" ]]; then
  if [[ "${DB_ENGINE:-}" == "postgres" ]]; then
    MODE="postgres"
  elif [[ -n "${DB_ENGINE:-}" ]]; then
    MODE="sqlite"
  elif [[ "$PG_DIRECT" != "1" && -z "${DATABASE_HOST:-}" ]] && has_running_db_container "$PROBE_COMPOSE_FILE" "$PROBE_DB_SERVICE" "$ENV_FILE"; then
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
  if [[ "$PG_DIRECT" != "1" && -z "$CLI_COMPOSE_FILE" && -z "$CLI_DB_SERVICE" && -n "${DATABASE_HOST:-}" ]]; then
    PG_DIRECT="1"
  fi
  if [[ "$PG_DIRECT" == "1" ]]; then
    if ! command -v pg_dump >/dev/null 2>&1; then
      echo "pg_dump command is required for direct postgres backup." >&2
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
  fi
  : "${DATABASE_PASSWORD:?DATABASE_PASSWORD must be set (via --env-file or environment) for postgres backup}"
fi

STATUS_DIR="${BACKUP_STATUS_DIR:-${DATA_ROOT_RESOLVED%/}/backup-status}"
STAGE_BASE="${CLI_STAGE_DIR:-${TMPDIR:-/tmp}}"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
UTC_ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
BUNDLE_NAME="teaminfo-backup-${MODE}-${STAMP}"
OUT_ARCHIVE_TAR="${OUTPUT_DIR%/}/${BUNDLE_NAME}.tar.gz"
if [[ -n "$ENCRYPT_TOOL" ]]; then
  FINAL_ARCHIVE="${OUT_ARCHIVE_TAR}.${ENCRYPT_TOOL}"
else
  FINAL_ARCHIVE="${OUT_ARCHIVE_TAR}"
fi

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[dry-run] mode=${MODE}"
  echo "[dry-run] format=${ARCHIVE_FORMAT}"
  if [[ "$MODE" == "sqlite" ]]; then
    echo "[dry-run] sqlite_path=${SQLITE_PATH_RESOLVED}"
  elif [[ "$PG_DIRECT" == "1" ]]; then
    echo "[dry-run] pg_direct=1 host=${DATABASE_HOST:-127.0.0.1} port=${DATABASE_PORT:-5432} db=${DATABASE_NAME:-teaminfo} user=${DATABASE_USER:-teaminfo}"
  else
    echo "[dry-run] compose_file=${COMPOSE_FILE} db_service=${DB_SERVICE} db=${DATABASE_NAME:-teaminfo} user=${DATABASE_USER:-teaminfo}"
  fi
  echo "[dry-run] media_dir=${MEDIA_DIR}"
  echo "[dry-run] stage_dir=${STAGE_BASE}"
  echo "[dry-run] exclude_previews=${EXCLUDE_PREVIEWS}"
  echo "[dry-run] keep_count=${KEEP_COUNT}"
  echo "[dry-run] encrypt=${ENCRYPT_TOOL:-none}"
  echo "[dry-run] output_archive=${FINAL_ARCHIVE}"
  exit 0
fi

umask 077

BACKUP_STARTED="1"
BACKUP_SUCCEEDED="0"
STAGE_PARENT=""
TMP_ARCHIVE=""
TMP_ENC=""
TMP_SHA256=""
TMP_STATUS=""
TAR_ERR_FILE=""

cleanup_on_exit() {
  local exit_code=$?
  rm -rf -- "${STAGE_PARENT:-}" "${TMP_ARCHIVE:-}" "${TMP_ENC:-}" "${TMP_SHA256:-}" "${TMP_STATUS:-}" "${TAR_ERR_FILE:-}"
  if [[ "$exit_code" -ne 0 && "$BACKUP_STARTED" == "1" && "$BACKUP_SUCCEEDED" == "0" && -n "${STATUS_DIR:-}" ]]; then
    if mkdir -p "$STATUS_DIR" 2>/dev/null && [[ -w "$STATUS_DIR" ]]; then
      chmod 755 "$STATUS_DIR" 2>/dev/null || true
      local fail_tmp="${STATUS_DIR}/status.json.$$.tmp"
      local fail_ts="${UTC_ISO:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}"
      if cat > "$fail_tmp" <<EOF 2>/dev/null
{
  "ok": false,
  "timestamp": "${fail_ts}",
  "mode": "${MODE}",
  "error": "backup failed (exit ${exit_code})"
}
EOF
      then
        chmod 644 "$fail_tmp" 2>/dev/null || true
        mv -f -- "$fail_tmp" "${STATUS_DIR}/status.json" 2>/dev/null || rm -f -- "$fail_tmp" 2>/dev/null || true
      else
        rm -f -- "$fail_tmp" 2>/dev/null || true
      fi
    fi
  fi
  exit "$exit_code"
}
trap cleanup_on_exit EXIT

mkdir -p "$STAGE_BASE"
STAGE_PARENT="$(mktemp -d -- "${STAGE_BASE%/}/teaminfo-backup.XXXXXX")"
chmod 700 "$STAGE_PARENT"
TAR_ERR_FILE="${STAGE_PARENT}/tar.stderr"

sqlite_quote_dot_arg() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '"%s"' "$value"
}

run_tar_tolerate_changed() {
  local err_file="$1"
  shift
  local rc=0
  LC_ALL=C tar "$@" 2> "$err_file" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    return 0
  fi
  if [[ "$rc" -eq 1 && -s "$err_file" ]]; then
    local has_tar_warning=0
    local line
    while IFS= read -r line || [[ -n "$line" ]]; do
      [[ -z "$line" ]] && continue
      if [[ "$line" == *tar:* ]]; then
        has_tar_warning=1
        if [[ "$line" != *"file changed as we read it"* ]]; then
          cat "$err_file" >&2
          return 1
        fi
      else
        cat "$err_file" >&2
        return 1
      fi
    done < "$err_file"
    if [[ "$has_tar_warning" -eq 1 ]]; then
      cat "$err_file" >&2
      return 0
    fi
  fi
  cat "$err_file" >&2
  return "$rc"
}

STAGE="${STAGE_PARENT}/${BUNDLE_NAME}"
mkdir -p "$STAGE"

GIT_SHA="unknown"
if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  GIT_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
fi

cat > "$STAGE/metadata.txt" <<EOF
format=${ARCHIVE_FORMAT}
created_at=${UTC_ISO}
mode=${MODE}
exclude_previews=${EXCLUDE_PREVIEWS}
git_sha=${GIT_SHA}
encrypted=${ENCRYPTED_FLAG}
EOF

if [[ "$MODE" == "sqlite" ]]; then
  sqlite3 "$SQLITE_PATH_RESOLVED" ".timeout 15000" ".backup $(sqlite_quote_dot_arg "$STAGE/db.sqlite3")"
  INTEGRITY="$(sqlite3 "$STAGE/db.sqlite3" "PRAGMA integrity_check;")"
  if [[ "$INTEGRITY" != "ok" ]]; then
    echo "SQLite backup integrity_check failed: $INTEGRITY" >&2
    exit 1
  fi
else
  if [[ "$PG_DIRECT" == "1" ]]; then
    PGPASSWORD="$DATABASE_PASSWORD" pg_dump \
      -h "${DATABASE_HOST:-127.0.0.1}" \
      -p "${DATABASE_PORT:-5432}" \
      -U "${DATABASE_USER:-teaminfo}" \
      -d "${DATABASE_NAME:-teaminfo}" \
      -Fc \
      > "$STAGE/db.dump"
  else
    PGPASSWORD="$DATABASE_PASSWORD" docker compose "${COMPOSE_ARGS[@]}" exec -T \
      -e PGPASSWORD \
      "$DB_SERVICE" \
      pg_dump -U "${DATABASE_USER:-teaminfo}" -d "${DATABASE_NAME:-teaminfo}" -Fc \
      > "$STAGE/db.dump"
  fi
  if [[ ! -s "$STAGE/db.dump" ]]; then
    echo "PostgreSQL pg_dump produced an empty archive." >&2
    exit 1
  fi
fi

# GNU tar resolves the second -C relative to the staging directory.
MEDIA_PARENT="$(dirname -- "$MEDIA_DIR")"
if [[ "$MEDIA_PARENT" != /* ]]; then
  MEDIA_PARENT="$PWD/$MEDIA_PARENT"
fi
MEDIA_BASENAME="$(basename "$MEDIA_DIR")"
TAR_EXCLUDES=(
  --anchored
  --exclude="${MEDIA_BASENAME}/_chunk_uploads"
  --exclude="${MEDIA_BASENAME}/_pending_uploads"
  --exclude="${MEDIA_BASENAME}/_watermark_cache"
  --exclude="${MEDIA_BASENAME}/.gc_storage.lock"
)
if [[ "$EXCLUDE_PREVIEWS" == "1" ]]; then
  TAR_EXCLUDES+=(
    --exclude="${MEDIA_BASENAME}/previews"
    --exclude="${MEDIA_BASENAME}/thumbnails"
    --exclude="${MEDIA_BASENAME}/tiff_pages"
  )
fi

mkdir -p "$OUTPUT_DIR"
chmod 700 "$OUTPUT_DIR" || true
TMP_ARCHIVE="${OUT_ARCHIVE_TAR}.$$.tmp"
TMP_SHA256="${FINAL_ARCHIVE}.sha256.$$.tmp"

if [[ "$ARCHIVE_FORMAT" == "2" ]]; then
  run_tar_tolerate_changed "$TAR_ERR_FILE" \
    -C "$MEDIA_PARENT" "${TAR_EXCLUDES[@]}" -cf "$STAGE/files.tar" "$MEDIA_BASENAME"
  (
    cd "$STAGE"
    sha256sum metadata.txt db.* files.tar > SHA256SUMS
  )
  tar -C "$STAGE_PARENT" -czf "$TMP_ARCHIVE" "$BUNDLE_NAME"
else
  (
    cd "$STAGE"
    sha256sum metadata.txt db.* > SHA256SUMS
  )
  ESC_MEDIA_BASENAME="$(printf '%s' "$MEDIA_BASENAME" | sed 's/[][\\.^$*|()+?{}]/\\&/g')"
  run_tar_tolerate_changed "$TAR_ERR_FILE" \
    -czf "$TMP_ARCHIVE" \
    -C "$STAGE_PARENT" "$BUNDLE_NAME" \
    "${TAR_EXCLUDES[@]}" \
    --transform="flags=r;s|^${ESC_MEDIA_BASENAME}\(/\|$\)|${BUNDLE_NAME}/files\1|" \
    -C "$MEDIA_PARENT" "$MEDIA_BASENAME"
fi

if [[ "$ENCRYPT_TOOL" == "age" ]]; then
  TMP_ENC="${FINAL_ARCHIVE}.$$.tmp"
  age -r "$ENCRYPT_RECIPIENT" -o "$TMP_ENC" "$TMP_ARCHIVE"
  rm -f -- "$TMP_ARCHIVE"
  TMP_ARCHIVE=""
elif [[ "$ENCRYPT_TOOL" == "gpg" ]]; then
  TMP_ENC="${FINAL_ARCHIVE}.$$.tmp"
  gpg --batch --yes --trust-model always -e -r "$ENCRYPT_RECIPIENT" -o "$TMP_ENC" "$TMP_ARCHIVE"
  rm -f -- "$TMP_ARCHIVE"
  TMP_ARCHIVE=""
else
  TMP_ENC="$TMP_ARCHIVE"
  TMP_ARCHIVE=""
fi

chmod 600 "$TMP_ENC"
ARCHIVE_SHA="$(sha256sum "$TMP_ENC" | awk '{print $1}')"
ARCHIVE_BYTES="$(wc -c < "$TMP_ENC" | tr -d ' ')"
printf '%s  %s\n' "$ARCHIVE_SHA" "$(basename "$FINAL_ARCHIVE")" > "$TMP_SHA256"
chmod 600 "$TMP_SHA256"
mv -f -- "$TMP_ENC" "$FINAL_ARCHIVE"
TMP_ENC=""
mv -f -- "$TMP_SHA256" "${FINAL_ARCHIVE}.sha256"
TMP_SHA256=""
chmod 600 "$FINAL_ARCHIVE" "${FINAL_ARCHIVE}.sha256"

if mkdir -p "$STATUS_DIR" 2>/dev/null && [[ -w "$STATUS_DIR" ]]; then
  chmod 755 "$STATUS_DIR" 2>/dev/null || true
  TMP_STATUS="${STATUS_DIR}/status.json.$$.tmp"
  cat > "$TMP_STATUS" <<EOF
{
  "ok": true,
  "timestamp": "${UTC_ISO}",
  "mode": "${MODE}",
  "sha256": "${ARCHIVE_SHA}",
  "bytes": ${ARCHIVE_BYTES},
  "archive_name": "$(basename "$FINAL_ARCHIVE")"
}
EOF
  chmod 644 "$TMP_STATUS"
  mv -f -- "$TMP_STATUS" "${STATUS_DIR}/status.json"
  TMP_STATUS=""
else
  echo "Warning: cannot write backup status to ${STATUS_DIR} (not writable)." >&2
fi
BACKUP_SUCCEEDED="1"

if [[ "$KEEP_COUNT" -gt 0 ]]; then
  mapfile -t MODE_ARCHIVES < <(
    find "${OUTPUT_DIR%/}" -maxdepth 1 -type f \
      \( -name "teaminfo-backup-${MODE}-*.tar.gz" -o -name "teaminfo-backup-${MODE}-*.tar.gz.age" -o -name "teaminfo-backup-${MODE}-*.tar.gz.gpg" \) \
      -printf '%f\n' | sort -r
  )
  if [[ "${#MODE_ARCHIVES[@]}" -gt "$KEEP_COUNT" ]]; then
    for old_name in "${MODE_ARCHIVES[@]:$KEEP_COUNT}"; do
      old_path="${OUTPUT_DIR%/}/${old_name}"
      rm -f -- "$old_path" "${old_path}.sha256"
    done
  fi
fi

echo "Backup created: ${FINAL_ARCHIVE}"
echo "Checksum file:  ${FINAL_ARCHIVE}.sha256"
