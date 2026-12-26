#!/usr/bin/env bash
set +x
set -euo pipefail

if [ "$#" -ne 0 ] || [ "$(id -u)" -ne 0 ]; then
  echo "install-github-runner accepts no arguments and must run as root" >&2
  exit 2
fi

umask 077
RUNNER_VERSION="2.339.1"
RUNNER_SHA256="e281e58381a03c67a5f4387b0323ac57c879e24872a46e14570b1ef0690f49d0"
RUNNER_USER="twnrunner"
RUNNER_GROUP="twnrunner"
RUNNER_HOME="/home/twnrunner"
RUNNER_ROOT="/opt/actions-runner"
BOOTSTRAP_ROOT="/var/lib/twn-stock-bootstrap"
REPOSITORY_URL="https://github.com/ayakasanma/twn_stock_market_analysis"
SERVICE_NAME="twn-stock-github-runner.service"
SERVICE_PATH="/etc/systemd/system/${SERVICE_NAME}"
ARCHIVE=""
TOKEN="${RUNNER_TOKEN:-}"
export -n TOKEN 2>/dev/null || true
CONFIGURED=false
CONFIG_ATTEMPTED=false
RUNTIME_OWNED=false
SERVICE_INSTALLED=false
unset RUNNER_TOKEN || true

cleanup() {
  local status=$?
  set +x
  TOKEN=""
  unset TOKEN || true
  if [ -n "${ARCHIVE}" ]; then
    rm -f -- "${ARCHIVE}"
  fi
  if [ "${status}" -ne 0 ]; then
    if [ "${CONFIGURED}" = true ] || [ "${CONFIG_ATTEMPTED}" = true ]; then
      if [ "${SERVICE_INSTALLED}" = true ]; then
        systemctl disable --now "${SERVICE_NAME}" >/dev/null 2>&1 || true
      fi
      echo "runner runtime was retained because registration may have reached GitHub" >&2
      echo "check the repository runner list, then explicitly deregister from ${RUNNER_ROOT} with config.sh remove and a fresh GitHub removal token before deleting the runtime" >&2
    elif [ "${RUNTIME_OWNED}" = true ] && \
      [ "${RUNNER_ROOT}" = "/opt/actions-runner" ] && \
      [ -d "${RUNNER_ROOT}" ] && [ ! -L "${RUNNER_ROOT}" ]; then
      rm -rf -- "${RUNNER_ROOT}"
    fi
  fi
  exit "${status}"
}
trap cleanup EXIT

if [ -L "${RUNNER_ROOT}" ] || [ -e "${RUNNER_ROOT}" ]; then
  echo "${RUNNER_ROOT} must be absent before installing a fresh runner" >&2
  exit 1
fi
if [ -L "${SERVICE_PATH}" ] || [ -e "${SERVICE_PATH}" ]; then
  echo "${SERVICE_PATH} already exists; deregister and remove the previous runner first" >&2
  exit 1
fi
for path in "${RUNNER_HOME}" "${BOOTSTRAP_ROOT}" "${BOOTSTRAP_ROOT}/import"; do
  if [ -L "${path}" ] || { [ -e "${path}" ] && [ ! -d "${path}" ]; }; then
    echo "${path} must be a real directory, not a symlink or other file type" >&2
    exit 1
  fi
done

if ! getent group twnstock >/dev/null; then
  echo "required authority group twnstock does not exist" >&2
  exit 1
fi
if ! getent group "${RUNNER_GROUP}" >/dev/null; then
  groupadd --system "${RUNNER_GROUP}"
fi
if [ "$(getent group "${RUNNER_GROUP}" | cut -d: -f3)" -eq 0 ]; then
  echo "${RUNNER_GROUP} must not resolve to the root group" >&2
  exit 1
fi
if ! id "${RUNNER_USER}" >/dev/null 2>&1; then
  useradd --system --gid "${RUNNER_GROUP}" --create-home \
    --home-dir "${RUNNER_HOME}" --shell /usr/sbin/nologin "${RUNNER_USER}"
fi
if [ "$(id -u "${RUNNER_USER}")" -eq 0 ] || \
  [ "$(id -gn "${RUNNER_USER}")" != "${RUNNER_GROUP}" ] || \
  [ "$(getent passwd "${RUNNER_USER}" | cut -d: -f6)" != "${RUNNER_HOME}" ] || \
  [ "$(getent passwd "${RUNNER_USER}" | cut -d: -f7)" != "/usr/sbin/nologin" ]; then
  echo "${RUNNER_USER} is not the dedicated unprivileged runner account" >&2
  exit 1
fi

has_twnstock=false
while IFS= read -r group; do
  case "${group}" in
    "${RUNNER_GROUP}") ;;
    twnstock) has_twnstock=true ;;
    *)
      echo "${RUNNER_USER} must not belong to supplemental group ${group}" >&2
      exit 1
      ;;
  esac
done < <(id -nG "${RUNNER_USER}" | tr ' ' '\n' | sed '/^$/d')
if [ "${has_twnstock}" = false ]; then
  usermod -a -G twnstock "${RUNNER_USER}"
fi
if [ "$(id -nG "${RUNNER_USER}" | tr ' ' '\n' | sort -u | paste -sd: -)" != \
  "$(printf '%s\n' "${RUNNER_GROUP}" twnstock | sort -u | paste -sd: -)" ]; then
  echo "${RUNNER_USER} must have only ${RUNNER_GROUP} and twnstock group membership" >&2
  exit 1
fi

install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 "${RUNNER_HOME}"
install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 "${RUNNER_ROOT}"
RUNTIME_OWNED=true
if find "${RUNNER_ROOT}" -mindepth 1 -print -quit | grep -q .; then
  echo "${RUNNER_ROOT} is not empty" >&2
  exit 1
fi
install -d -o root -g twnstock -m 0750 "${BOOTSTRAP_ROOT}"
install -d -o "${RUNNER_USER}" -g twnstock -m 0750 \
  "${BOOTSTRAP_ROOT}/import"
for expected in \
  "${RUNNER_HOME}|${RUNNER_USER}:${RUNNER_GROUP}:700" \
  "${RUNNER_ROOT}|${RUNNER_USER}:${RUNNER_GROUP}:700" \
  "${BOOTSTRAP_ROOT}|root:twnstock:750" \
  "${BOOTSTRAP_ROOT}/import|${RUNNER_USER}:twnstock:750"; do
  path="${expected%%|*}"
  metadata="${expected#*|}"
  if [ "$(stat -c '%U:%G:%a' "${path}")" != "${metadata}" ]; then
    echo "${path} ownership or mode is not exact" >&2
    exit 1
  fi
done
unset expected path metadata

ARCHIVE="$(mktemp "/tmp/actions-runner-linux-arm64-${RUNNER_VERSION}.XXXXXX.tar.gz")"
if [ ! -f "${ARCHIVE}" ] || [ -L "${ARCHIVE}" ] || \
  [ "$(stat -c '%U:%G:%a' "${ARCHIVE}")" != "root:root:600" ]; then
  echo "runner archive must be a root-owned 0600 regular file" >&2
  exit 1
fi
curl --proto '=https' --tlsv1.2 -fL \
  "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-arm64-${RUNNER_VERSION}.tar.gz" \
  -o "${ARCHIVE}"
printf '%s  %s\n' "${RUNNER_SHA256}" "${ARCHIVE}" | sha256sum -c -
if [ ! -f "${ARCHIVE}" ] || [ -L "${ARCHIVE}" ] || \
  [ "$(stat -c '%U:%G:%a' "${ARCHIVE}")" != "root:root:600" ]; then
  echo "verified runner archive metadata changed unexpectedly" >&2
  exit 1
fi
tar --extract --gzip --file "${ARCHIVE}" --directory "${RUNNER_ROOT}" --no-same-owner
bash "${RUNNER_ROOT}/bin/installdependencies.sh"
chown -R "${RUNNER_USER}:${RUNNER_GROUP}" "${RUNNER_ROOT}"
chmod 0700 "${RUNNER_ROOT}"
install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 \
  "${RUNNER_ROOT}/.home" "${RUNNER_ROOT}/.home/.cache" \
  "${RUNNER_ROOT}/.home/.config"
if [ "$(stat -c '%U:%G:%a' "${RUNNER_ROOT}")" != \
  "${RUNNER_USER}:${RUNNER_GROUP}:700" ]; then
  echo "${RUNNER_ROOT} ownership or mode changed during extraction" >&2
  exit 1
fi

if [ -z "${TOKEN}" ]; then
  if [ -t 0 ]; then
    read -r -s -p "Short-lived GitHub runner registration token: " TOKEN </dev/tty
    printf '\n' >/dev/tty
  else
    IFS= read -r TOKEN || [ -n "${TOKEN}" ]
  fi
fi
# Windows PowerShell 5 may add a UTF-8 BOM and CRLF when piping to a native
# process. Normalize only that transport framing, not token whitespace.
UTF8_BOM=$'\xEF\xBB\xBF'
TOKEN="${TOKEN#"${UTF8_BOM}"}"
TOKEN="$(printf '%s' "${TOKEN}" | tr -d '\015')"
unset UTF8_BOM
if [ -z "${TOKEN}" ]; then
  echo "GitHub runner registration token is empty" >&2
  exit 1
fi

if pgrep -u "${RUNNER_USER}" >/dev/null 2>&1; then
  echo "${RUNNER_USER} must have no running processes during registration" >&2
  exit 1
fi

CONFIG_ATTEMPTED=true
if ! (
  cd "${RUNNER_ROOT}"
  # The runner supports ACTIONS_RUNNER_INPUT_TOKEN and removes that variable
  # after reading it.  Keep it out of argv (including an `env KEY=value`
  # wrapper), and start from a minimal exported environment so unrelated root
  # secrets cannot cross the privilege boundary.
  while IFS= read -r exported_name; do
    unset "${exported_name}" 2>/dev/null || true
  done < <(compgen -e)
  export HOME="${RUNNER_ROOT}/.home"
  export XDG_CACHE_HOME="${RUNNER_ROOT}/.home/.cache"
  export XDG_CONFIG_HOME="${RUNNER_ROOT}/.home/.config"
  export PATH="/usr/local/bin:/usr/bin:/bin"
  export LANG="C.UTF-8"
  export ACTIONS_RUNNER_INPUT_TOKEN="${TOKEN}"
  /usr/sbin/runuser --preserve-environment -u "${RUNNER_USER}" -- \
    ./config.sh --unattended --disableupdate --replace \
      --url "${REPOSITORY_URL}" \
      --name "oci-a1-production" --labels "oci-bootstrap" --work "_work" \
      >/dev/null 2>&1
); then
  TOKEN=""
  unset TOKEN || true
  rm -rf -- "${RUNNER_ROOT}/_diag"
  install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 \
    "${RUNNER_ROOT}/_diag"
  echo "GitHub persistent runner registration failed" >&2
  exit 1
fi
CONFIGURED=true
TOKEN=""
unset TOKEN || true

rm -rf -- "${RUNNER_ROOT}/_diag"
install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 \
  "${RUNNER_ROOT}/_diag"

install -o root -g root -m 0644 /dev/stdin "${SERVICE_PATH}" <<'UNIT'
[Unit]
Description=Persistent GitHub Actions runner for the OCI A1 production host
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=twnrunner
Group=twnrunner
SupplementaryGroups=twnstock
WorkingDirectory=/opt/actions-runner
Environment=HOME=/opt/actions-runner/.home
Environment=XDG_CACHE_HOME=/opt/actions-runner/.home/.cache
Environment=XDG_CONFIG_HOME=/opt/actions-runner/.home/.config
ExecStart=/opt/actions-runner/run.sh
Restart=always
RestartSec=5
KillMode=control-group
KillSignal=SIGTERM
TimeoutStopSec=5min
UMask=0077
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
SERVICE_INSTALLED=true
if [ "$(stat -c '%U:%G:%a' "${SERVICE_PATH}")" != "root:root:644" ]; then
  echo "${SERVICE_PATH} ownership or mode is not exact" >&2
  exit 1
fi

systemctl daemon-reload
systemctl start "${SERVICE_NAME}"
systemctl is-active --quiet "${SERVICE_NAME}"
systemctl enable "${SERVICE_NAME}"
echo "Started persistent runner oci-a1-production; dispatch exactly one fresh bootstrap workflow."
