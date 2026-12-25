#!/usr/bin/env bash
set -euo pipefail

REPOSITORY_URL="${TWN_STOCK_REPOSITORY_URL:-git@github.com:ayakasanma/twn_stock_market_analysis.git}"
BRANCH="${TWN_STOCK_BRANCH:-main}"
BASE="${TWN_STOCK_APP_ROOT:-/opt/twn-stock}"
REPOSITORY="${BASE}/repository"
RELEASES="${BASE}/releases"
RUNTIME="${BASE}/runtime"
PYTHON_VERSION="3.11.15"
NODE_VERSION="22.23.1"
WRANGLER_VERSION="4.112.0"
PLAYWRIGHT_BROWSERS_PATH="${RUNTIME}/playwright"
SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
export PLAYWRIGHT_BROWSERS_PATH

if [ "$(id -u)" -ne 0 ]; then
  echo "sync-release must run as root" >&2
  exit 2
fi

python3 "${SOURCE_ROOT}/scripts/ops/oci_pipeline.py" \
  --root /srv/twn-stock validate-root >/dev/null
mkdir -p "${RELEASES}" "${RUNTIME}/releases" /srv/twn-stock/state
exec 9>/srv/twn-stock/locks/pipeline.lock
flock 9

# Keep publish controls readable by the read-only runner, but move every
# credential to a root-only EnvironmentFile that systemd reads before dropping
# privileges.  This also upgrades hosts that used the original combined file.
if [ -f /etc/twn-stock/pipeline.env ]; then
  python3 - /etc/twn-stock/pipeline.env /etc/twn-stock/secrets.env <<'PY'
import os
import pathlib
import tempfile

public_path = pathlib.Path(__import__("sys").argv[1])
secret_path = pathlib.Path(__import__("sys").argv[2])
secret_keys = {
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID",
    "FINMIND_TOKEN",
    "RCLONE_CONFIG_R2_ACCESS_KEY_ID",
    "RCLONE_CONFIG_R2_SECRET_ACCESS_KEY",
    "ALERT_SMTP_USER",
    "ALERT_SMTP_PASSWORD",
}

def assignment_key(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    key = stripped.split("=", 1)[0]
    return key if key.replace("_", "").isalnum() else None

secret_lines: dict[str, str] = {}
secret_order: list[str] = []
if secret_path.exists():
    for line in secret_path.read_text(encoding="utf-8").splitlines():
        key = assignment_key(line)
        if key in secret_keys:
            if key not in secret_lines:
                secret_order.append(key)
            secret_lines[key] = line

public_lines: list[str] = []
for line in public_path.read_text(encoding="utf-8").splitlines():
    key = assignment_key(line)
    if key in secret_keys:
        if key not in secret_lines:
            secret_order.append(key)
        secret_lines[key] = line
    else:
        public_lines.append(line)

def atomic_write(path: pathlib.Path, content: str, mode: int, gid: int) -> None:
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chown(temporary, 0, gid)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

twnstock_gid = __import__("grp").getgrnam("twnstock").gr_gid
atomic_write(public_path, "\n".join(public_lines).rstrip() + "\n", 0o640, twnstock_gid)
secret_content = "\n".join(secret_lines[key] for key in secret_order).rstrip() + "\n"
atomic_write(secret_path, secret_content, 0o600, 0)
PY
fi

if [ ! -d "${REPOSITORY}/.git" ]; then
  git clone --filter=blob:none "${REPOSITORY_URL}" "${REPOSITORY}"
fi
git -C "${REPOSITORY}" fetch --prune origin "${BRANCH}"
SHA="$(git -C "${REPOSITORY}" rev-parse "origin/${BRANCH}")"
RELEASE="${RELEASES}/${SHA}"
ACTIVE_RELEASE="$(readlink -f "${BASE}/current" 2>/dev/null || true)"
if [ "${TWN_STOCK_FORCE_SYNC:-false}" != "true" ] && \
  [ -n "${ACTIVE_RELEASE}" ] && \
  [ "${ACTIVE_RELEASE}" = "${RELEASE}" ] && \
  [ -d "${RELEASE}/frontend/node_modules" ] && \
  [ -x "${RUNTIME}/venv/bin/python" ]; then
  echo "Release ${SHA} is already active; skipping in-place rebuild."
  exit 0
fi

# Never mutate an already-active release directory in place (npm ci removes
# node_modules before reinstalling). Stage forced rebuilds of the same commit
# into a fresh timestamped worktree/runtime release instead.
RELEASE_ID="${SHA}"
if [ -n "${ACTIVE_RELEASE}" ] && [ "${ACTIVE_RELEASE}" = "${RELEASE}" ]; then
  RELEASE_ID="${SHA}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  RELEASE="${RELEASES}/${RELEASE_ID}"
fi

if [ ! -d "${RELEASE}" ]; then
  git -C "${REPOSITORY}" worktree add --detach "${RELEASE}" "${SHA}"
fi

RUNTIME_RELEASE="${RUNTIME}/releases/${RELEASE_ID}"
if [ ! -x "${RUNTIME_RELEASE}/venv/bin/python" ] || [ "$("${RUNTIME_RELEASE}/venv/bin/python" -c 'import platform; print(platform.python_version())' 2>/dev/null || true)" != "${PYTHON_VERSION}" ]; then
  rm -rf "${RUNTIME_RELEASE}"
  "${HOME}/.local/bin/uv" venv --python "${PYTHON_VERSION}" "${RUNTIME_RELEASE}/venv"
fi
"${HOME}/.local/bin/uv" pip install --python "${RUNTIME_RELEASE}/venv/bin/python" -r "${RELEASE}/requirements-production.txt"
install -d -m 0755 "${PLAYWRIGHT_BROWSERS_PATH}"
"${RUNTIME_RELEASE}/venv/bin/python" -m playwright install --with-deps chromium
chmod -R a+rX "${PLAYWRIGHT_BROWSERS_PATH}"

if [ "$(node --version)" != "v${NODE_VERSION}" ]; then
  echo "Expected Node v${NODE_VERSION}; found $(node --version)" >&2
  exit 1
fi
WRANGLER_OUTPUT="$(wrangler --version)"
WRANGLER_ACTUAL="$(printf '%s\n' "${WRANGLER_OUTPUT}" | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
if [ "${WRANGLER_ACTUAL}" != "${WRANGLER_VERSION}" ]; then
  echo "Expected Wrangler ${WRANGLER_VERSION}; found ${WRANGLER_OUTPUT}" >&2
  exit 1
fi

npm ci --prefix "${RELEASE}/frontend"
"${RUNTIME_RELEASE}/venv/bin/python" -m compileall -q "${RELEASE}/backend" "${RELEASE}/scripts"
(
  cd "${RELEASE}"
  "${RUNTIME_RELEASE}/venv/bin/python" -m unittest discover -s tests
)
npm test --prefix "${RELEASE}/frontend"

ln -sfn "releases/${RELEASE_ID}/venv" "${RUNTIME}/.venv-new"
ln -sfn "releases/${RELEASE_ID}" "${BASE}/.current-new"
mv -Tf "${RUNTIME}/.venv-new" "${RUNTIME}/venv"
mv -Tf "${BASE}/.current-new" "${BASE}/current"

# Keep only the active release plus the two newest rollback candidates.  A
# release owns both its git worktree/node_modules and its pinned Python venv.
mapfile -t STALE_RELEASES < <(
  find "${RELEASES}" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' \
    | sort -nr | tail -n +4 | cut -d' ' -f2-
)
for stale_release in "${STALE_RELEASES[@]}"; do
  stale_sha="$(basename "${stale_release}")"
  if [ "${stale_sha}" = "${RELEASE_ID}" ]; then
    continue
  fi
  git -C "${REPOSITORY}" worktree remove --force "${stale_release}" || rm -rf -- "${stale_release}"
  rm -rf -- "${RUNTIME}/releases/${stale_sha}"
done
git -C "${REPOSITORY}" worktree prune

install -d -o twnstock -g twnstock -m 0750 /var/lib/twn-stock-mirror /var/lib/twn-stock-mirror/releases
install -m 0755 "${RELEASE}/ops/oci/bin/run-stage.sh" /usr/local/sbin/twn-stock-run-stage
install -m 0755 "${RELEASE}/ops/oci/bin/backup.sh" /usr/local/sbin/twn-stock-backup
install -m 0755 "${RELEASE}/ops/oci/bin/verify-backup.sh" /usr/local/sbin/twn-stock-verify-backup
install -m 0755 "${RELEASE}/ops/oci/bin/mirror-authorities.sh" /usr/local/sbin/twn-stock-mirror-authorities
install -m 0755 "${RELEASE}/ops/oci/bin/notify-failure.py" /usr/local/sbin/twn-stock-notify-failure
install -m 0755 "${RELEASE}/ops/oci/bin/bootstrap-authorities.sh" /usr/local/sbin/twn-stock-bootstrap-authorities
install -m 0644 "${RELEASE}"/ops/oci/systemd/* /etc/systemd/system/
systemctl daemon-reload
echo 'twnrunner ALL=(twnstock) NOPASSWD: /usr/local/sbin/twn-stock-mirror-authorities' >/etc/sudoers.d/twn-stock-mirror
chmod 0440 /etc/sudoers.d/twn-stock-mirror

MARKER_RC=0
"${RUNTIME_RELEASE}/venv/bin/python" \
  "${RELEASE}/scripts/ops/oci_secure_data_dirs.py" \
  --root /srv/twn-stock bootstrap-marker-status >/dev/null 2>&1 || MARKER_RC=$?
if [ "${MARKER_RC}" -eq 3 ] && \
  [ ! -L /srv/twn-stock/db/current ] && \
  [ ! -L /srv/twn-stock/site/current ]; then
  echo 'twnrunner ALL=(root) NOPASSWD: /usr/local/sbin/twn-stock-bootstrap-authorities' >/etc/sudoers.d/twn-stock-bootstrap
  chmod 0440 /etc/sudoers.d/twn-stock-bootstrap
elif [ "${MARKER_RC}" -eq 0 ]; then
  rm -f /etc/sudoers.d/twn-stock-bootstrap
elif [ "${MARKER_RC}" -eq 3 ]; then
  echo "Refusing to re-grant bootstrap sudo while db/current or site/current already exists" >&2
  rm -f /etc/sudoers.d/twn-stock-bootstrap
else
  echo "Unsafe /srv/twn-stock/state/bootstrap-complete marker detected" >&2
  rm -f /etc/sudoers.d/twn-stock-bootstrap
  exit 1
fi

echo "Activated ${RELEASE_ID}"
