#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 0 ] || [ "$(id -u)" -ne 0 ]; then
  echo "bootstrap-authorities accepts no arguments and must run as root" >&2
  exit 2
fi

ROOT="/srv/twn-stock"
IMPORT="/var/lib/twn-stock-bootstrap/import"
MARKER="${ROOT}/state/bootstrap-complete"
STAMP="bootstrap-$(date -u +%Y%m%dT%H%M%SZ)"
DB_SOURCE="${IMPORT}/chip_strategy.db"
SITE_SOURCE="${IMPORT}/dist"
PIPELINE_SOURCE="${IMPORT}/pipeline.env"
SECRETS_SOURCE="${IMPORT}/secrets.env"
LOCK="${ROOT}/state/pipeline.lock"
TIMERS=(
  twn-stock-release-sync.timer
  twn-stock-market-close.timer
  twn-stock-mainforce.timer
  twn-stock-full.timer
  twn-stock-etf.timer
  twn-stock-kline-backfill.timer
  twn-stock-mainforce-backfill.timer
  twn-stock-backup.timer
  twn-stock-verify.timer
)

mountpoint -q "${ROOT}"
test -f "${ROOT}/.twn-stock-data-volume"
test ! -e "${MARKER}"
test -f "${DB_SOURCE}"
test ! -L "${DB_SOURCE}"
test -f "${SITE_SOURCE}/static-api/_manifest.json"
test -f "${PIPELINE_SOURCE}"
test -f "${SECRETS_SOURCE}"

# Both files were staged by an unprivileged runner.  Parse a closed whitelist
# before installing them; never source runner-controlled text as root.
python3 - "${PIPELINE_SOURCE}" "${SECRETS_SOURCE}" <<'PY'
import shlex
import sys
from pathlib import Path

expected_public = {
    "CLOUDFLARE_PAGES_PROJECT": "twn-stock-market-analysis",
    "CLOUDFLARE_SHADOW_BRANCH": "oracle-shadow",
    "CLOUDFLARE_SHADOW_URL": "https://oracle-shadow.twn-stock-market-analysis.pages.dev",
    "CLOUDFLARE_PRODUCTION_URL": "https://twn-stock-market-analysis.pages.dev",
    "TWN_STOCK_PUBLISH": "shadow",
    "TWN_STOCK_BROWSER_SMOKE": "true",
    "TWN_STOCK_MIN_FREE_GB": "8",
    "PLAYWRIGHT_BROWSERS_PATH": "/opt/twn-stock/runtime/playwright",
    "SCHEDULER_ENABLED": "false",
    "AUTO_BOOTSTRAP_ETF_ON_START": "false",
    "DATA_REFRESH_BOOTSTRAP_LIMIT": "0",
    "DATA_REFRESH_BOOTSTRAP_BARS": "1280",
    "DATA_REFRESH_MAX_WORKERS": "4",
    "DATA_REFRESH_MAINFORCE_LIMIT": "0",
    "DATA_REFRESH_MAINFORCE_MIN_VOLUME": "0",
    "DATA_REFRESH_MAINFORCE_HISTORY_DAYS": "60",
    "DATA_REFRESH_MAINFORCE_MIN_HISTORY_DAYS": "60",
    "DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT": "0",
}
allowed_secrets = {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "FINMIND_TOKEN"}

def parse_environment(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise SystemExit(f"invalid environment line {path}:{number}")
        key, encoded = line.split("=", 1)
        if not key or key in values or not key.replace("_", "").isalnum():
            raise SystemExit(f"invalid or duplicate environment key {path}:{number}")
        decoded = shlex.split(encoded, posix=True)
        if len(decoded) != 1:
            raise SystemExit(f"invalid environment value {path}:{number}")
        values[key] = decoded[0]
    return values

public = parse_environment(Path(sys.argv[1]))
secrets = parse_environment(Path(sys.argv[2]))
if public != expected_public:
    raise SystemExit("bootstrap public environment does not match the closed production whitelist")
if set(secrets) != allowed_secrets:
    raise SystemExit("bootstrap secret environment contains missing or unexpected keys")
if not secrets["CLOUDFLARE_API_TOKEN"] or not secrets["CLOUDFLARE_ACCOUNT_ID"]:
    raise SystemExit("Cloudflare bootstrap credentials are empty")
PY

# A retry after an interrupted bootstrap must not race a Persistent timer.
systemctl disable --now "${TIMERS[@]}"

# Install non-secret controls separately from credentials.  The GitHub runner
# may read publish mode for cache namespace selection, but it must never be
# able to read Cloudflare, FinMind, R2, or SMTP credentials.
install -o root -g twnstock -m 0640 "${PIPELINE_SOURCE}" /etc/twn-stock/pipeline.env
install -o root -g root -m 0600 "${SECRETS_SOURCE}" /etc/twn-stock/secrets.env
rm -f "${PIPELINE_SOURCE}" "${SECRETS_SOURCE}"

# Static cache archives are expected to be regular files/directories only.
# Reject links before the root validator opens any runner-controlled path.
if find "${SITE_SOURCE}" -type l -print -quit | grep -q .; then
  echo "bootstrap Pages snapshot may not contain symbolic links" >&2
  exit 1
fi

# Validate the candidate files themselves, including every production-wide
# static contract, before either authority symlink can move.  Hold the shared
# authority lock so a cache mirror cannot observe an interrupted bootstrap.
exec 9>"${LOCK}"
flock 9
(
  cd /opt/twn-stock/current
  /opt/twn-stock/runtime/venv/bin/python - "${DB_SOURCE}" "${SITE_SOURCE}" <<'PY'
import json
import sys
from pathlib import Path

from scripts.ops.oci_pipeline import validate_database, validate_site_directory

database = Path(sys.argv[1])
site = Path(sys.argv[2])
validate_database(database)
contract = validate_site_directory(site, expected_session=None, deployment_kind="rollback")
print(json.dumps(contract, ensure_ascii=False, indent=2))
PY
)

DB_RELEASE="${ROOT}/db/releases/${STAMP}"
SITE_RELEASE="${ROOT}/site/releases/${STAMP}/dist"
install -d -o twnstock -g twnstock -m 0750 "${DB_RELEASE}" "${SITE_RELEASE}"
cp "${DB_SOURCE}" "${DB_RELEASE}/chip_strategy.db"
cp -a "${SITE_SOURCE}/." "${SITE_RELEASE}/"
chown -R twnstock:twnstock "${ROOT}/db/releases/${STAMP}" "${ROOT}/site/releases/${STAMP}"
chmod 0640 "${DB_RELEASE}/chip_strategy.db"
chmod -R u=rwX,g=rX,o= "${ROOT}/site/releases/${STAMP}"

ln -sfn "releases/${STAMP}" "${ROOT}/db/.current-new"
mv -Tf "${ROOT}/db/.current-new" "${ROOT}/db/current"
ln -sfn "releases/${STAMP}/dist" "${ROOT}/site/.current-new"
mv -Tf "${ROOT}/site/.current-new" "${ROOT}/site/current"
flock -u 9
exec 9>&-

# Verify the activated symlinks before Persistent timers are enabled.  This
# command owns the only pipeline flock while it runs, avoiding nested locks.
runuser -u twnstock -- env \
  TWN_STOCK_MIN_FREE_GB=8 \
  /opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_pipeline.py verify --required-stage none

systemctl enable --now "${TIMERS[@]}"
install -o root -g root -m 0644 /dev/null "${MARKER}"

# Bootstrap is deliberately one-shot.  A future disaster restore requires an
# operator to remove the marker and reinstall this narrow sudo rule as root.
rm -f /etc/sudoers.d/twn-stock-bootstrap
echo "Bootstrapped and fully validated database/site authorities at ${STAMP}"
