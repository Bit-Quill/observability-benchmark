#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Every check of the repository, in one run. Exit 0 only when all pass.
#   tools/check_all.sh [--skip-app] [--only <check>[,<check>...]]
#   tools/check_all.sh --list        print the name of every check, one per line, and exit
# --only runs the named checks only (the names that --list prints). .github/workflows/checks.yml runs each check
# in a CI job with --only.
# Tools (override with environment variables):
#   PY          Python 3.12 with the harness and generator requirements (pytest, pytest-xdist, ...) default: python3
#   CFN_LINT    cfn-lint                                                                          default: cfn-lint
#   SHELLCHECK  shellcheck                                                                        default: shellcheck
#   NPM         npm (Node 20+) for the Mission Control app                                       default: npm
# Also on PATH: git; aws (AWS CLI v2; some tests run it with fake credentials and no network); ssh-keygen (OpenSSH,
# for the key-material tests). The user running the checks needs a passwd entry (getpwuid of its uid; ssh-keygen
# and some tests look up the home directory), which matters in a container started with `-u <uid>`.
# Checks: harness tests (includes the Mission Control publisher, replay and Lambda tests; they run in parallel with
# pytest-xdist, one worker per CPU), generator tests,
# tools/regen tests, tools/figures tests (they need tools/figures/requirements.txt), tools/workloads_appendix.py --check, tools/clickstack_overlay.py --check,
# tools/check_identifiers.py (no environment identifiers in the tracked files), the Mission Control
# app (npm ci, typecheck, build, test), cfn-lint on the CloudFormation templates, shellcheck on the deploy/, infra/,
# tools/ and mission-control/ scripts.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PY=${PY:-python3}; CFN_LINT=${CFN_LINT:-cfn-lint}; SHELLCHECK=${SHELLCHECK:-shellcheck}; NPM=${NPM:-npm}
CHECKS=(harness generator regen figures appendix overlay identifiers app cfn-lint shellcheck)
SKIP_APP=0; ONLY=""
while [ $# -gt 0 ]; do
  case $1 in
    --skip-app) SKIP_APP=1 ;;
    --only) [ $# -ge 2 ] || { echo "--only needs a check name" >&2; exit 2; }; ONLY=$2; shift ;;
    --list) printf '%s\n' "${CHECKS[@]}"; exit 0 ;;
    *) echo "usage: tools/check_all.sh [--skip-app] [--only <check>[,<check>...]] | --list" >&2; exit 2 ;;
  esac
  shift
done
if [ -n "$ONLY" ]; then
  IFS=, read -ra SEL <<< "$ONLY"
  for c in "${SEL[@]}"; do
    case " ${CHECKS[*]} " in *" $c "*) ;; *) echo "unknown check: $c (tools/check_all.sh --list)" >&2; exit 2 ;; esac
  done
fi
want() {   # want <check>: true when this run includes the check
  [ -z "$ONLY" ] && return 0
  case ",$ONLY," in *",$1,"*) return 0 ;; esac
  return 1
}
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
tools/install_hooks.sh   # the secret hooks of this clone, when they are missing; does nothing in CI
want harness   && run harness   bash -c "cd harness && $PY -m pytest -q -p no:cacheprovider -n auto tests"
want generator && run generator bash -c "cd generator && $PY -m pytest -q -p no:cacheprovider tests"
want regen     && run regen     bash -c "cd tools/regen && $PY -m pytest -q -p no:cacheprovider ."
want figures   && run figures   bash -c "cd tools/figures && $PY -m pytest -q -p no:cacheprovider ."
want appendix  && run appendix  "$PY" tools/workloads_appendix.py --check
want overlay   && run overlay   "$PY" tools/clickstack_overlay.py --check
want identifiers && run identifiers "$PY" tools/check_identifiers.py
if [ $SKIP_APP -eq 0 ] && want app; then
  # in a scratch copy, so the checkout gets no node_modules or dist
  APPDIR=$(mktemp -d)
  cp -r mission-control/. "$APPDIR/"
  run app bash -c "cd '$APPDIR' && $NPM ci --no-audit --no-fund >/dev/null && $NPM run --silent typecheck && $NPM run --silent build >/dev/null && test -f dist/index.html && $NPM test >/dev/null && echo 'typecheck, build and tests ok'"
fi
want cfn-lint  && run cfn-lint  "$CFN_LINT" infra/campaign/base.yaml infra/mission-control/template.yaml
if want shellcheck; then
  if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    mapfile -t SH < <(git ls-files 'deploy/*.sh' 'infra/*.sh' 'tools/*.sh' 'mission-control/*.sh')
  else
    mapfile -t SH < <(find deploy infra tools mission-control -name '*.sh' -not -path '*/node_modules/*' | sort)
  fi
  run shellcheck "$SHELLCHECK" -S warning "${SH[@]}"
fi
echo "checks failed: $fails"
[ $fails -eq 0 ]
