# SPDX-License-Identifier: Apache-2.0
"""D-294: what a merged report says about rounds that loaded nothing.

A round without a load unit read the indexes and tables an earlier run left (a plan without TC-ING-01, a
`--reuse-load` run); the run's data check (obench.datacheck, data-check.json) says whether they held the tier's
dataset. The campaign spec may name the earlier load (a job's `params.data_from`, which the engine writes into the
run env's `campaign` block, {campaign, job}). The merged report states this first: the data was not loaded again,
which job loaded it, that the latency results are the tier's, and that ingest and storage are reported by the
campaign that loaded it.
"""
from __future__ import annotations

import json
import os
import re
from html import escape

LOAD_UNIT = re.compile(r"^r\d+-(?:TC-ING-01|LOAD)-")
STO_UNIT = re.compile(r"^r\d+-TC-STO-01-")
SER_UNIT = re.compile(r"^r\d+-TC-SER-01-")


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
    if any(STO_UNIT.match(n) for n in names):       # D-295: storage is measured on the reused data
        out["storage"] = True
    if not any(SER_UNIT.match(n) for n in names):
        out["no_serial"] = True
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


def _df(x) -> dict | None:
    if isinstance(x, dict) and x.get("job"):
        return {"campaign": x.get("campaign"), "job": x["job"]}
    return {"campaign": None, "job": str(x)} if x else None


def scope(runs: list) -> dict | None:
    """The merged report's `reused_data` block: None when every round loaded."""
    rr = [r for r in runs if r.get("reused_data")]
    if not rr:
        return None
    src = []
    for r in rr:
        d = _df(r["reused_data"].get("data_from"))
        if d and d not in src:
            src.append(d)
    out = {"runs": [r.get("run_id") for r in rr], "all_rounds": len(rr) == len(runs), "data_from": src,
           "data_check": {r.get("run_id"): (r["reused_data"].get("data_check") or {}).get("ok") for r in rr}}
    if all(r["reused_data"].get("storage") for r in rr):
        out["storage"] = True
    if all(r["reused_data"].get("no_serial") for r in rr):
        out["no_serial"] = True
    return out


def _name(d: dict) -> str:
    return ("job %s of campaign %s" % (d["job"], d["campaign"])) if d.get("campaign") else "job %s" % d["job"]


def html(sc: dict | None) -> str:
    """The callout at the top of both views."""
    if not sc:
        return ""
    dc = sc.get("data_check") or {}
    checked = [k for k, v in dc.items() if v]
    unchecked = [k for k, v in dc.items() if not v]
    src = sc.get("data_from") or []
    who = " and ".join(_name(d) for d in src) if src else "an earlier run"
    many = len(sc["runs"]) > 1
    subj = ("These rounds" if many else "This round") if sc.get("all_rounds") else \
        ("Rounds %s" if many else "Round %s") % escape(", ".join(sc["runs"]))
    txt = ("<b>%s on loaded data (D-294).</b> %s did not load the data again: %s the indexes and "
           "tables that %s loaded on the same stack. " % ("Tests" if sc.get("no_serial") else "Latency rerun", subj,
                                                          "each read" if many else "it read", escape(who)))
    if checked:
        txt += ("Before its first unit, the data check proved that they hold exactly the tier's dataset (row "
                "counts per service, day and severity or status code, and the row check's totals) and that the "
                "ClickHouse tables and OS-OPT index settings are those of the current schema files (%s). "
                % escape(", ".join(checked)))
    if unchecked:
        txt += "No passed data check is recorded for %s. " % escape(", ".join(unchecked))
    camps = [d["campaign"] or d["job"] for d in src]
    by = ("%s (the load these rounds read)" % escape(", ".join(camps))) if camps else "the run that loaded the data"
    if sc.get("no_serial"):              # D-295: a run of other tests on the loaded data (no serial latency pass)
        txt += "The results on this page are measured on that data. "
    else:
        txt += ("The latency, answer-check and floor results on this page are the tier's, over every query the "
                "rounds scored. ")
    if sc.get("storage"):
        txt += ("Ingest is not part of this campaign: it is reported by %s. Storage is measured on this data "
                "(TC-STO-01, after every target settled)." % by)
    else:
        txt += "Ingest and storage are not part of this campaign: they are reported by %s." % by
    return '<div class="callout" role="note" id="rerun-scope"><p>%s</p></div>' % txt
