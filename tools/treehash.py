#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Content hash of a code tree: SHA-256 over the sorted (path, SHA-256 of file) of harness/, infra/, plans/,
queries/ and schemas/, ignoring __pycache__, *.pyc and .pytest_cache. The campaign engine checks it on both client
hosts before a job runs and records it with the job's results. Usage: treehash.py ROOT"""
import hashlib
import os
import sys

root = sys.argv[1]
out = []
for top in ("harness", "infra", "plans", "queries", "schemas"):
    for d, dirs, files in os.walk(os.path.join(root, top)):
        dirs[:] = [x for x in dirs if x not in ("__pycache__", ".pytest_cache")]
        for f in files:
            if f.endswith(".pyc"):
                continue
            p = os.path.join(d, f)
            with open(p, "rb") as fh:
                out.append("%s %s" % (os.path.relpath(p, root), hashlib.sha256(fh.read()).hexdigest()))
print(hashlib.sha256("\n".join(sorted(out)).encode()).hexdigest(), len(out))
