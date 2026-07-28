#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 0 ] || [ "$(id -un)" != twnstock ]; then
  echo "backup accepts no arguments and must run as twnstock" >&2
  exit 2
fi

if [ -r /etc/twn-stock/pipeline.env ]; then
  set -a
  # shellcheck disable=SC1091
  source /etc/twn-stock/pipeline.env
  set +a
fi

ROOT="${TWN_STOCK_DATA_ROOT:-/srv/twn-stock}"
TWN_STOCK_BACKUP_STARTED_EPOCH="$(date +%s)"
export TWN_STOCK_BACKUP_STARTED_EPOCH
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_pipeline.py \
  --root "${ROOT}" validate-root >/dev/null
for persistent_directory in \
  "${ROOT}/restore-drills" \
  "${ROOT}/state/backup-verifications"
do
  test -d "${persistent_directory}"
  test ! -L "${persistent_directory}"
  test "$(stat -c '%U:%G:%a' -- "${persistent_directory}")" = "twnstock:twnstock:750"
done
unset persistent_directory
BACKUP_LOCK="${ROOT}/locks/backup.lock"
test ! -L "${BACKUP_LOCK}"
exec 8>"${BACKUP_LOCK}"
if ! flock -n 8; then
  echo "another backup is already running" >&2
  exit 1
fi

# A SIGKILL/OOM cannot run shell traps.  Once the backup single-flight lock is
# held, reclaim only strict, direct-child scratch/orphan names older than 12h.
/opt/twn-stock/runtime/venv/bin/python - "${ROOT}" <<'PY'
import json
import hashlib
import math
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path


root = Path(sys.argv[1]).resolve(strict=True)
backup_root = root / "backup"
restore_root = root / "restore-drills"
evidence_root = root / "state" / "backup-verifications"
state_root = root / "state"
for path in (backup_root, restore_root, evidence_root, state_root):
    if path.is_symlink() or not path.is_dir() or path.resolve(strict=True) != path:
        raise SystemExit(f"unsafe backup state directory: {path}")
cutoff = time.time() - 12 * 60 * 60
release_name = re.compile(r"^[0-9]{8}T[0-9]{6}Z$")
drill_name = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9]+$")
partial_name = re.compile(r"^\.partial-[0-9]{8}T[0-9]{6}Z-[0-9]+$")
draft_name = re.compile(r"^\.backup-evidence-[0-9]{8}T[0-9]{6}Z-[0-9]+\.json$")
commit_name = re.compile(r"^[0-9]{8}T[0-9]{6}Z\.commit$")
removed: list[str] = []


def old(path: Path) -> bool:
    return path.lstat().st_mtime < cutoff


def remove_old_directories(parent: Path, pattern: re.Pattern[str]) -> None:
    for child in parent.iterdir():
        if (
            pattern.fullmatch(child.name)
            and not child.is_symlink()
            and child.is_dir()
            and old(child)
        ):
            shutil.rmtree(child)
            removed.append(str(child))


remove_old_directories(restore_root, drill_name)
remove_old_directories(backup_root, partial_name)
for draft in state_root.iterdir():
    if draft_name.fullmatch(draft.name) and not draft.is_symlink() and draft.is_file() and old(draft):
        draft.unlink()
        removed.append(str(draft))

latest_path = state_root / "last-backup-verify.json"
latest_release: Path | None = None
if latest_path.exists() and not latest_path.is_symlink() and latest_path.stat().st_size <= 1024 * 1024:
    try:
        latest_payload = json.loads(latest_path.read_text(encoding="utf-8"))
        latest_release = Path(str(latest_payload.get("backup_release") or "")).resolve(strict=False)
    except (OSError, TypeError, ValueError):
        latest_release = None
for release in backup_root.iterdir():
    if (
        not release_name.fullmatch(release.name)
        or release.is_symlink()
        or not release.is_dir()
        or not old(release)
    ):
        continue
    historical = evidence_root / f"{release.name}.json"
    commit = evidence_root / f"{release.name}.commit"
    if historical.is_file() and not historical.is_symlink():
        try:
            if historical.stat().st_size > 1024 * 1024:
                raise ValueError("historical evidence is unexpectedly large")
            historical_bytes = historical.read_bytes()
            historical_payload = json.loads(historical_bytes.decode("utf-8"))
            if not isinstance(historical_payload, dict):
                raise TypeError("historical evidence is not an object")
            if commit.is_symlink() or not commit.is_file() or commit.stat().st_size > 1024 * 1024:
                raise ValueError("historical commit marker is missing or unsafe")
            commit_payload = json.loads(commit.read_text(encoding="utf-8"))
            if not isinstance(commit_payload, dict):
                raise TypeError("historical commit marker is not an object")
            expected_commit_keys = {
                "schema_version",
                "guard_state",
                "backup_release_name",
                "evidence_sha256",
                "started_at",
                "guarded_at",
                "elapsed_seconds",
                "resource_usage",
            }
            started_at = datetime.fromisoformat(str(commit_payload.get("started_at")))
            guarded_at = datetime.fromisoformat(str(commit_payload.get("guarded_at")))
            elapsed = float(commit_payload.get("elapsed_seconds"))
            recorded_release = Path(
                str(historical_payload.get("backup_release") or "")
            ).resolve(strict=False)
            if (
                historical_payload.get("evidence_commit_state") == "awaiting_guard"
                and recorded_release == release.resolve(strict=True)
                and set(commit_payload) == expected_commit_keys
                and commit_payload.get("schema_version") == 1
                and commit_payload.get("guard_state") == "passed"
                and commit_payload.get("backup_release_name") == release.name
                and commit_payload.get("evidence_sha256")
                == hashlib.sha256(historical_bytes).hexdigest()
                and started_at.tzinfo is not None
                and guarded_at.tzinfo is not None
                and guarded_at >= started_at
                and math.isfinite(elapsed)
                and elapsed > 0
                and isinstance(commit_payload.get("resource_usage"), dict)
            ):
                continue
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            pass
        historical.unlink(missing_ok=True)
        removed.append(str(historical))
    if commit.exists() or commit.is_symlink():
        commit.unlink(missing_ok=True)
        removed.append(str(commit))
    resolved_release = release.resolve(strict=True)
    shutil.rmtree(release)
    removed.append(str(release))
    if latest_release == resolved_release:
        latest_path.unlink(missing_ok=True)
for orphan in evidence_root.iterdir():
    if (
        commit_name.fullmatch(orphan.name)
        and not orphan.is_symlink()
        and orphan.is_file()
        and old(orphan)
        and not orphan.with_suffix(".json").is_file()
    ):
        orphan.unlink()
        removed.append(str(orphan))
if removed:
    print(json.dumps({"removed_stale_backup_state": removed}, ensure_ascii=False))
PY

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="${ROOT}/backup/${STAMP}"
PARTIAL="${ROOT}/backup/.partial-${STAMP}-$$"
EVIDENCE_DRAFT="${ROOT}/state/.backup-evidence-${STAMP}-$$.json"
COMMIT_MARKER="${ROOT}/state/backup-verifications/${STAMP}.commit"
export TWN_STOCK_BACKUP_EVIDENCE_DRAFT="${EVIDENCE_DRAFT}"
rm -rf "${PARTIAL}"
rm -f "${EVIDENCE_DRAFT}"
mkdir -p "${PARTIAL}"
# shellcheck disable=SC2329  # Invoked by EXIT trap.
cleanup_partial() {
  rm -rf -- "${PARTIAL}"
  rm -f -- "${EVIDENCE_DRAFT}"
}
trap cleanup_partial EXIT

# The coordinator acquires the pipeline lock itself.  Do not hold an outer
# flock here or the nested verification would self-deadlock.
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_pipeline.py verify --required-stage none

# Reacquire the same lock once, only for the immutable DB/site snapshot.  A
# writer that wins the race after verify can only expose another promoted,
# already-validated authority.
exec 9>"${ROOT}/locks/pipeline.lock"
flock 9
sqlite3 "${ROOT}/db/current/chip_strategy.db" ".backup '${PARTIAL}/chip_strategy.db'"
tar -C "${ROOT}/site/current" -czf "${PARTIAL}/site.tar.gz" .
/opt/twn-stock/runtime/venv/bin/python - \
  "${ROOT}" "${ROOT}/db/current" "${ROOT}/site/current" "${PARTIAL}/authority.json" <<'PY'
import hashlib
import json
import os
import sys
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


root = Path(sys.argv[1]).resolve(strict=True)
db_current = Path(sys.argv[2])
site_current = Path(sys.argv[3])
output = Path(sys.argv[4])
for label, current in (("database", db_current), ("site", site_current)):
    if not current.is_symlink() or os.path.isabs(os.readlink(current)):
        raise SystemExit(f"{label} current must be a relative symlink")
db_release = db_current.resolve(strict=True)
site_dist = site_current.resolve(strict=True)
if db_release.parent != (root / "db" / "releases").resolve(strict=True):
    raise SystemExit("database current escapes db/releases")
if site_dist.name != "dist" or site_dist.parent.parent != (root / "site" / "releases").resolve(strict=True):
    raise SystemExit("site current escapes site/releases/<run-id>/dist")
payload = {
    "database_release": db_release.name,
    "database_sha256": sha256_file(db_release / "chip_strategy.db"),
    "site_release": site_dist.parent.name,
    "site_manifest_sha256": sha256_file(site_dist / "static-api" / "_manifest.json"),
}
temporary = output.with_name(f".{output.name}.{os.getpid()}")
temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
os.replace(temporary, output)
PY
flock -u 9
exec 9>&-

sqlite3 "${PARTIAL}/chip_strategy.db" 'PRAGMA quick_check;' | grep -qx ok
zstd -T0 --rm "${PARTIAL}/chip_strategy.db"
(
  cd "${PARTIAL}"
  sha256sum authority.json chip_strategy.db.zst site.tar.gz >SHA256SUMS
  sha256sum -c SHA256SUMS
)
mv -T "${PARTIAL}" "${OUT}"
trap - EXIT
# shellcheck disable=SC2329  # Invoked by EXIT trap.
cleanup_evidence() {
  rm -f -- "${EVIDENCE_DRAFT}"
}
trap cleanup_evidence EXIT

# Accept the backup only after isolated DB/site restore and full contract QA.
if ! TWN_STOCK_BACKUP_RELEASE="${OUT}" /usr/local/sbin/twn-stock-verify-backup; then
  rm -rf -- "${OUT}"
  exit 1
fi

r2_configured=0
r2_rc=0
r2_purge_rc=0
if [ -n "${RCLONE_CONFIG_R2_ACCESS_KEY_ID:-}" ] && [ -n "${R2_BUCKET:-}" ]; then
  r2_configured=1
  # Leave a deterministic margin inside the unit's two-hour ceiling so an
  # unreachable R2 endpoint cannot prevent local evidence finalization.
  /usr/bin/timeout --signal=TERM --kill-after=30s 20m \
    rclone copy "${OUT}" "r2:${R2_BUCKET}/daily/${STAMP}" --immutable || r2_rc=$?
  if [ "${r2_rc}" -ne 0 ]; then
    /usr/bin/timeout --signal=TERM --kill-after=30s 5m \
      rclone purge "r2:${R2_BUCKET}/daily/${STAMP}" || r2_purge_rc=$?
  fi
fi

# Finalize acceptance evidence after the optional bounded R2 copy, so
# memory.peak/swap/OOM/CPU cover the entire backup workload rather than merely
# the restore helper. Retention happens only after this commit marker exists;
# a failed finalizer therefore cannot prune the last usable local release.
if ! (
  cd /opt/twn-stock/current
  /opt/twn-stock/runtime/venv/bin/python - \
    "${EVIDENCE_DRAFT}" "${ROOT}/state/backup-verifications/${STAMP}.json" \
    "${ROOT}/state/last-backup-verify.json" "${COMMIT_MARKER}" \
    "${r2_configured}" "${r2_rc}" "${r2_purge_rc}" <<'PY'
import hashlib
import json
import math
import os
import stat
import sys
import time
from datetime import datetime, time as datetime_time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts.ops.oci_pipeline import capture_resource_usage
from scripts.ops.oci_shadow_acceptance import _resource_errors


draft = Path(sys.argv[1])
historical = Path(sys.argv[2])
latest = Path(sys.argv[3])
commit_marker = Path(sys.argv[4])
r2_configured = sys.argv[5] == "1"
r2_exit_code = int(sys.argv[6])
r2_purge_exit_code = int(sys.argv[7])
payload = json.loads(draft.read_text(encoding="utf-8"))
if not isinstance(payload, dict) or payload.get("status") != "success":
    raise SystemExit("backup restore evidence draft is not successful")
raw_started = os.environ.get("TWN_STOCK_BACKUP_STARTED_EPOCH")
try:
    started = float(raw_started or "")
except ValueError as exc:
    raise SystemExit("TWN_STOCK_BACKUP_STARTED_EPOCH is missing or invalid") from exc
if not math.isfinite(started) or started <= 0 or started > time.time():
    raise SystemExit("TWN_STOCK_BACKUP_STARTED_EPOCH is outside the valid range")
payload["r2_copy"] = {
    "configured": r2_configured,
    "status": "not_configured" if not r2_configured else ("success" if r2_exit_code == 0 else "failed"),
    "exit_code": r2_exit_code,
    "purge_status": (
        "not_needed"
        if not r2_configured or r2_exit_code == 0
        else ("success" if r2_purge_exit_code == 0 else "failed")
    ),
    "purge_exit_code": r2_purge_exit_code,
}

TAIPEI = ZoneInfo("Asia/Taipei")
MAX_BACKUP_SECONDS = 7200.0
GIB = 1024**3


def atomic_write_bytes(path: Path, data: bytes) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = os.open(path.parent, flags)
    temporary_name = f".{path.name}.{os.getpid()}.{time.time_ns()}"
    try:
        try:
            existing = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise RuntimeError(f"backup evidence target is not a regular file: {path}")
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent_fd,
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(
            temporary_name,
            path.name,
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
        )
        os.fsync(parent_fd)
    finally:
        try:
            os.unlink(temporary_name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        os.close(parent_fd)


def atomic_write_payload(path: Path) -> None:
    atomic_write_bytes(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
    )


def encode_payload(value: dict[str, object]) -> bytes:
    return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")


def exclusive_write_bytes(path: Path, data: bytes) -> None:
    parent_fd = os.open(
        path.parent,
        os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
    )
    created = False
    try:
        descriptor = os.open(
            path.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent_fd,
        )
        created = True
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.fsync(parent_fd)
    except Exception:
        if created:
            try:
                os.unlink(path.name, dir_fd=parent_fd)
                os.fsync(parent_fd)
            except FileNotFoundError:
                pass
        raise
    finally:
        os.close(parent_fd)


def read_regular_bytes(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1024 * 1024:
            raise RuntimeError("previous latest backup evidence is unsafe or unexpectedly large")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(descriptor)


def unlink_and_sync(path: Path) -> None:
    parent_fd = os.open(
        path.parent,
        os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        try:
            os.unlink(path.name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def sample_final_evidence() -> tuple[float, datetime, dict[str, object]]:
    sampled_epoch = time.time()
    if sampled_epoch < started:
        raise RuntimeError("system clock moved before the backup start during evidence finalization")
    sampled_at = datetime.fromtimestamp(sampled_epoch, timezone.utc)
    try:
        resource_usage: dict[str, object] = capture_resource_usage()
    except Exception as exc:  # Missing telemetry retains a usable backup but cannot pass acceptance.
        resource_usage = {
            "available": False,
            "scope": "cgroup-v2",
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }
    return sampled_epoch, sampled_at, resource_usage


def commit_guard_errors(
    sampled_epoch: float,
    sampled_at: datetime,
    resource_usage: dict[str, object],
) -> list[str]:
    errors: list[str] = []
    elapsed = sampled_epoch - started
    if not math.isfinite(elapsed) or elapsed <= 0 or elapsed > MAX_BACKUP_SECONDS:
        errors.append("backup evidence commit exceeded the 7,200-second limit")
    started_local = datetime.fromtimestamp(started, timezone.utc).astimezone(TAIPEI)
    window_start = datetime.combine(started_local.date(), datetime_time(0, 0), TAIPEI)
    deadline = datetime.combine(started_local.date(), datetime_time(12, 0), TAIPEI)
    if not window_start <= sampled_at.astimezone(TAIPEI) <= deadline:
        errors.append("backup evidence commit fell outside its scheduled morning window")
    if resource_usage.get("available"):
        try:
            expected_ocpus_raw = float(os.environ.get("TWN_STOCK_EXPECTED_OCPUS", "1"))
            expected_memory_gb = float(os.environ.get("TWN_STOCK_EXPECTED_MEMORY_GB", "6"))
            if (
                not math.isfinite(expected_ocpus_raw)
                or expected_ocpus_raw < 1
                or not expected_ocpus_raw.is_integer()
                or not math.isfinite(expected_memory_gb)
                or expected_memory_gb < 6
            ):
                raise ValueError
        except ValueError:
            errors.append("root-controlled backup resource profile is invalid")
        else:
            errors.extend(
                _resource_errors(
                    {"resource_usage": resource_usage},
                    {
                        "expected_ocpus": int(expected_ocpus_raw),
                        "expected_memory_gb": expected_memory_gb,
                        "max_memory_peak_ratio": 0.90,
                        "max_swap_peak_bytes": GIB,
                    },
                    expected_unit="twn-stock-backup.service",
                )
            )
    return errors


# Evidence must never become more durable than the restore-tested payload it
# vouches for. Flush every regular release member and both directory entries
# before committing latest/historical JSON.
release = Path(str(payload.get("backup_release") or ""))
if release.is_symlink() or not release.is_dir():
    raise RuntimeError("backup release is missing or unsafe before evidence commit")
for member in release.iterdir():
    if member.is_symlink() or not member.is_file():
        raise RuntimeError(f"backup release has an unsafe member: {member.name}")
    descriptor = os.open(member, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
for directory in (release, release.parent):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

previous_latest: bytes | None = None
if latest.exists() or latest.is_symlink():
    previous_latest = read_regular_bytes(latest)
if historical.exists() or historical.is_symlink():
    raise RuntimeError("historical backup evidence commit marker already exists")


def rollback_evidence() -> None:
    unlink_and_sync(commit_marker)
    unlink_and_sync(historical)
    if previous_latest is None:
        unlink_and_sync(latest)
    else:
        atomic_write_bytes(latest, previous_latest)


# A pending two-file commit can never satisfy shadow acceptance.  The immutable
# ``.commit`` marker is the sole linearization point: it is written only after
# byte-identical evidence files are durable and a final wall-clock/cgroup guard
# has passed.  Any kill before that marker leaves evidence that the loader must
# reject.
pending_epoch, pending_at, pending_resource = sample_final_evidence()
payload["evidence_commit_state"] = "pending"
payload["verified_at"] = pending_at.isoformat()
payload["evidence_committed_at"] = pending_at.isoformat()
payload["elapsed_seconds"] = round(pending_epoch - started, 3)
payload["resource_usage"] = pending_resource
try:
    atomic_write_payload(latest)
    atomic_write_payload(historical)
except Exception:
    rollback_evidence()
    raise

committed_epoch, committed_at, committed_resource = sample_final_evidence()
guard_errors = commit_guard_errors(committed_epoch, committed_at, committed_resource)
if guard_errors:
    rollback_evidence()
    raise RuntimeError("backup evidence post-commit guard failed: " + "; ".join(guard_errors))
payload["evidence_commit_state"] = "awaiting_guard"
payload["verified_at"] = committed_at.isoformat()
payload["evidence_committed_at"] = committed_at.isoformat()
payload["elapsed_seconds"] = round(committed_epoch - started, 3)
payload["resource_usage"] = committed_resource
committed_bytes = encode_payload(payload)
try:
    atomic_write_bytes(latest, committed_bytes)
    atomic_write_bytes(historical, committed_bytes)
except Exception:
    rollback_evidence()
    raise

final_epoch, final_at, final_resource = sample_final_evidence()
guard_errors = commit_guard_errors(final_epoch, final_at, final_resource)
if guard_errors:
    rollback_evidence()
    raise RuntimeError("backup evidence final durable-commit guard failed: " + "; ".join(guard_errors))
marker_payload = {
    "schema_version": 1,
    "guard_state": "passed",
    "backup_release_name": Path(str(payload.get("backup_release") or "")).name,
    "evidence_sha256": hashlib.sha256(committed_bytes).hexdigest(),
    "started_at": datetime.fromtimestamp(started, timezone.utc).isoformat(),
    "guarded_at": final_at.isoformat(),
    "elapsed_seconds": round(final_epoch - started, 3),
    "resource_usage": final_resource,
}
try:
    exclusive_write_bytes(commit_marker, encode_payload(marker_payload))
except Exception:
    rollback_evidence()
    raise
print(json.dumps({**payload, **marker_payload}, ensure_ascii=False, indent=2))
PY
)
then
  if [ "${r2_configured}" -eq 1 ] && [ "${r2_rc}" -eq 0 ]; then
    /usr/bin/timeout --signal=TERM --kill-after=30s 5m \
      rclone purge "r2:${R2_BUCKET}/daily/${STAMP}" || \
      echo "warning: unable to remove unfinalized R2 backup daily/${STAMP}" >&2
  fi
  rm -f -- "${ROOT}/state/backup-verifications/${STAMP}.json"
  rm -f -- "${COMMIT_MARKER}"
  /opt/twn-stock/runtime/venv/bin/python - \
    "${ROOT}/state/last-backup-verify.json" "${OUT}" <<'PY' || true
import json
import sys
from pathlib import Path

latest = Path(sys.argv[1])
release = Path(sys.argv[2]).resolve()
try:
    payload = json.loads(latest.read_text(encoding="utf-8"))
    recorded = Path(str(payload.get("backup_release") or "")).resolve()
except (OSError, ValueError, TypeError):
    recorded = None
if recorded == release:
    latest.unlink(missing_ok=True)
PY
  rm -rf -- "${OUT}"
  exit 1
fi
rm -f -- "${EVIDENCE_DRAFT}"

# The current release is now durably represented by both latest and historical
# evidence. Pruning after that commit preserves at least this restore-tested
# local backup even if the host was offline longer than the retention window.
find "${ROOT}/backup" -mindepth 1 -maxdepth 1 -type d -mtime +7 -exec rm -rf -- {} +
while IFS= read -r -d '' expired_evidence; do
  rm -f -- "${expired_evidence}" "${expired_evidence%.json}.commit"
done < <(
  find "${ROOT}/state/backup-verifications" -mindepth 1 -maxdepth 1 \
    -type f -name '*.json' -mtime +30 -print0
)

# Preserve and (when configured) copy a valid backup even when the independent
# shadow acceptance gate needs to alert. ``cmd || rc=$?`` suppresses errexit
# only for this final check while retaining its nonzero service result.
acceptance_rc=0
if [ "${TWN_STOCK_PUBLISH:-none}" = shadow ]; then
  /opt/twn-stock/runtime/venv/bin/python \
    /opt/twn-stock/current/scripts/ops/oci_shadow_acceptance.py collect \
    || acceptance_rc=$?
fi
if [ "${r2_rc}" -ne 0 ]; then
  echo "optional R2 copy failed with exit code ${r2_rc}; local restore evidence was retained" >&2
fi
final_rc="${r2_rc}"
if [ "${acceptance_rc}" -ne 0 ]; then
  final_rc="${acceptance_rc}"
fi
exit "${final_rc}"
