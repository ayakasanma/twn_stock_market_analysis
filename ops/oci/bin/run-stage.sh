#!/usr/bin/env bash
set -euo pipefail

STAGE="${1:?stage is required}"
if [ -r /etc/twn-stock/pipeline.env ]; then
  set -a
  # shellcheck disable=SC1091
  source /etc/twn-stock/pipeline.env
  set +a
fi

case "${STAGE}" in
  market-close|mainforce|full|etf|kline-backfill|mainforce-backfill)
    exec /opt/twn-stock/runtime/venv/bin/python \
      /opt/twn-stock/current/scripts/ops/oci_pipeline.py run "${STAGE}" \
      --publish "${TWN_STOCK_PUBLISH:-shadow}"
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
