#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Install (or update) the Mission Control publisher on a campaign controller. Runs ON the controller (piped over SSH
# by deploy/mc-up.sh) as the controller user, with sudo for the systemd unit. It does not touch the engine, its
# service, its code tree or its venv packages: the publisher is files under /opt/obench-mc (and the package
# obench_mc_lib, D-192), run by the venv's python with the lowest CPU and IO priority and hard CPU and memory caps.
#   publisher-install.sh BUCKET BINDINGS PYTHON [URL SECRET_ID REGION [INSTANCE [DEPLOYMENT]]]
# INSTANCE installs an extra publisher that feeds another Mission Control stack's bucket from this controller
# (/opt/obench-mc-INSTANCE, units obench-mc-publisher-INSTANCE and obench-mc-truth-INSTANCE). An extra instance gets
# no tunnel unit: the controller's own instance serves the local inbox.
# DEPLOYMENT feeds the account's hub (D-109): the publisher, the truth check and the tunnel run with --deployment, and
# instead of clearing all of data/ only this deployment's own documents and index file are deleted before the start
# (publish.py --clean-only; refused when the hub keeps ended runs of a deployment with this id).
set -euo pipefail
BUCKET=$1; BINDINGS=$2; PY=$3; URL=${4:-}; SID=${5:-}; REGION=${6:-us-west-2}; INSTANCE=${7:-}; DEP=${8:-}
# "-" stands for an empty value (ssh drops empty arguments; deploy/mc-up.sh sends "-" instead)
[ "$INSTANCE" != - ] || INSTANCE=""; [ "$DEP" != - ] || DEP=""
if [ $# -gt 8 ]; then echo "too many arguments ($#): a value with a space or a shifted argument" >&2; exit 2; fi
if [ -n "$INSTANCE" ] && ! [[ $INSTANCE =~ ^[a-z0-9][a-z0-9-]{0,39}$ ]]; then echo "bad instance name $INSTANCE" >&2; exit 2; fi
if [ -n "$DEP" ] && { ! [[ $DEP =~ ^[a-z0-9]{2,21}$ ]] || [ "$DEP" = hub ]; }; then echo "bad deployment id $DEP" >&2; exit 2; fi
DA=${DEP:+ --deployment $DEP}
SFX=${INSTANCE:+-$INSTANCE}
D=/opt/obench-mc$SFX
sudo mkdir -p $D/out
sudo chown -R "$(id -un)":"$(id -gn)" $D
sudo systemctl stop obench-mc-publisher$SFX.service 2>/dev/null || true
find $D/out -maxdepth 1 -name '*.json' -delete   # the restarted publisher rebuilds every document
# nothing an earlier publisher wrote survives a redeploy: the new one (with the current denylist) rebuilds it all
if [ -z "$DEP" ]; then aws s3 rm "s3://$BUCKET/data/" --recursive --only-show-errors; fi
# the obench modules publish.py imports (tools/mc_publisher_lib.py, D-192), in place before publish.py is replaced
rm -rf $D/obench_mc_lib.new && mkdir $D/obench_mc_lib.new && tar -xzf /tmp/obench-mc-lib.tgz -C $D/obench_mc_lib.new
rm -rf $D/obench_mc_lib && mv $D/obench_mc_lib.new/obench_mc_lib $D/obench_mc_lib
rm -rf $D/obench_mc_lib.new && rm -f /tmp/obench-mc-lib.tgz
install -m 0644 /tmp/obench-mc-publish.py $D/publish.py
install -m 0644 /tmp/obench-mc-explain.py $D/explain.py
install -m 0644 /tmp/obench-mc-campaign_status.py $D/campaign_status.py
install -m 0644 /tmp/obench-mc-explain-static.json $D/explain-static.json
install -m 0644 /tmp/obench-mc-truthcheck.py $D/truthcheck.py
install -m 0644 /tmp/obench-mc-tunnel_server.py $D/tunnel_server.py
mkdir -p $D/app.new && tar -xzf /tmp/obench-mc-app.tgz -C $D/app.new && rm -f /tmp/obench-mc-app.tgz
if [ -d "$D/app" ]; then mv "$D/app" "$D/app.old.$(date +%s)"; fi
mv $D/app.new $D/app
find $D -maxdepth 1 -name 'app.old.*' -mmin +1 -exec rm -r {} + 2>/dev/null || true
rm -f /tmp/obench-mc-tunnel_server.py
if [ -z "$INSTANCE" ]; then
# tunnel mode: the same app on 127.0.0.1:8766 only, commands into each campaign's local inbox (reach it with ssh -L)
sudo tee /etc/systemd/system/obench-mc-tunnel.service > /dev/null <<U
[Unit]
Description=obench Mission Control, tunnel mode (loopback only; commands to the local inbox)
After=network-online.target
[Service]
User=$(id -un)
ExecStart=$PY $D/tunnel_server.py --app $D/app --data $D/out --bindings $BINDINGS --port 8766$DA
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
fi
mkdir -p $D/truth
if [ -n "$DEP" ]; then   # the hub: only this deployment's own keys and index file (other deployments' data stays)
  $PY $D/publish.py --bindings $BINDINGS --bucket $BUCKET --deployment $DEP --clean-only
fi
rm -f /tmp/obench-mc-publish.py /tmp/obench-mc-explain.py /tmp/obench-mc-campaign_status.py /tmp/obench-mc-explain-static.json /tmp/obench-mc-truthcheck.py
if [ -n "$URL" ]; then
  # truth check every 2 minutes: the dashboard through the gate against the engine's own files (no LLM)
  sudo tee /etc/systemd/system/obench-mc-truth$SFX.service > /dev/null <<U
[Unit]
Description=obench Mission Control truth check (dashboard through the gate vs the engine files)
[Service]
Type=oneshot
User=$(id -un)
ExecStart=$PY $D/truthcheck.py --bindings $BINDINGS --url $URL --secret-id $SID --region $REGION --out $D/truth$DA
SuccessExitStatus=3
Nice=19
IOSchedulingClass=idle
CPUQuota=10%
MemoryMax=150M
NoNewPrivileges=true
StandardOutput=append:$D/truth.log
StandardError=append:$D/truth.log
U
  sudo tee /etc/systemd/system/obench-mc-truth$SFX.timer > /dev/null <<U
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
sudo tee /etc/systemd/system/obench-mc-publisher$SFX.service > /dev/null <<U
[Unit]
Description=obench Mission Control publisher (read-only: engine files and S3 in, dashboard JSON out)
After=network-online.target
Wants=network-online.target
[Service]
User=$(id -un)
ExecStart=$PY $D/publish.py --bindings $BINDINGS --bucket $BUCKET --out $D/out --interval 60 --explain-static $D/explain-static.json$DA
Restart=always
RestartSec=60
Nice=19
IOSchedulingClass=idle
CPUSchedulingPolicy=idle
CPUQuota=15%
MemoryMax=600M
MemoryHigh=500M
TasksMax=32
NoNewPrivileges=true
ProtectSystem=full
StandardOutput=append:$D/publisher.log
StandardError=append:$D/publisher.log
[Install]
WantedBy=multi-user.target
U
sudo systemctl daemon-reload
sudo systemctl enable obench-mc-publisher$SFX.service > /dev/null 2>&1
sudo systemctl restart obench-mc-publisher$SFX.service
if [ -z "$INSTANCE" ]; then
  sudo systemctl enable obench-mc-tunnel.service > /dev/null 2>&1
  sudo systemctl restart obench-mc-tunnel.service
fi
if [ -n "$URL" ]; then sudo systemctl enable --now obench-mc-truth$SFX.timer > /dev/null 2>&1; fi
sleep 5
systemctl is-active obench-mc-publisher$SFX.service
echo PUBLISHER=ok
