#!/usr/bin/env bash
set -euo pipefail

if [ -r /etc/twn-stock/pipeline.env ]; then
  set -a
  # shellcheck disable=SC1091
  source /etc/twn-stock/pipeline.env
  set +a
fi

ROOT="${TWN_STOCK_DATA_ROOT:-/srv/twn-stock}"
mountpoint -q "${ROOT}"
test -f "${ROOT}/.twn-stock-data-volume"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="${ROOT}/backup/${STAMP}"
PARTIAL="${ROOT}/backup/.partial-${STAMP}-$$"
rm -rf "${PARTIAL}"
mkdir -p "${PARTIAL}"
cleanup_partial() {
  rm -rf -- "${PARTIAL}"
}
trap cleanup_partial EXIT

# The coordinator acquires the pipeline lock itself.  Do not hold an outer
# flock here or the nested verification would self-deadlock.
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_pipeline.py verify --required-stage none

# Reacquire the same lock once, only for the immutable DB/site snapshot.  A
# writer that wins the race after verify can only expose another promoted,
# already-validated authority.
exec 9>"${ROOT}/state/pipeline.lock"
flock 9
sqlite3 "${ROOT}/db/current/chip_strategy.db" ".backup '${PARTIAL}/chip_strategy.db'"
tar -C "${ROOT}/site/current" -czf "${PARTIAL}/site.tar.gz" .
flock -u 9
exec 9>&-

sqlite3 "${PARTIAL}/chip_strategy.db" 'PRAGMA quick_check;' | grep -qx ok
zstd -T0 --rm "${PARTIAL}/chip_strategy.db"
(
  cd "${PARTIAL}"
  sha256sum chip_strategy.db.zst site.tar.gz >SHA256SUMS
  sha256sum -c SHA256SUMS
)
mv -T "${PARTIAL}" "${OUT}"
trap - EXIT

# Accept the backup only after isolated DB/site restore and full contract QA.
if ! TWN_STOCK_BACKUP_RELEASE="${OUT}" /usr/local/sbin/twn-stock-verify-backup; then
  rm -rf -- "${OUT}"
  exit 1
fi

find "${ROOT}/backup" -mindepth 1 -maxdepth 1 -type d -mtime +7 -exec rm -rf -- {} +

if [ -n "${RCLONE_CONFIG_R2_ACCESS_KEY_ID:-}" ] && [ -n "${R2_BUCKET:-}" ]; then
  rclone copy "${OUT}" "r2:${R2_BUCKET}/daily/${STAMP}" --immutable
fi
