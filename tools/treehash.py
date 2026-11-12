#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Content hash of a code tree: SHA-256 over the sorted (path, SHA-256 of file) of harness/, infra/, plans/,
queries/ and schemas/, ignoring __pycache__, *.pyc and .pytest_cache. The campaign engine checks it on both client
hosts before a job runs and records it with the job's results; the engine computes its own value with this file of
its code tree (obench.campaign.engine.treehash), so there is one implementation. Standard library only.
Usage: treehash.py ROOT"""
import hashlib
import os
import sys

TOPS = ("harness", "infra", "plans", "queries", "schemas")


def tree_hash(root: str) -> tuple:
    """(hex digest, number of files) of the code tree at `root`."""
    out = []
    for top in TOPS:
        for d, dirs, files in os.walk(os.path.join(root, top)):
            dirs[:] = [x for x in dirs if x not in ("__pycache__", ".pytest_cache")]
            for f in files:
                if f.endswith(".pyc"):
                    continue
                p = os.path.join(d, f)
                with open(p, "rb") as fh:
                    out.append("%s %s" % (os.path.relpath(p, root), hashlib.sha256(fh.read()).hexdigest()))
    return hashlib.sha256("\n".join(sorted(out)).encode()).hexdigest(), len(out)


if __name__ == "__main__":
    print("%s %d" % tree_hash(sys.argv[1]))
