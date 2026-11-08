# SPDX-License-Identifier: Apache-2.0
"""Campaign report: one page over the scored run folders of a campaign (one T0 round per stack).

    obench report --campaign RUN_DIR [RUN_DIR ...] [--rehearsal RUN_DIR] --out DIR

Per stack: suite and overall geomean ratios OS-OPT/CH (with each run's 95% CI), ingest rows/s per system and the
sweep knees. Across stacks: the geometric mean of the per-stack ratios and the between-stack spread (max/min of the
per-stack ratios), per suite and per query. The rehearsal (a full-size round that is not scored) is shown in its own,
labelled section and never enters the across-stack numbers. Each run's own report is built first when missing.
"""
from __future__ import annotations

import json
import math
import os
from html import escape

from .html import CSS, table


def _geo(v):
    v = [x for x in v if x and x > 0]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def _spread(v):
    v = [x for x in v if x and x > 0]
    return (max(v) / min(v)) if len(v) > 1 else None


def run_summary(path: str) -> dict:
    from .build import build
    from .model import RunModel
    rj = os.path.join(path, "report", "report.json")
    if not os.path.exists(rj):
        build(path)
    rep = json.load(open(rj))
    m = RunModel(path)
    ing = {}
    for s in ("os", "ch"):
        for r in m.rounds("TC-ING-01"):
            res = m.result("TC-ING-01", s, r) or {}
            if res.get("rows_per_s"):
                ing[s] = {"rows_per_s": res["rows_per_s"], "all_targets_rows_per_s": res.get("all_targets_rows_per_s"),
                          "loader": res.get("loader_setting"), "round": r}
    rec = {}
    for name in os.listdir(path):
        if name.startswith("record") and name.endswith(".json"):
            rec = json.load(open(os.path.join(path, name)))
    env = m.env or {}
    camp = env.get("campaign") or {}
    return {"path": path, "run_id": m.id, "rounds": m.rounds("TC-SER-01"), "suites": rep.get("suites") or {},
            "overall": rep.get("overall"), "per_query": rep.get("per_query") or {}, "sweeps": rep.get("sweeps"),
            "invalid_units": rep.get("invalid_units"), "ingest": ing, "record": rec or camp,
            "stack": env.get("deploy_run_id") or env.get("run_id"),
            "service_software": ((env.get("os") or {}).get("service_software") or {}).get("CurrentVersion")}


def merge(runs: list) -> dict:
    suites = sorted({su for r in runs for su in r["suites"]})
    out = {"suites": {}, "overall": None, "queries": {}, "ingest": {}}
    for su in suites:
        v = [r["suites"].get(su, {}).get("geomean") for r in runs]
        out["suites"][su] = {"geomean": _geo(v), "spread": _spread(v), "per_stack": v}
    ov = [(r["overall"] or {}).get("geomean") for r in runs]
    out["overall"] = {"geomean": _geo(ov), "spread": _spread(ov), "per_stack": ov}
    qids = sorted({q for r in runs for q in r["per_query"]})
    for q in qids:
        v = [(r["per_query"].get(q) or {}).get("ratio") for r in runs]
        out["queries"][q] = {"geomean": _geo(v), "spread": _spread(v), "per_stack": v,
                             "n": sum(1 for x in v if x)}
    for s in ("os", "ch"):
        v = [(r["ingest"].get(s) or {}).get("rows_per_s") for r in runs]
        out["ingest"][s] = {"mean": (sum(x for x in v if x) / len([x for x in v if x])) if any(v) else None,
                            "spread": _spread(v), "per_stack": v}
    if out["ingest"]["os"]["mean"] and out["ingest"]["ch"]["mean"]:
        out["ingest"]["ratio_os_over_ch"] = out["ingest"]["os"]["mean"] / out["ingest"]["ch"]["mean"]
    return out


def _f(x, nd=2):
    return "n/a" if x is None else ("%.*f" % (nd, x))


def _stack_rows(runs):
    rows = []
    for r in runs:
        ov = r["overall"] or {}
        rows.append([escape(str(r["stack"])), escape(r["run_id"]), ",".join(str(x) for x in r["rounds"]),
                     "%s [%s, %s]" % (_f(ov.get("geomean")), _f(ov.get("lo")), _f(ov.get("hi"))),
                     _f((r["ingest"].get("os") or {}).get("rows_per_s"), 0),
                     _f((r["ingest"].get("ch") or {}).get("rows_per_s"), 0),
                     escape(json.dumps((r["record"] or {}).get("loader_setting") or
                                       (r["ingest"].get("os") or {}).get("loader"))),
                     escape(str(r["service_software"])), len(r.get("invalid_units") or [])])
    return rows


def build_campaign(run_paths: list, out_dir: str, rehearsal: str | None = None, name: str = "campaign") -> str:
    runs = [run_summary(p) for p in run_paths]
    reh = run_summary(rehearsal) if rehearsal else None
    mg = merge(runs)
    head = ["stack", "run", "round", "overall OS-OPT/CH [CI]", "OS-OPT ingest rows/s", "CH ingest rows/s",
            "loader setting", "OS service software", "invalid units"]
    secs = []
    secs.append(("stacks", "Scored rounds, one stack each", '<p class="note">Ratio below 1: OS-OPT lower latency. '
                 'Each row is one T0 round on its own fresh stack.</p>' + table(head, _stack_rows(runs))))
    srows = [[su, _f(v["geomean"]), _f(v["spread"]), ", ".join(_f(x) for x in v["per_stack"])]
             for su, v in mg["suites"].items()]
    o = mg["overall"]
    srows.append(["all", _f(o["geomean"]), _f(o["spread"]), ", ".join(_f(x) for x in o["per_stack"])])
    secs.append(("across", "Across stacks", '<p class="note">Geometric mean of the per-stack suite ratios; spread = '
                 'largest / smallest per-stack ratio (1.00 = identical stacks).</p>'
                 + table(["suite", "geomean OS-OPT/CH", "between-stack spread", "per stack"], srows)
                 + "<h3>Ingest</h3>" + table(["system", "mean rows/s", "spread", "per stack"], [
                     [s, _f(v["mean"], 0), _f(v["spread"]), ", ".join(_f(x, 0) for x in v["per_stack"])]
                     for s, v in mg["ingest"].items() if isinstance(v, dict)])))
    qrows = [[q, _f(v["geomean"]), _f(v["spread"]), v["n"], ", ".join(_f(x) for x in v["per_stack"])]
             for q, v in mg["queries"].items()]
    secs.append(("queries", "Per query across stacks", table(["query", "geomean ratio", "spread", "stacks",
                                                              "per stack"], qrows)))
    if reh:
        secs.append(("rehearsal", "Rehearsal (not scored)", '<p class="note">Full-size rehearsal round on the first '
                     'stack, before the loader setting was frozen. Shown for reference only; not part of any number '
                     'above.</p>' + table(head, _stack_rows([reh]))))
    toc = "".join('<a href="#%s">%s</a>' % (a, escape(t)) for a, t, _ in secs)
    body = "".join('<h2 id="%s">%s</h2>%s' % (a, escape(t), h) for a, t, h in secs)
    html = ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>%s</title><style>%s</style></head>'
            '<body><header class="top"><h1>Campaign report: %s</h1><div class="sub">%d scored stacks</div></header>'
            '<div class="layout"><nav class="toc">%s</nav><main>%s</main></div></body></html>' % (
                escape(name), CSS, escape(name), len(runs), toc, body))
    os.makedirs(out_dir, exist_ok=True)
    p = os.path.join(out_dir, "index.html")
    open(p, "w").write(html)
    json.dump({"runs": [{k: v for k, v in r.items() if k != "per_query"} for r in runs], "merged": mg,
               "rehearsal": {k: v for k, v in reh.items() if k != "per_query"} if reh else None},
              open(os.path.join(out_dir, "campaign-report.json"), "w"), indent=1, default=str)
    return p
