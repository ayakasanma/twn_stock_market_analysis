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

sudo install -d -o twnstock -g twnstock "${RUNNER_ROOT}"
cd "${RUNNER_ROOT}"
if [ ! -x ./run.sh ]; then
  curl -fL "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-arm64-${RUNNER_VERSION}.tar.gz" -o runner.tar.gz
  echo "${RUNNER_SHA256}  runner.tar.gz" | sha256sum -c -
  tar xzf runner.tar.gz
  rm runner.tar.gz
fi
sudo -u twnstock ./config.sh --unattended --replace \
  --url "${REPOSITORY_URL}" --token "${TOKEN}" \
  --name "oci-a1-production" --labels "oci-bootstrap" --work "_work"
sudo ./svc.sh install twnstock
sudo ./svc.sh start
