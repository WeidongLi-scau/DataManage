#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/restore-check.sh --archive PATH [OPTIONS]

Non-destructively verify a DataManage (TeamInfo) backup archive created by scripts/backup.sh
inside an isolated temporary directory without modifying the live database or DATA_ROOT.

Options:
  --archive PATH       Path to teaminfo-backup-*.tar.gz (required, or positional arg)
  --mode MODE          auto | sqlite | postgres (default: auto, read from metadata.txt)
  --env-file PATH      Optional environment file (.env or .env.local)
  --compose-file PATH  Docker Compose file for pg_restore fallback (default: compose.yaml)
  --db-service NAME    Compose PostgreSQL service name (default: db)
  -h, --help           Show this help message
EOF
}

ARCHIVE=""
MODE="auto"
ENV_FILE=""
CLI_COMPOSE_FILE=""
CLI_DB_SERVICE=""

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
    --compose-file)
      CLI_COMPOSE_FILE="${2:?--compose-file requires a path}"
      shift 2
      ;;
    --db-service)
      CLI_DB_SERVICE="${2:?--db-service requires a name}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [[ -z "$ARCHIVE" ]]; then
        ARCHIVE="$1"
        shift
      else
        echo "Unexpected positional argument: $1" >&2
        usage >&2
        exit 2
      fi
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

if [[ -n "$ENV_FILE" ]]; then
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "Environment file not found: $ENV_FILE" >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

COMPOSE_FILE="${CLI_COMPOSE_FILE:-${COMPOSE_FILE:-compose.yaml}}"
DB_SERVICE="${CLI_DB_SERVICE:-${DB_SERVICE:-db}}"
COMPOSE_ARGS=(-f "$COMPOSE_FILE")
if [[ -n "$ENV_FILE" ]]; then
  COMPOSE_ARGS+=(--env-file "$ENV_FILE")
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
  local listing verbose_listing
  listing="$(tar -tzf "$tar_path")"
  while IFS= read -r entry; do
    [[ -z "$entry" ]] && continue
    if [[ "$entry" == /* || "$entry" == \\* || "$entry" == *\\* || "$entry" == ".." || "$entry" == ../* || "$entry" == */../* || "$entry" == */.. ]]; then
      echo "Unsafe path detected inside archive $tar_path: $entry" >&2
      exit 1
    fi
  done <<< "$listing"

  verbose_listing="$(tar -tvzf "$tar_path")"
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    local mode_field="${line%% *}"
    if [[ "$mode_field" != -* && "$mode_field" != d* ]]; then
      echo "Unsafe non-regular archive entry detected inside $tar_path: $line" >&2
      exit 1
    fi
  done <<< "$verbose_listing"
}

check_tar_safety "$ARCHIVE"

WORK_DIR="$(mktemp -d -- "${TMPDIR:-/tmp}/teaminfo-restore-check.XXXXXX")"
chmod 700 "$WORK_DIR"
trap 'rm -rf -- "$WORK_DIR"' EXIT

tar -C "$WORK_DIR" -xzf "$ARCHIVE"

BUNDLE_DIR=""
if [[ -f "$WORK_DIR/SHA256SUMS" ]]; then
  BUNDLE_DIR="$WORK_DIR"
else
  for candidate in "$WORK_DIR"/*; do
    if [[ -d "$candidate" && -f "$candidate/SHA256SUMS" ]]; then
      BUNDLE_DIR="$candidate"
      break
    fi
  done
fi

if [[ -z "$BUNDLE_DIR" || ! -f "$BUNDLE_DIR/metadata.txt" || ! -f "$BUNDLE_DIR/SHA256SUMS" ]]; then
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
  echo "Could not determine valid backup mode (got '${MODE:-<empty>}')." >&2
  exit 1
fi

if [[ "$MODE" == "sqlite" ]]; then
  DB_MEMBER="db.sqlite3"
else
  DB_MEMBER="db.dump"
fi

declare -A MANIFEST_FILES=()
while IFS= read -r sum_line; do
  [[ -z "$sum_line" ]] && continue
  sum_path="${sum_line#*  }"
  if [[ "$sum_path" == "$sum_line" ]]; then
    sum_path="${sum_line#* \*}"
  fi
  sum_path="${sum_path#./}"
  if [[ -z "$sum_path" || "$sum_path" == /* || "$sum_path" == *\\* || "$sum_path" == ".." || "$sum_path" == ../* || "$sum_path" == */../* || "$sum_path" == */.. ]]; then
    echo "Unsafe path in SHA256SUMS: $sum_line" >&2
    exit 1
  fi
  MANIFEST_FILES["$sum_path"]=1
done < "$BUNDLE_DIR/SHA256SUMS"

for required_member in "metadata.txt" "$DB_MEMBER" "files.tar.gz"; do
  if [[ -z "${MANIFEST_FILES[$required_member]:-}" ]]; then
    echo "SHA256SUMS missing required entry: $required_member" >&2
    exit 1
  fi
done

(
  cd "$BUNDLE_DIR"
  sha256sum -c SHA256SUMS >/dev/null
)

if [[ "$MODE" == "sqlite" ]]; then
  if ! command -v sqlite3 >/dev/null 2>&1; then
    echo "sqlite3 command is required to verify sqlite backup." >&2
    exit 1
  fi
  if [[ ! -s "$BUNDLE_DIR/db.sqlite3" ]]; then
    echo "Backup bundle does not contain a non-empty db.sqlite3." >&2
    exit 1
  fi
  INTEGRITY="$(sqlite3 "$BUNDLE_DIR/db.sqlite3" "PRAGMA integrity_check;")"
  if [[ "$INTEGRITY" != "ok" ]]; then
    echo "SQLite integrity_check failed: $INTEGRITY" >&2
    exit 1
  fi
  TABLE_COUNT="$(sqlite3 -readonly "$BUNDLE_DIR/db.sqlite3" "SELECT count(*) FROM sqlite_master;")"
  if [[ -z "$TABLE_COUNT" || "$TABLE_COUNT" -lt 1 ]]; then
    echo "SQLite database appears empty (sqlite_master count=$TABLE_COUNT)." >&2
    exit 1
  fi
else
  if [[ ! -s "$BUNDLE_DIR/db.dump" ]]; then
    echo "Backup bundle does not contain a non-empty db.dump." >&2
    exit 1
  fi
  TOC_OUTPUT=""
  if command -v pg_restore >/dev/null 2>&1; then
    TOC_OUTPUT="$(pg_restore --list "$BUNDLE_DIR/db.dump")"
  elif command -v docker >/dev/null 2>&1 && [[ -f "$COMPOSE_FILE" ]]; then
    TOC_OUTPUT="$(docker compose "${COMPOSE_ARGS[@]}" exec -T "$DB_SERVICE" pg_restore --list < "$BUNDLE_DIR/db.dump")"
  else
    echo "Neither local pg_restore nor docker compose ($COMPOSE_FILE) is available to verify db.dump." >&2
    exit 1
  fi
  if [[ -z "$TOC_OUTPUT" ]]; then
    echo "pg_restore --list produced an empty table of contents." >&2
    exit 1
  fi
fi

if [[ ! -f "$BUNDLE_DIR/files.tar.gz" ]]; then
  echo "Backup bundle does not contain files.tar.gz." >&2
  exit 1
fi
check_tar_safety "$BUNDLE_DIR/files.tar.gz"

MEDIA_STAGE="$WORK_DIR/media_stage"
mkdir -p "$MEDIA_STAGE"
tar -C "$MEDIA_STAGE" -xzf "$BUNDLE_DIR/files.tar.gz"
if [[ ! -d "$MEDIA_STAGE/files" ]]; then
  echo "Unexpected files.tar.gz layout: expected top-level 'files/' directory." >&2
  exit 1
fi

FILES_COUNT="$(find "$MEDIA_STAGE/files" -type f | wc -l | tr -d ' ')"

echo "Restore check PASSED: archive=${ARCHIVE} mode=${MODE} db_check=ok files_count=${FILES_COUNT}"
