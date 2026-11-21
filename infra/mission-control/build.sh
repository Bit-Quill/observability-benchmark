#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Build Mission Control on a remote build host (see builder.sh): the app in a pinned Node container (npm ci from the
# committed lockfile), cfn-lint on the template, and the Mission Control tests, each at nice 19. Copies the built
# app back as OUT/app-dist.tgz plus OUT/build.log.
#   infra/mission-control/build.sh --state DIR --out DIR [--lock]
# --lock resolves the exact versions in package.json, writes package-lock.json and copies both back (first build only).
set -euo pipefail
cd "$(dirname "$0")/../.."
STATE=""; OUT=""; LOCK=0
while [ $# -gt 0 ]; do
  case $1 in --state) STATE=$2; shift 2;; --out) OUT=$2; shift 2;; --lock) LOCK=1; shift;; *) echo "unknown $1" >&2; exit 2;; esac
done
# shellcheck disable=SC1091
. "$STATE/builder.env"
mkdir -p "$OUT"
NODE_IMAGE=node:22.11.0-bookworm-slim@sha256:f035ba7ffee18f67200e2eb8018e0f13c954ec16338f264940f701997e3c12da
PY_IMAGE=python:3.12.7-slim-bookworm@sha256:60d9996b6a8a3689d36db740b49f4327be3be09a21122bd02fb8895abb38b50d
SSH=(ssh -F /dev/null -i "$KEY" ${PROXY:+-o "ProxyCommand=$PROXY"} -o ConnectTimeout=10 -o ServerAliveInterval=30 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STATE/known_hosts" ubuntu@"$IP")
SCP=(scp -F /dev/null -i "$KEY" ${PROXY:+-o "ProxyCommand=$PROXY"} -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STATE/known_hosts")
# the tracked tree (as deploy/oneclick.py ships it to the controller), so a test that reads or imports another file of
# the repository finds it on the build host too; node_modules and dist are not tracked. A tracked file missing from the
# working tree is skipped with a warning, as oneclick.py skips it, here instead of with GNU tar's --ignore-failed-read,
# which bsdtar (macOS) rejects
tracked_files() {
  git ls-files -z | while IFS= read -r -d '' f; do
    if [ -f "$f" ]; then printf '%s\0' "$f"; else echo "build.sh: skipped $f (tracked, not in the working tree)" >&2; fi
  done
}
# On macOS every file of a clone carries extended attributes (com.apple.provenance): bsdtar would store them as pax
# headers, which GNU tar on the build host warns about, and add an AppleDouble ._<name> entry for each file.
# --no-xattrs drops the headers and COPYFILE_DISABLE the ._ entries; GNU tar ignores the variable
export COPYFILE_DISABLE=1
tracked_files | tar --null --no-xattrs -T - -czf "$OUT/src.tgz"
"${SCP[@]}" "$OUT/src.tgz" ubuntu@"$IP":src.tgz
"${SSH[@]}" bash -s -- "$NODE_IMAGE" "$PY_IMAGE" "$LOCK" > "$OUT/build.log" 2>&1 <<'R' || { tail -40 "$OUT/build.log"; exit 1; }
set -euo pipefail
NODE_IMAGE=$1; PY_IMAGE=$2; LOCK=$3
if ! command -v docker > /dev/null; then
  sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io > /dev/null
  sudo usermod -aG docker ubuntu
fi
rm -rf ~/b && mkdir ~/b && tar -xzf ~/src.tgz -C ~/b
cd ~/b
D="sudo nice -n 19 docker run --rm -u $(id -u):$(id -g) -e HOME=/tmp -e npm_config_update_notifier=false -e PIP_DISABLE_PIP_VERSION_CHECK=1 -e PIP_NO_WARN_SCRIPT_LOCATION=1"
sudo docker pull -q "$NODE_IMAGE" > /dev/null; sudo docker pull -q "$PY_IMAGE" > /dev/null
echo "node image $NODE_IMAGE"
echo "python image $PY_IMAGE"
if [ "$LOCK" = 1 ]; then
  $D -v ~/b/mission-control:/w -w /w "$NODE_IMAGE" sh -c 'npm install --no-audit --no-fund --save-exact \
    @cloudscape-design/components@3 @cloudscape-design/global-styles@1 react@18.3.1 react-dom@18.3.1 && \
    npm install --no-audit --no-fund --save-exact --save-dev @types/react@18.3.12 @types/react-dom@18.3.1 \
    @vitejs/plugin-react@4.3.4 typescript@5.6.3 vite@5.4.11'
fi
$D -v ~/b/mission-control:/w -w /w "$NODE_IMAGE" sh -c 'npm ci --no-audit --no-fund && npm run build && npm test'
echo "BUILD=ok"
$D -v ~/b:/w -w /w "$PY_IMAGE" sh -c 'pip install -q --no-cache-dir cfn-lint==1.20.0 > /dev/null && PATH=/tmp/.local/bin:$PATH cfn-lint infra/mission-control/template.yaml'
echo "CFNLINT=ok"
# as root: a test runs a child interpreter with only PYTHONPATH set, which sees system site-packages, not a user site
DR="sudo nice -n 19 docker run --rm -e HOME=/tmp -e PIP_DISABLE_PIP_VERSION_CHECK=1 -e PIP_ROOT_USER_ACTION=ignore -e PYTHONDONTWRITEBYTECODE=1"
$DR -v ~/b:/w -w /w/harness "$PY_IMAGE" sh -c 'pip install -q --no-cache-dir pytest==8.3.4 PyYAML==6.0.2 boto3==1.35.99 numpy==2.1.3 pyarrow==18.1.0 requests==2.32.3 > /dev/null && \
  python -m pytest -q -p no:cacheprovider tests/test_mc_publish.py tests/test_mc_lambdas.py tests/test_campaign_eta.py tests/test_mc_replay.py tests/test_mc_hub_publish.py \
  tests/test_d191_publisher.py'
echo "TESTS=ok"
tar -czf ~/app-dist.tgz -C ~/b/mission-control/dist .
R
"${SCP[@]}" ubuntu@"$IP":app-dist.tgz "$OUT/app-dist.tgz"
if [ "$LOCK" = 1 ]; then
  "${SCP[@]}" ubuntu@"$IP":b/mission-control/package.json mission-control/package.json
  "${SCP[@]}" ubuntu@"$IP":b/mission-control/package-lock.json mission-control/package-lock.json
fi
grep -E '^(node image|python image|BUILD|CFNLINT|TESTS)|passed|failed' "$OUT/build.log"
echo "APP=$OUT/app-dist.tgz"
