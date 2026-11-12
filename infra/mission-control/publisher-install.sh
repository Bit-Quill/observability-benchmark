#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Install (or update) the Mission Control publisher on a campaign controller. Runs ON the controller (piped over SSH
# by deploy/mc-up.sh) as the controller user, with sudo for the systemd unit. It does not touch the engine, its
# service, its code tree or its venv packages: the publisher, truth check and tunnel run from the obench package
# deployed with them (/opt/obench-mc/lib/obench, PYTHONPATH=/opt/obench-mc/lib) with the venv's python, at the lowest
# CPU and IO priority and with hard CPU and memory caps.
#   publisher-install.sh BUCKET BINDINGS PYTHON [URL SECRET_ID REGION]
set -euo pipefail
BUCKET=$1; BINDINGS=$2; PY=$3; URL=${4:-}; SID=${5:-}; REGION=${6:-us-west-2}
D=/opt/obench-mc
sudo mkdir -p $D/out
sudo chown -R "$(id -un)":"$(id -gn)" $D
# stop everything that runs from lib/ before lib/ is swapped (a lazy import from the moved lib would fail); the units
# are restarted below
sudo systemctl stop obench-mc-publisher.service obench-mc-tunnel.service obench-mc-truth.timer \
  obench-mc-truth.service 2>/dev/null || true
find $D/out -maxdepth 1 -name '*.json' -delete   # the restarted publisher rebuilds every document
# nothing an earlier publisher wrote survives a redeploy: the new one (with the current denylist) rebuilds it all
aws s3 rm "s3://$BUCKET/data/" --recursive --only-show-errors
install -m 0644 /tmp/obench-mc-explain-static.json $D/explain-static.json
mkdir -p $D/lib.new && tar -xzf /tmp/obench-mc-lib.tgz -C $D/lib.new && rm -f /tmp/obench-mc-lib.tgz
if [ -d "$D/lib" ]; then mv "$D/lib" "$D/lib.old.$(date +%s)"; fi
mv $D/lib.new $D/lib
find $D -maxdepth 1 -name 'lib.old.*' -mmin +1 -exec rm -r {} + 2>/dev/null || true
# the loose module files of earlier installs
rm -f $D/publish.py $D/explain.py $D/campaign_status.py $D/truthcheck.py $D/tunnel_server.py
mkdir -p $D/app.new && tar -xzf /tmp/obench-mc-app.tgz -C $D/app.new && rm -f /tmp/obench-mc-app.tgz
if [ -d "$D/app" ]; then mv "$D/app" "$D/app.old.$(date +%s)"; fi
mv $D/app.new $D/app
find $D -maxdepth 1 -name 'app.old.*' -mmin +1 -exec rm -r {} + 2>/dev/null || true
# tunnel mode: the same app on 127.0.0.1:8766 only, commands into each campaign's local inbox (reach it with ssh -L)
sudo tee /etc/systemd/system/obench-mc-tunnel.service > /dev/null <<U
[Unit]
Description=obench Mission Control, tunnel mode (loopback only; commands to the local inbox)
After=network-online.target
[Service]
User=$(id -un)
Environment=PYTHONPATH=$D/lib
ExecStart=$PY -m obench.mc.tunnel_server --app $D/app --data $D/out --bindings $BINDINGS --port 8766
Restart=always
RestartSec=10
Nice=19
CPUQuota=10%
MemoryMax=150M
NoNewPrivileges=true
StandardOutput=append:$D/tunnel.log
StandardError=append:$D/tunnel.log
[Install]
WantedBy=multi-user.target
U
mkdir -p $D/truth
rm -f /tmp/obench-mc-explain-static.json
if [ -n "$URL" ]; then
  # truth check every 2 minutes: the dashboard through the gate against the engine's own files (no LLM)
  sudo tee /etc/systemd/system/obench-mc-truth.service > /dev/null <<U
[Unit]
Description=obench Mission Control truth check (dashboard through the gate vs the engine files)
[Service]
Type=oneshot
User=$(id -un)
Environment=PYTHONPATH=$D/lib
ExecStart=$PY -m obench.mc.truthcheck --bindings $BINDINGS --url $URL --secret-id $SID --region $REGION --out $D/truth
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
else
  # no URL: no truth check; a unit left from an earlier deploy with URL would run a module of the old install
  sudo systemctl disable obench-mc-truth.timer > /dev/null 2>&1 || true
  sudo rm -f /etc/systemd/system/obench-mc-truth.service /etc/systemd/system/obench-mc-truth.timer
fi
sudo tee /etc/systemd/system/obench-mc-publisher.service > /dev/null <<U
[Unit]
Description=obench Mission Control publisher (read-only: engine files and S3 in, dashboard JSON out)
After=network-online.target
Wants=network-online.target
[Service]
User=$(id -un)
Environment=PYTHONPATH=$D/lib
ExecStart=$PY -m obench.mc.publish --bindings $BINDINGS --bucket $BUCKET --out $D/out --interval 60 --explain-static $D/explain-static.json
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
sudo systemctl enable obench-mc-tunnel.service > /dev/null 2>&1
sudo systemctl restart obench-mc-tunnel.service
if [ -n "$URL" ]; then sudo systemctl enable --now obench-mc-truth.timer > /dev/null 2>&1; fi
sleep 5
systemctl is-active obench-mc-publisher.service
echo PUBLISHER=ok
