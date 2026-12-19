#!/usr/bin/env bash
set -euo pipefail
umask 077

backup_main() {
  local action="$1" deploy_dir candidate interpreter=''
  local -a candidates=(python3 python)
  shift
  deploy_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
  if [[ -n "${BACKUP_PYTHON:-}" ]]; then
    candidates=("$BACKUP_PYTHON")
  fi
  for candidate in "${candidates[@]}"; do
    if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1; then
      interpreter="$candidate"
      break
    fi
  done
  if [[ -z "$interpreter" ]]; then
    if [[ -n "${BACKUP_PYTHON:-}" ]]; then
      printf '%s\n' 'BACKUP_PYTHON 指定的程序不可用或低于 Python 3.12。' >&2
    else
      printf '%s\n' 'python3 和 python 均不可用或低于 Python 3.12，可通过 BACKUP_PYTHON 指定。' >&2
    fi
    return 1
  fi
  "$interpreter" -X utf8 "$deploy_dir/scripts/backup_restore.py" "$action" "$deploy_dir" "$@"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  backup_main backup "$@"
fi
