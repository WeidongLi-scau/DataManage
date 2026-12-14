#!/usr/bin/env bash
# Shared archive verification and safe environment helpers sourced by
# scripts/backup.sh, scripts/restore.sh, and scripts/restore-check.sh.

TAR_SAFETY_LISTING=""
TAR_SAFETY_VERBOSE=""

BUNDLE_RAW_PREFIX=""
BUNDLE_REL_PREFIX=""
# Shared output globals read by sourcing scripts (restore.sh, restore-check.sh).
# shellcheck disable=SC2034
BUNDLE_STRIP_COMPONENTS=0
META_TAR_ENTRY=""
# shellcheck disable=SC2034
SUMS_TAR_ENTRY=""
DB_SQLITE_TAR_ENTRY=""
DB_DUMP_TAR_ENTRY=""

# shellcheck disable=SC2034
FILES_TAR_ARG=""
# shellcheck disable=SC2034
FILES_STRIP_COMPONENTS=0
# shellcheck disable=SC2034
DECRYPTED_ARCHIVE_PATH=""

load_env_file_safe() {
  local env_file="$1"
  if [[ ! -f "$env_file" ]]; then
    echo "Environment file not found: $env_file" >&2
    exit 1
  fi

  local raw_line trimmed key val val_trimmed
  while IFS= read -r raw_line || [[ -n "$raw_line" ]]; do
    raw_line="${raw_line%$'\r'}"
    trimmed="${raw_line#"${raw_line%%[![:space:]]*}"}"
    [[ -z "$trimmed" || "$trimmed" == \#* ]] && continue

    if [[ "$trimmed" == export[[:space:]]* ]]; then
      trimmed="${trimmed#export}"
      trimmed="${trimmed#"${trimmed%%[![:space:]]*}"}"
    fi

    if [[ "$trimmed" != *=* ]]; then
      echo "Malformed line in environment file $env_file: $raw_line" >&2
      exit 1
    fi

    key="${trimmed%%=*}"
    key="${key%"${key##*[![:space:]]}"}"
    if [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
      echo "Invalid variable name in environment file $env_file: $key" >&2
      exit 1
    fi

    val="${trimmed#*=}"
    val_trimmed="${val#"${val%%[![:space:]]*}"}"
    val_trimmed="${val_trimmed%"${val_trimmed##*[![:space:]]}"}"

    if [[ "${#val_trimmed}" -ge 2 && "$val_trimmed" == \"*\" ]]; then
      val="${val_trimmed:1:${#val_trimmed}-2}"
      val="${val//\\\"/\"}"
      val="${val//\\\\/\\}"
    elif [[ "${#val_trimmed}" -ge 2 && "$val_trimmed" == \'*\' ]]; then
      val="${val_trimmed:1:${#val_trimmed}-2}"
    else
      val="$val_trimmed"
    fi

    export "${key}=${val}"
  done < "$env_file"
}

verify_archive_sidecar_sha256() {
  local archive="$1"
  if [[ -f "${archive}.sha256" ]]; then
    local expected_sha actual_sha
    expected_sha="$(awk 'NR==1 {print $1}' "${archive}.sha256")"
    actual_sha="$(sha256sum "$archive" | awk '{print $1}')"
    if [[ -z "$expected_sha" || "$expected_sha" != "$actual_sha" ]]; then
      echo "Archive SHA-256 verification failed against ${archive}.sha256" >&2
      exit 1
    fi
  fi
}

check_tar_safety() {
  local tar_path="$1"
  local compression="${2:-gz}"
  local -a list_flags verbose_flags
  case "$compression" in
    gz)
      list_flags=(-tzf)
      verbose_flags=(-tvzf)
      ;;
    raw)
      list_flags=(-tf)
      verbose_flags=(-tvf)
      ;;
    *)
      echo "Unsupported tar compression mode: $compression" >&2
      exit 1
      ;;
  esac

  TAR_SAFETY_LISTING="$(tar "${list_flags[@]}" "$tar_path")"
  local entry
  while IFS= read -r entry; do
    [[ -z "$entry" ]] && continue
    if [[ "$entry" == /* || "$entry" == \\* || "$entry" == *\\* || "$entry" == ".." || "$entry" == ../* || "$entry" == */../* || "$entry" == */.. ]]; then
      echo "Unsafe path detected inside archive $tar_path: $entry" >&2
      exit 1
    fi
  done <<< "$TAR_SAFETY_LISTING"

  TAR_SAFETY_VERBOSE="$(tar "${verbose_flags[@]}" "$tar_path")"
  local line mode_field
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    mode_field="${line%% *}"
    if [[ "$mode_field" != -* && "$mode_field" != d* ]]; then
      echo "Unsafe non-regular archive entry detected inside $tar_path: $line" >&2
      exit 1
    fi
  done <<< "$TAR_SAFETY_VERBOSE"
}

# Populates BUNDLE_* / SUMS_TAR_ENTRY / META_TAR_ENTRY / DB_* globals for callers.
# shellcheck disable=SC2034
discover_bundle_layout() {
  BUNDLE_RAW_PREFIX=""
  BUNDLE_REL_PREFIX=""
  BUNDLE_STRIP_COMPONENTS=0
  META_TAR_ENTRY=""
  SUMS_TAR_ENTRY=""
  DB_SQLITE_TAR_ENTRY=""
  DB_DUMP_TAR_ENTRY=""

  local entry clean norm prefix
  local depth1_sums="" depth1_raw=""
  local depth2_sums="" depth2_raw="" depth2_rel=""
  local -a depth2_prefixes=()

  while IFS= read -r entry; do
    [[ -z "$entry" ]] && continue
    clean="${entry%/}"
    if [[ "$clean" == "SHA256SUMS" ]]; then
      depth1_sums="$entry"
      depth1_raw=""
    elif [[ "$clean" == "./SHA256SUMS" ]]; then
      depth1_sums="$entry"
      depth1_raw="."
    else
      norm="${clean#./}"
      if [[ "$norm" == */SHA256SUMS ]]; then
        prefix="${norm%/SHA256SUMS}"
        if [[ -n "$prefix" && "$prefix" != */* && "$prefix" != "files" ]]; then
          depth2_sums="$entry"
          depth2_rel="$prefix"
          if [[ "$clean" == ./* ]]; then
            depth2_raw="./${prefix}"
          else
            depth2_raw="$prefix"
          fi
          depth2_prefixes+=("$prefix")
        fi
      fi
    fi
  done <<< "$TAR_SAFETY_LISTING"

  if [[ -n "$depth1_sums" ]]; then
    SUMS_TAR_ENTRY="$depth1_sums"
    BUNDLE_RAW_PREFIX="$depth1_raw"
    BUNDLE_REL_PREFIX=""
    if [[ "$BUNDLE_RAW_PREFIX" == "." ]]; then
      BUNDLE_STRIP_COMPONENTS=1
    else
      BUNDLE_STRIP_COMPONENTS=0
    fi
  elif [[ -n "$depth2_sums" ]]; then
    if [[ "${#depth2_prefixes[@]}" -gt 1 ]]; then
      echo "Invalid backup bundle: multiple top-level SHA256SUMS entries found" >&2
      exit 1
    fi
    SUMS_TAR_ENTRY="$depth2_sums"
    BUNDLE_RAW_PREFIX="$depth2_raw"
    BUNDLE_REL_PREFIX="$depth2_rel"
    if [[ "$BUNDLE_RAW_PREFIX" == ./* ]]; then
      BUNDLE_STRIP_COMPONENTS=2
    else
      BUNDLE_STRIP_COMPONENTS=1
    fi
  else
    echo "Invalid backup bundle: missing SHA256SUMS or metadata.txt" >&2
    exit 1
  fi

  local expected_meta expected_sqlite expected_dump
  if [[ -n "$BUNDLE_REL_PREFIX" ]]; then
    expected_meta="${BUNDLE_REL_PREFIX}/metadata.txt"
    expected_sqlite="${BUNDLE_REL_PREFIX}/db.sqlite3"
    expected_dump="${BUNDLE_REL_PREFIX}/db.dump"
  else
    expected_meta="metadata.txt"
    expected_sqlite="db.sqlite3"
    expected_dump="db.dump"
  fi

  while IFS= read -r entry; do
    [[ -z "$entry" ]] && continue
    clean="${entry%/}"
    norm="${clean#./}"
    if [[ "$norm" == "$expected_meta" && -z "$META_TAR_ENTRY" ]]; then
      META_TAR_ENTRY="$entry"
    elif [[ "$norm" == "$expected_sqlite" && -z "$DB_SQLITE_TAR_ENTRY" ]]; then
      DB_SQLITE_TAR_ENTRY="$entry"
    elif [[ "$norm" == "$expected_dump" && -z "$DB_DUMP_TAR_ENTRY" ]]; then
      DB_DUMP_TAR_ENTRY="$entry"
    fi
  done <<< "$TAR_SAFETY_LISTING"

  if [[ -z "$META_TAR_ENTRY" ]]; then
    echo "Invalid backup bundle: missing SHA256SUMS or metadata.txt" >&2
    exit 1
  fi
}

find_bundle_member_tar_entry() {
  local member_name="$1"
  local expected
  if [[ -n "$BUNDLE_REL_PREFIX" ]]; then
    expected="${BUNDLE_REL_PREFIX}/${member_name}"
  else
    expected="$member_name"
  fi
  local entry clean norm
  while IFS= read -r entry; do
    [[ -z "$entry" ]] && continue
    clean="${entry%/}"
    norm="${clean#./}"
    if [[ "$norm" == "$expected" ]]; then
      printf '%s\n' "$entry"
      return 0
    fi
  done <<< "$TAR_SAFETY_LISTING"
  return 1
}

tar_has_files_subtree() {
  local prefix="${1:-}"
  local expected_dir
  if [[ -n "$prefix" ]]; then
    expected_dir="${prefix}/files"
  else
    expected_dir="files"
  fi
  local entry clean norm
  while IFS= read -r entry; do
    [[ -z "$entry" ]] && continue
    clean="${entry%/}"
    norm="${clean#./}"
    if [[ "$norm" == "$expected_dir" || "$norm" == "${expected_dir}/"* ]]; then
      return 0
    fi
  done <<< "$TAR_SAFETY_LISTING"
  return 1
}

# Populates FILES_TAR_ARG and FILES_STRIP_COMPONENTS globals for restore.sh.
# shellcheck disable=SC2034
find_files_subtree_arg() {
  local prefix="${1:-}"
  local expected_dir
  if [[ -n "$prefix" ]]; then
    expected_dir="${prefix}/files"
  else
    expected_dir="files"
  fi
  FILES_TAR_ARG=""
  FILES_STRIP_COMPONENTS=0
  local entry clean norm
  while IFS= read -r entry; do
    [[ -z "$entry" ]] && continue
    clean="${entry%/}"
    norm="${clean#./}"
    if [[ "$norm" == "$expected_dir" || "$norm" == "${expected_dir}/"* ]]; then
      if [[ "$clean" == ./* ]]; then
        FILES_TAR_ARG="./${expected_dir}"
        if [[ -n "$prefix" ]]; then
          FILES_STRIP_COMPONENTS=2
        else
          FILES_STRIP_COMPONENTS=1
        fi
      else
        FILES_TAR_ARG="${expected_dir}"
        if [[ -n "$prefix" ]]; then
          FILES_STRIP_COMPONENTS=1
        else
          FILES_STRIP_COMPONENTS=0
        fi
      fi
      return 0
    fi
  done <<< "$TAR_SAFETY_LISTING"
  return 1
}

count_tar_files_regular() {
  local prefix="${1:-}"
  local expected_prefix
  if [[ -n "$prefix" ]]; then
    expected_prefix="${prefix}/files/"
  else
    expected_prefix="files/"
  fi
  local -a entries verbose_lines
  mapfile -t entries <<< "$TAR_SAFETY_LISTING"
  mapfile -t verbose_lines <<< "$TAR_SAFETY_VERBOSE"
  local count=0 i entry vline mode_field norm
  for ((i = 0; i < ${#entries[@]}; i++)); do
    entry="${entries[$i]}"
    vline="${verbose_lines[$i]:-}"
    [[ -z "$entry" || -z "$vline" ]] && continue
    mode_field="${vline%% *}"
    if [[ "$mode_field" == -* ]]; then
      norm="${entry#./}"
      if [[ "$norm" == "${expected_prefix}"* ]]; then
        count=$((count + 1))
      fi
    fi
  done
  printf '%s\n' "$count"
}

verify_bundle_manifest() {
  local bundle_dir="$1"
  local db_member="$2"
  local media_member="${3:-}"
  local archive_format="${4:-2}"
  local media_stage_dir="${5:-}"
  local archive_prefix="${6:-}"

  if [[ ! -f "$bundle_dir/metadata.txt" || ! -f "$bundle_dir/SHA256SUMS" ]]; then
    echo "Invalid backup bundle: missing SHA256SUMS or metadata.txt" >&2
    exit 1
  fi

  declare -A MANIFEST_FILES=()
  local -a bundle_sum_lines=()
  local -a media_sum_lines=()
  local sum_line sum_path
  while IFS= read -r sum_line; do
    [[ -z "$sum_line" ]] && continue
    sum_path="${sum_line#*  }"
    if [[ "$sum_path" == "$sum_line" ]]; then
      sum_path="${sum_line#* \*}"
    fi
    if [[ "$sum_path" == "$sum_line" ]]; then
      echo "Malformed line in SHA256SUMS: $sum_line" >&2
      exit 1
    fi
    sum_path="${sum_path#./}"
    if [[ -z "$sum_path" || "$sum_path" == /* || "$sum_path" == \\* || "$sum_path" == *\\* || "$sum_path" == ".." || "$sum_path" == ../* || "$sum_path" == */../* || "$sum_path" == */.. ]]; then
      echo "Unsafe path in SHA256SUMS: $sum_line" >&2
      exit 1
    fi
    MANIFEST_FILES["$sum_path"]=1
    if [[ -n "$media_stage_dir" && -n "$media_member" && "$sum_path" == "$media_member" ]]; then
      media_sum_lines+=("$sum_line")
    else
      bundle_sum_lines+=("$sum_line")
    fi
  done < "$bundle_dir/SHA256SUMS"

  local -a required_members=("metadata.txt" "$db_member")
  if [[ "$archive_format" == "1" || "$archive_format" == "2" ]]; then
    if [[ -z "$media_member" ]]; then
      echo "Media member name is required for format=${archive_format}" >&2
      exit 1
    fi
    required_members+=("$media_member")
  fi

  local required_member
  for required_member in "${required_members[@]}"; do
    if [[ -z "${MANIFEST_FILES[$required_member]:-}" ]]; then
      echo "SHA256SUMS missing required entry: $required_member" >&2
      exit 1
    fi
  done

  if [[ "$archive_format" == "3" ]]; then
    if ! tar_has_files_subtree "$archive_prefix"; then
      echo "Backup bundle format=3 is missing files/ entries in archive." >&2
      exit 1
    fi
  fi

  if [[ -n "$media_stage_dir" && -n "$media_member" ]]; then
    if [[ "${#bundle_sum_lines[@]}" -gt 0 ]]; then
      (
        cd "$bundle_dir" || exit 1
        printf '%s\n' "${bundle_sum_lines[@]}" | sha256sum -c - >/dev/null
      )
    fi
    if [[ "${#media_sum_lines[@]}" -gt 0 ]]; then
      (
        cd "$media_stage_dir" || exit 1
        printf '%s\n' "${media_sum_lines[@]}" | sha256sum -c - >/dev/null
      )
    fi
  else
    (
      cd "$bundle_dir" || exit 1
      sha256sum -c SHA256SUMS >/dev/null
    )
  fi
}

# Populates DECRYPTED_ARCHIVE_PATH global for restore.sh / restore-check.sh.
# shellcheck disable=SC2034
decrypt_archive_if_needed() {
  local archive="$1"
  local decrypt_mode="${2:-auto}"
  local decrypt_requested="${3:-0}"
  local identity_file="${4:-}"
  local work_dir="$5"

  local tool=""
  case "$decrypt_mode" in
    none)
      DECRYPTED_ARCHIVE_PATH="$archive"
      return 0
      ;;
    age|gpg)
      tool="$decrypt_mode"
      ;;
    auto)
      if [[ "$archive" == *.age ]]; then
        tool="age"
      elif [[ "$archive" == *.gpg ]]; then
        tool="gpg"
      elif [[ "$decrypt_requested" == "1" ]]; then
        echo "Cannot auto-detect decryption format for archive '$archive'; specify --decrypt age|gpg." >&2
        exit 2
      else
        DECRYPTED_ARCHIVE_PATH="$archive"
        return 0
      fi
      ;;
    *)
      echo "Invalid --decrypt mode '$decrypt_mode' (expected auto, age, gpg, or none)." >&2
      exit 2
      ;;
  esac

  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "${tool} command is required to decrypt $archive." >&2
    exit 1
  fi
  if [[ -n "$identity_file" && ! -f "$identity_file" ]]; then
    echo "Identity file not found: $identity_file" >&2
    exit 1
  fi

  local out_tar="${work_dir%/}/decrypted-bundle.tar.gz"
  umask 077
  if [[ "$tool" == "age" ]]; then
    if [[ -n "$identity_file" ]]; then
      age -d -i "$identity_file" -o "$out_tar" "$archive"
    else
      age -d -o "$out_tar" "$archive"
    fi
  else
    if [[ -n "$identity_file" ]]; then
      local gpg_home="${work_dir%/}/gnupg_home"
      mkdir -p "$gpg_home"
      chmod 700 "$gpg_home"
      if grep -q "BEGIN PGP PRIVATE KEY" "$identity_file" 2>/dev/null || gpg --homedir "$gpg_home" --batch --import "$identity_file" >/dev/null 2>&1; then
        gpg --homedir "$gpg_home" --batch --yes -d -o "$out_tar" "$archive"
      else
        gpg --batch --yes --pinentry-mode loopback --passphrase-file "$identity_file" -d -o "$out_tar" "$archive"
      fi
    else
      gpg --batch --yes -d -o "$out_tar" "$archive"
    fi
  fi

  chmod 600 "$out_tar"
  DECRYPTED_ARCHIVE_PATH="$out_tar"
}
