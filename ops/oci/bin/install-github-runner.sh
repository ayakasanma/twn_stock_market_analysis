#!/usr/bin/env bash
set -euo pipefail

TOKEN="${RUNNER_TOKEN:-${1:-}}"
if [ -z "${TOKEN}" ]; then
  read -r -s -p "Short-lived GitHub runner registration token: " TOKEN
  echo
fi
test -n "${TOKEN}"
RUNNER_VERSION="2.336.0"
RUNNER_SHA256="58b758e420b87093fbd4bfddd368074960053e2f1388f01848c82624b90f27d1"
RUNNER_ROOT="/opt/actions-runner"
REPOSITORY_URL="https://github.com/ayakasanma/twn_stock_market_analysis"
RUNNER_USER="twnrunner"

if ! id "${RUNNER_USER}" >/dev/null 2>&1; then
  sudo useradd --system --create-home --home-dir "/home/${RUNNER_USER}" --shell /bin/bash "${RUNNER_USER}"
fi
sudo usermod -a -G twnstock "${RUNNER_USER}"
sudo install -d -o "${RUNNER_USER}" -g "${RUNNER_USER}" "${RUNNER_ROOT}"
sudo install -d -o "${RUNNER_USER}" -g twnstock -m 0750 /var/lib/twn-stock-bootstrap
sudo install -d -o "${RUNNER_USER}" -g twnstock -m 0750 /var/lib/twn-stock-bootstrap/import
cd "${RUNNER_ROOT}"
if [ ! -x ./run.sh ]; then
  sudo -u "${RUNNER_USER}" curl -fL \
    "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-arm64-${RUNNER_VERSION}.tar.gz" \
    -o runner.tar.gz
  echo "${RUNNER_SHA256}  runner.tar.gz" | sha256sum -c -
  sudo -u "${RUNNER_USER}" tar xzf runner.tar.gz
  sudo -u "${RUNNER_USER}" rm runner.tar.gz
fi
if [ -f .service ]; then
  sudo ./svc.sh stop || true
  sudo ./svc.sh uninstall || true
fi
sudo rm -f .runner .credentials .credentials_rsaparams
sudo chown -R "${RUNNER_USER}:${RUNNER_USER}" "${RUNNER_ROOT}"
sudo -u "${RUNNER_USER}" ./config.sh --unattended --replace \
  --url "${REPOSITORY_URL}" --token "${TOKEN}" \
  --name "oci-a1-production" --labels "oci-bootstrap" --work "_work"
sudo ./svc.sh install "${RUNNER_USER}"
sudo ./svc.sh start
