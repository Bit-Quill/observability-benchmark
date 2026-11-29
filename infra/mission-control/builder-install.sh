#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Install (or update) the controller's combined-summary builder (D-407): obench.report.combined.builder as the
# always-running unit obench-mc-builder, which applies the Mission Control command build-combined for any campaign on
# this controller, finished or not (a campaign's engine exits when its campaign is done). Runs ON the controller as
# the controller user, with sudo for the systemd unit. It does not touch the engines, their units, code trees or
# venvs, the publisher or the tunnel: the builder is files under /opt/obench-mc/builder, run by the given python.
#   builder-install.sh BINDINGS PYTHON SRC_TGZ [BUCKET [DEPLOYMENT]]
# SRC_TGZ: a tar.gz of the repository's harness/ directory (tar -czf X harness), copied to the controller first.
# BUCKET and DEPLOYMENT: the Mission Control (hub) bucket and deployment id the publisher runs with; the builder then
# also reads commands/<DEPLOYMENT>--build/ there. Without them it reads only its local inbox (the tunnel mode).
set -euo pipefail
BINDINGS=$1; PY=$2; SRC=$3; BUCKET=${4:-}; DEP=${5:-}
[ "$BUCKET" != - ] || BUCKET=""; [ "$DEP" != - ] || DEP=""
if [ $# -gt 5 ]; then echo "too many arguments ($#)" >&2; exit 2; fi
if [ -n "$DEP" ] && { ! [[ $DEP =~ ^[a-z0-9]{2,21}$ ]] || [ "$DEP" = hub ]; }; then echo "bad deployment id $DEP" >&2; exit 2; fi
if [ -n "$BUCKET" ] && ! [[ $BUCKET =~ ^[a-z0-9][a-z0-9.-]{2,62}$ ]]; then echo "bad bucket name" >&2; exit 2; fi
[ -f "$BINDINGS" ] && [ -x "$PY" ] && [ -f "$SRC" ] || { echo "bindings, python or source tarball missing" >&2; exit 2; }
"$PY" -c "import numpy, pyarrow, yaml, boto3" || { echo "$PY lacks numpy, pyarrow, yaml or boto3" >&2; exit 2; }
D=/opt/obench-mc/builder
sudo mkdir -p $D
sudo chown -R "$(id -un)":"$(id -gn)" $D
N=$D/src.new.$$; mkdir -p $N && tar -xzf "$SRC" -C $N
[ -f $N/harness/obench/report/combined/builder.py ] || { echo "the tarball has no harness/obench/report/combined/builder.py" >&2; exit 2; }
if [ -d $D/src ]; then mv $D/src "$D/src.old.$(date +%s)"; fi
mv $N $D/src
find $D -maxdepth 1 -name 'src.old.*' -mmin +1 -exec rm -r {} + 2>/dev/null || true
ARGS="--bindings $BINDINGS${BUCKET:+ --bucket $BUCKET}${DEP:+ --deployment $DEP}"
sudo tee /etc/systemd/system/obench-mc-builder.service > /dev/null <<U
[Unit]
Description=obench Mission Control combined-summary builder (applies build-combined; one build at a time)
After=network-online.target
Wants=network-online.target
[Service]
User=$(id -un)
WorkingDirectory=$D/src/harness
Environment=PYTHONPATH=$D/src/harness
ExecStart=$PY -m obench.report.combined.builder $ARGS --interval 15
Restart=always
RestartSec=30
# a reinstall or restart leaves a running build alone: the builder finds its exit code again by its pid and rc file
KillMode=process
Nice=19
IOSchedulingClass=idle
CPUQuota=100%
MemoryMax=2G
TasksMax=64
NoNewPrivileges=true
StandardOutput=append:$D/builder.log
StandardError=append:$D/builder.log
[Install]
WantedBy=multi-user.target
U
sudo systemctl daemon-reload
sudo systemctl enable obench-mc-builder.service > /dev/null 2>&1
sudo systemctl restart obench-mc-builder.service
sleep 5
systemctl is-active obench-mc-builder.service
echo BUILDER=ok
