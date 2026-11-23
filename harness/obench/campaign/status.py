# SPDX-License-Identifier: Apache-2.0
"""campaign-status.json and the live page (one table of jobs and stacks) from the engine state.

ETA per job: campaign_etas() below (one rule shared with the Mission Control publisher), each with its basis
string; a job that waits for a free stack starts when the earliest-finishing job holding a stack in its account ends;
the campaign ETA is the latest job ETA, on the critical path. Times are shown in UTC and in Vancouver time. Spend is
deployed hours x list price per stack (instances and domain nodes; storage and transfer not included), counted from
when the campaign started using the stack (stack_spend()), plus the controller.
"""
from __future__ import annotations

import datetime as dt
import html
import json
from zoneinfo import ZoneInfo

VAN = ZoneInfo("America/Vancouver")


def _ts(s):
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _fmt(t):
    if not t:
        return None, None
    u = dt.datetime.fromtimestamp(t, dt.timezone.utc)
    return u.strftime("%Y-%m-%dT%H:%MZ"), u.astimezone(VAN).strftime("%a %b %-d, %-I:%M %p") + " Vancouver time"


# ---------------------------------------------------------------------------------------------- ETA
# One ETA rule for the engine status and the dashboard (obench.mc.publish uses this function from its own copy).
#   running job:  max(run start + estimate_h, measured projection), plus the estimate of later phases (post-plan);
#                 a measured projection exists only when the current phase has measured progress (a load with its
#                 rows left and measured rate, or at least half of the units done);
#   pending, queued or not yet running: chained after the jobs it waits for, plus a deploy lead, plus estimate_h;
#   the campaign ETA is the latest job ETA, reached through the chain of dependencies (the critical path).
# Every ETA carries a basis string that says which of these produced it.
DEPLOY_LEAD_S = 1800.0
POST_LOAD_SHARE = {"round": 0.55, "repro": 0.55, "tuned_round": 0.5}   # docs/test-plan.md section 13 (assumption)
POST_PLAN_H = 4.0                                                      # throughput post-plan per round (D-71)
POST_PLAN_KINDS = ("round", "repro", "tuned_round")
STOPPED = ("halted", "rejected", "failed_deploy", "teardown_unverified")


def _h(sec):
    return "%.1f h" % (sec / 3600.0)


def _count(n):
    for div, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(n) >= div:
            return "%.1f%s" % (n / div, unit)
    return "%d" % n


def job_view(j, spec_doc=None) -> dict:
    """The fields of a spec job the ETA needs, from a spec Job object or a spec job dict."""
    g = (lambda k, d=None: getattr(j, k, d)) if not isinstance(j, dict) else (lambda k, d=None: j.get(k, d))
    params = g("params") or {}
    inherited = set(((spec_doc or {}).get("frozen") or {}).keys())    # D-83: settings carried in the spec, no job
    deps = list(g("needs") or []) + list(g("run_needs") or []) + \
        [d for d in (g("loader_from") or []) if d not in inherited] + list(params.get("start_after_terminal") or []) + \
        ([g("after")] if g("after") else [])         # D-124: an addendum starts after its job
    kind = g("kind")
    opted_out = isinstance(j, dict) and "post_plan" in j and j["post_plan"] is None    # a job's `post_plan: null`
    pp = None if opted_out else (g("post_plan") or params.get("post_plan") or (spec_doc or {}).get("post_plan"))
    if not isinstance(j, dict) and spec_doc and getattr(j, "post_plan", "x") is None:
        pp = None                                   # a spec Job whose post-plan was resolved to none
    pph = 0.0
    if pp and kind in POST_PLAN_KINDS:
        pph = float(pp.get("estimate_h", POST_PLAN_H)) if isinstance(pp, dict) else POST_PLAN_H
    return {"id": g("id"), "kind": kind, "estimate_h": float(g("estimate_h") or (spec_doc or {}).get("estimate_h") or 16),
            "deps": deps, "post_plan_h": pph, "stop_after_round": params.get("stop_after_round"),
            "after_terminal": list(params.get("start_after_terminal") or [])}


# a job between halts whose failed units are being rerun on the loaded data: the engine phase `rerunning` (engine rerun
# support), or a halted job with an active recovery record (written by a recovery job on the controller)
RERUN_PHASES = ("rerunning",)
RECOVERY_RECENT_S = 2 * 3600
RERUN_DEFAULT_S = 1800.0


def recovery_view(js: dict, rec: dict | None, now: float, weights: dict | None = None) -> dict | None:
    """The recovery of one job, one shape for both sources: the engine's own record (`js["rerun"]`, phase
    `rerunning`) or a recovery file record (`rec`). -> {state: recovering | resumed | failed | unknown, label,
    source, units: [{unit, attempt, state, started_at, ended_at, eta, eta_kind, reason}], resume, end (epoch),
    reachable, last_seen} or None when the job is not recovering and has not recovered recently.

    A record whose source could not be read is kept and marked `reachable: false` with its last-seen time; it never
    raises. `weights`: (test, system) -> (seconds, source) for units without a start-based estimate."""
    try:
        own = js.get("rerun") if isinstance(js.get("rerun"), dict) else None
        r = own or (rec if isinstance(rec, dict) else None)
        if not r:
            return None
        ph = js.get("phase")
        units = []
        end = None
        for u in r.get("units") or []:
            if not isinstance(u, dict) or not u.get("unit"):
                continue
            st = str(u.get("state") or u.get("status") or "unknown")
            a, b = _ts(u.get("started_at")), _ts(u.get("ended_at"))
            eta, kind = (b, "actual") if b else (None, None)
            if not b:
                test = "-".join(str(u["unit"]).split("-")[1:-1])
                w = (typical_of(weights or {}, test, u["unit"]) or (None,))[0]
                dur = float(u.get("estimate_s") or w or RERUN_DEFAULT_S)
                eta, kind = max(now, (a or now) + dur), "estimate"
            end = max(end or 0.0, eta or 0.0)
            units.append({"unit": u["unit"], "attempt": u.get("attempt"), "state": st,
                          "started_at": u.get("started_at"), "ended_at": u.get("ended_at"),
                          "eta": eta, "eta_kind": kind, "reason": u.get("reason")})
        res = r.get("resume") if isinstance(r.get("resume"), dict) else {}
        bad = [u for u in units if u["state"] in ("failed", "invalid")]
        live = [u for u in units if u["state"] in ("running", "pending", "queued", "unknown")]
        if res.get("result") == "yes":
            state = "resumed"
        elif res.get("result") == "no" or (bad and not live):
            state = "failed"
        elif r.get("reachable") is False and live:
            state = "unknown"
        else:
            state = "recovering"
        t_last = _ts(r.get("updated") or r.get("last_seen")) or now
        ps = _ts(js.get("phase_since"))
        if not own and ps and ps > t_last + 60:
            return None                       # the job changed phase after this recovery (e.g. halted again)
        if state in ("resumed", "failed") and ph not in ("halted",) + RERUN_PHASES and now - t_last > RECOVERY_RECENT_S:
            return None                       # an old recovery of a job that has moved on
        if state == "resumed" and ph not in ("halted",) + RERUN_PHASES:
            label = "recovered"
        elif state == "unknown":
            label = "recovering (unknown, last seen %s)" % (_fmt(_ts(r.get("last_seen")))[0] or "never")
        else:
            label = {"recovering": "recovering", "resumed": "recovering: resumed",
                     "failed": "recovering: rerun failed"}[state]
        return {"state": state, "label": label, "source": "engine" if own else "recovery file",
                "units": units, "resume": res or None, "end": end, "reason": r.get("reason"),
                "reachable": r.get("reachable", True), "last_seen": r.get("last_seen"), "job_phase": ph}
    except Exception as e:  # noqa: BLE001  a malformed record is shown as such, never fatal
        return {"state": "unknown", "label": "recovering (record unreadable: %s)" % type(e).__name__, "units": [],
                "source": "recovery file", "end": None, "reachable": None}


def add_recovery(view, js, rv, now):
    """ETA of a job that is recovering: its remaining steps (the share of the plan estimate not done yet) and its
    post-plan follow the end of the last rerun unit."""
    if not rv or rv.get("state") not in ("recovering", "unknown") or js.get("phase") not in ("halted",) + RERUN_PHASES:
        return view
    c = js.get("conductor") or {}
    n, d = c.get("steps") or 0, c.get("steps_done") or 0
    left = view["estimate_h"] * 3600 * ((n - d) / n if n else 0.5)
    t0 = max(now, rv.get("end") or now)
    view["fixed_eta"] = (t0 + left + view["post_plan_h"] * 3600,
                         "recovering: reruns end %s, then %d of %d steps (%s of the plan estimate) + %s post-plan" % (
                             _fmt(t0)[0], n - d, n, _h(left), _h(view["post_plan_h"] * 3600)))
    view["recovering"] = True
    return view


SECONDARY_ENDED = ("done", "failed", "missed", "skipped")


def add_secondary(view, x, sec, now):
    """D-84: a second post-plan that a separate job runs on the round's stack after the engine's post-plan. Not
    started yet: its estimate is added to the job's post-plan time. Running: the job ends when it ends (its start +
    estimate, never before now); the engine's archive and teardown follow as before. Ended: nothing is added."""
    h = float((sec or {}).get("estimate_h") or 2.0)
    stage = (x or {}).get("stage") or "wait"
    rule = (sec or {}).get("rule") or "secondary"
    if stage in SECONDARY_ENDED:
        return view
    view["secondary_rule"] = rule
    if stage == "wait":
        view["post_plan_h"] = float(view.get("post_plan_h") or 0.0) + h
        view["secondary_h"] = h
        return view
    t0 = _ts((x or {}).get("leased")) or now
    view["fixed_eta"] = (max(now, t0 + h * 3600), "%s secondary post-plan running since %s: + %s estimate" % (
        rule, _fmt(t0)[0], _h(h * 3600)))
    return view


def load_projection(view, now, os_left, os_rate, ch_rows=0, ch_rate=0):
    """Measured projection of a job whose current unit is the bulk load: OpenSearch rows left at the measured rate,
    then the ClickHouse load (the load is exclusive, OpenSearch first), then the post-load share of the estimate."""
    if not os_rate or os_rate <= 0:
        return None
    t = os_left / os_rate + ((ch_rows / ch_rate) if ch_rate else 0.0)
    after = POST_LOAD_SHARE.get(view["kind"], 0.5) * view["estimate_h"] * 3600
    return {"t": now + t + after, "basis": "measured %s rows/s, %s rows left (%s), then %s after the load (plan share)" % (
        _count(os_rate), _count(os_left), _h(t), _h(after)),
        # the load itself: OpenSearch ends at os_end, ClickHouse (loaded after it) at load_end
        "os_end": now + os_left / os_rate, "load_end": now + t,
        "load_basis": "%s rows left at the measured %s rows/s%s" % (
            _count(os_left), _count(os_rate), (", then %s ClickHouse rows at %s rows/s" % (
                _count(ch_rows), _count(ch_rate))) if ch_rate else "")}


def unit_projection(c, js, t0, now):
    """The measured projection of a conductor run once half its units are done: (eta, basis) or None.

    The time per unit is the time from `t0` to the end of the last finished step (`last_step_end`), divided by the
    units done. Dividing the time up to NOW instead made the ETA slip while a long unit ran (with half the units done,
    by 2 h per hour of a hold), because the running unit's elapsed time was spread over the units done. The running
    units end at their own ETA when progress.json has one (a unit budget, or the worst case of a hold's plan), else
    no earlier than now; the units after them take the measured time per unit."""
    n, d = c.get("units") or 0, c.get("units_done") or 0
    if not n or not d or d / n < 0.5:
        return None
    last = _ts(c.get("last_step_end"))
    upto = min(now, last) if last and last >= t0 else now
    per = max(0.0, upto - t0) / d
    pg = js.get("progress") or {}
    running = [u for u in pg.get("units_running") or [] if u]
    ru_end = _ts(pg.get("eta_unit_at")) if running else None
    if ru_end:
        left = max(0, n - d - len(running))
        t = max(now, ru_end) + per * left
        return t, "measured: %d of %d units done, %s per unit; running %s ends %s (%s), then %d unit(s)" % (
            d, n, _h(per), ", ".join(running), _fmt(ru_end)[0], pg.get("eta_basis") or "unit ETA", left)
    t = max(now, upto + per * (n - d))
    return t, "measured: %d of %d units done, %s per unit up to %s, extrapolated" % (d, n, _h(per), _fmt(upto)[0])


def eta(view, js, now, dep_etas, measured=None, slot=None):
    """(epoch seconds or None, basis). `dep_etas` maps job id -> (eta, basis) for jobs computed earlier. `slot`
    (epoch seconds, job id): a job that waits for a free stack starts no earlier than when that job ends."""
    ph = js.get("phase")
    c = js.get("conductor") or {}
    if view.get("kind") == "historical":           # D-150: never scheduled, so no ETA and no place on the path
        return None, "historical: kept for diagnosis, not scheduled"
    est = view["estimate_h"] * 3600
    post = view["post_plan_h"] * 3600
    post_txt = (", + %s post-plan" % _h(post)) if post else ""
    if view.get("secondary_h") and post:
        post_txt += " (incl. %s %s secondary)" % (_h(view["secondary_h"] * 3600), view.get("secondary_rule"))
    if ph == "done":
        return _ts(js.get("ended")) or now, "finished"
    if view.get("fixed_eta") and (ph in ("running", "archiving") or view.get("recovering")):
        return view["fixed_eta"]
    if ph in STOPPED:
        return None, "%s: no ETA until it is resumed or restarted" % ph
    if ph == "waiting_input":
        return None, "waiting for an operator signal"
    held = js.get("held")
    if isinstance(held, dict) and ph not in ("running", "trials", "archiving", "reporting"):
        return None, "held since %s (%s): no ETA until it is released" % (held.get("since") or "-", held.get("reason") or "-")
    start = _ts(js.get("run_started")) or _ts(js.get("started")) if view["kind"] in ("tune",) else _ts(js.get("run_started"))
    if view["kind"] == "adopt":
        start = _ts(c.get("first_start"))
    if view["kind"] == "tune" and not start:
        start = _ts((js.get("prep") or {}).get("started"))
    if start and (ph in ("running", "trials", "archiving") or view["kind"] == "adopt"):
        pst = _ts((js.get("post") or {}).get("started"))
        if pst and not (js.get("post") or {}).get("ended") and post:
            # the job's post-plan runs now: its conductor's units are the post-plan's, so its progress is measured
            # from the post-plan's start, and only what follows it (a secondary post-plan) is added
            sec = float(view.get("secondary_h") or 0.0) * 3600
            pp = max(0.0, post - sec)
            t, basis = pst + pp, "post-plan estimate from its start (%s + %s)" % (_fmt(pst)[0], _h(pp))
            pr = unit_projection(c, js, pst, now)
            if pr:
                # half the post-plan's units are done: the measured projection replaces the estimate
                t, basis = pr[0], "post-plan " + pr[1]
            t = max(t, now)
            return t + sec, basis + ((", + %s %s secondary" % (_h(sec), view.get("secondary_rule"))) if sec else "")
        base = start + est
        t, basis = base, "plan estimate from run start (%s + %s)" % (_fmt(start)[0], _h(est))
        n, d = c.get("units") or 0, c.get("units_done") or 0
        if view["kind"] == "adopt" and c.get("rounds"):
            upto = int(view.get("stop_after_round") or 99)
            d = sum(v[0] for k, v in c["rounds"].items() if int(k) <= upto)
            n = sum(v[1] for k, v in c["rounds"].items() if int(k) <= upto)
        if measured and measured.get("t"):
            if measured["t"] > t:
                t, basis = measured["t"], measured["basis"]
            else:
                basis += "; measured projection is earlier (%s)" % measured["basis"]
        elif n and d / n >= 0.5 and "ING" not in str(c.get("current") or ""):
            pr = unit_projection(dict(c, units=n, units_done=d), js, start, now)
            if pr and pr[0] > t:
                t, basis = pr
        t = max(t, now)
        return t + post, basis + post_txt
    # not running yet: after the jobs it waits for. A dependency named in start_after_terminal is met by any end of
    # that job, so one that has stopped (halted, ...) counts as ended now rather than as a job without an ETA.
    def dep_t(x):
        t, b = dep_etas.get(x, (None, ""))
        if t is None and x in (view.get("after_terminal") or []) and str(b).split(":")[0] in STOPPED:
            return now
        return t
    deps = [dep_t(x) for x in view["deps"]]
    if any(x is None for x in deps) and view["deps"]:
        blocked = [x for x in view["deps"] if dep_t(x) is None]
        return None, "waits for %s, which has no ETA" % ", ".join(blocked)
    after = max(deps + [now] + ([slot[0]] if slot and slot[0] else []))
    lead = 0.0 if ph in ("ready",) else (DEPLOY_LEAD_S * 0.5 if ph in ("checking", "preparing") else DEPLOY_LEAD_S)
    if view["kind"] in ("tune", "addendum"):        # an addendum deploys nothing (D-124)
        lead = 0.0
    why = ("after %s" % ", ".join(view["deps"])) if view["deps"] else "from now"
    if slot and slot[0]:
        free = "a free stack when %s ends (%s)" % (slot[1], _fmt(slot[0])[0])
        why = ("after %s and %s" % (", ".join(view["deps"]), free)) if view["deps"] else "after " + free
    return after + lead + est + post, "plan estimate %s: %s lead + %s%s" % (why, _h(lead), _h(est), post_txt)


# phases in which a job's stack is deployed and is released again when the job ends (when the job tears it down)
HOLDS_STACK = ("deploying", "waiting_ready", "recovering", "checking", "preparing", "ready", "running", "trials",
               "archiving", "tearing_down")


def campaign_etas(views, jss, now, measured=None, stacks=None):
    """ETA of every job: (etas {job id: (eta, basis)}, the views with `slot_after` set where a job waits for a stack).

    `views` in spec order (dependencies first), `jss` job id -> engine job state, `measured` job id -> measured
    projection, `stacks` job id -> {"pool": account key or None (one pool), "new": the job deploys its own stack when
    it starts (not an existing stack, not up yet), "teardown": the job tears its stack down when it ends}.
    A job waits for a free stack when it is `queued` for capacity, or when it is `pending`, will deploy a new stack and
    another job of its pool is queued (the pool is full). It then starts when the earliest-finishing job holding a stack
    of its pool ends (each released stack goes to one waiting job, in spec order; a job given a stack releases it again
    at its own ETA); its ETA is that time, or its dependencies' ETAs when later, plus its own lead, estimate and
    post-plan. Without a holder that releases a stack, the plain rule stands."""
    measured, stacks = measured or {}, stacks or {}
    etas = {}
    for v in views:
        etas[v["id"]] = eta(v, jss.get(v["id"]) or {}, now, etas, measured=measured.get(v["id"]))
    info = lambda jid: stacks.get(jid) or {}  # noqa: E731
    full = {info(v["id"]).get("pool") for v in views if (jss.get(v["id"]) or {}).get("phase") == "queued"}
    free = {}
    for v in views:
        js = jss.get(v["id"]) or {}
        t = etas[v["id"]][0]
        if (js.get("phase") in HOLDS_STACK or v.get("recovering")) and info(v["id"]).get("teardown", True) and t:
            free.setdefault(info(v["id"]).get("pool"), []).append((t, v["id"]))
    for f in free.values():
        f.sort()
    for v in views:
        jid, js = v["id"], jss.get(v["id"]) or {}
        v.pop("slot_after", None)
        pool = info(jid).get("pool")
        waits = js.get("phase") == "queued" or (js.get("phase") == "pending" and info(jid).get("new")
                                                  and pool in full)
        slot = None
        if waits and free.get(pool):
            slot = free[pool].pop(0)
            v["slot_after"] = slot[1]
        etas[jid] = eta(v, js, now, etas, measured=measured.get(jid), slot=slot)
        if slot and etas[jid][0] and info(jid).get("teardown", True):
            free[pool].append((etas[jid][0], jid))
            free[pool].sort()
    return etas, views


def stack_spend(st, now, prices=None):
    """(stacks, total): per stack the hours this campaign used it x its list price. A stack counts from the later of
    its creation and the first start of a job of this campaign on it (the campaign's start when no job started on
    it), to its teardown or now; a stack that existed before the campaign (an existing stack taken over) is not
    charged for that earlier time. `up_total_h` is the stack's whole age."""
    camp0 = _ts(st.get("created"))
    first = {}
    for js in (st.get("jobs") or {}).values():
        t = _ts(js.get("started"))
        if js.get("run") and t:
            first[js["run"]] = min(first.get(js["run"], t), t)
    out, total = [], 0.0
    for run, s in sorted((st.get("stacks") or {}).items()):
        t0 = _ts(s.get("created"))
        t1 = _ts(s.get("down")) or now
        frm = max([x for x in (t0, first.get(run) or camp0) if x] or [0])
        h = max(0.0, (t1 - frm) / 3600) if frm else 0.0
        rate = s.get("usd_per_h") or (prices or {}).get(run) or 0
        usd = h * rate
        total += usd
        out.append({"run": run, "account": s.get("account"), "up_h": round(h, 2),
                    "up_total_h": round((t1 - t0) / 3600, 2) if t0 else None,
                    "counted_from": dt.datetime.fromtimestamp(frm, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if frm else None, "usd_per_h": s.get("usd_per_h"), "spend_usd": round(usd, 2),
                    "down": s.get("down"), "service_software": s.get("service_software")})
    return out, total


def critical_path(views, etas):
    """The latest-finishing job and the chain of dependencies that ends in it."""
    by = {v["id"]: v for v in views}
    last = max((v["id"] for v in views if etas.get(v["id"], (None,))[0]), key=lambda k: etas[k][0], default=None)
    path, cur = [], last
    while cur and cur not in path:
        path.append(cur)
        v = by.get(cur, {})
        ds = [x for x in v.get("deps", []) + ([v["slot_after"]] if v.get("slot_after") else [])
              if etas.get(x, (None,))[0]]
        cur = max(ds, key=lambda k: etas[k][0]) if ds else None
    return {"eta": etas[last][0] if last else None, "job": last, "path": list(reversed(path)),
            "basis": etas[last][1] if last else "no job has an ETA"}


# ---------------------------------------------------------------------------------------------- per-test times
# Start and end of every unit of a round, actual or estimated, that add up to the round's ETA (one rule for the
# dashboard). The round's time is split into its main plan, [start, eta - post-plan], and its post-plan, [that end,
# eta]. In run order, inside each: a finished unit has its actual start and end; a running unit its actual start and
# an estimated end (a measured projection when there is one, the load; else start + its typical duration); the
# pending units share the time left until the end of their part, in proportion to their typical durations (units of
# one step run side by side on their own clients, so a step takes its longest unit; the load is exclusive, OpenSearch
# first, so its units follow each other).
EXCLUSIVE = ("TC-ING-01",)


def unit_system(unit: str) -> str:
    return unit.rsplit("-", 1)[-1]


# A unit id ends in its system: os (OS-OPT), ch (ClickHouse, exporter schema), cs (ClickHouse, ClickStack schema) or
# both (a joint unit). Mission Control has two sides, OpenSearch and ClickHouse: a ClickStack unit is on the ClickHouse
# side. UNIT_SYSTEMS is the regular expression group of the suffixes.
UNIT_SYSTEMS = "os|ch|cs|both"
SIDE = {"os": "os", "ch": "ch", "cs": "ch", "both": "both"}
SYSTEM_LABEL = {"os": "OpenSearch", "ch": "ClickHouse", "cs": "ClickHouse (ClickStack)", "both": "both"}


def unit_side(unit: str) -> str:
    """The Mission Control side of a unit id: os, ch (ClickHouse, either schema) or both."""
    s = unit_system(unit)
    return SIDE.get(s, s)


def system_side(system: str) -> str:
    return SIDE.get(system, system)


def typical_of(weights, test: str, unit: str):
    """(seconds, source) of a unit from (test, system) weights; a ClickStack unit without its own measurement takes
    the ClickHouse exporter's of the same test (one ClickHouse cluster, the same data), then the test's plan value."""
    s = unit_system(unit)
    return (weights.get((test, s)) or (weights.get((test, "ch")) if s == "cs" else None)
            or weights.get((test, "*")))


def round_schedule(steps, start_t, main_end, eta_t, units, weights, now, projections=None):
    """Rows {key, test, unit, system, role, start, start_kind, end, end_kind, status, basis} in run order, and the
    end of the running step (None when no step runs).

    steps: [{key, test, role: main | post, units: [unit]}] in run order; start_t: the round's start (actual run
    start, or its estimated start); main_end: end of the main plan (eta - post-plan); eta_t: the round ETA;
    units: unit -> {started_at, ended_at, status} (epoch seconds or ISO); weights: (test, system) -> (seconds,
    source); projections: unit -> (end epoch, basis) of a running unit."""
    projections = projections or {}
    rows, cursor, running_end = [], start_t, None

    def t(x):
        return x if isinstance(x, (int, float)) else _ts(x)

    def w(test, unit):
        return typical_of(weights, test, unit) or (600.0, "default 10 min")

    for role, w1 in (("main", main_end), ("post", eta_t)):
        part = [s for s in steps if (s.get("role") or "main") == role]
        if not part:
            continue
        pend = []
        for s in part:
            us = s.get("units") or []
            st = {u: units.get(u) or {} for u in us}
            started = [u for u in us if t(st[u].get("started_at"))]
            ended = [u for u in us if t(st[u].get("ended_at"))]
            if us and len(ended) == len(us):
                for u in us:
                    a, b = t(st[u]["started_at"]) or t(st[u]["ended_at"]), t(st[u]["ended_at"])
                    rows.append(_row(s, u, role, a, "actual", b, "actual", st[u].get("status") or "done", "engine"))
                    cursor = max(cursor or b, b)
                continue
            if started and not pend:
                prev = None
                ends = []
                for u in us:
                    a = t(st[u].get("started_at"))
                    if t(st[u].get("ended_at")):
                        b, bk, why = t(st[u]["ended_at"]), "actual", "engine"
                    elif u in projections:
                        b, bk, why = projections[u][0], "estimate", projections[u][1]
                    else:
                        sec, src = w(s["test"], u)
                        a0 = a or (prev if s["test"] in EXCLUSIVE and prev else cursor)
                        b, bk, why = max(now, a0 + sec), "estimate", "started + typical duration %s (%s)" % (
                            _h(sec), src)
                    a_kind = st[u].get("start_kind") or ("actual" if a else "estimate")
                    if s["test"] in EXCLUSIVE and prev and a_kind == "derived":
                        a, a_kind = prev, "estimate"   # the exclusive load: this system starts when the one before ends
                    if not a:
                        a = prev if s["test"] in EXCLUSIVE and prev else cursor
                    b = max(b, now) if bk == "estimate" else b
                    rows.append(_row(s, u, role, a, a_kind, b, bk, st[u].get("status") or "running", why))
                    ends.append(b)
                    prev = b
                running_end = max(ends) if ends else None
                cursor = max([cursor or 0] + ends)
                continue
            pend.append(s)
        if not pend:
            continue
        sw = []
        for s in pend:
            ws = [w(s["test"], u) for u in s.get("units") or []]
            secs = [x[0] for x in ws] or [600.0]
            sw.append(sum(secs) if s["test"] in EXCLUSIVE else max(secs))
        avail = max(0.0, w1 - (cursor if cursor is not None else w1))
        f = avail / sum(sw) if sum(sw) else 0.0
        why = ("share of the %s left until %s, by typical duration" % (_h(avail), _fmt(w1)[0]) if avail else
               "no time left in the round's estimate: the steps before end later than it")
        for i, s in enumerate(pend):
            a0 = cursor
            b0 = w1 if i == len(pend) - 1 and avail else a0 + sw[i] * f
            nxt, mine = a0, []
            for u in s.get("units") or []:
                sec, src = w(s["test"], u)
                if s["test"] in EXCLUSIVE:
                    a, b = nxt, nxt + sec * f
                    nxt = b
                else:
                    a, b = a0, a0 + sec * f
                mine.append(_row(s, u, role, a, "estimate", b, "estimate",
                                 (units.get(u) or {}).get("status") or "pending",
                                 "%s; typical %s (%s)" % (why, _h(sec), src)))
            if mine:   # the step ends at b0 exactly, so the last step ends at the part's end (no rounding drift)
                max(mine, key=lambda r: r["end"])["end"] = b0
            rows += mine
            cursor = b0
    return rows, running_end


def _row(s, u, role, a, ak, b, bk, status, basis):
    return {"key": s.get("key"), "test": s.get("test"), "unit": u, "system": unit_system(u), "side": unit_side(u),
            "system_label": SYSTEM_LABEL.get(unit_system(u), unit_system(u)), "role": role,
            "start": a, "start_kind": ak, "end": b, "end_kind": bk, "status": status, "basis": basis}


# ---------------------------------------------------------------------------------------------- unit status
# The status derivation rules (one function for the engine status, the dashboard and the status script):
# - a unit's final status comes from its last unit_end event (done, invalid, failed), never from step records;
# - a unit is `running` only when the conductor is alive, its heartbeat is newer than 2 poll intervals, and the unit
#   has a unit_start with no unit_end;
# - when the run halted or ended, every unit that did not finish is `stopped`, with the reason;
# - when liveness is unknown or older than 2 poll intervals, an unfinished started unit is `unknown` since the last
#   heartbeat, never the last known value;
# - a unit with no unit_start is `pending` while the run is live, `stopped` once it ended.
FINAL = ("done", "invalid", "failed", "skipped")

# gate titles (obench.gates.TITLES; a copy because this file also runs on its own next to the publisher, and a test
# keeps the two equal)
GATE_TITLES = {"G-01": "Versions as pinned", "G-02": "Answers", "G-03": "Row check", "G-04": "Cluster health",
               "G-05": "Host parity (CH)", "G-06": "Client not saturated", "G-07": "Errors", "G-08": "No restart",
               "G-09": "Raw data archived", "G-10": "Telemetry present", "G-11": "GA only (CH)",
               "G-12": "Raw data outside git", "G-13": "Result size", "G-14": "OS-OPT settings",
               "G-15": "Template re-test", "G-16": "Cold state", "G-17": "Data invariants",
               "G-19": "Text index used (CH)", "G-20": "Empty answers", "G-21": "Segment merges (OS-OPT)",
               "G-22": "Attribute mapping (OS-OPT)", "G-23": "Shard placement (OS-OPT)"}
_EMPTY = (None, "", "None", "null", "none")


def failure_reason(status, error=None, gates_failed=None, detail=None) -> str:
    """The reason shown for a failed or invalid unit: the conductor's error text, else the gates that failed (with
    their titles), plus any detail from the unit's result. Never empty and never the text "None"."""
    err = None if error in _EMPTY else str(error)
    gates = [x for x in (gates_failed or []) if x]
    out = []
    if gates:
        out.append("gate %s failed" % ", ".join("%s (%s)" % (x, GATE_TITLES[x]) if x in GATE_TITLES else x
                                               for x in gates))
    if err:
        out.append(err)
    if detail and detail not in _EMPTY:
        out.append(str(detail))
    return "; ".join(out) or "%s: the conductor recorded no error text and no failed gate" % (status or "failed")


def unit_states(units, events, conductor, now, poll_s=60.0):
    """`units`: ordered unit ids of the run's plan; `events`: the conductor's event records (dicts with kind, unit,
    ts, status, gates_failed, reason); `conductor`: {alive: bool|None, heartbeat_at: iso|None, ended: bool,
    reason: str|None}. Returns {unit: {status, since, reason, started_at, ended_at, gates_failed}}."""
    start, end, halt = {}, {}, None
    for e in events or []:
        k = e.get("kind")
        if k == "unit_start" and e.get("unit"):
            start[e["unit"]] = e.get("ts")
            end.pop(e["unit"], None)          # a new attempt starts over
        elif k == "unit_end" and e.get("unit"):
            end[e["unit"]] = e
        elif k == "halt":
            halt = e.get("reason") or "halted"
    c = conductor or {}
    hb = _ts(c.get("heartbeat_at"))
    fresh = bool(c.get("alive")) and hb is not None and now - hb <= 2 * poll_s
    ended = bool(c.get("ended"))
    reason = c.get("reason") or (("conductor halted: %s" % halt) if halt else "the run ended")
    out = {}
    for u in list(units) + [x for x in start if x not in units]:
        e = end.get(u)
        if e and e.get("status") in FINAL:
            out[u] = {"status": e["status"], "since": e.get("ts"), "started_at": start.get(u), "ended_at": e.get("ts"),
                      "gates_failed": e.get("gates_failed") or [],
                      "reason": failure_reason(e["status"], e.get("error"), e.get("gates_failed"))
                      if e["status"] in ("failed", "invalid") else (None if e.get("error") in _EMPTY else e["error"])}
        elif u in start:
            if fresh and not ended:
                out[u] = {"status": "running", "since": start[u], "started_at": start[u]}
            elif ended:
                out[u] = {"status": "stopped", "since": c.get("ended_at") or c.get("heartbeat_at"),
                          "started_at": start[u], "reason": reason}
            else:
                out[u] = {"status": "unknown", "since": c.get("heartbeat_at"), "started_at": start[u],
                          "reason": "no current heartbeat from the conductor"}
        else:
            # never started: the run halted or ended before this unit's step. `not_started` tells it apart from a
            # unit stopped while it ran (the dashboard labels it so, never as skipped)
            out[u] = ({"status": "stopped", "since": c.get("ended_at") or c.get("heartbeat_at"), "reason": reason,
                       "not_started": True}
                      if ended else {"status": "pending"})
    return out


def conductor_view(job_status: dict, now: float, poll_s=60.0) -> dict:
    """Liveness of a job's conductor from the engine status: the engine's own `conductor` field when present
    (heartbeat from progress.json), else the engine poll itself (a job the engine saw running at `observed_at`)."""
    c = dict(job_status.get("conductor") or {}) if isinstance(job_status.get("conductor"), dict) else {}
    ph = job_status.get("phase")
    obs = job_status.get("observed_at") or job_status.get("checked")
    if "alive" not in c:
        c["alive"] = ph in ("running", "trials") if obs else None
        c["heartbeat_at"] = obs
        c["basis"] = "engine poll"
    else:
        c["basis"] = "conductor heartbeat"
    c["ended"] = ph in STOPPED or ph in ("done", "archiving", "tearing_down", "held") or bool(job_status.get("halted"))
    if c["ended"]:
        c["reason"] = job_status.get("note") or ph
        c["ended_at"] = job_status.get("since")
    return c


def _cp_out(cp):
    u, v = _fmt(cp["eta"])
    return dict(cp, eta_utc=u, eta_vancouver=v)


def _part_units(x) -> list:
    """Unit rows of one quick group: the shared status rule (unit_states, from unit_start/unit_end events) joined
    with the unit manifests (test, side, attempt)."""
    us = x.get("units_status") or {}
    meta = {u.get("unit"): u for u in x.get("units") or []}
    rows = []
    for unit in list(meta) + [u for u in us if u not in meta]:
        m, v = meta.get(unit) or {}, us.get(unit) or {}
        rows.append({"unit": unit, "test": m.get("test") or unit.split("-", 1)[1].rsplit("-", 1)[0],
                     "side": m.get("system") or unit.rsplit("-", 1)[1], "status": v.get("status") or m.get("status"),
                     "attempt": m.get("attempts"), "started": v.get("started_at") or m.get("started"),
                     "ended": v.get("ended_at") or m.get("ended"), "duration_s": m.get("duration_s"),
                     "gates_failed": v.get("gates_failed") or m.get("gates_failed") or [],
                     "reason": v.get("reason") or m.get("error"), "since": v.get("since")})
    return rows


FINISHED = ("done", "invalid", "failed", "skipped")


def _part_view(cr, x) -> dict:
    rows = _part_units(x)
    c = dict(x.get("conductor") or {})
    cond = {"alive": c.get("alive"), "heartbeat_at": c.get("heartbeat_at"), "state": x.get("run_state")}
    t0 = _ts(x.get("started"))
    if x.get("ended"):
        eta, basis = x["ended"], "ended"
    elif t0 and x.get("budget_s"):
        eta = _fmt(t0 + float(x["budget_s"]))[0]
        basis = "group budget %ss from its start (upper bound)" % int(float(x["budget_s"]))
    else:
        eta, basis = None, "not started"
    return {"id": x.get("id"), "tier": x.get("tier"), "stack": x.get("stack"), "run": x.get("stack_run"),
            "account": x.get("account"), "conductor_run": cr, "state": x.get("state"), "tests": x.get("tests"),
            "budget_s": x.get("budget_s"), "started": x.get("started"), "ended": x.get("ended"), "exit": x.get("exit"),
            "conductor": cond, "observed_at": x.get("observed_at"), "progress": x.get("progress"),
            "units_status": rows, "units": len(rows), "units_done": sum(1 for r in rows if r["status"] in FINISHED),
            "current": [r["unit"] for r in rows if r["status"] == "running"], "eta_at": eta, "eta_basis": basis,
            "report_s3": x.get("report_s3")}


def _report_view(r):
    """The report preparation step (contract): {state: waiting|building|ready|failed, step:
    merging|rendering|uploading, started, ended, error, budget_s, files: [{tier, path, s3, bytes, sha256}]}. `ready`
    means built and uploaded; only the publisher marks a report published."""
    if not r:
        return None
    return {"state": r.get("state"), "step": r.get("step"), "started": r.get("started"), "ended": r.get("ended"),
            "error": r.get("error"), "budget_s": r.get("budget_s"), "run": r.get("run"),
            "files": [{k: f.get(k) for k in ("tier", "path", "s3", "bytes", "sha256", "run_copy")}
                      for f in r.get("files") or []]}


def _quick_notes() -> list:
    from .quick import QUICK_NOTES
    return list(QUICK_NOTES)


def _quick_fields(js) -> dict:
    """Quick job fields of the engine/dashboard contract (BRIEF-quick 3.3): `parts` (one per test group, with its
    conductor liveness, progress.json, unit rows, ETA and report link), job totals, `reports`, `previous_runs` and
    `leases`."""
    parts = [_part_view(cr, x) for cr, x in sorted((js.get("parts") or {}).items(),
                                                   key=lambda kv: kv[1].get("n", 0))]
    live = [p for p in parts if p["state"] == "running"]
    by_tier = {}
    for p in parts:
        t = by_tier.setdefault(p["tier"], [0, 0])
        t[0] += p["units_done"]
        t[1] += p["units"]
    rows = [dict(r, tier=p["tier"], stack=p["stack"], conductor_run=p["conductor_run"], part=p["id"])
            for p in parts for r in p["units_status"]]
    etas = [p["eta_at"] for p in parts if p["eta_at"] and p["eta_basis"] != "ended"]
    prev = []
    for k, r in enumerate(js.get("previous_runs") or []):
        prev.append({"run": k + 1, "started": r.get("started"), "ended": r.get("ended"),
                     "reports": r.get("reports"), "report": _report_view(r.get("report")),
                     "parts": list((r.get("parts") or {}).values())})
    return {"parts": parts, "partitions": parts, "queue": [q.get("id") for q in js.get("queue") or []],
            "units": len(rows), "units_done": sum(1 for r in rows if r["status"] in FINISHED),
            "current": ", ".join(u for p in live for u in p["current"]) or None,
            "units_status": rows, "progress": (live[0]["progress"] if live else None),
            "eta_at": max(etas) if etas else (js.get("ended")), "eta_basis":
                ("latest group budget end (upper bound)" if etas else ("ended" if js.get("ended") else None)),
            "previous_runs": prev,
            "report": _report_view(js.get("report")),
            "quick_notes": _quick_notes(),
            "leases": {k: {"run": v.get("run"), "state": v.get("state"), "since": v.get("leased_since"),
                           "account": v.get("account"), "note": v.get("note"), "last_error": v.get("last_error"),
                           "datascan": v.get("datascan")}
                       for k, v in (js.get("stacks") or {}).items()},
            "quick_progress": ", ".join("units %d/%d, %s" % (v[0], v[1], t) for t, v in sorted(by_tier.items())),
            "observed_at": max([p["observed_at"] for p in live if p.get("observed_at")] or [None],
                               key=lambda x: x or ""),
            "conductor": {"alive": any(p["conductor"].get("alive") for p in live) if live else False,
                          "heartbeat_at": max([p["conductor"].get("heartbeat_at") or "" for p in live] or [""]) or None}}


BAD_UNIT = ("failed", "invalid")


def job_failures(js: dict) -> dict:
    """The failed and invalid units of every conductor run of a job (its main plan and its post-plans), the
    automatic resumes and the OOM kills, so a campaign-level check cannot read `failed -` while a run of the job has
    failed units. A unit's status is its last `unit_end` event (engine `unit_ends`), else the run's state.json
    summary (finished steps only). -> {failed_units (every run but superseded post-plans), failed_units_current
    (the running conductor's summary, as before), run_failures [{conductor_run, role, unit, status, gates_failed,
    at}], auto_resumes [{conductor_run, at, reason}], ooms [...]}."""
    post = js.get("post") or {}
    cur = js.get("conductor_run")
    runs = []
    if js.get("main_conductor_run") and post.get("run"):
        runs.append((js["main_conductor_run"], "main", js.get("main_conductor")))
    for h in js.get("post_history") or []:
        if isinstance(h, dict) and h.get("run"):
            runs.append((h["run"], "post (superseded)", None))
    if cur:
        runs.append((cur, "post" if post.get("run") == cur else "main", js.get("conductor")))
    ends = js.get("unit_ends") or {}
    out, seen = [], set()
    for cr, role, summ in runs:
        if cr in seen:
            continue
        seen.add(cr)
        last = ends.get(cr) or {}
        bad = {u: v for u, v in last.items() if isinstance(v, dict) and v.get("status") in BAD_UNIT}
        for u in (summ or {}).get("failed_units") or []:
            bad.setdefault(u, {"status": "failed"} if u not in last else None)
        for u, v in sorted((u, v) for u, v in bad.items() if v):
            out.append({"conductor_run": cr, "role": role, "unit": u, "status": v.get("status"),
                        "gates_failed": v.get("gates_failed") or [], "at": v.get("ts")})
    return {"failed_units": list(dict.fromkeys(x["unit"] for x in out if x["role"] != "post (superseded)")),
            "failed_units_current": list((js.get("conductor") or {}).get("failed_units") or []),
            "run_failures": out, "auto_resumes": list(js.get("auto_resumes") or []), "ooms": list(js.get("ooms") or [])}


def historical_note(rec: dict) -> str:
    """D-150: the reference a historical job is listed with: why, its runs and their archive (bucket-relative)."""
    return "historical%s; runs %s; archive %s" % (": " + rec["why"] if rec.get("why") else "",
                                                  ", ".join(rec.get("conductor_runs") or []) or "-",
                                                  ", ".join(rec.get("archive") or []) or "-")


def job_eta(eng, j, js, now, etas):
    """Engine status wrapper of eta(): `etas` maps job id -> (eta, basis)."""
    return eta(job_view(j, eng.spec.doc), js, now, etas)


def engine_stack_info(eng) -> dict:
    """campaign_etas() stack info from the engine's bindings and state."""
    out = {}
    for j in eng.spec.jobs:
        sb = (eng.bind.get("stacks") or {}).get(j.stack) or {}
        run = sb.get("run_id")
        up = bool(run and run in (eng.state.get("stacks") or {}) and not eng.state["stacks"][run].get("down"))
        out[j.id] = {"pool": sb.get("account"), "new": j.kind != "addendum" and not sb.get("existing") and not up,
                     "teardown": bool(getattr(j, "teardown", True))}
    return out


def build(eng):
    import time
    now = time.time()
    st = eng.state
    stacks, total = stack_spend(st, now)
    ctl = eng.bind.get("controller") or {}
    if ctl.get("created"):
        usd = (now - _ts(ctl["created"])) / 3600 * float(ctl.get("usd_per_h", 0.1445))
        total += usd
    jobs = []
    views = [job_view(j, eng.spec.doc) for j in eng.spec.jobs]
    etas, views = campaign_etas(views, st["jobs"], now, stacks=engine_stack_info(eng))
    for j in eng.spec.jobs:
        js = st["jobs"][j.id]
        e, basis = etas[j.id]
        c = js.get("conductor") or {}
        eu, ev = _fmt(e)
        g = js.get("guards") or {}
        hist = j.kind == "historical"
        stack = js.get("run") or (j.record.get("stack_run") if hist else eng.bind["stacks"][j.stack].get("run_id"))
        jobs.append({"id": j.id, "kind": j.kind, "scored": j.scored, "stack": stack, "account": js.get("account"),
                     # D-150: a historical job is listed as historical with its record, whatever state it recorded
                     "phase": "historical" if hist else "held" if js.get("held") else js["phase"],
                     "historical": dict(j.record) if hist else None, "held": None if hist else js.get("held"),
                     "hold_reason": (js.get("held") or {}).get("reason"), "underlying_phase": js["phase"],
                     "since": js.get("phase_since"), "note": js.get("note") or
                     (js["history"][-1]["note"] if js.get("history") else ""),
                     "current": c.get("current"), "units_done": c.get("units_done"), "units": c.get("units"),
                     "failed_units": c.get("failed_units") or [], "halted": c.get("halted"),
                     "retries": js.get("retries", 0), "resumes": js.get("resumes", 0),
                     **job_failures(js),
                     "eta_utc": eu, "eta_vancouver": ev, "eta_basis": basis, "guards_ok": g.get("ok"), "guard_problems": g.get("problems"),
                     "service_software": (g.get("service_software") or {}).get("CurrentVersion"),
                     "last_error": js.get("last_error"), "queued_since": js.get("queued_since"),
                     "progress": js.get("progress"), "memory": js.get("memory"),
                     **{k: js[k] for k in ("observed_at", "units_status", "reports", "quotas", "started", "ended")
                        if k in js}})
        if j.kind == "quick":
            jobs[-1].update(_quick_fields(js))
        if hist:
            jobs[-1]["note"] = historical_note(j.record)
    alerts = [e for e in st.get("events", []) if e["level"] in ("alert",)][-20:]
    out = {"campaign": st["campaign"], "checked": dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"), "spec_hash": st.get("spec_hash"), "jobs": jobs, "stacks": stacks,
        "spend_usd": round(total, 2), "frozen": {k: {s: {x: v.get(x) for x in ("conc", "bulk_mb")}
                                                     for s, v in f.items() if isinstance(v, dict)}
                                                 for k, f in st.get("frozen", {}).items()},
        "campaign_eta": _cp_out(critical_path(views, etas)),
        "capacity": st.get("capacity"), "signals": st.get("signals"), "events": st.get("events", [])[-60:],
        "alerts": alerts, "event_seq": st.get("event_seq", 0)}
    (eng.home / "www" / "campaign-status.json").write_text(json.dumps(out, indent=1, default=str))
    (eng.home / "www" / "index.html").write_text(page(out))
    return out


def page(d) -> str:
    e = html.escape
    rows = []
    for j in d["jobs"]:
        prog = ("%s/%s" % (j["units_done"], j["units"])) if j.get("units") else ""
        cls = {"done": "ok", "running": "run", "halted": "bad", "rejected": "bad"}.get(j["phase"], "")
        rows.append("<tr class='%s'><td>%s</td><td>%s%s</td><td>%s</td><td>%s</td><td><b>%s</b><br><small>%s</small>"
                    "</td><td>%s</td><td>%s</td><td>%s</td><td>%s<br><small>%s</small></td><td>%s</td></tr>" % (
                        cls, e(j["id"]), e(j["kind"]), "" if j["scored"] else " (not scored)", e(str(j["stack"])),
                        e(str(j["account"])), e(j["phase"]), e(str(j["note"] or ""))[:200],
                        e(str(j["current"] or "")), prog, e(", ".join(j["failed_units"]) or "-"),
                        e(str(j["eta_utc"] or "-")), e(str(j["eta_vancouver"] or "")),
                        e("; ".join(j["guard_problems"] or []) or ("ok" if j["guards_ok"] else "-"))))
    st_rows = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>$%s</td><td>%s</td></tr>" % (
        e(s["run"]), e(str(s["account"])), s["up_h"], s["usd_per_h"], s["spend_usd"], e(str(s["down"] or "up")))
        for s in d["stacks"])
    ev = "".join("<li>%s <b>%s</b> %s: %s</li>" % (e(x["t"]), e(x["level"]), e(str(x["job"])), e(x["text"]))
                 for x in reversed(d["events"][-30:]))
    fr = e(json.dumps(d["frozen"]))
    van = dt.datetime.now(VAN).strftime("%a %b %-d, %-I:%M %p")
    return """<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="60">
<title>campaign %s</title><style>body{font:13px system-ui,sans-serif;margin:16px}table{border-collapse:collapse}
td,th{border:1px solid #ccc;padding:3px 6px;vertical-align:top}tr.ok{background:#eef8ee}tr.run{background:#eef3fb}
tr.bad{background:#fbeeee}small{color:#555}</style></head><body>
<h2>Campaign %s</h2><p>checked %s (%s Vancouver time); spend so far $%s at list price; frozen loader setting %s</p>
<table><tr><th>job</th><th>kind</th><th>stack</th><th>acct</th><th>phase</th><th>current unit</th><th>units</th>
<th>failed</th><th>ETA</th><th>guards</th></tr>%s</table>
<h3>Stacks</h3><table><tr><th>stack</th><th>acct</th><th>up h</th><th>$/h</th><th>spend</th><th>down</th></tr>%s</table>
<h3>Events</h3><ul>%s</ul></body></html>""" % (e(d["campaign"]), e(d["campaign"]), e(d["checked"]), van,
                                               d["spend_usd"], fr, "".join(rows), st_rows, ev)
