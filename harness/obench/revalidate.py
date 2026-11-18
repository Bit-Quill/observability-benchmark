# SPDX-License-Identifier: Apache-2.0
"""Re-derive a TC-VAL-01 unit offline from its archived answers (no query runs), as a new attempt of the same unit.

    python -m obench.revalidate RUN_DIR UNIT --reason TEXT [--dry-run]

Reads the current attempt's validation.json and answers-{os,ch,ref}.jsonl, compares every entry again with the
catalog's current equivalence (resolved with the entry's own literals) and writes attempt n+1 with validation.json,
result.json, the answers (copied) and revalidate.json (per entry: old and new outcome). Entries whose rule needs the
predicate rows (any_n, sorted_prefix: not archived), entries that failed to execute and entries whose query id the
current catalog no longer has (source ids of runs before D-104, which ran other texts) keep their verdict. The
earlier attempts stay and are labelled superseded. Prints the outcome changes as JSON."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from . import answers, catalog as catalog_mod, evidence, rules
from .rundir import RunDir, now_iso, read_json, write_json

KEEP_RULES = ("any_n", "sorted_prefix")


def _answers(ad: str) -> dict:
    out = {}
    for side in ("os", "ch", "ref"):
        p = os.path.join(ad, "answers-%s.jsonl" % side)
        if not os.path.exists(p):
            continue
        for line in open(p, encoding="utf-8"):
            if line.strip():
                r = json.loads(line)
                out[(r["qid"], int(r["literal_set"]), side)] = {"columns": r.get("columns") or [],
                                                               "rows": r.get("rows") or []}
    return out


def rederive(val: dict, ans: dict, cat) -> tuple:
    """-> (new validation dict, changes list)."""
    entries, changes = [], []
    for e in val.get("entries") or []:
        n = dict(e)
        q = cat.queries.get(e["qid"])
        if q is None:
            n["rederived"] = False
            n["rederive_note"] = "query id not in the current catalog (D-104): verdict kept"
            entries.append(n)
            continue
        if (q.equivalence or {}).get("rule") in KEEP_RULES:
            n["rederived"] = False
            entries.append(n)
            continue
        eq = answers.resolved_eq(q.equivalence, e.get("literals") or {})
        a_os, a_ch = ans.get((e["qid"], int(e["literal_set"]), "os")), ans.get((e["qid"], int(e["literal_set"]), "ch"))
        if eq.get("rule") not in KEEP_RULES and e.get("outcome") != "error" and a_os is not None and a_ch is not None:
            v = rules.compare(eq, a_os, a_ch, ref=ans.get((e["qid"], int(e["literal_set"]), "ref")))
            n.update(outcome=v["outcome"], reason=v["reason"], details=v["details"], rule=eq.get("rule"),
                     rederived=True)
            n["check"] = evidence.record(eq, a_os, a_ch, ref=ans.get((e["qid"], int(e["literal_set"]), "ref")),
                                         outcome=v["outcome"])          # D-121: the record of the new verdict
        else:
            n["rederived"] = False
        if n.get("outcome") != e.get("outcome"):
            changes.append({"qid": e["qid"], "literal_set": e["literal_set"], "old": e.get("outcome"),
                            "new": n.get("outcome"), "old_reason": e.get("reason"), "new_reason": n.get("reason")})
        entries.append(n)
    out = dict(val, entries=entries, summary=answers.summarize(entries))
    return out, changes


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench.revalidate")
    ap.add_argument("run_dir")
    ap.add_argument("unit")
    ap.add_argument("--reason", required=True)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    rd = RunDir(os.path.dirname(a.run_dir.rstrip("/")), os.path.basename(a.run_dir.rstrip("/")))
    um = rd.unit_manifest(a.unit)
    cur = um["attempts"][-1]
    src = rd.p(a.unit, "a%d" % cur["attempt"])
    val = read_json(os.path.join(src, "validation.json"))
    new, changes = rederive(val, _answers(src), catalog_mod.load())
    old_sum, new_sum = val.get("summary") or {}, new["summary"]
    per_query = {q: {"old": (old_sum.get(q) or {}).get("outcome"), "new": s["outcome"],
                     "old_scored": (old_sum.get(q) or {}).get("scored"), "new_scored": s["scored"]}
                 for q, s in new_sum.items()}
    report = {"unit": a.unit, "from_attempt": cur["attempt"], "reason": a.reason, "changes": changes,
              "queries_changed": {q: v for q, v in per_query.items() if v["old"] != v["new"]},
              "per_query": per_query}
    if a.dry_run:
        print(json.dumps(report, indent=1, default=str))
        return 0
    for x in um["attempts"]:
        x.setdefault("superseded", {"label": "superseded", "reason": a.reason[:300], "at": now_iso()})
    write_json(rd.p(a.unit, "manifest.json"), um)
    ad = rd.new_attempt(a.unit, {k: cur.get(k) for k in ("test", "round", "system", "client", "prereq")} |
                        {"derived_from": cur["attempt"], "offline": True, "reason": a.reason[:300]})
    shutil.copytree(src, ad, dirs_exist_ok=True)          # answers, requests, telemetry: the same evidence
    write_json(os.path.join(ad, "validation.json"), new)
    counts = {}
    for s in new_sum.values():
        counts[s["outcome"]] = counts.get(s["outcome"], 0) + 1
    res = dict(read_json(os.path.join(src, "result.json")) or {}, counts=counts,
               scored=sorted(q for q, s in new_sum.items() if s["scored"]),
               excluded=sorted(q for q, s in new_sum.items() if not s["scored"]), rederived_from=cur["attempt"])
    write_json(os.path.join(ad, "result.json"), res)
    write_json(os.path.join(ad, "revalidate.json"), report)
    from . import gates as gates_mod
    gl = gates_mod.evaluate(ad, read_json(os.path.join(ad, "manifest.json")) or {}, rd.state())
    write_json(os.path.join(ad, "gates.json"), gl)
    rd.finish_attempt(a.unit, cur.get("status") or "done", result_status=res.get("status"),
                      gates_failed=cur.get("gates_failed") or [])
    print(json.dumps(report, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
