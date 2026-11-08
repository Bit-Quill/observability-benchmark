# SPDX-License-Identifier: Apache-2.0
"""Qualification (TC-ENV-01..04) and compat gates (G-01, G-11, G-14, G-15, G-16, G-18, query texts parse)."""
from __future__ import annotations

import os

from .. import backends, render
from ..rundir import write_json

GATE_FILES = {"G-01": "g01.json", "G-11": "g11.json", "G-14": "g14.json", "G-15": "template-retest.json",
              "G-16": "g16-cold.json", "G-18": "g18.json"}
GATE_SYSTEMS = {"G-11": {"ch"}, "G-14": {"os"}, "G-15": {"os"}, "G-18": {"os"}}
BLOCKING_COMPAT = {"G-01", "G-11"}


def run_qualify(ctx) -> dict:
    ev = backends.run_qualify(ctx.env, ctx.test_id, ctx.system, dict(ctx.params), ctx.ad)
    write_json(os.path.join(ctx.ad, "env", "%s.json" % ctx.test_id), ev)
    return {"status": "ok" if ev.get("status") in ("pass", "skip") else "fail", "evidence": ev,
            "qualified": ev.get("status") == "pass"}


def run_compat(ctx) -> dict:
    p = ctx.params
    gates = list(p.get("gates") or [])
    if ctx.round == int(p.get("cold_gate_round", 1)) and _plan_has_type(ctx.plan, "cold"):
        gates.append("G-16")
    out, blocked = {}, []
    for gate in gates:
        if ctx.system not in GATE_SYSTEMS.get(gate, {"os", "ch"}):
            continue
        pre = (ctx.env.get("gates_passed") or {})
        if gate == "G-16" and "G-16" in pre:
            # the cold mechanism was checked once on this topology before the run (evidence file in env.json);
            # a second reboot cycle here would not change the outcome
            ev = {"status": "pass" if pre["G-16"] else "fail", "pre_recorded": True,
                  "evidence": ctx.env.get("g16_evidence"), "detail": ctx.env.get("g16_detail", "")}
        else:
            ev = backends.run_qualify(ctx.env, gate, ctx.system, {"round": ctx.round,
                                                                  "dataset": p.get("g15_dataset")}, ctx.ad)
        write_json(os.path.join(ctx.ad, "compat", GATE_FILES.get(gate, gate.lower() + ".json")), ev)
        out[gate] = ev.get("status")
        if gate in BLOCKING_COMPAT and ev.get("status") == "fail":
            blocked.append(gate)
    parse = {}
    if p.get("explain_all", True):
        rc = ctx.rctx()
        for qid in ctx.cat.ids():
            q = ctx.cat.get(qid)
            for (system, lang) in q.texts:
                if system != ctx.system:
                    continue
                be = ctx.backend(system, lang)
                text = render.render(q, system, lang, render.literals(q, ctx.round, 0, "hot", rc))
                r = be.explain(text)
                parse["%s/%s" % (qid, lang)] = {"status": _explain_status(r), "error": r.error}
        write_json(os.path.join(ctx.ad, "compat", "explain.json"), parse)
    failed = sorted(k for k, v in parse.items() if v["status"] not in ("ok", "deferred"))
    return {"status": "blocked" if blocked else "ok", "gates": out, "blocked_by": blocked,
            "parse_failures": failed, "parsed": len(parse),
            "deferred": sorted(k for k, v in parse.items() if v["status"] == "deferred")}


MISSING_TARGET = ("not found", "UNKNOWN_TABLE", "UNKNOWN_DATABASE", "doesn't exist", "does not exist", "no such index",
                  "index_not_found")


def _explain_status(r) -> str:
    """A text that cannot be explained because its index/table does not exist yet (compat runs before the load) is
    'deferred': TC-CAP-01 explains every text again after the load."""
    if r.status == "ok":
        return "ok"
    err = str(r.error or "")
    return "deferred" if any(m.lower() in err.lower() for m in MISSING_TARGET) else r.status


def _plan_has_type(plan, typ) -> bool:
    return any(t.type == typ and t.enabled for t in plan.tests)
