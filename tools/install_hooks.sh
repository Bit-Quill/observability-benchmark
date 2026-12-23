#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Install the git hooks of this clone when they are missing (.pre-commit-config.yaml). Commands that developers run
# anyway call it, so nobody has to remember `pre-commit install`. It never fails its caller. It does nothing in CI and
# outside a git clone.
[ -z "${CI:-}" ] || exit 0
cd "$(dirname "$0")/.." || exit 0
[ "$(git rev-parse --show-toplevel 2>/dev/null)" = "$(pwd -P)" ] || exit 0
warn() { echo "WARNING: secret hooks: $*. See CONTRIBUTING.md, \"Secret scanning\"." >&2; }
command -v gitleaks >/dev/null || warn "gitleaks is not installed, so commits will fail"
for h in pre-commit pre-push; do
  grep -qs pre-commit.com "$(git rev-parse --git-path "hooks/$h")" && continue
  if ! command -v pre-commit >/dev/null; then
    warn "NOT INSTALLED in this clone, because pre-commit is missing"
  elif out=$(pre-commit install 2>&1); then
    echo "secret hooks: installed in this clone" >&2
  else
    warn "NOT INSTALLED: $out"
  fi
  break
done
exit 0
