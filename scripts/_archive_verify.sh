#!/usr/bin/env bash
# Shared archive verification helpers sourced by scripts/restore.sh and scripts/restore-check.sh.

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

  local listing verbose_listing
  listing="$(tar "${list_flags[@]}" "$tar_path")"
  while IFS= read -r entry; do
    [[ -z "$entry" ]] && continue
    if [[ "$entry" == /* || "$entry" == \\* || "$entry" == *\\* || "$entry" == ".." || "$entry" == ../* || "$entry" == */../* || "$entry" == */.. ]]; then
      echo "Unsafe path detected inside archive $tar_path: $entry" >&2
      exit 1
    fi
  done <<< "$listing"

  verbose_listing="$(tar "${verbose_flags[@]}" "$tar_path")"
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    local mode_field="${line%% *}"
    if [[ "$mode_field" != -* && "$mode_field" != d* ]]; then
      echo "Unsafe non-regular archive entry detected inside $tar_path: $line" >&2
      exit 1
    fi
  done <<< "$verbose_listing"
}

verify_bundle_manifest() {
  local bundle_dir="$1"
  local db_member="$2"
  local media_member="$3"

  if [[ ! -f "$bundle_dir/metadata.txt" || ! -f "$bundle_dir/SHA256SUMS" ]]; then
    echo "Invalid backup bundle: missing SHA256SUMS or metadata.txt" >&2
    exit 1
  fi

  declare -A MANIFEST_FILES=()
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
  done < "$bundle_dir/SHA256SUMS"

  local required_member
  for required_member in "metadata.txt" "$db_member" "$media_member"; do
    if [[ -z "${MANIFEST_FILES[$required_member]:-}" ]]; then
      echo "SHA256SUMS missing required entry: $required_member" >&2
      exit 1
    fi
  done

  (
    cd "$bundle_dir" || exit 1
    sha256sum -c SHA256SUMS >/dev/null
  )
}
