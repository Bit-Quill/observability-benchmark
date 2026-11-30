#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# D-71 post-plan proof on one leased stack (tier S): the round part, then the post-plan exactly as the engine starts it
# (--reuse-load --results-from), then the targets are dropped. Run on client A with nohup.
PY=/opt/obench/venv/bin/python
cd ~/obench/harness || exit 2
M=tpproof-main-$(date +%H%M)
{
date -u +%FT%TZ start
$PY -m obench.cli run --plan ../plans/quick.yaml --tier S --round-index 1 --only TC-ING-01,TC-CON-01,TC-CON-03 \
  --env ~/run/env-run.json --run-id $M --runs ~/runs; echo "main rc=$?"
date -u +%FT%TZ post
$PY -m obench.cli run --plan ../plans/quick.yaml --tier S --round-index 1 --only TC-CON-05,TC-HOLD-01,TC-PEAK-01 \
  --reuse-load --results-from $M --env ~/run/env-run.json --run-id $M-tp --runs ~/runs; echo "post rc=$?"
$PY -m obench.campaign.dropattempt --env ~/run/env-run.json --run-id $M --round 1 --out ~/runs/$M.dropped.json
date -u +%FT%TZ end
echo "DONE $M"
} > ~/runs/tpproof.log 2>&1
