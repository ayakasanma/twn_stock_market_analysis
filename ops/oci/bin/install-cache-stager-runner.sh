#!/usr/bin/env bash
set +x
set -euo pipefail

if [ "$#" -ne 0 ] || [ "$(id -u)" -ne 0 ]; then
  echo "install-cache-stager-runner accepts no arguments and must run as root" >&2
  exit 2
fi

RUNNER_VERSION="2.336.0"
RUNNER_SHA256="04cf0be1aff4c3ec3554466c39124ca250e3effd8873bb7e8d68535aa9505d5d"
RUNNER_USER="twnrunner"
RUNNER_GROUP="twnrunner"
RUNNER_ROOT="/opt/actions-runner-cache-stager"
TRANSFER_ROOT="/var/lib/twn-stock-authority-transfer"
REPOSITORY_URL="https://github.com/ayakasanma/twn_stock_market_analysis"
SERVICE_NAME="twn-stock-cache-stager-runner.service"
SERVICE_PATH="/etc/systemd/system/${SERVICE_NAME}"
ARCHIVE=""
TOKEN="${RUNNER_TOKEN:-}"
export -n TOKEN 2>/dev/null || true
CONFIGURED=false
CONFIG_ATTEMPTED=false
FIREWALL_RULE_ADDED=false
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
    if [ "${SERVICE_INSTALLED}" = true ]; then
      systemctl disable --now "${SERVICE_NAME}" >/dev/null 2>&1 || true
    fi
    if [ "${CONFIGURED}" = true ] || [ "${CONFIG_ATTEMPTED}" = true ]; then
      echo "runner runtime retained because registration may have reached GitHub" >&2
      echo "inspect the repository runner list and explicitly deregister before deleting it" >&2
    elif [ "${RUNTIME_OWNED}" = true ] && [ "${RUNNER_ROOT}" = "/opt/actions-runner-cache-stager" ] && [ ! -L "${RUNNER_ROOT}" ]; then
      rm -rf -- "${RUNNER_ROOT}"
    fi
  fi
  if [ "${status}" -ne 0 ] && [ "${FIREWALL_RULE_ADDED}" = true ] && \
    [ "${CONFIG_ATTEMPTED}" = false ]; then
    iptables -D OUTPUT -d 169.254.169.254 -p tcp --dport 80 \
      -m owner --uid-owner "${RUNNER_USER}" -j REJECT || true
  elif [ "${status}" -ne 0 ] && [ "${FIREWALL_RULE_ADDED}" = true ]; then
    echo "metadata firewall retained until explicit runner teardown" >&2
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
if [ -L "${TRANSFER_ROOT}" ] || { [ -e "${TRANSFER_ROOT}" ] && [ ! -d "${TRANSFER_ROOT}" ]; }; then
  echo "${TRANSFER_ROOT} must be a real directory, not a symlink or other file type" >&2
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
# Windows PowerShell 5 writes a UTF-8 BOM and CRLF when piping to a native
# process. Accept that transport without changing the actual GitHub token.
UTF8_BOM=$'\xEF\xBB\xBF'
TOKEN="${TOKEN#"${UTF8_BOM}"}"
TOKEN="$(printf '%s' "${TOKEN}" | tr -d '\015')"
unset UTF8_BOM
if [ -z "${TOKEN}" ]; then
  echo "GitHub runner registration token is empty" >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends ca-certificates curl iptables python3 sqlite3 zstd
unset DEBIAN_FRONTEND

if ! getent group "${RUNNER_GROUP}" >/dev/null; then
  groupadd --system "${RUNNER_GROUP}"
fi
if ! id "${RUNNER_USER}" >/dev/null 2>&1; then
  useradd --system --gid "${RUNNER_GROUP}" --create-home \
    --home-dir "/home/${RUNNER_USER}" --shell /usr/sbin/nologin "${RUNNER_USER}"
fi
if [ "$(id -u "${RUNNER_USER}")" -eq 0 ] || [ "$(id -gn "${RUNNER_USER}")" != "${RUNNER_GROUP}" ]; then
  echo "${RUNNER_USER} is not the dedicated unprivileged cache-stager account" >&2
  exit 1
fi
if [ "$(id -nG "${RUNNER_USER}" | tr ' ' '\n' | LC_ALL=C sort -u | paste -sd: -)" != \
  "${RUNNER_GROUP}" ]; then
  echo "${RUNNER_USER} must belong only to primary group ${RUNNER_GROUP}" >&2
  exit 1
fi

# OCI uses 169.254.169.254 for both IMDS HTTP and VCN DNS. Block only HTTP/80
# for the runner UID so it cannot obtain the waiter's instance-principal
# material while DNS on UDP/TCP 53 remains usable for GitHub and cache access.
if ! iptables -C OUTPUT -d 169.254.169.254 -p tcp --dport 80 \
  -m owner --uid-owner "${RUNNER_USER}" -j REJECT 2>/dev/null; then
  iptables -I OUTPUT -d 169.254.169.254 -p tcp --dport 80 \
    -m owner --uid-owner "${RUNNER_USER}" -j REJECT
  FIREWALL_RULE_ADDED=true
fi
iptables -C OUTPUT -d 169.254.169.254 -p tcp --dport 80 \
  -m owner --uid-owner "${RUNNER_USER}" -j REJECT

install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 "${RUNNER_ROOT}"
RUNTIME_OWNED=true
install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 "${TRANSFER_ROOT}"
if [ "$(stat -c '%U:%G:%a' "${TRANSFER_ROOT}")" != "${RUNNER_USER}:${RUNNER_GROUP}:700" ]; then
  echo "${TRANSFER_ROOT} ownership or mode is not isolated" >&2
  exit 1
fi

ARCHIVE="$(mktemp /tmp/actions-runner-linux-x64-${RUNNER_VERSION}.XXXXXX.tar.gz)"
curl --proto '=https' --tlsv1.2 -fL \
  "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz" \
  -o "${ARCHIVE}"
printf '%s  %s\n' "${RUNNER_SHA256}" "${ARCHIVE}" | sha256sum -c -
tar --extract --gzip --file "${ARCHIVE}" --directory "${RUNNER_ROOT}" --no-same-owner
bash "${RUNNER_ROOT}/bin/installdependencies.sh"
chown -R "${RUNNER_USER}:${RUNNER_GROUP}" "${RUNNER_ROOT}"
install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 \
  "${RUNNER_ROOT}/.home" "${RUNNER_ROOT}/.home/.cache" "${RUNNER_ROOT}/.home/.config"

if pgrep -u "${RUNNER_USER}" >/dev/null 2>&1; then
  echo "${RUNNER_USER} must have no running processes during registration" >&2
  exit 1
fi

CONFIG_ATTEMPTED=true
if ! (
  cd "${RUNNER_ROOT}"
  # Pass the supported secret input through a minimal inherited environment,
  # never argv.  With no other process running as twnrunner, the short-lived
  # value cannot be inspected by a concurrent process under that account.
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
    ./config.sh --unattended --ephemeral --disableupdate --replace \
      --url "${REPOSITORY_URL}" \
      --name "oci-cache-stager-e2" --labels "oci-cache-stager" --work "_work" \
      >/dev/null 2>&1
); then
  TOKEN=""
  unset TOKEN || true
  rm -rf -- "${RUNNER_ROOT}/_diag"
  install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 \
    "${RUNNER_ROOT}/_diag"
  echo "GitHub ephemeral runner registration failed" >&2
  exit 1
fi
CONFIGURED=true
TOKEN=""
unset TOKEN || true

# Remove configuration diagnostics before accepting work. The short-lived
# registration token is never written to a unit, environment file, or log.
rm -rf -- "${RUNNER_ROOT}/_diag"
install -d -o "${RUNNER_USER}" -g "${RUNNER_GROUP}" -m 0700 "${RUNNER_ROOT}/_diag"

install -o root -g root -m 0644 /dev/stdin "${SERVICE_PATH}" <<'UNIT'
[Unit]
Description=One-job GitHub cache-stager runner for the temporary OCI E2 host
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=twnrunner
Group=twnrunner
WorkingDirectory=/opt/actions-runner-cache-stager
Environment=HOME=/opt/actions-runner-cache-stager/.home
Environment=XDG_CACHE_HOME=/opt/actions-runner-cache-stager/.home/.cache
Environment=XDG_CONFIG_HOME=/opt/actions-runner-cache-stager/.home/.config
ExecStartPre=+/usr/sbin/iptables -C OUTPUT -d 169.254.169.254 -p tcp --dport 80 -m owner --uid-owner twnrunner -j REJECT
ExecStart=/opt/actions-runner-cache-stager/run.sh
ExecStopPost=-/usr/bin/rm -f /opt/actions-runner-cache-stager/.runner /opt/actions-runner-cache-stager/.credentials /opt/actions-runner-cache-stager/.credentials_rsaparams
Restart=no
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=full
ReadWritePaths=/opt/actions-runner-cache-stager /var/lib/twn-stock-authority-transfer

[Install]
WantedBy=multi-user.target
UNIT
SERVICE_INSTALLED=true

systemctl daemon-reload
systemctl start "${SERVICE_NAME}"
systemctl is-active --quiet "${SERVICE_NAME}"
echo "Started isolated one-job runner oci-cache-stager-e2; dispatch stage-oci-cache-transfer.yml on main."
