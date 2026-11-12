#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Bootstrap an Ubuntu 24.04 (arm64 or x86_64) pilot host: Docker + compose, Python venv for obgen and the
# OpenSearch/ClickHouse probe clients, and the official ClickHouse release (sha512-verified, unmodified).
# Usage: CH_VERSION=26.10.2.103 bash bootstrap-host.sh      (idempotent; last log line is EXIT=<code>)
set -euo pipefail
CH_VERSION="${CH_VERSION:-26.10.2.103}"
CH_TAG="v${CH_VERSION}-stable"
ARCH="$(dpkg --print-architecture)"   # arm64 | amd64
WORK="${WORK:-$HOME/work}"
mkdir -p "$WORK"/{bin,logs,out,seed,data,ch,evidence}

sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io docker-compose-v2 git jq python3-venv python3-dev \
  build-essential sysstat zstd curl ca-certificates >/dev/null
sudo usermod -aG docker "$USER" || true
sudo sysctl -q -w vm.max_map_count=262144

# Python environment (obgen + clients)
if [ ! -x "$WORK/venv/bin/python" ]; then python3 -m venv "$WORK/venv"; fi
"$WORK/venv/bin/pip" install -q --upgrade pip
"$WORK/venv/bin/pip" install -q 'pyarrow>=17' 'numpy>=1.26' requests requests-aws4auth boto3 'opensearch-py>=2.6' pytest

# ClickHouse: official GitHub release tgz assets, sha512 verified, installed with the shipped install scripts.
if ! command -v clickhouse >/dev/null 2>&1 || ! clickhouse --version | grep -q "$CH_VERSION"; then
  cd "$WORK/ch"
  base="https://github.com/ClickHouse/ClickHouse/releases/download/${CH_TAG}"
  for p in clickhouse-common-static clickhouse-server clickhouse-client; do
    f="${p}-${CH_VERSION}-${ARCH}.tgz"
    [ -f "$f" ] || curl -fsSL -o "$f" "$base/$f"
    curl -fsSL -o "$f.sha512" "$base/$f.sha512"
    sha512sum -c "$f.sha512"
    tar -xzf "$f"
  done
  sudo "clickhouse-common-static-${CH_VERSION}/install/doinst.sh"
  # server doinst.sh runs `clickhouse install`; with no TTY it creates the default user with an empty password,
  # which is acceptable because the server listens on localhost only (default listen_host) and the SG has no CH ports.
  sudo "clickhouse-server-${CH_VERSION}/install/doinst.sh" configure < /dev/null
  sudo "clickhouse-client-${CH_VERSION}/install/doinst.sh"
fi
clickhouse --version
echo "EXIT=0"
