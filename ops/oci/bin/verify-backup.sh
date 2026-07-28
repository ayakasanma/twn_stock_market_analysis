#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 0 ] || [ "$(id -un)" != twnstock ]; then
  echo "verify-backup accepts no arguments and must run as twnstock" >&2
  exit 2
fi

ROOT="${TWN_STOCK_DATA_ROOT:-/srv/twn-stock}"
BACKUP_ROOT="${ROOT}/backup"
RELEASE="${TWN_STOCK_BACKUP_RELEASE:-}"
EVIDENCE_DRAFT="${TWN_STOCK_BACKUP_EVIDENCE_DRAFT:-}"
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_pipeline.py \
  --root "${ROOT}" validate-root >/dev/null
test -d "${ROOT}/restore-drills"
test ! -L "${ROOT}/restore-drills"
test "$(stat -c '%U:%G:%a' -- "${ROOT}/restore-drills")" = "twnstock:twnstock:750"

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
test -f "${RELEASE}/authority.json"
test -f "${RELEASE}/chip_strategy.db.zst"
test -f "${RELEASE}/site.tar.gz"
test -n "${EVIDENCE_DRAFT}"
case "$(readlink -m "${EVIDENCE_DRAFT}")" in
  "$(readlink -f "${ROOT}/state")"/.backup-evidence-*.json) ;;
  *) echo "backup evidence draft is outside the fixed state path" >&2; exit 2 ;;
esac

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
    "${RELEASE}" "${EVIDENCE_DRAFT}" <<'PY'
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from scripts.ops.oci_bootstrap_contract import validate_bootstrap_authority

database = Path(sys.argv[1])
site = Path(sys.argv[2])
release = Path(sys.argv[3])
draft_path = Path(sys.argv[4])
authority_contract = validate_bootstrap_authority(database, site)
contract = authority_contract["site"]["baseline"]
manifest_path = site / "static-api" / "_manifest.json"
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
authority = json.loads((release / "authority.json").read_text(encoding="utf-8"))
if not isinstance(authority, dict):
    raise SystemExit("backup authority metadata is not an object")
for key in ("database_release", "site_release"):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", str(authority.get(key) or "")):
        raise SystemExit(f"backup authority metadata has invalid {key}")
for key in ("database_sha256", "site_manifest_sha256"):
    if not re.fullmatch(r"[0-9a-f]{64}", str(authority.get(key) or "")):
        raise SystemExit(f"backup authority metadata has invalid {key}")
database_contract = authority_contract["database"]
authority_target_date = str(database_contract["site_authority_target"])
target_kline_stocks = int(database_contract["target_kline_stock_count"])
required_stock_id = str(database_contract["required_stock_id"])
required_stock_kline_count = int(database_contract["required_stock_kline_count"])


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


payload = {
    "status": "success",
    "restore_verified_at": datetime.now(timezone.utc).isoformat(),
    "backup_release": str(release),
    "backup_release_name": release.name,
    "authority_target_date": authority_target_date,
    "target_kline_stocks": target_kline_stocks,
    "required_stock_id": required_stock_id,
    "required_stock_kline_count": required_stock_kline_count,
    "database_sha256": sha256_file(database),
    "authority_database_release": authority["database_release"],
    "authority_database_sha256": authority["database_sha256"],
    "database_bytes": database.stat().st_size,
    "site_manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
    "authority_site_release": authority["site_release"],
    "authority_site_manifest_sha256": authority["site_manifest_sha256"],
    "site_contract": contract,
    "authority_contract": authority_contract,
}
if payload["site_manifest_sha256"] != payload["authority_site_manifest_sha256"]:
    raise SystemExit("restored site manifest does not match the snapshotted site authority")
if payload["target_kline_stocks"] < 1800:
    raise SystemExit("restored database target K-line coverage is below 1,800 stocks")
if payload["required_stock_id"] != "8358" or payload["required_stock_kline_count"] < 1:
    raise SystemExit("restored database has no positive 8358 K-line on the site authority target")


def atomic_write(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


atomic_write(draft_path)
PY
)

trap - EXIT
cleanup
