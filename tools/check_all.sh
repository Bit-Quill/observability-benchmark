#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Every check of the repository, in one run. Exit 0 only when all pass.
#   tools/check_all.sh [--skip-app]
# Tools (override with environment variables):
#   PY          Python 3.11+ with the harness and generator requirements (pytest, pyarrow, ...)   default: python3
#   CFN_LINT    cfn-lint                                                                          default: cfn-lint
#   SHELLCHECK  shellcheck                                                                        default: shellcheck
#   NPM         npm (Node 20+) for the Mission Control app                                       default: npm
# Also on PATH: git; aws (AWS CLI v2; some tests run it with fake credentials and no network); ssh-keygen (OpenSSH,
# for the key-material tests). The user running the checks needs a passwd entry (getpwuid of its uid; ssh-keygen
# and some tests look up the home directory), which matters in a container started with `-u <uid>`.
# Checks: harness tests (includes the Mission Control publisher, replay and Lambda tests), generator tests,
# tools/regen tests, tools/workloads_appendix.py --check, the Mission Control app (npm ci, typecheck, build),
# cfn-lint on the CloudFormation templates, shellcheck on the deploy/, infra/, tools/, mission-control/ and generator/
# scripts.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PY=${PY:-python3}; CFN_LINT=${CFN_LINT:-cfn-lint}; SHELLCHECK=${SHELLCHECK:-shellcheck}; NPM=${NPM:-npm}
SKIP_APP=0; [ "${1:-}" = "--skip-app" ] && SKIP_APP=1
fails=0
run() {   # name command...
  local name=$1; shift
  local t0; t0=$(date +%s)
  local out; out=$("$@" 2>&1); local rc=$?
  local last; last=$(printf '%s\n' "$out" | grep -v '^\s*$' | tail -1)
  if [ $rc -eq 0 ]; then echo "PASS $name ($(( $(date +%s) - t0 )) s): $last"
  else echo "FAIL $name (rc $rc): $last"; printf '%s\n' "$out" | tail -40 | sed 's/^/    /'; fails=$((fails + 1)); fi
}
cd "$ROOT" || exit 2
run harness   bash -c "cd harness && $PY -m pytest -q -p no:cacheprovider tests"
run generator bash -c "cd generator && $PY -m pytest -q -p no:cacheprovider tests"
run regen     bash -c "cd tools/regen && $PY -m pytest -q -p no:cacheprovider test_purge_v2.py"
run appendix  "$PY" tools/workloads_appendix.py --check
if [ $SKIP_APP -eq 0 ]; then
  # in a scratch copy, so the checkout gets no node_modules or dist
  APPDIR=$(mktemp -d)
  cp -r mission-control/. "$APPDIR/"
  run app bash -c "cd '$APPDIR' && $NPM ci --no-audit --no-fund >/dev/null && $NPM run --silent typecheck && $NPM run --silent build >/dev/null && test -f dist/index.html && echo 'typecheck and build ok'"
fi
run cfn-lint  "$CFN_LINT" infra/campaign/base.yaml infra/mission-control/template.yaml
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  mapfile -t SH < <(git ls-files 'deploy/*.sh' 'infra/*.sh' 'tools/*.sh' 'mission-control/*.sh' 'generator/*.sh')
else
  mapfile -t SH < <(find deploy infra tools mission-control generator -name '*.sh' -not -path '*/node_modules/*' | sort)
fi
run shellcheck "$SHELLCHECK" -S warning "${SH[@]}"
echo "checks failed: $fails"
[ $fails -eq 0 ]
