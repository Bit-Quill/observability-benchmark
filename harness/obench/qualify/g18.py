# SPDX-License-Identifier: Apache-2.0
"""G-18 qlogs source: every query on the OTel v1.2 layout (catalog `data: qlogs`) runs its pinned PPL text, the
text the unified query set gives (the v1.2 text after the three documented substitutions, with the set's revisions),
checked by SHA-256 against queries/catalog/qlogs.sha256, and uses no placeholder other than ${os_qlogs}, ${t0} and
${t1}.

    python -m obench.qualify.g18 --write     # pin the current texts (only when the source version changes)
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

from ..env import REPO

CAT = REPO / "queries" / "catalog" / "queries.yaml"
PIN = REPO / "queries" / "catalog" / "qlogs.sha256"
ALLOWED = {"os_qlogs", "t0", "t1"}
PH = re.compile(r"\$\{([A-Za-z0-9_]+)\}")


def _texts() -> dict:
    doc = yaml.safe_load(CAT.read_text())
    return {q["id"]: q["ppl"].strip() for q in doc["queries"] if q.get("ppl") and q.get("data") == "qlogs"}


def digest(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def check() -> dict:
    texts = _texts()
    pinned = json.loads(PIN.read_text()) if PIN.exists() else {}
    problems = []
    if not pinned:
        problems.append("no pinned hashes (%s)" % PIN.name)
    for qid, t in sorted(texts.items()):
        extra = sorted(set(PH.findall(t)) - ALLOWED)
        if extra:
            problems.append("%s uses placeholders %s" % (qid, extra))
        if pinned and pinned.get("queries", {}).get(qid) != digest(t):
            problems.append("%s differs from the pinned text" % qid)
    missing = sorted(set(pinned.get("queries", {})) - set(texts))
    if missing:
        problems.append("pinned queries missing from the catalog: %s" % missing)
    return {"gate": "G-18", "pass": not problems, "status": "fail" if problems else "pass",
            "source_version": pinned.get("source_version"), "queries": len(texts), "problems": problems,
            "detail": "; ".join(problems[:5])}


def write() -> dict:
    doc = yaml.safe_load(CAT.read_text())
    out = {"source_version": str(doc.get("source_version")),
           "normalization": "whitespace runs collapsed to one space, then SHA-256",
           "queries": {qid: digest(t) for qid, t in sorted(_texts().items())}}
    PIN.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    return out


if __name__ == "__main__":
    print(json.dumps(write() if "--write" in sys.argv else check(), indent=1))
