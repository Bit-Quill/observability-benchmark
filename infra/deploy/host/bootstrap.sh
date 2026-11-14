#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Bootstrap one benchmark host, run once as root from EC2 user data (RUN, BUCKET, REGION exported there).
#   role ch:     data volume on /var/lib/clickhouse, official ClickHouse release assets (SHA-512 checked, installed
#                unmodified), HTTPS 8443 with the per-run certificate, password user, 3-shard cluster definition
#   role client: Python venv with the pinned harness requirements, CA bundle, intra-run SSH key
# Both: chrony on the Amazon Time Sync Service, fio/sysbench/iperf3, the 1 s host sampler as a systemd service.
# The result (ok, or the failing step and exit code, plus host facts) goes to s3://$BUCKET/runs/$RUN/bootstrap/<name>.json.
set -euo pipefail
ROLE="$1"
SRC=/opt/obench/src
H="$SRC/infra/deploy/host"
B=/opt/obench/bootstrap
mkdir -p "$B"
U() { python3 "$H/s3util.py" "$@"; }
STEP=start
finish() {
  rc=$?
  python3 "$H/facts.py" facts "$ROLE" "$STEP" "$rc" > "$B/facts.json" 2>> "$B/facts.err" || echo "{\"role\":\"$ROLE\",\"step\":\"$STEP\",\"rc\":$rc,\"ok\":false}" > "$B/facts.json"
  U report "$B/facts.json" || true
}
trap finish EXIT
export DEBIAN_FRONTEND=noninteractive

# No package changes while a run measures (G-08). Ubuntu's apt-daily-upgrade timer fires daily between 06:00 and
# 07:00 host time; unattended-upgrades then installs security updates, and after a libc upgrade needrestart restarts
# every service that maps the old library, clickhouse-server and obench-hostmon included. A host keeps the image's
# packages plus those the package step below installs for its whole life; needrestart only lists what it would restart.
STEP=no-auto-upgrades
systemctl disable --now apt-daily.timer apt-daily-upgrade.timer >/dev/null 2>&1 || true
systemctl stop apt-daily.service apt-daily-upgrade.service unattended-upgrades.service >/dev/null 2>&1 || true
systemctl disable unattended-upgrades.service >/dev/null 2>&1 || true
printf 'APT::Periodic::Update-Package-Lists "0";\nAPT::Periodic::Unattended-Upgrade "0";\n' > /etc/apt/apt.conf.d/99obench-no-auto
mkdir -p /etc/needrestart/conf.d
echo "\$nrconf{restart} = 'l';" > /etc/needrestart/conf.d/90-obench.conf

STEP=packages
for _ in 1 2 3; do
  apt-get update -qq && apt-get install -y -qq chrony fio sysbench iperf3 sysstat jq zstd xfsprogs python3-venv curl \
    ca-certificates >/dev/null && break
  sleep 15
done
mkdir -p /etc/chrony/sources.d
echo "server 169.254.169.123 prefer iburst minpoll 4 maxpoll 4" > /etc/chrony/sources.d/aws-time-sync.sources
systemctl restart chrony || true

STEP="env"
U wait-env /opt/obench/env.json 1800
NAME=$(U myname /opt/obench/env.json)
echo "$NAME" > /opt/obench/name

STEP=ssh
U get "runs/$RUN/keys/intra.pub" /opt/obench/intra.pub
install -d -o ubuntu -g ubuntu -m 700 /home/ubuntu/.ssh
grep -qf /opt/obench/intra.pub /home/ubuntu/.ssh/authorized_keys 2>/dev/null || cat /opt/obench/intra.pub >> /home/ubuntu/.ssh/authorized_keys
chown ubuntu:ubuntu /home/ubuntu/.ssh/authorized_keys

STEP=hostmon
mkdir -p /var/lib/obench/hostmon
cat > /etc/systemd/system/obench-hostmon.service <<EOF
[Unit]
Description=obench 1 s host sampler
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 $SRC/harness/obench/telemetry/hostmon.py --out /var/lib/obench/hostmon --name $NAME --bucket $BUCKET --prefix runs/$RUN/hostmon/$NAME --region $REGION
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now obench-hostmon

if [ "$ROLE" = ch ]; then
  STEP=volume
  DEV=$(python3 "$H/facts.py" datadev)
  [ -n "$DEV" ]
  blkid "$DEV" >/dev/null 2>&1 || mkfs.xfs -q "$DEV"
  UUID=$(blkid -s UUID -o value "$DEV")
  mkdir -p /var/lib/clickhouse
  grep -q "$UUID" /etc/fstab || echo "UUID=$UUID /var/lib/clickhouse xfs defaults,noatime,nofail 0 2" >> /etc/fstab
  mountpoint -q /var/lib/clickhouse || mount /var/lib/clickhouse

  STEP=clickhouse-download
  V=$(jq -r .ch.version /opt/obench/env.json)
  TAG=$(jq -r .ch.tag /opt/obench/env.json)
  ARCH=$(dpkg --print-architecture)
  mkdir -p /opt/obench/ch
  cd /opt/obench/ch
  # The GitHub release first; ClickHouse's own package repository (the same release files and .sha512 files) when
  # GitHub's release downloads fail (they answered 504 to every request from this region for a period on
  # 2026-11-08 while the rest of GitHub was up). The source used is recorded in $B/ch-source.txt.
  gh="https://github.com/ClickHouse/ClickHouse/releases/download/${TAG}"
  pk="https://packages.clickhouse.com/tgz/${TAG##*-}"
  : > "$B/sha512.txt"
  for p in clickhouse-common-static clickhouse-server clickhouse-client; do
    f="${p}-${V}-${ARCH}.tgz"
    ok=""
    for base in "$gh" "$pk"; do
      if curl -fsSL --retry 5 -o "$f.sha512" "$base/$f.sha512" && curl -fsSL --retry 5 -o "$f" "$base/$f"; then
        echo "$f $base" >> "$B/ch-source.txt"; ok=1; break
      fi
    done
    [ -n "$ok" ]
    sha512sum -c "$f.sha512" >> "$B/sha512.txt"
    tar -xzf "$f"
  done
  STEP=clickhouse-install
  "clickhouse-common-static-${V}/install/doinst.sh"
  "clickhouse-server-${V}/install/doinst.sh" configure < /dev/null
  "clickhouse-client-${V}/install/doinst.sh"
  cd /

  STEP=clickhouse-config
  mkdir -p /etc/clickhouse-server/tls /etc/clickhouse-server/config.d /etc/clickhouse-server/users.d
  for f in server.crt server.key ca.pem; do U get "runs/$RUN/tls/$f" "/etc/clickhouse-server/tls/$f"; done
  U secret > /opt/obench/ch-password
  chmod 600 /opt/obench/ch-password
  python3 "$H/ch_config.py" /opt/obench/env.json "$NAME" /opt/obench/ch-password /etc/clickhouse-server
  chown -R clickhouse:clickhouse /etc/clickhouse-server /var/lib/clickhouse
  chmod 600 /etc/clickhouse-server/tls/server.key
  # mount ordering only; no ordering on cloud-init, so the unit has no dependency cycle and starts on every boot
  mkdir -p /etc/systemd/system/clickhouse-server.service.d
  printf '[Unit]\nRequiresMountsFor=/var/lib/clickhouse\n' > /etc/systemd/system/clickhouse-server.service.d/obench.conf
  systemctl daemon-reload
  systemctl enable clickhouse-server

  STEP=clickhouse-start
  systemctl restart --no-block clickhouse-server
  for _ in $(seq 1 120); do clickhouse-client -q 'SELECT 1' >/dev/null 2>&1 && break; sleep 2; done
  clickhouse-client -q 'SELECT version()'
  DNS=$(U mydns /opt/obench/env.json)
  printf 'header = "X-ClickHouse-Key: %s"\n' "$(cat /opt/obench/ch-password)" | \
    curl -fsS -K - --cacert /etc/clickhouse-server/tls/ca.pem -H "X-ClickHouse-User: obench" \
    "https://$DNS:8443/?query=SELECT%20version()" > "$B/https-check.txt"
  install -d -o ubuntu -g ubuntu /opt/obench/out
fi

if [ "$ROLE" = client ]; then
  STEP=venv
  python3 -m venv /opt/obench/venv
  /opt/obench/venv/bin/pip install -q --upgrade pip
  /opt/obench/venv/bin/pip install -q -r "$SRC/infra/deploy/requirements.txt"
  STEP=client-files
  mkdir -p /opt/obench/tls /opt/obench/keys /opt/obench/data /opt/obench/out
  U get "runs/$RUN/tls/ca.pem" /opt/obench/tls/ca.pem
  U get "runs/$RUN/keys/intra" /opt/obench/keys/intra
  chmod 600 /opt/obench/keys/intra
  echo "export PYTHONPATH=$SRC/harness" > /etc/profile.d/obench.sh
  chown -R ubuntu:ubuntu /opt/obench
fi
STEP="done"
