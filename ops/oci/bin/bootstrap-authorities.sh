#!/usr/bin/env bash
set -euo pipefail

ROOT="${TWN_STOCK_DATA_ROOT:-/srv/twn-stock}"
IMPORT="${1:-${ROOT}/import}"
STAMP="bootstrap-$(date -u +%Y%m%dT%H%M%SZ)"
DB_SOURCE="${IMPORT}/chip_strategy.db"
SITE_SOURCE="${IMPORT}/dist"

test -f "${DB_SOURCE}"
test -f "${SITE_SOURCE}/static-api/_manifest.json"
sqlite3 "${DB_SOURCE}" 'PRAGMA wal_checkpoint(TRUNCATE);'
sqlite3 "${DB_SOURCE}" 'PRAGMA quick_check;' | grep -qx ok

python3 - "${SITE_SOURCE}/static-api/_manifest.json" <<'PY'
import json
import sys
manifest = json.load(open(sys.argv[1], encoding="utf-8"))
assert int(manifest.get("exported_stock_count") or 0) >= 1800
assert int(manifest.get("required_stock_asset_count") or 0) >= 4
by_url = {row.get("url"): row for row in manifest.get("urls") or []}
for url in (
    "/api/stocks/8358/kline?limit=360&tf=D",
    "/api/stocks/8358/kline?limit=200&tf=W",
    "/api/stocks/8358/kline?limit=120&tf=M",
    "/api/stocks/8358/analysis",
):
    row = by_url.get(url)
    assert row and row.get("source") == "computed" and not row.get("empty"), url
PY

DB_RELEASE="${ROOT}/db/releases/${STAMP}"
SITE_RELEASE="${ROOT}/site/releases/${STAMP}/dist"
install -d -o twnstock -g twnstock "${DB_RELEASE}" "${SITE_RELEASE}"
cp "${DB_SOURCE}" "${DB_RELEASE}/chip_strategy.db"
cp -a "${SITE_SOURCE}/." "${SITE_RELEASE}/"
chown -R twnstock:twnstock "${ROOT}/db/releases/${STAMP}" "${ROOT}/site/releases/${STAMP}"

ln -sfn "releases/${STAMP}" "${ROOT}/db/.current-new"
mv -Tf "${ROOT}/db/.current-new" "${ROOT}/db/current"
ln -sfn "releases/${STAMP}/dist" "${ROOT}/site/.current-new"
mv -Tf "${ROOT}/site/.current-new" "${ROOT}/site/current"

systemctl enable --now twn-stock-release-sync.timer twn-stock-market-close.timer \
  twn-stock-mainforce.timer twn-stock-full.timer twn-stock-etf.timer \
  twn-stock-kline-backfill.timer twn-stock-mainforce-backfill.timer \
  twn-stock-backup.timer twn-stock-verify.timer

echo "Bootstrapped database and site authorities at ${STAMP}"
