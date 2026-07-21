#!/usr/bin/env bash
set -euo pipefail

if [ -r /etc/twn-stock/pipeline.env ]; then
  set -a
  # shellcheck disable=SC1091
  source /etc/twn-stock/pipeline.env
  set +a
fi

ROOT="${TWN_STOCK_DATA_ROOT:-/srv/twn-stock}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="${ROOT}/backup/${STAMP}"
mkdir -p "${OUT}"
sqlite3 "${ROOT}/db/current/chip_strategy.db" ".backup '${OUT}/chip_strategy.db'"
sqlite3 "${OUT}/chip_strategy.db" 'PRAGMA quick_check;' | grep -qx ok
tar -C "${ROOT}/site/current" -czf "${OUT}/site.tar.gz" .
zstd -T0 --rm "${OUT}/chip_strategy.db"
sha256sum "${OUT}"/* > "${OUT}/SHA256SUMS"

find "${ROOT}/backup" -mindepth 1 -maxdepth 1 -type d -mtime +7 -exec rm -rf -- {} +

if [ -n "${RCLONE_CONFIG_R2_ACCESS_KEY_ID:-}" ] && [ -n "${R2_BUCKET:-}" ]; then
  rclone copy "${OUT}" "r2:${R2_BUCKET}/daily/${STAMP}" --immutable
fi
