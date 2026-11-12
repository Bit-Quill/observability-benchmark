# SPDX-License-Identifier: Apache-2.0
"""ETAs and per-unit schedules (obench.campaign.status): the measured load projection, plan durations and planned
steps, typical unit durations, and every unit's start and end adding up to the job's ETA."""
from __future__ import annotations

import time
from pathlib import Path

from obench.campaign import status as cstatus

from .common import iso
from .unitview import sweep_detail


class ScheduleMixin:
    def measured(self, view, js, spec):
        """Measured projection of a round whose current unit is the bulk load (OpenSearch loads first): the domain's
        searchable documents against the load's total, at the rate of the last 15 minutes."""
        c = js.get("conductor") or {}
        run = js.get("run")
        if view["kind"] not in cstatus.POST_LOAD_SHARE or "TC-ING-01" not in str(c.get("current") or "") or not run:
            return None
        env = self.env_of(run)
        docs = [p for p in (self.domain.get(run) or {}).get("SearchableDocuments") or [] if p[1] is not None]
        if not env or len(docs) < 3:
            return None
        tot = self.load_totals(run, js.get("account") or env.get("account"), env, spec)
        if not tot:
            return None
        recent = [p for p in docs if p[0] >= docs[-1][0] - 900]
        rate = (recent[-1][1] - recent[0][1]) / max(1, recent[-1][0] - recent[0][0]) if len(recent) >= 2 else 0
        left = max(0.0, tot["os"] - docs[-1][1])
        if left <= tot["os"] * 0.001:
            left, rate = 0.0, 1.0
        return cstatus.load_projection(view, time.time(), left, rate, tot["ch"], self.ch_rate())

    def etas(self, spec, st, jobs):
        """ETA of every job with its basis, and the campaign ETA on the critical path (one rule with the engine)."""
        sj = {j["id"]: j for j in spec.get("jobs", [])}
        order = {k: i for i, k in enumerate(sj)}
        now, ms = time.time(), {}
        jobs.sort(key=lambda x: order.get(x["id"], 999))     # spec order: dependencies come first
        jss = st.get("jobs") or {}
        views = cstatus.job_views([dict(sj.get(j["id"]) or {"id": j["id"], "kind": j.get("kind")}) for j in jobs],
                                  spec, jss, now)
        for j, v in zip(jobs, views):
            try:
                ms[j["id"]] = self.measured(v, jss.get(j["id"]) or {}, spec)
            except Exception:  # noqa: BLE001  no measured progress: the plan estimate stands
                ms[j["id"]] = None
        etas, views = cstatus.campaign_etas(views, jss, now, measured=ms,
                                            stacks=cstatus.stack_info(sj.values(), self.bind, st))
        vb = {v["id"]: v for v in views}
        for j in jobs:
            t, basis = etas[j["id"]]
            m = ms.get(j["id"])
            j["current_detail"] = m.get("basis") if m else sweep_detail((jss.get(j["id"]) or {}).get("progress"))
            j["eta_utc"] = iso(t) if t else None
            j["eta_basis"] = basis
            j.pop("eta_vancouver", None)
            j["needs"] = vb[j["id"]]["deps"]
            j["waits_for_stack_of"] = vb[j["id"]].get("slot_after")
        self._eta_state = {"etas": etas, "views": vb, "ms": ms, "jss": jss, "now": now, "spec": spec}
        cp = cstatus.critical_path(views, etas)
        cp["eta_utc"] = iso(cp["eta"]) if cp.get("eta") else None
        cp.pop("eta", None)
        return cp

    # ---------------------------------------------------------------- per-test start and end (status.round_schedule)
    TYPICAL_EVERY_S = 3600

    def plan_seconds(self, plan_rel) -> dict:
        """(test, "*") -> seconds from a plan's own duration parameters (duration_s, hold_s, measure_s, budget_s). A plan
        that cannot be read gives {} and its error (plan_errors) until a later call reads it."""
        cache = self.__dict__.setdefault("_plan_secs", {})
        errs = self.__dict__.setdefault("_planned_err", {})
        ek = (plan_rel, None, "durations")
        if plan_rel in cache:
            return cache[plan_rel]
        out = {}
        try:
            from obench.plan import read_doc
            doc = read_doc(str(Path(self.bind.get("src") or "") / plan_rel))
            tier = str(doc.get("tier") or "M")
            for t in doc.get("tests") or []:
                p = t.get("params") or {}
                b = p.get("budget_s")
                b = b.get(tier) if isinstance(b, dict) else b
                sec = p.get("duration_s") or p.get("hold_s") or b
                if isinstance(sec, (int, float)) and sec > 0:
                    out[(t["id"], "*")] = float(sec)
        except Exception as e:  # noqa: BLE001  without the plan reader the measured and default durations stand
            errs[ek] = "%s: %s" % (type(e).__name__, str(e)[:200])
            return {}
        errs.pop(ek, None)
        cache[plan_rel] = out
        return out

    def planned_steps(self, plan_rel, round_no, role) -> list:
        """The steps the conductor will run for a plan on one fresh stack (obench.select.build_steps with the
        round index), for a round or post-plan that has not started; cached per plan and round. A plan that cannot
        be read gives [] and its error (plan_errors) until a later call reads it."""
        cache = self.__dict__.setdefault("_planned", {})
        errs = self.__dict__.setdefault("_planned_err", {})
        k = (plan_rel, round_no, role)
        if k not in cache:
            try:
                from obench import catalog as catalog_mod
                from obench import plan as plan_mod
                from obench.cli import executor_types
                from obench.select import Selection, build_steps
                src = Path(self.bind.get("src") or "")
                cat = catalog_mod.load(str(src / "queries" / "catalog"))
                plan = plan_mod.load(str(src / plan_rel), cat, executor_types())
                cache[k] = [{"key": s.key, "test": s.test.id, "role": role, "units": s.units()} for s in build_steps(
                    plan, Selection(round_index=round_no, reuse_load=role == "post"))]
                errs.pop(k, None)
            except Exception as e:  # noqa: BLE001
                errs[k] = "%s: %s" % (type(e).__name__, str(e)[:200])
                return []
        return cache[k]

    def plan_errors(self) -> list:
        """The plans the schedule helpers could not read (plan_seconds, planned_steps), one line each."""
        return ["plan %s (%s%s): %s" % (k[0], k[2], ", round index %s" % k[1] if k[1] is not None else "", v)
                for k, v in sorted(self.__dict__.get("_planned_err", {}).items(), key=lambda kv: str(kv[0]))]

    def typical(self, runs, extra=None) -> dict:
        """(test, system) -> (seconds, source): the median duration of this campaign's finished units of the test,
        else of the tier-M units in the results mirror, else the plan's own duration parameter."""
        own = {}
        for r in runs.values():
            tests = {u: s["test"] for s in r.get("steps") or [] for u in s.get("units") or []}
            for u, x in (r.get("unit_status") or {}).items():
                a, b = cstatus._ts(x.get("started_at")), cstatus._ts(x.get("ended_at"))
                if x.get("status") == "done" and a and b and b > a and u in tests:
                    own.setdefault((tests[u], cstatus.unit_system(u)), []).append(b - a)
        for k, v in (extra or {}).items():
            own.setdefault(k, []).append(v)
        med = lambda v: sorted(v)[len(v) // 2]  # noqa: E731
        out = {k: (med(v), "measured in this campaign, %d unit(s)" % len(v)) for k, v in own.items()}
        for k, v in self.mirror_durations().items():
            out.setdefault(k, (med(v), "measured on tier M in earlier rounds, %d unit(s)" % len(v)))
        return out

    def add_schedules(self, camp, results):
        """Per job: `schedule` (every unit's start and end, actual or estimate, adding up to the job's ETA),
        `step_end` (the end of the step running now) and `schedule_check`. Recomputed from the files each cycle."""
        es = getattr(self, "_eta_state", None)
        if not es:
            return
        spec = es["spec"]
        sj = {j["id"]: j for j in spec.get("jobs", [])}
        runs = {}
        for s in (results.get("stacks") or {}).values():
            runs.update(s.get("runs") or {})
        now = es["now"]
        pp_spec = spec.get("post_plan") or {}
        extra, prepared = {}, []
        for j in camp.get("jobs") or []:
            jid, v, js = j["id"], es["views"].get(j["id"]), es["jss"].get(j["id"]) or {}
            t = (es["etas"].get(jid) or (None, None))[0]
            if not v or v["kind"] not in cstatus.POST_PLAN_KINDS or not t:
                continue
            s_j = sj.get(jid) or {}
            rno = int(s_j.get("round") or 1)
            post = js.get("post") or {}
            main_run = (js.get("main_conductor_run") if post.get("run") else None) or js.get("conductor_run")
            own_pp = s_j.get("post_plan", "inherit")
            pp_plan = own_pp if isinstance(own_pp, str) and own_pp != "inherit" else \
                (pp_spec.get("plan") if own_pp == "inherit" and v["kind"] in (pp_spec.get("kinds") or []) else None)
            steps, units, src = [], {}, {}
            for cr, role, plan in ((main_run, "main", s_j.get("plan")), (post.get("run"), "post", pp_plan)):
                if role == "post" and not v["post_plan_h"]:
                    continue
                r = runs.get(cr) if cr else None
                if r and r.get("steps"):
                    steps += [{"key": x.get("key"), "test": x.get("test"), "role": role, "units": x.get("units") or []}
                              for x in r["steps"]]
                    for u, x in (r.get("unit_status") or {}).items():
                        units[u] = {"started_at": x.get("started_at"), "ended_at": x.get("ended_at"),
                                    "status": x.get("status")}
                    # a running step the conductor has not archived yet has no recorded start (the dashboard shows
                    # its units from the time it first saw them): it started when the step before it ended
                    prev = None
                    for x in r["steps"]:
                        us_ = x.get("units") or []
                        for u in us_:
                            uu = units.get(u) or {}
                            if not x.get("started") and not uu.get("ended_at") and uu.get("started_at") and prev:
                                if cstatus._ts(uu["started_at"]) > prev + 120:
                                    uu.update(started_at=prev, start_kind="derived")
                        ends = [cstatus._ts((units.get(u) or {}).get("ended_at")) for u in us_]
                        ends = [e for e in ends if e]
                        if ends:
                            prev = max(ends + [prev or 0])
                    src[role] = "the run's steps"
                elif plan:
                    steps += self.planned_steps(plan, rno, role)
                    src[role] = "the plan (%s, round index %d)" % (plan, rno)
            # a rerun in progress (recovery): the unit runs again from its rerun's start; its earlier attempt's end no
            # longer ends it
            rvr = js.get("rerun") if isinstance(js.get("rerun"), dict) else js.get("_recovery")
            for y in (rvr or {}).get("units") or [] if isinstance(rvr, dict) else []:
                if isinstance(y, dict) and y.get("unit") and y.get("started_at"):
                    units[y["unit"]] = {"started_at": y.get("started_at"), "ended_at": y.get("ended_at"),
                                        "status": y.get("state") or y.get("status")}
            m = es["ms"].get(jid) or {}
            proj = {}
            if m.get("load_end"):
                for x in steps:
                    if x["test"] == "TC-ING-01" and x["role"] == "main":
                        for u in x["units"]:
                            if not cstatus._ts((units.get(u) or {}).get("ended_at")):
                                proj[u] = ((m["os_end"] if u.endswith("-os") else m["load_end"]),
                                           "measured projection: " + str(m.get("load_basis") or m.get("basis")))
                                a = (units.get(u) or {}).get("started_at")
                                a = a if isinstance(a, (int, float)) else cstatus._ts(a)
                                if u.endswith("-ch"):
                                    a = m["os_end"]          # ClickHouse loads after OpenSearch (exclusive)
                                if a and proj[u][0] > a:
                                    extra[("TC-ING-01", cstatus.unit_system(u))] = proj[u][0] - a
            prepared.append((j, v, js, t, steps, units, proj, src, s_j))
        for j, v, js, t, steps, units, proj, src, s_j in prepared:
            weights = self.typical(runs, extra)
            for plan in (s_j.get("plan"), (pp_spec or {}).get("plan")):
                for k, sec in self.plan_seconds(plan).items() if plan else []:
                    weights.setdefault(k, (sec, "plan parameter"))
            est, post_s = v["estimate_h"] * 3600, v["post_plan_h"] * 3600
            started = cstatus._ts(js.get("run_started"))
            ph = js.get("phase")
            start_t = started if started and ph in ("running", "trials", "archiving", "done", "halted",
                                                    "rerunning") else t - post_s - est
            rows, run_end = cstatus.round_schedule(steps, start_t, t - post_s, t, units, weights, now, proj)
            out = []
            for r in rows:
                out.append(dict(r, start=iso(r["start"]) if r["start"] else None,
                                end=iso(r["end"]) if r["end"] else None))
            j["schedule"] = out or None
            j["schedule_source"] = src or None
            cur = [r for r in rows if r["start_kind"] in ("actual", "derived") and r["end_kind"] == "estimate"]
            cn = (js.get("progress") or {}).get("counters") or {}
            prog = None
            if cn.get("rows_total"):
                prog = "loaded %s of %s rows (%.0f%%) at %s rows/s over the last 60 s" % (
                    cstatus._count(cn.get("rows_done") or 0), cstatus._count(cn["rows_total"]),
                    100.0 * (cn.get("rows_done") or 0) / cn["rows_total"], cstatus._count(cn.get("rows_per_s_60s") or 0))
            elif cn.get("requests_planned"):
                prog = "%s of %s requests" % (cn.get("requests_done"), cn["requests_planned"])
            elif cn.get("step"):
                prog = "open-loop step %s at %s req/s offered" % (cn["step"], cn.get("offered_rps"))
            for r in out:
                if prog and r["start_kind"] in ("actual", "derived") and r["end_kind"] == "estimate":
                    r["progress"] = prog
            j["step_end"] = {"at": iso(run_end), "kind": "estimate", "units": [r["unit"] for r in cur],
                             "progress": prog,
                             "basis": "; ".join(dict.fromkeys(r["basis"] for r in cur))[:400]} if run_end else None
            last = max((r["end"] for r in rows if r["end"]), default=None)
            j["schedule_check"] = {"last_end": iso(last) if last else None, "eta": iso(t),
                                   "adds_up": bool(last) and abs(last - t) < 1.0,
                                   "round_start": iso(start_t),
                                   "round_start_kind": "actual" if start_t == started else "estimate"}
