# SPDX-License-Identifier: Apache-2.0
"""failures.json: one record per unit attempt that did not end `done`, in the current runs and the runs they
superseded (see obench.mc.publish)."""
from __future__ import annotations

import json
import os
import re

from ..drivers import types_with
from .common import RESULTS_EVERY_S, failure_text
from .redact import redact_text
from .unitview import (LOG_LINES, bad_gates, decision_of, error_class, log_tail, short_cause, sweep_view,
                       unit_status_from_archive)


# ---------------------------------------------------------------- failure records (failures.json)
# One record per unit attempt that did not end `done`, in the current conductor runs and in the runs they superseded
# (the main plan's units a post-plan reruns, superseded post-plans, aborted attempts): what failed, how (error, gates,
# the sweep step reached and its verdict), where (job, stack, conductor run, attempt), when, and whether it counts.
FAIL_STATUSES = ("failed", "invalid", "error", "stopped", "unknown")
ERROR_CAP = 4096             # bytes of error text per record
FAILURES_CAP = 1_500_000     # bytes per campaign document; log tails are dropped first, then the oldest records
SUPERSEDED_EVERY_S = 1800    # a superseded or aborted run's archive no longer changes
SWEEP_TYPES = types_with("stepped")


class FailuresMixin:
    # ---------------------------------------------------------------- failures (failures.json)
    def failure_runs(self, jid, js) -> list:
        """Every conductor run of a job that can hold a failed attempt, newest last: earlier attempts the engine
        aborted (restart), superseded post-plans, the main plan of a round in its post-plan, and the current run(s).
        Each: {cr, label, kind, stack_run, uri, superseded_by, rerun_tests}."""
        run = js.get("run")
        out = []
        cur = self.job_cruns(jid, js, self.bind)
        main_cr = js.get("main_conductor_run") or (cur[0][0] if cur else None)
        ab = [a for a in js.get("aborted") or [] if isinstance(a, dict) and a.get("conductor_run")]
        for i, a in enumerate(ab):
            nxt = ab[i + 1]["conductor_run"] if i + 1 < len(ab) else main_cr
            out.append({"cr": a["conductor_run"], "label": "attempt %s (aborted)" % a.get("n", i + 1), "kind": "aborted",
                        "stack_run": run, "uri": a.get("archive"), "ended": a.get("ended"),
                        "superseded_by": {"conductor_run": nxt, "decision": a.get("signal") or "restart",
                                          "label": "restarted: %s" % redact_text(a.get("reason") or "-")[:300]}})
        post = js.get("post") or {}
        hist = [p for p in js.get("post_history") or [] if isinstance(p, dict) and p.get("run")]
        for i, p in enumerate(hist):
            if not p.get("superseded"):
                continue
            nxt = hist[i + 1]["run"] if i + 1 < len(hist) else post.get("run")
            out.append({"cr": p["run"], "label": "post-plan %s" % os.path.basename(str(p.get("plan") or "")),
                        "kind": "post_superseded", "stack_run": run, "ended": p.get("ended"), "state": p.get("state"),
                        "superseded_by": {"conductor_run": nxt, "decision": p.get("superseded"),
                                          "label": "superseded (%s)" % p.get("superseded")}})
        rerun = set(self.plan_view({"plan": post.get("plan")}).get("plan_tests") or []) if post.get("plan") else set()
        for cr, label, extra in cur:
            r = {"cr": cr, "label": label or "current run", "kind": "current", "stack_run": extra.get("stack_run") or run,
                 "superseded_by": None}
            if label == "main plan" and post.get("run"):
                r.update(kind="main", rerun_tests=sorted(rerun) or None,
                         superseded_by={"conductor_run": post["run"], "decision": decision_of(post.get("plan")),
                                        "label": "rerun by post-plan %s" % os.path.basename(str(post.get("plan") or "")),
                                        "running": js.get("phase") == "running"})
            out.append(r)
        return out

    def failure_records(self, st, results, stacks) -> tuple:
        """(records, runs): a record per attempt not `done`; per run its kind, what superseded it and, for runs
        that are not current, every unit's status (the dashboard's attempts table shows those next to the
        current attempt)."""
        recs, runs = [], []
        for jid, js in (st.get("jobs") or {}).items():
            if js.get("kind") not in self.UNIT_KINDS:
                continue
            for fr in self.failure_runs(jid, js):
                s = stacks.get(fr["stack_run"]) or {}
                env = s.get("env") or self.env_of(fr["stack_run"]) or {}
                if fr.get("uri"):
                    bucket, _, prefix = str(fr["uri"])[5:].partition("/")
                else:
                    bucket = env.get("data_bucket") or env.get("bucket")
                    prefix = "runs/%s/conductor/%s/" % (fr["stack_run"], fr["cr"])
                if not bucket:
                    continue
                prefix = prefix if prefix.endswith("/") else prefix + "/"
                acct = s.get("account") or self.account_of_bucket(bucket) or js.get("account")
                live = fr["kind"] == "current"
                every = RESULTS_EVERY_S if live else SUPERSEDED_EVERY_S
                pub = ((results.get("stacks") or {}).get(fr["stack_run"]) or {}).get("runs", {}).get(fr["cr"])
                cache = self.results.get(fr["stack_run"]) or {}
                s3 = None
                if pub is not None:          # the shared status rule already decided these (results.json)
                    # a unit the post-plan reruns is published `superseded` with its own status in `was`
                    ust = {k: dict(v, status=v.get("was") or v.get("status")) for k, v in
                           (pub.get("unit_status") or {}).items()}
                    arch = unit_status_from_archive((cache.get("states") or {}).get(fr["cr"]),
                                                    (cache.get("events") or {}).get(fr["cr"]))
                    for k, v in ust.items():
                        a = arch.get(k) or {}
                        for x in ("error", "saturation_failed", "attempt", "step", "type", "result_status"):
                            if a.get(x) is not None:
                                v.setdefault(x, a[x])
                else:
                    s3 = self.session(acct).client("s3")
                    f = self._fold(s3, bucket, prefix, every)
                    ust = unit_status_from_archive(f["state"], f["events"])
                runs.append({"job": jid, "conductor_run": fr["cr"], "label": fr["label"], "kind": fr["kind"],
                             "stack_run": fr["stack_run"], "superseded_by": fr.get("superseded_by"),
                             "rerun_tests": fr.get("rerun_tests"), "ended": fr.get("ended"),
                             "units": {k: {"status": v.get("status"), "started": v.get("started_at"),
                                           "ended": v.get("ended_at"), "attempt": v.get("attempt")}
                                       for k, v in sorted(ust.items())} if fr["kind"] != "current" else None})
                for unit, v in sorted(ust.items()):
                    if v.get("status") not in FAIL_STATUSES:
                        continue
                    if v.get("status") in ("stopped", "unknown") and not v.get("started_at"):
                        continue             # never started: not an attempt (the matrix shows it stopped)
                    m = re.match(r"^(r\d+)-(.+)-(os|ch|both)$", unit)
                    rnd, test, side = m.groups() if m else (None, unit, None)
                    attempt = v.get("attempt") or "a1"
                    s3 = s3 or self.session(acct).client("s3")
                    d = self._unit_detail(s3, bucket, "%s%s/%s/" % (prefix, unit, attempt),
                                          every if v.get("status") != "unknown" else RESULTS_EVERY_S)
                    res = d.get("result") if isinstance(d.get("result"), dict) else {}
                    err = failure_text(v.get("error")) or failure_text(res.get("error")) or (
                        failure_text(v.get("reason")) if v.get("status") in ("stopped", "unknown") else None)
                    gates = bad_gates(d.get("gates"), d.get("manifest"), res)
                    sw = sweep_view(res, d.get("gates"), d.get("manifest"), v.get("error")) \
                        if (v.get("type") in SWEEP_TYPES or re.match(r"TC-(CON|HOLD|PEAK)-", test)) else None
                    tb = log_tail(res.get("traceback"), 20) if res.get("traceback") else []
                    sup = fr.get("superseded_by")
                    hl = self.history_label(js, {"held_since": (js.get("held") or {}).get("since")
                                                       if isinstance(js.get("held"), dict) else None})
                    if hl and not sup:       # a held job whose run had halted is History, not a current failure
                        sup = {"conductor_run": None, "decision": "history",
                               "label": "History: %s %s (%s)" % (hl["label"], hl.get("at") or "", hl.get("why") or "")}
                    if fr["kind"] == "main" and fr.get("rerun_tests") is not None and test not in fr["rerun_tests"]:
                        sup = None           # the post-plan does not rerun this test: the main plan's attempt counts
                    rec = {"job": jid, "stack": js.get("stack"), "stack_run": fr["stack_run"], "conductor_run": fr["cr"],
                           "run_label": fr["label"], "run_kind": fr["kind"], "unit": unit, "round": rnd, "test": test,
                           "side": side, "attempt": attempt, "status": v.get("status"),
                           "started": v.get("started_at"), "ended": v.get("ended_at") or (
                               fr.get("ended") if v.get("status") == "stopped" else None),
                           "counts": sup is None, "superseded_by": sup,
                           "error": redact_text(err)[:ERROR_CAP] if err else None, "error_class": error_class(err),
                           "gates_failed": gates, "gate_ids": v.get("gates_failed") or None, "sweep": sw,
                           "log_tail": (tb + (d.get("log") or []))[-LOG_LINES:] or None,
                           "evidence": "runs/%s/conductor/%s/%s/%s/" % (fr["stack_run"], fr["cr"], unit, attempt)
                           if not fr.get("uri") else "%s%s/%s/" % (prefix, unit, attempt),
                           "files": [x for x in d.get("files") or [] if x.endswith((".json", ".log"))][:20] or None,
                           "step": v.get("step")}
                    if (sw or {}).get("verdict") and not err and not gates:
                        rec["error_class"] = error_class(sw["verdict"])
                    d77 = (res.get("d77") or {}).get("reasons") if isinstance(res.get("d77"), dict) else None
                    if d77 or (v.get("saturation_failed") and (sw or {}).get("verdict")):
                        rec["d77"] = d77 or [sw["verdict"]]
                        rec["error_class"] = "D-77 not saturated"
                    warns = [g for g in gates if str(g.get("status")).lower() == "warn"]
                    if warns:
                        rec["warnings"] = warns
                    rec["cause"] = short_cause(v.get("status"), err, gates, sw, rec.get("d77"))
                    rd = self.rederived(fr["cr"], unit)
                    if rd:
                        rec["rederived"] = rd
                        rec["cause"] += "; %s: %s%s" % (rd.get("label_tag") or "re-derived (H-30)", rd.get("status"),
                                                          " (%s)" % rd["label"] if rd.get("label") else "")
                    recs.append({k: x for k, x in rec.items() if x is not None})
        return recs, runs

    def failures_doc(self, st, results, stacks) -> dict:
        recs, runs = self.failure_records(st, results, stacks)
        cur = [r for r in recs if r.get("counts")]
        sup = [r for r in recs if not r.get("counts")]
        cur.sort(key=lambda r: str(r.get("ended") or r.get("started") or ""), reverse=True)
        sup.sort(key=lambda r: str(r.get("ended") or r.get("started") or ""), reverse=True)
        doc = {"schema": "obench-mc-failures/1", "records": cur + sup, "runs": runs,
               "counts": {"current": len(cur), "superseded": len(sup)}}
        size = len(json.dumps(doc, default=str))
        if size > FAILURES_CAP:
            for r in reversed(doc["records"]):
                if size <= FAILURES_CAP:
                    break
                n = len(json.dumps(r.get("log_tail") or [], default=str))
                if r.pop("log_tail", None) is not None:
                    r["log_tail_dropped"] = True
                    size -= n
            while size > FAILURES_CAP and len(doc["records"]) > 1:
                size -= len(json.dumps(doc["records"].pop(), default=str))
                doc["truncated"] = True
        return doc
