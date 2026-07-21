#!/usr/bin/env bash
set -euo pipefail

STAGE="${1:?stage is required}"
test -r /etc/twn-stock/pipeline.env
set -a
# shellcheck disable=SC1091
source /etc/twn-stock/pipeline.env
set +a

case "${TWN_STOCK_PUBLISH:-}" in
  none|shadow|production) ;;
  *)
    echo "TWN_STOCK_PUBLISH must be explicitly set to none, shadow, or production" >&2
    exit 2
    ;;
esac

if [ "${STAGE}" != verify ] && [ "${TWN_STOCK_PUBLISH}" != none ]; then
  : "${CLOUDFLARE_API_TOKEN:?Cloudflare API token is required for publishing}"
  : "${CLOUDFLARE_ACCOUNT_ID:?Cloudflare account ID is required for publishing}"
fi

case "${STAGE}" in
  market-close|mainforce|full|etf|kline-backfill|mainforce-backfill)
    exec /opt/twn-stock/runtime/venv/bin/python \
      /opt/twn-stock/current/scripts/ops/oci_pipeline.py run "${STAGE}" \
      --publish "${TWN_STOCK_PUBLISH}"
    ;;
  verify)
    exec /opt/twn-stock/runtime/venv/bin/python \
      /opt/twn-stock/current/scripts/ops/oci_pipeline.py verify --required-stage auto
    ;;
  *)
    echo "Unknown stage: ${STAGE}" >&2
    exit 2
    ;;
esac
