#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 0 ] || [ "$(id -u)" -ne 0 ]; then
  echo "bootstrap-authorities accepts no arguments and must run as root" >&2
  exit 2
fi

ROOT="/srv/twn-stock"
IMPORT="/var/lib/twn-stock-bootstrap/import"
SEALED_BASE="${ROOT}/bootstrap-sealed"
SEALED_ROOT=""
DB_RELEASE=""
SITE_RELEASE_ROOT=""
PROMOTION_STARTED=false
PROMOTION_COMMITTED=false
BOOTSTRAP_LOCK_DIR="/run/twn-stock-bootstrap"
BOOTSTRAP_LOCK="${BOOTSTRAP_LOCK_DIR}/bootstrap.lock"
STAMP="bootstrap-$(date -u +%Y%m%dT%H%M%SZ)-$$"
LOCK="${ROOT}/locks/pipeline.lock"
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

/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_pipeline.py \
  --root "${ROOT}" validate-root >/dev/null
if [ -L "${BOOTSTRAP_LOCK_DIR}" ]; then
  echo "bootstrap runtime lock directory may not be a symbolic link" >&2
  exit 1
fi
install -d -o root -g root -m 0700 "${BOOTSTRAP_LOCK_DIR}"
test "$(stat -c '%U:%G:%a' -- "${BOOTSTRAP_LOCK_DIR}")" = "root:root:700"
if [ -L "${BOOTSTRAP_LOCK}" ]; then
  echo "bootstrap lock may not be a symbolic link" >&2
  exit 1
fi
exec 8>"${BOOTSTRAP_LOCK}"
chmod 0600 "${BOOTSTRAP_LOCK}"
if ! flock -n 8; then
  echo "another authority bootstrap is already running" >&2
  exit 1
fi
# The secure helper walks from the mount dirfd with O_NOFOLLOW and prepares all
# privileged bootstrap directories without check-then-install traversal.
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_secure_data_dirs.py \
  --root "${ROOT}" prepare-bootstrap-layout >/dev/null

# A retry after marker creation must not disable healthy production timers.
# Check the marker from the mount/state dirfds so twnstock cannot race a root
# path lookup.  Exit code 3 is the sole accepted "not complete" result.
MARKER_RC=0
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_secure_data_dirs.py \
  --root "${ROOT}" bootstrap-marker-status >/dev/null || MARKER_RC=$?
if [ "${MARKER_RC}" -eq 0 ]; then
  rm -f /etc/sudoers.d/twn-stock-bootstrap
  echo "Authorities were already bootstrapped; timers were left unchanged"
  exit 0
fi
if [ "${MARKER_RC}" -ne 3 ]; then
  echo "bootstrap completion marker is unsafe" >&2
  exit "${MARKER_RC}"
fi
unset MARKER_RC

# Only a genuinely incomplete bootstrap may stop persistent writers.
systemctl disable --now "${TIMERS[@]}"
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_secure_data_dirs.py \
  --root "${ROOT}" scavenge-bootstrap-releases >/dev/null

cleanup_bootstrap() {
  local status=$?
  set +e
  if [ "${PROMOTION_STARTED}" = false ] && [ "${PROMOTION_COMMITTED}" = false ]; then
    if [ -n "${DB_RELEASE}" ]; then
      rm -rf -- "${DB_RELEASE}"
    fi
    if [ -n "${SITE_RELEASE_ROOT}" ]; then
      rm -rf -- "${SITE_RELEASE_ROOT}"
    fi
  fi
  if [ -n "${SEALED_ROOT}" ] && [ -d "${SEALED_ROOT}" ] && [ ! -L "${SEALED_ROOT}" ]; then
    rm -rf -- "${SEALED_ROOT}"
  fi
  exit "${status}"
}
trap cleanup_bootstrap EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# The import directory belongs to the unprivileged repository runner.  Seal a
# closed, root-only snapshot before parsing or validating anything so later
# checks and installs cannot observe different bytes after a runner-side race.
test "$(stat -c '%U:%G:%a' -- "${SEALED_BASE}")" = "root:root:700"
while IFS= read -r -d '' stale_snapshot; do
  if [ -L "${stale_snapshot}" ] || [ ! -d "${stale_snapshot}" ] || \
    [ "$(stat -c '%U:%G:%a' -- "${stale_snapshot}")" != "root:root:700" ]; then
    echo "unsafe stale bootstrap snapshot: ${stale_snapshot}" >&2
    exit 1
  fi
  rm -rf -- "${stale_snapshot}"
done < <(
  find "${SEALED_BASE}" -xdev -mindepth 1 -maxdepth 1 \
    -type d -name 'snapshot.*' -print0
)
unexpected_sealed_entry="$(
  find "${SEALED_BASE}" -xdev -mindepth 1 -maxdepth 1 -print -quit
)"
if [ -n "${unexpected_sealed_entry}" ]; then
  echo "bootstrap sealed base contains an unexpected entry" >&2
  exit 1
fi
unset unexpected_sealed_entry
SEALED_ROOT="$(mktemp -d "${SEALED_BASE}/snapshot.XXXXXXXX")"
chown root:root "${SEALED_ROOT}"
chmod 0700 "${SEALED_ROOT}"

python3 - "${IMPORT}" "${SEALED_ROOT}" <<'PY'
import os
import stat
import sys

source_path = sys.argv[1]
destination_path = sys.argv[2]
expected_root = {"chip_strategy.db", "dist", "pipeline.env", "secrets.env"}
read_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
directory_flags = read_flags | os.O_DIRECTORY
max_entries = 30_000
max_site_files = 20_000
max_depth = 64
max_database_bytes = 8 * 1024**3
max_site_bytes = 4 * 1024**3
max_environment_file_bytes = 1024**2
max_total_bytes = max_database_bytes + max_site_bytes + 2 * max_environment_file_bytes
min_free_bytes = 8 * 1024**3
metadata_allowance_per_entry_bytes = 16 * 1024


def fail(message: str) -> None:
    raise SystemExit(f"unsafe bootstrap import: {message}")


def component(name: str, relative: tuple[str, ...]) -> str:
    if not name or name in {".", ".."} or "/" in name or "\x00" in name:
        fail(f"invalid path component at {'/'.join(relative) or '.'}")
    return name


class CopyBudget:
    def __init__(self) -> None:
        self.entries = 0
        self.total_bytes = 0
        self.promotion_bytes = 0
        self.site_files = 0
        self.site_bytes = 0

    def _reserve_entry(self, relative: tuple[str, ...]) -> None:
        if len(relative) > max_depth:
            fail(f"{'/'.join(relative)} exceeds the maximum directory depth")
        self.entries += 1
        if self.entries > max_entries:
            fail(f"bootstrap import exceeds {max_entries} entries")

    def reserve_directory(self, relative: tuple[str, ...]) -> None:
        self._reserve_entry(relative)

    def reserve_file(
        self,
        size: int,
        relative: tuple[str, ...],
        destination_directory_fd: int,
    ) -> None:
        self._reserve_entry(relative)
        label = "/".join(relative)
        if relative == ("chip_strategy.db",):
            if size > max_database_bytes:
                fail(f"{label} exceeds the database byte budget")
        elif relative and relative[0] == "dist":
            self.site_files += 1
            self.site_bytes += size
            if self.site_files > max_site_files or self.site_bytes > max_site_bytes:
                fail("dist exceeds the Pages file or byte budget")
        elif size > max_environment_file_bytes:
            fail(f"{label} exceeds the environment-file byte budget")
        self.total_bytes += size
        if self.total_bytes > max_total_bytes:
            fail("bootstrap import exceeds the total byte budget")
        filesystem = os.fstatvfs(destination_directory_fd)
        available = filesystem.f_bavail * filesystem.f_frsize
        fragment_size = max(1, filesystem.f_frsize)
        allocated_size = ((size + fragment_size - 1) // fragment_size) * fragment_size
        self.promotion_bytes += allocated_size
        if available < min_free_bytes or allocated_size > available - min_free_bytes:
            fail(f"sealing {label} would violate the 8 GiB free-space reserve")

    def require_promotion_headroom(self, destination_directory_fd: int) -> None:
        filesystem = os.fstatvfs(destination_directory_fd)
        available = filesystem.f_bavail * filesystem.f_frsize
        # A later cp creates another fully allocated authority release.  Round
        # every file to the destination fragment size and reserve a deliberately
        # conservative metadata/directory allowance so a boundary-size import
        # cannot pass here and then consume the operational 8 GiB floor.
        metadata_bytes = (self.entries + 4) * metadata_allowance_per_entry_bytes
        required = min_free_bytes + self.promotion_bytes + metadata_bytes
        if available < required:
            fail(
                "sealed import lacks headroom for a second authority copy "
                "plus the 8 GiB reserve"
            )


budget = CopyBudget()


def directory_state(fd: int) -> tuple[int, int, int, int, int, int]:
    value = os.fstat(fd)
    if not stat.S_ISDIR(value.st_mode):
        fail("directory was replaced by a non-directory")
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_nlink,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def file_state(fd: int, relative: tuple[str, ...]) -> tuple[int, ...]:
    value = os.fstat(fd)
    label = "/".join(relative)
    if not stat.S_ISREG(value.st_mode):
        fail(f"{label} is not a regular file")
    if value.st_nlink != 1:
        fail(f"{label} is hard-linked")
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def copy_regular(
    source_directory_fd: int,
    destination_directory_fd: int,
    name: str,
    relative: tuple[str, ...],
) -> None:
    try:
        source_fd = os.open(name, read_flags, dir_fd=source_directory_fd)
    except OSError as error:
        fail(f"cannot open {'/'.join(relative)} without following links: {error}")
    try:
        before = file_state(source_fd, relative)
        budget.reserve_file(before[4], relative, destination_directory_fd)
        destination_fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
            dir_fd=destination_directory_fd,
        )
        try:
            remaining = before[4]
            while remaining:
                block = os.read(source_fd, min(1024 * 1024, remaining))
                if not block:
                    fail(f"{'/'.join(relative)} became shorter while it was being sealed")
                view = memoryview(block)
                while view:
                    written = os.write(destination_fd, view)
                    if written <= 0:
                        fail(f"short write while sealing {'/'.join(relative)}")
                    view = view[written:]
                remaining -= len(block)
            if os.read(source_fd, 1):
                fail(f"{'/'.join(relative)} grew while it was being sealed")
        finally:
            os.close(destination_fd)
        if file_state(source_fd, relative) != before:
            fail(f"{'/'.join(relative)} changed while it was being sealed")
    finally:
        os.close(source_fd)


def copy_directory(
    source_directory_fd: int,
    destination_directory_fd: int,
    relative: tuple[str, ...],
) -> None:
    before = directory_state(source_directory_fd)
    try:
        names = sorted(os.listdir(source_directory_fd))
    except OSError as error:
        fail(f"cannot list {'/'.join(relative) or '.'}: {error}")
    for raw_name in names:
        name = component(raw_name, relative)
        child_relative = (*relative, name)
        try:
            value = os.stat(name, dir_fd=source_directory_fd, follow_symlinks=False)
        except OSError as error:
            fail(f"cannot inspect {'/'.join(child_relative)}: {error}")
        if stat.S_ISLNK(value.st_mode):
            fail(f"{'/'.join(child_relative)} is a symbolic link")
        if stat.S_ISREG(value.st_mode):
            copy_regular(source_directory_fd, destination_directory_fd, name, child_relative)
            continue
        if not stat.S_ISDIR(value.st_mode):
            fail(f"{'/'.join(child_relative)} is not a regular file or directory")
        budget.reserve_directory(child_relative)
        try:
            source_child_fd = os.open(name, directory_flags, dir_fd=source_directory_fd)
        except OSError as error:
            fail(f"cannot open {'/'.join(child_relative)} without following links: {error}")
        try:
            if not stat.S_ISDIR(os.fstat(source_child_fd).st_mode):
                fail(f"{'/'.join(child_relative)} was replaced by a non-directory")
            os.mkdir(name, 0o700, dir_fd=destination_directory_fd)
            destination_child_fd = os.open(
                name, directory_flags, dir_fd=destination_directory_fd
            )
            try:
                copy_directory(source_child_fd, destination_child_fd, child_relative)
            finally:
                os.close(destination_child_fd)
        finally:
            os.close(source_child_fd)
    if directory_state(source_directory_fd) != before:
        fail(f"{'/'.join(relative) or '.'} changed while it was being sealed")


try:
    source_root_fd = os.open(source_path, directory_flags)
except OSError as error:
    fail(f"cannot open import directory without following links: {error}")
destination_root_fd = os.open(destination_path, directory_flags)
try:
    filesystem = os.fstatvfs(destination_root_fd)
    if filesystem.f_bavail * filesystem.f_frsize < min_free_bytes:
        fail("bootstrap sealed volume has less than 8 GiB free")
    root_before = directory_state(source_root_fd)
    try:
        root_names = set(os.listdir(source_root_fd))
    except OSError as error:
        fail(f"cannot list import directory: {error}")
    if root_names != expected_root:
        missing = sorted(expected_root - root_names)
        unexpected = sorted(root_names - expected_root)
        fail(f"root entries do not match closed set; missing={missing}, unexpected={unexpected}")

    for name in ("chip_strategy.db", "pipeline.env", "secrets.env"):
        copy_regular(source_root_fd, destination_root_fd, name, (name,))

    try:
        source_site_fd = os.open("dist", directory_flags, dir_fd=source_root_fd)
    except OSError as error:
        fail(f"cannot open dist without following links: {error}")
    try:
        budget.reserve_directory(("dist",))
        os.mkdir("dist", 0o700, dir_fd=destination_root_fd)
        destination_site_fd = os.open("dist", directory_flags, dir_fd=destination_root_fd)
        try:
            copy_directory(source_site_fd, destination_site_fd, ("dist",))
        finally:
            os.close(destination_site_fd)
    finally:
        os.close(source_site_fd)

    if directory_state(source_root_fd) != root_before:
        fail("import root changed while it was being sealed")
    budget.require_promotion_headroom(destination_root_fd)
finally:
    os.close(destination_root_fd)
    os.close(source_root_fd)
PY

DB_SOURCE="${SEALED_ROOT}/chip_strategy.db"
SITE_SOURCE="${SEALED_ROOT}/dist"
PIPELINE_SOURCE="${SEALED_ROOT}/pipeline.env"
SECRETS_SOURCE="${SEALED_ROOT}/secrets.env"
test -f "${DB_SOURCE}"
test ! -L "${DB_SOURCE}"
test -f "${SITE_SOURCE}/static-api/_manifest.json"
test -f "${PIPELINE_SOURCE}"
test -f "${SECRETS_SOURCE}"

# Both files were copied into the root-only sealed snapshot.  Parse a closed
# whitelist before installing them; never source runner-controlled text as root.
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
    "TWN_STOCK_EXPECTED_OCPUS": "1",
    "TWN_STOCK_EXPECTED_MEMORY_GB": "6",
    "TWN_STOCK_SHADOW_REQUIRED_SESSIONS": "5",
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
# static contract and the exact SQLite/site target linkage, before either
# authority symlink can move.  Hold the shared authority lock so a cache mirror
# cannot observe an interrupted bootstrap.
exec 9>"${LOCK}"
flock 9
(
  cd /opt/twn-stock/current
  /opt/twn-stock/runtime/venv/bin/python \
    scripts/ops/oci_bootstrap_contract.py \
    --database "${DB_SOURCE}" --site "${SITE_SOURCE}"
)

DB_RELEASE="${ROOT}/db/releases/${STAMP}"
SITE_RELEASE_ROOT="${ROOT}/site/releases/${STAMP}"
SITE_RELEASE="${SITE_RELEASE_ROOT}/dist"
test ! -e "${DB_RELEASE}"
test ! -L "${DB_RELEASE}"
test ! -e "${SITE_RELEASE_ROOT}"
test ! -L "${SITE_RELEASE_ROOT}"
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_secure_data_dirs.py \
  --root "${ROOT}" create-bootstrap-release --stamp "${STAMP}" >/dev/null
cp "${DB_SOURCE}" "${DB_RELEASE}/chip_strategy.db"
cp -a "${SITE_SOURCE}/." "${SITE_RELEASE}/"
chown -R twnstock:twnstock "${ROOT}/db/releases/${STAMP}" "${ROOT}/site/releases/${STAMP}"
chmod 0640 "${DB_RELEASE}/chip_strategy.db"
chmod -R u=rwX,g=rX,o= "${ROOT}/site/releases/${STAMP}"

# The sealer's rounded forecast is deliberately conservative, but recheck the
# real filesystem after cp/chown/chmod while the pipeline lock is still held.
# A failed gate leaves current untouched and the EXIT trap removes this release.
read -r available_blocks fragment_size < <(stat -f -c '%a %S' "${ROOT}")
if (( available_blocks * fragment_size < 8 * 1024 * 1024 * 1024 + 1024 * 1024 )); then
  echo "authority copy would leave less than 8 GiB free" >&2
  exit 1
fi
unset available_blocks fragment_size

PROMOTION_STARTED=true
ln -sfn "releases/${STAMP}" "${ROOT}/db/.current-new"
mv -Tf "${ROOT}/db/.current-new" "${ROOT}/db/current"
ln -sfn "releases/${STAMP}/dist" "${ROOT}/site/.current-new"
mv -Tf "${ROOT}/site/.current-new" "${ROOT}/site/current"
PROMOTION_COMMITTED=true

flock -u 9
exec 9>&-

# Run the ordinary storage/site authority verification before Persistent timers
# are enabled.  It owns the only pipeline flock while it runs and may checkpoint
# SQLite, so the final linked-contract/fsync gate must run after it.
runuser -u twnstock -- env \
  TWN_STOCK_MIN_FREE_GB=8 \
  /opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_pipeline.py verify --required-stage none

# Reacquire the shared authority lock, revalidate the activated DB/site target,
# and durably flush any SQLite checkpoint plus every promoted file/directory.
# No timer or manual writer can alter current between this final gate and its
# fsync while the lock is held.
exec 9>"${LOCK}"
flock 9
runuser -u twnstock -- \
  /opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_bootstrap_contract.py \
  --database "${ROOT}/db/current/chip_strategy.db" \
  --site "${ROOT}/site/current" \
  --fsync-promoted
flock -u 9
exec 9>&-

systemctl enable --now "${TIMERS[@]}"
/opt/twn-stock/runtime/venv/bin/python \
  /opt/twn-stock/current/scripts/ops/oci_secure_data_dirs.py \
  --root "${ROOT}" mark-bootstrap-complete >/dev/null

# Bootstrap is deliberately one-shot.  A future disaster restore requires an
# operator to remove the marker and reinstall this narrow sudo rule as root.
rm -f /etc/sudoers.d/twn-stock-bootstrap
echo "Bootstrapped and fully validated database/site authorities at ${STAMP}"
