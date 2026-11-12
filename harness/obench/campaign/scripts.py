# SPDX-License-Identifier: Apache-2.0
"""Shell scripts and options the campaign engine writes to the client hosts (prepare, run wrapper, SSH between
the clients, archive excludes)."""
from __future__ import annotations


ARCHIVE_EXCLUDE = "--exclude '*/prebuilt/*' --exclude 'prebuilt/*'"
INTRA_OPTS = ("-i /opt/obench/keys/intra -o StrictHostKeyChecking=accept-new "
              "-o UserKnownHostsFile=/opt/obench/keys/known_hosts -o ConnectTimeout=10")


PREP_SCRIPT = """#!/bin/bash
# Campaign preparation on client A (written by the campaign engine): code tree, dataset fetch + SHA-256 check,
# run env, copy to client B, tree hash check on both clients. Done file ~/camp/prep.done (PREP=ok|fail).
set -uo pipefail
PY=/opt/obench/venv/bin/python
B={cli_b}
O="{intra}"
fail() {{ echo "PREP=fail $*" > ~/camp/prep.done; exit 1; }}
{{
mkdir -p ~/obench.new ~/run && rm -rf ~/obench.new/* && tar -xzf ~/camp/{tb} -C ~/obench.new || fail untar
rsync -a --delete ~/obench.new/ ~/obench/ || fail rsync-local
HA=$(python3 ~/obench/tools/treehash.py ~/obench | cut -d' ' -f1)
[ "$HA" = "{hash}" ] || fail "tree hash cli-a $HA != {hash}"
cd ~/obench/harness
$PY -m obench.env pull --run-id {run} --bucket {bucket} --out ~/run/env.json || fail env-pull
sudo mkdir -p /opt/obench/data && sudo chown ubuntu:ubuntu /opt/obench/data
t0=$(date +%s)
$PY -m obench.prepare --env ~/run/env.json --out ~/run/env-run.json --dest /opt/obench/data {tiers} || fail "dataset fetch/verify"
echo "fetch seconds=$(( $(date +%s) - t0 ))"
for TP in {pins}; do
  M=$(sha256sum /opt/obench/data/${{TP%%=*}}/manifest.json | cut -d' ' -f1)
  [ "$M" = "${{TP#*=}}" ] || fail "manifest sha256 of ${{TP%%=*}} $M != pinned"
done
$PY - <<'P'
import json, os
p = os.path.expanduser("~/run/env-run.json")
e = json.load(open(p))
e["gates_passed"] = {{"G-16": False}}
e["g16_detail"] = "REBOOT_NODE fails on the tested OS-OPT build; no cold test (D-43)"
json.dump(e, open(p, "w"), indent=1, sort_keys=True)
P
if [ -n "$B" ]; then
  rsync -a --delete --exclude __pycache__ -e "ssh $O" ~/obench/ ubuntu@$B:obench/ || fail push-code
  rsync -a -e "ssh $O" ~/run/ ubuntu@$B:run/ || fail push-env
  ssh $O ubuntu@$B "sudo mkdir -p /opt/obench/data && sudo chown ubuntu:ubuntu /opt/obench/data" || fail mkdir-b
  rsync -a -e "ssh $O" /opt/obench/data/ ubuntu@$B:/opt/obench/data/ || fail push-data
  HB=$(ssh $O ubuntu@$B "python3 /home/ubuntu/obench/tools/treehash.py /home/ubuntu/obench" | cut -d' ' -f1)
  [ "$HB" = "{hash}" ] || fail "tree hash cli-b $HB != {hash}"
  for TP in {pins}; do
    MB=$(ssh $O ubuntu@$B "sha256sum /opt/obench/data/${{TP%%=*}}/manifest.json" | cut -d' ' -f1)
    [ "$MB" = "${{TP#*=}}" ] || fail "cli-b manifest of ${{TP%%=*}} $MB"
  done
fi
echo "PREP=ok code $HA" > ~/camp/prep.done
}} >> ~/camp/prep.log 2>&1
""".replace("{intra}", INTRA_OPTS)


RUN_WRAPPER = """#!/bin/bash
# Written by the campaign engine. Started with RESUME="" or RESUME=--resume.
PY=/opt/obench/venv/bin/python
cd ~/obench/harness
{body}
echo "EXIT=$?" > {done}
"""
