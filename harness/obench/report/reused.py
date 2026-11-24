# SPDX-License-Identifier: Apache-2.0
"""D-294: what a merged report says about rounds that loaded nothing.

A round without a load unit read the indexes and tables an earlier run left (a plan without TC-ING-01, a
`--reuse-load` run); the run's data check (obench.datacheck, data-check.json) says whether they held the tier's
dataset. The campaign spec may name the earlier load (a job's `params.data_from`, which the engine writes into the
run env's `campaign` block). The merged report states this first, with the queries its geometric means cover, so a
reader does not take a rerun of a few queries for a tier headline.
"""
from __future__ import annotations

import json
import os
import re
from html import escape

LOAD_UNIT = re.compile(r"^r\d+-(?:TC-ING-01|LOAD)-")


def _rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def of_run(path: str, env: dict | None = None) -> dict | None:
    """{data_check, data_from} of a run folder without a load unit; None for a run that loaded."""
    try:
        names = os.listdir(path)
    except OSError:
        return None
    if any(LOAD_UNIT.match(n) for n in names):
        return None
    dc = _rj(os.path.join(path, "data-check.json")) or {}
    last = (dc.get("checks") or [None])[-1]
    out = {"data_check": None, "data_from": ((env or {}).get("campaign") or {}).get("data_from")}
    if last:
        rows = []
        for r, rec in sorted((last.get("rounds") or {}).items()):
            for c in rec.get("checks") or []:
                rows.append({"round": int(r), "system": c.get("system"), "signal": c.get("signal"),
                             "ok": bool(c.get("ok")), "rows": ((c.get("rows") or {}).get("totals") or {}).get("rows"),
                             "schema": None if c.get("schema") is None else bool((c["schema"] or {}).get("same"))})
        out["data_check"] = {"ok": bool(last.get("ok")), "at": last.get("at"), "tier": last.get("tier"),
                             "checks": rows}
    return out


def scope(runs: list, queries: list) -> dict | None:
    """The merged report's `reused_data` block: None when every round loaded."""
    rr = [r for r in runs if r.get("reused_data")]
    if not rr:
        return None
    return {"runs": [r.get("run_id") for r in rr], "all_rounds": len(rr) == len(runs),
            "data_from": sorted({r["reused_data"]["data_from"] for r in rr if r["reused_data"].get("data_from")}),
            "data_check": {r.get("run_id"): (r["reused_data"].get("data_check") or {}).get("ok") for r in rr},
            "queries": list(queries)}


def html(sc: dict | None) -> str:
    """The callout at the top of both views."""
    if not sc:
        return ""
    q = sc.get("queries") or []
    dc = sc.get("data_check") or {}
    checked = [k for k, v in dc.items() if v]
    unchecked = [k for k, v in dc.items() if not v]
    src = ("the indexes and tables that %s loaded on the same stack" % ", ".join(sc["data_from"])
           if sc.get("data_from") else "the indexes and tables an earlier run loaded on the same stack")
    txt = ("<b>Rerun on loaded data (D-294).</b> %s loaded nothing: %s read %s. " % (
        "These rounds" if sc.get("all_rounds") else "Rounds %s" % escape(", ".join(sc["runs"])),
        "each" if len(sc["runs"]) > 1 else "it", escape(src)))
    if checked:
        txt += ("Before its first unit, the data check proved that they hold exactly the tier's dataset (row "
                "counts per service, day and severity or status code, and the row check's totals) and that the "
                "ClickHouse tables and OS-OPT index settings are those of the current schema files (%s). "
                % escape(", ".join(checked)))
    if unchecked:
        txt += "No passed data check is recorded for %s. " % escape(", ".join(unchecked))
    txt += ("Every geometric mean on this page covers %d %s only (%s), not the tier's full query set, so it is "
            "not a tier headline." % (len(q), "query" if len(q) == 1 else "queries", escape(", ".join(q))))
    return '<div class="callout" role="note" id="rerun-scope"><p>%s</p></div>' % txt
