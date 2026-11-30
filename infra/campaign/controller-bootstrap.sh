#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Controller bootstrap (runs on the controller as ubuntu). Installs the AWS CLI, a venv with the harness, systemd units
# for the engine and the loopback-only status page. Expects /opt/obench-campaign/src (code), bindings.yaml, keys/,
# stacks/<run>/env.json already copied. SPEC (relative to the code tree) selects the campaign spec the engine runs.
set -euo pipefail
H=/opt/obench-campaign
SPEC=${SPEC:?set SPEC to the campaign spec, relative to the code tree (a file in campaigns/)}
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv python3-pip rsync unzip jq > /dev/null
if ! command -v aws > /dev/null; then
  cd /tmp && curl -sSo awscliv2.zip https://awscli.amazonaws.com/awscli-exe-linux-aarch64.zip && unzip -qo awscliv2.zip \
    && sudo ./aws/install > /dev/null && cd -
fi
python3 -m venv $H/venv
$H/venv/bin/pip install -q -e "$H/src/harness[test]"
mkdir -p ~/.aws
# one profile per other account in the bindings: the engine assumes that account's campaign role from here
{
echo "[default]"
$H/venv/bin/python - "$H/bindings.yaml" <<'P'
import sys, yaml
b = yaml.safe_load(open(sys.argv[1]))
print("region = %s" % b.get("region", "us-west-2"))      # the deployment's region (D-171)
for k, a in b["accounts"].items():
    if a.get("profile"):
        print("[profile %s]\nrole_arn = arn:aws:iam::%s:role/obench-%s-xacct\ncredential_source = Ec2InstanceMetadata\n"
              "region = %s\nduration_seconds = 3600" % (a["profile"], a["account_id"], b["campaign_id"],
                                                        b.get("region", "us-west-2")))
P
} > ~/.aws/config
mkdir -p $H/keys && chmod 700 $H/keys
find $H/keys -name "*.pem" -exec chmod 600 {} +
sudo tee /etc/systemd/system/obench-campaign.service > /dev/null <<U
[Unit]
Description=obench campaign engine
After=network-online.target
Wants=network-online.target
[Service]
User=ubuntu
WorkingDirectory=$H/src/harness
Environment=PATH=$H/venv/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$H/venv/bin/python -m obench.cli campaign run --spec $H/src/$SPEC --bindings $H/bindings.yaml
Restart=on-failure
RestartSec=30
# deploys, teardowns and archive copies run as detached children: a restart of the engine must not kill them
KillMode=process
StandardOutput=append:$H/logs/engine.log
StandardError=append:$H/logs/engine.log
[Install]
WantedBy=multi-user.target
U
sudo tee /etc/systemd/system/obench-campaign-page.service > /dev/null <<U
[Unit]
Description=obench campaign status page (loopback only)
[Service]
User=ubuntu
ExecStart=/usr/bin/python3 -m http.server 8765 --bind 127.0.0.1 --directory $H/www
Restart=always
[Install]
WantedBy=multi-user.target
U
mkdir -p $H/logs $H/www
sudo systemctl daemon-reload
sudo systemctl enable --now obench-campaign-page.service
echo BOOTSTRAP=ok
