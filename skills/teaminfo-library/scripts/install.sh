#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)

PYTHON_BIN=""
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1; then
    if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
      PYTHON_BIN=$candidate
      break
    fi
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  printf '%s\n' "ERROR: Python 3.9 or newer is required to run TeamInfo skill installer." >&2
  exit 2
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/install.py" "$@"
