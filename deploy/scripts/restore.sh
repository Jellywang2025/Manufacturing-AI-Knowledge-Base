#!/usr/bin/env bash
set -euo pipefail
# 与备份共用归档格式、校验和离线维护流程。
source "$(dirname -- "${BASH_SOURCE[0]}")/backup.sh"
backup_main restore "$@"
