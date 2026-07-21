#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 0 ] || [ "$(id -un)" != twnstock ]; then
  echo "verify-backup accepts no arguments and must run as twnstock" >&2
  exit 2
fi

ROOT="${TWN_STOCK_DATA_ROOT:-/srv/twn-stock}"
BACKUP_ROOT="${ROOT}/backup"
RELEASE="${TWN_STOCK_BACKUP_RELEASE:-}"
mountpoint -q "${ROOT}"
test -f "${ROOT}/.twn-stock-data-volume"

if [ -z "${RELEASE}" ]; then
  RELEASE="$(find "${BACKUP_ROOT}" -mindepth 1 -maxdepth 1 -type d ! -name '.partial-*' -printf '%T@ %p\n' \
    | sort -nr | head -n 1 | cut -d' ' -f2-)"
fi
test -n "${RELEASE}"
RELEASE="$(readlink -f "${RELEASE}")"
case "${RELEASE}" in
  "$(readlink -f "${BACKUP_ROOT}")"/*) ;;
  *) echo "backup release is outside ${BACKUP_ROOT}: ${RELEASE}" >&2; exit 2 ;;
esac
test -f "${RELEASE}/SHA256SUMS"
test -f "${RELEASE}/chip_strategy.db.zst"
test -f "${RELEASE}/site.tar.gz"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$$"
SCRATCH="${ROOT}/restore-drills/${STAMP}"
cleanup() {
  rm -rf -- "${SCRATCH}"
}
trap cleanup EXIT
mkdir -p "${SCRATCH}/site"

(
  cd "${RELEASE}"
  sha256sum -c SHA256SUMS
)
zstd -d -q -c "${RELEASE}/chip_strategy.db.zst" >"${SCRATCH}/chip_strategy.db"

# Extract only regular files/directories. A damaged archive must never create
# links or escape the isolated drill directory.
/opt/twn-stock/runtime/venv/bin/python - "${RELEASE}/site.tar.gz" "${SCRATCH}/site" <<'PY'
import shutil
import sys
import tarfile
from pathlib import Path

archive = Path(sys.argv[1])
root = Path(sys.argv[2]).resolve()
with tarfile.open(archive, "r:gz") as source:
    for member in source.getmembers():
        destination = (root / Path(member.name)).resolve()
        if destination != root and root not in destination.parents:
            raise SystemExit(f"backup archive path escapes restore root: {member.name}")
        if member.isdir():
            destination.mkdir(parents=True, exist_ok=True)
        elif member.isfile():
            destination.parent.mkdir(parents=True, exist_ok=True)
            handle = source.extractfile(member)
            if handle is None:
                raise SystemExit(f"unable to read backup member: {member.name}")
            with handle, destination.open("wb") as output:
                shutil.copyfileobj(handle, output)
        else:
            raise SystemExit(f"backup archive contains a non-file member: {member.name}")
PY

(
  cd /opt/twn-stock/current
  /opt/twn-stock/runtime/venv/bin/python - \
    "${SCRATCH}/chip_strategy.db" "${SCRATCH}/site" \
    "${ROOT}/state/last-backup-verify.json" "${RELEASE}" <<'PY'
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from scripts.ops.oci_pipeline import validate_database, validate_site_directory

database = Path(sys.argv[1])
site = Path(sys.argv[2])
report_path = Path(sys.argv[3])
release = Path(sys.argv[4])
validate_database(database)
contract = validate_site_directory(site, expected_session=None, deployment_kind="rollback")
payload = {
    "status": "success",
    "verified_at": datetime.now(timezone.utc).isoformat(),
    "backup_release": str(release),
    "site_contract": contract,
}
temporary = report_path.with_name(f".{report_path.name}.{os.getpid()}")
temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
os.replace(temporary, report_path)
print(json.dumps(payload, ensure_ascii=False, indent=2))
PY
)

trap - EXIT
cleanup
