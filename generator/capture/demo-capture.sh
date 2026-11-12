#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run the OpenTelemetry Demo (Astronomy Shop) with Locust at a fixed user count and capture OTLP JSON
# logs/traces/metrics with the collector file exporter.
# Usage: bash demo-capture.sh <users> <minutes> <run_name>
#   env: DEMO_DIR (default ~/work/demo, a clone of open-telemetry/opentelemetry-demo at tag DEMO_TAG)
#        DEMO_TAG (default 3.1.0), CAPTURE_ROOT (default ~/work/seed)
# Output: $CAPTURE_ROOT/<run_name>/{traces,logs,metrics}*.jsonl, host.csv (1 s vmstat), docker-stats.txt, run.json
# Last line of stdout: EXIT=<code>
set -euo pipefail
USERS="${1:?users}"; MINUTES="${2:?minutes}"; RUN="${3:?run name}"
HERE="$(cd "$(dirname "$0")" && pwd)"
DEMO_TAG="${DEMO_TAG:-3.1.0}"
DEMO_DIR="${DEMO_DIR:-$HOME/work/demo}"
CAPTURE_ROOT="${CAPTURE_ROOT:-$HOME/work/seed}"
OUT="$CAPTURE_ROOT/$RUN"
mkdir -p "$OUT"; chmod 0777 "$OUT"
[ -d "$DEMO_DIR/.git" ] || git clone -q --depth 1 --branch "$DEMO_TAG" https://github.com/open-telemetry/opentelemetry-demo.git "$DEMO_DIR"
cd "$DEMO_DIR"
export OBENCH_CAPTURE_DIR="$OUT" OBENCH_CAPTURE_CONFIG="$HERE/demo/otelcol-config-capture.yml"
export LOCUST_USERS="$USERS" DEMO_VERSION="${DEMO_VERSION:-$DEMO_TAG}"
DC=(docker compose --env-file .env --env-file .env.override -f compose.yaml -f compose.full.yaml -f "$HERE/demo/compose.capture.yaml")

"${DC[@]}" down --remove-orphans >/dev/null 2>&1 || true
"${DC[@]}" pull -q
"${DC[@]}" up --force-recreate --remove-orphans --detach
start="$(date -u +%FT%TZ)"
vmstat -t -n 1 > "$OUT/host-vmstat.txt" & VM=$!
( while true; do docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}}' | sed "s/^/$(date -u +%FT%TZ),/"; sleep 30; done ) > "$OUT/docker-stats.csv" & DS=$!
sleep $(( MINUTES * 60 ))
"${DC[@]}" stop load-generator
sleep 30   # let in-flight batches drain to the file exporter
end="$(date -u +%FT%TZ)"
kill $VM $DS || true
"${DC[@]}" ps --format '{{.Name}} {{.Image}} {{.Status}}' > "$OUT/containers.txt"
"${DC[@]}" logs --no-color otel-collector 2>&1 | tail -n 200 > "$OUT/otel-collector.log"
"${DC[@]}" down --remove-orphans
printf '{"users":%s,"minutes":%s,"start":"%s","end":"%s","demo_tag":"%s","demo_version":"%s","arch":"%s"}\n' \
  "$USERS" "$MINUTES" "$start" "$end" "$DEMO_TAG" "$DEMO_VERSION" "$(uname -m)" > "$OUT/run.json"
ls -la "$OUT"
echo "EXIT=0"
