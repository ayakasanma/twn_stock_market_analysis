#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ] || [ "$(id -un)" != twnstock ]; then
  echo "run-stage requires one stage (plus an optional acceptance mode) and must run as twnstock" >&2
  exit 2
fi
STAGE="${1:?stage is required}"
if [ "$#" -eq 2 ] && [ "${STAGE}" != acceptance ]; then
  echo "only acceptance accepts a second mode argument" >&2
  exit 2
fi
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

if [ "${STAGE}" != verify ] && [ "${STAGE}" != acceptance ] && [ "${TWN_STOCK_PUBLISH}" != none ]; then
  : "${CLOUDFLARE_API_TOKEN:?Cloudflare API token is required for publishing}"
  : "${CLOUDFLARE_ACCOUNT_ID:?Cloudflare account ID is required for publishing}"
fi

case "${STAGE}" in
  market-close|mainforce|full|etf|kline-backfill|mainforce-backfill)
    exec /opt/twn-stock/runtime/venv/bin/python \
      /opt/twn-stock/current/scripts/ops/oci_pipeline.py run "${STAGE}" \
      --publish "${TWN_STOCK_PUBLISH}"
    ;;
  cutover)
    if [ "${TWN_STOCK_PUBLISH}" != shadow ]; then
      echo "cutover requires the persistent publish mode to remain shadow" >&2
      exit 2
    fi
    exec /opt/twn-stock/runtime/venv/bin/python \
      /opt/twn-stock/current/scripts/ops/oci_pipeline.py run full \
      --publish production
    ;;
  verify)
    /opt/twn-stock/runtime/venv/bin/python \
      /opt/twn-stock/current/scripts/ops/oci_pipeline.py verify --required-stage auto
    if [ "${TWN_STOCK_PUBLISH}" = shadow ] && [ "$(TZ=Asia/Taipei date +%H)" = 23 ]; then
      exec /opt/twn-stock/runtime/venv/bin/python \
        /opt/twn-stock/current/scripts/ops/oci_shadow_acceptance.py collect
    fi
    ;;
  acceptance)
    MODE="${2:-collect}"
    case "${MODE}" in
      collect|require-ready) ;;
      *) echo "acceptance mode must be collect or require-ready" >&2; exit 2 ;;
    esac
    exec /opt/twn-stock/runtime/venv/bin/python \
      /opt/twn-stock/current/scripts/ops/oci_shadow_acceptance.py "${MODE}"
    ;;
  *)
    echo "Unknown stage: ${STAGE}" >&2
    exit 2
    ;;
esac
