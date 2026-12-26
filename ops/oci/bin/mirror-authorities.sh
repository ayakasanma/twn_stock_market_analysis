#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 0 ] || [ "$(id -un)" != twnstock ]; then
  echo "mirror-authorities accepts no arguments and must run as twnstock" >&2
  exit 2
fi

DATA_ROOT="/srv/twn-stock"
MIRROR_ROOT="/var/lib/twn-stock-mirror"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$$"
RELEASE="${MIRROR_ROOT}/releases/${STAMP}"
PIPELINE_ENV="/etc/twn-stock/pipeline.env"
committed=false

cleanup_partial() {
  if [ "${committed}" != true ]; then
    rm -rf -- "${RELEASE}"
  fi
}
trap cleanup_partial EXIT
umask 0027
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_pipeline.py \
  --root "${DATA_ROOT}" validate-root >/dev/null
mkdir -p "${RELEASE}/dist"

PUBLISH_MODE="$(/opt/twn-stock/runtime/venv/bin/python - "${PIPELINE_ENV}" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
if path.is_symlink() or not path.is_file():
    raise SystemExit("pipeline.env is missing or unsafe")
declared: list[str] = []
for raw_line in path.read_text(encoding="utf-8").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    if key.strip() == "TWN_STOCK_PUBLISH":
        declared.append(value.strip().strip("\"'"))
if len(declared) != 1:
    raise SystemExit("pipeline.env has no unique TWN_STOCK_PUBLISH")
print(declared[0])
PY
)"
case "${PUBLISH_MODE}" in
  production)
    DB_PREFIX=static-market-db-oci
    SITE_PREFIX=static-pages-dist-oci
    ;;
  shadow)
    DB_PREFIX=oci-shadow-market-db
    SITE_PREFIX=oci-shadow-pages
    ;;
  *)
    echo "refusing to mirror an unknown publish mode: ${PUBLISH_MODE}" >&2
    exit 1
    ;;
esac

exec 9>"${DATA_ROOT}/locks/pipeline.lock"
flock 9
sqlite3 "${DATA_ROOT}/db/current/chip_strategy.db" ".backup '${RELEASE}/chip_strategy.db'"
if find "${DATA_ROOT}/site/current/." -type l -print -quit | grep -q .; then
  echo "site authority may not contain symbolic links" >&2
  exit 1
fi
cp -a "${DATA_ROOT}/site/current/." "${RELEASE}/dist/"
flock -u 9
exec 9>&-

(
  cd /opt/twn-stock/current
  /opt/twn-stock/runtime/venv/bin/python - "${RELEASE}/chip_strategy.db" "${RELEASE}/dist" <<'PY'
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
rm -f "${RELEASE}/chip_strategy.db-wal" "${RELEASE}/chip_strategy.db-shm"
printf 'db_prefix=%s\nsite_prefix=%s\n' "${DB_PREFIX}" "${SITE_PREFIX}" >"${RELEASE}/snapshot.env"
chmod 0640 "${RELEASE}/chip_strategy.db" "${RELEASE}/snapshot.env"
chmod -R u=rwX,g=rX,o= "${RELEASE}/dist"

ln -sfn "releases/${STAMP}" "${MIRROR_ROOT}/.current-new"
mv -Tf "${MIRROR_ROOT}/.current-new" "${MIRROR_ROOT}/current"
committed=true

mapfile -t stale_releases < <(
  find "${MIRROR_ROOT}/releases" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' \
    | sort -nr | tail -n +4 | cut -d' ' -f2-
)
for stale_release in "${stale_releases[@]}"; do
  rm -rf -- "${stale_release}"
done

echo "Created validated ${PUBLISH_MODE} mirror snapshot ${STAMP}"
