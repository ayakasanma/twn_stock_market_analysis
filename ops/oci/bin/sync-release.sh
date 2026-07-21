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

mkdir -p "${RELEASES}" "${RUNTIME}/releases" /srv/twn-stock/state
exec 9>/srv/twn-stock/state/pipeline.lock
flock 9
if [ ! -d "${REPOSITORY}/.git" ]; then
  git clone --filter=blob:none "${REPOSITORY_URL}" "${REPOSITORY}"
fi
git -C "${REPOSITORY}" fetch --prune origin "${BRANCH}"
SHA="$(git -C "${REPOSITORY}" rev-parse "origin/${BRANCH}")"
RELEASE="${RELEASES}/${SHA}"

if [ ! -d "${RELEASE}" ]; then
  git -C "${REPOSITORY}" worktree add --detach "${RELEASE}" "${SHA}"
fi

RUNTIME_RELEASE="${RUNTIME}/releases/${SHA}"
if [ ! -x "${RUNTIME_RELEASE}/venv/bin/python" ] || [ "$("${RUNTIME_RELEASE}/venv/bin/python" -c 'import platform; print(platform.python_version())' 2>/dev/null || true)" != "${PYTHON_VERSION}" ]; then
  rm -rf "${RUNTIME_RELEASE}"
  "${HOME}/.local/bin/uv" venv --python "${PYTHON_VERSION}" "${RUNTIME_RELEASE}/venv"
fi
"${HOME}/.local/bin/uv" pip install --python "${RUNTIME_RELEASE}/venv/bin/python" -r "${RELEASE}/requirements-production.txt"
"${RUNTIME_RELEASE}/venv/bin/python" -m playwright install --with-deps chromium

if [ "$(node --version)" != "v${NODE_VERSION}" ]; then
  echo "Expected Node v${NODE_VERSION}; found $(node --version)" >&2
  exit 1
fi
if [ "$(wrangler --version | awk '{print $1}')" != "${WRANGLER_VERSION}" ]; then
  echo "Expected Wrangler ${WRANGLER_VERSION}; found $(wrangler --version)" >&2
  exit 1
fi

npm ci --prefix "${RELEASE}/frontend"
"${RUNTIME_RELEASE}/venv/bin/python" -m compileall -q "${RELEASE}/backend" "${RELEASE}/scripts"
(
  cd "${RELEASE}"
  "${RUNTIME_RELEASE}/venv/bin/python" -m unittest discover -s tests
)
npm test --prefix "${RELEASE}/frontend"

ln -sfn "releases/${SHA}/venv" "${RUNTIME}/.venv-new"
ln -sfn "releases/${SHA}" "${BASE}/.current-new"
mv -Tf "${RUNTIME}/.venv-new" "${RUNTIME}/venv"
mv -Tf "${BASE}/.current-new" "${BASE}/current"

install -m 0755 "${RELEASE}/ops/oci/bin/run-stage.sh" /usr/local/sbin/twn-stock-run-stage
install -m 0755 "${RELEASE}/ops/oci/bin/backup.sh" /usr/local/sbin/twn-stock-backup
install -m 0755 "${RELEASE}/ops/oci/bin/notify-failure.py" /usr/local/sbin/twn-stock-notify-failure
install -m 0755 "${RELEASE}/ops/oci/bin/bootstrap-authorities.sh" /usr/local/sbin/twn-stock-bootstrap-authorities
install -m 0644 "${RELEASE}"/ops/oci/systemd/* /etc/systemd/system/
systemctl daemon-reload
echo 'twnstock ALL=(root) NOPASSWD: /usr/local/sbin/twn-stock-bootstrap-authorities' >/etc/sudoers.d/twn-stock-bootstrap
chmod 0440 /etc/sudoers.d/twn-stock-bootstrap

echo "Activated ${SHA}"
