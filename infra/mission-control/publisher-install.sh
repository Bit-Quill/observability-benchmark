#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Install (or update) the Mission Control publisher on a campaign controller. Runs ON the controller (piped over SSH
# by deploy/mc-up.sh) as the controller user, with sudo for the systemd unit. It does not touch the engine, its
# service, its code tree or its venv packages: the publisher is two files under /opt/obench-mc, run by the venv's
# python with the lowest CPU and IO priority and hard CPU and memory caps.
#   publisher-install.sh BUCKET BINDINGS PYTHON [URL SECRET_ID REGION]
set -euo pipefail
BUCKET=$1; BINDINGS=$2; PY=$3; URL=${4:-}; SID=${5:-}; REGION=${6:-us-west-2}
D=/opt/obench-mc
sudo mkdir -p $D/out
sudo chown -R "$(id -un)":"$(id -gn)" $D
sudo systemctl stop obench-mc-publisher.service 2>/dev/null || true
find $D/out -maxdepth 1 -name '*.json' -delete   # the restarted publisher rebuilds every document
# nothing an earlier publisher wrote survives a redeploy: the new one (with the current denylist) rebuilds it all
aws s3 rm "s3://$BUCKET/data/" --recursive --only-show-errors
install -m 0644 /tmp/obench-mc-publish.py $D/publish.py
install -m 0644 /tmp/obench-mc-explain.py $D/explain.py
install -m 0644 /tmp/obench-mc-campaign_status.py $D/campaign_status.py
install -m 0644 /tmp/obench-mc-explain-static.json $D/explain-static.json
install -m 0644 /tmp/obench-mc-truthcheck.py $D/truthcheck.py
mkdir -p $D/truth
rm -f /tmp/obench-mc-publish.py /tmp/obench-mc-explain.py /tmp/obench-mc-campaign_status.py /tmp/obench-mc-explain-static.json /tmp/obench-mc-truthcheck.py
if [ -n "$URL" ]; then
  # truth check every 2 minutes: the dashboard through the gate against the engine's own files (no LLM)
  sudo tee /etc/systemd/system/obench-mc-truth.service > /dev/null <<U
[Unit]
Description=obench Mission Control truth check (dashboard through the gate vs the engine files)
[Service]
Type=oneshot
User=$(id -un)
ExecStart=$PY $D/truthcheck.py --bindings $BINDINGS --url $URL --secret-id $SID --region $REGION --out $D/truth
SuccessExitStatus=3
Nice=19
IOSchedulingClass=idle
CPUQuota=10%
MemoryMax=150M
NoNewPrivileges=true
StandardOutput=append:$D/truth.log
StandardError=append:$D/truth.log
U
  sudo tee /etc/systemd/system/obench-mc-truth.timer > /dev/null <<U
[Unit]
Description=obench Mission Control truth check every 2 minutes
[Timer]
OnBootSec=120
OnUnitActiveSec=120
AccuracySec=5
[Install]
WantedBy=timers.target
U
fi
sudo tee /etc/systemd/system/obench-mc-publisher.service > /dev/null <<U
[Unit]
Description=obench Mission Control publisher (read-only: engine files and S3 in, dashboard JSON out)
After=network-online.target
Wants=network-online.target
[Service]
User=$(id -un)
ExecStart=$PY $D/publish.py --bindings $BINDINGS --bucket $BUCKET --out $D/out --interval 60 --explain-static $D/explain-static.json
Restart=always
RestartSec=60
Nice=19
IOSchedulingClass=idle
CPUSchedulingPolicy=idle
CPUQuota=15%
MemoryMax=300M
MemoryHigh=250M
TasksMax=32
NoNewPrivileges=true
ProtectSystem=full
StandardOutput=append:$D/publisher.log
StandardError=append:$D/publisher.log
[Install]
WantedBy=multi-user.target
U
sudo systemctl daemon-reload
sudo systemctl enable obench-mc-publisher.service > /dev/null 2>&1
sudo systemctl restart obench-mc-publisher.service
if [ -n "$URL" ]; then sudo systemctl enable --now obench-mc-truth.timer > /dev/null 2>&1; fi
sleep 5
systemctl is-active obench-mc-publisher.service
echo PUBLISHER=ok
