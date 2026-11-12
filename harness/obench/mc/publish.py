# SPDX-License-Identifier: Apache-2.0
"""Mission Control publisher: precomputed dashboard JSON from the campaign engine's files and the S3 archives.

    python -m obench.mc.publish --bindings B.yaml --bucket MC_BUCKET [--interval 60] [--once] [--out DIR]

Inputs, all read-only:
- the engine's state and status files under the campaign home (state/campaign-state.json, www/campaign-status.json,
  stacks/<run>/env.json, stacks/<run>/record-<job>.json, stacks/<run>/sweep/*.json, state/frozen-*.json and any
  tuning selection records state/{tune,selection}*.json);
- S3: each stack's host sampler chunks (runs/<run>/hostmon/<host>/), its archived conductor folder
  (runs/<run>/conductor/<conductor run>/: state.json and per-unit result.json);
- CloudWatch: the OpenSearch domain's own service metrics (AWS/ES).
It never opens a connection to the engine process, a system under test, a load client or an engine endpoint, so it
cannot change what a run measures. The engine does not know it exists; stopping it changes nothing.

Outputs (s3://MC_BUCKET/data/<name>.json, Cache-Control no-store, written only when the content changed):
campaign, events, loading, resources, results, repro, failures.

failures.json (schema obench-mc-failures/1): `records`, one per unit attempt that did not end `done` (failed,
invalid, error, stopped, unknown), in the job's current conductor runs and in the runs they superseded (aborted
attempts, superseded post-plans, the main plan's units a post-plan reruns); current records first, then superseded,
each newest first. A record: job, stack, stack_run, conductor_run, run_label, run_kind (current, main,
post_superseded, aborted), unit, round, test, side, attempt, status, started, ended, step; counts (true when no later
run replaced it) and superseded_by {conductor_run, decision, label}; error (redacted, at most 4 KB) and error_class;
gates_failed [{id, name, status, measured, limit, unit, message}] from gates.json; for sweeps, hold and peak `sweep`
{last_step {label, offered_rps, achieved_rps, p99_ms, error_rate, inflight_cap_full}, running_step, saturation,
reading, verdict}; log_tail (at most 40 lines at WARNING/ERROR or of a traceback); evidence (the attempt folder in
the stack's data bucket); cause (one line for the matrix tooltip). `runs`: per run its kind, superseded_by and, for
runs that are not current, every unit's status. Every text passes redact_text and the document the DENY check; the
document is capped at 1.5 MB (log tails dropped first).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

import yaml

# On the controller the publisher runs from the obench package deployed with it (publisher-install.sh puts it in
# /opt/obench-mc/lib and runs `python -m obench.mc.publish` with PYTHONPATH=/opt/obench-mc/lib), never from the
# package the controller venv resolves (its editable install points at the engine's code tree, which can be older).
from obench.mc import explain as explain_mod
from obench.campaign import status as cstatus
from obench.campaign import vocab

# the modules the publisher is made of; their names stay importable from here
from .common import (HOSTS_EVERY_S, KEEP_S, NEW_GROUP_GRACE_S, NEW_RUN_GRACE_S, RESULTS_EVERY_S, _age_s,  # noqa: F401
                     failure_text, iso, read_json, run_number)
from .failures import (ERROR_CAP, FAIL_STATUSES, FAILURES_CAP, SUPERSEDED_EVERY_S, SWEEP_TYPES,  # noqa: F401
                       FailuresMixin)
from .redact import (ARN_TOKEN, CONTAINER_ID, DENY, HASH_KEY, REDACTED, SECRET_KV, SECRETS, SENSITIVE,  # noqa: F401
                     denied, deny_scrub, redact_event_text, redact_report, redact_text, refused, scrub)
from .reports import ReportsMixin
from .schedule import ScheduleMixin
from .sources import SourcesMixin
from .unitview import (GATE_BAD, LOG_KEEP, LOG_LINES, _f, bad_gates, decision_of, error_class, log_tail,  # noqa: F401
                       serial_summary, short_cause, sweep_detail, sweep_view, unit_headline, unit_parts,
                       unit_status_from_archive)

HISTORY_PHASES = vocab.HISTORY_PHASES


class Publisher(ReportsMixin, SourcesMixin, ScheduleMixin, FailuresMixin):
    """The documents of one campaign (the reports, sources, schedule and failures parts are in their own modules)."""

    def __init__(self, bindings: str, bucket: str, out: str | None = None, region: str | None = None,
                 explain_static: str | None = None, entry: dict | None = None, prefix: str = "data/"):
        self.bind = yaml.safe_load(open(bindings))
        ob = self.own_bindings(entry, self.bind)
        if ob:
            # a campaign with its own bindings: keep the account profiles of the controller's bindings
            own = yaml.safe_load(open(ob)) or {}
            accts = dict(self.bind.get("accounts") or {}, **(own.get("accounts") or {}))
            self.bind = dict(self.bind)
            self.bind.update(own)
            self.bind["accounts"] = accts
        self.entry = entry or {}
        self.prefix = prefix
        self.home = Path(self.entry.get("home") or self.bind["home"])
        self.state_path = Path(self.entry.get("state_path") or self.home / "state" / "campaign-state.json")
        self.status_path = Path(self.entry.get("status_path") or self.home / "www" / "campaign-status.json")
        self.root_home = yaml.safe_load(open(bindings))["home"]
        self.poll_s = float(self.entry.get("poll_s") or 60)
        self.region = region or self.bind.get("region", "us-west-2")
        self.bucket = bucket
        self.out = Path(out) if out else self.home / "mc" / "out"
        self.out.mkdir(parents=True, exist_ok=True)
        self._sessions, self._hash = {}, {}
        self.series = {}          # (run, host) -> {"t": [...], metric: [...]}
        self.domain = {}          # run -> {metric: [[t, v], ...]}
        self.hosts = {}           # run -> (checked_at, [names])
        self.last_key = {}        # (run, host) -> newest chunk key read
        self.results = {}         # run -> {"at": t, "units": {key: {...}}, "etags": {key: etag}, "state": {...}}
        self._explain_at = 0.0
        self._unsent = set()      # documents written locally whose upload has not succeeded yet
        self._explain_missing = []  # tests of the campaign's plans with no explanation (from the last explain build)
        self.explain_static = explain_static
        self._totals = {}         # run -> {"os": docs, "ch": rows} of the round's load, from the dataset manifest
        self._plans = {}          # plan file -> plan_view()
        self._fails = {}          # failure records: archived folders and unit attempt folders read, by (bucket, prefix)

    @staticmethod
    def own_bindings(entry, root) -> Path | None:
        """A campaign's own bindings file: <home>/bindings.yaml, or <home>/../bindings.yaml when that one names <home>
        as its home (an engine instance: instances/<id>/bindings.yaml next to instances/<id>/home/). Without it the
        campaign's spec, plans and stacks were read from the controller's code tree."""
        if not entry or not entry.get("home") or Path(entry["home"]).resolve() == Path(root["home"]).resolve():
            return None
        h = Path(entry["home"])
        if (h / "bindings.yaml").exists():
            return h / "bindings.yaml"
        up = h.parent / "bindings.yaml"
        try:
            if up.exists() and Path((yaml.safe_load(open(up)) or {}).get("home") or "").resolve() == h.resolve():
                return up
        except (OSError, yaml.YAMLError):
            return None
        return None

    def spec(self, campaign):
        """The campaign spec in the engine's code tree whose name matches the engine state (read-only)."""
        src = Path(self.bind.get("src") or "")
        for f in sorted(glob.glob(str(src / "campaigns" / "*.yaml"))):
            try:
                d = yaml.safe_load(open(f)) or {}
            except (OSError, yaml.YAMLError):
                continue
            if d.get("name") == campaign:
                return d
        return {}

    @staticmethod
    def plan_roles(spec) -> dict:
        """plan file -> {role: main | post-plan, jobs: [...]}: each job's own plan, and the post-plan it runs after it
        (its own `post_plan`, else the campaign's when the job's kind is listed)."""
        out = {}
        cpp = spec.get("post_plan") if isinstance(spec.get("post_plan"), dict) else {}
        for j in spec.get("jobs") or []:
            if j.get("plan"):
                r = out.setdefault(j["plan"], {"role": "main", "jobs": []})
                r["jobs"].append(j.get("id"))
            pp = j.get("post_plan") or (cpp.get("plan") if j.get("kind") in (cpp.get("kinds") or []) else None)
            if isinstance(pp, dict):
                pp = pp.get("plan")
            if pp:
                r = out.setdefault(pp, {"role": "post-plan", "jobs": []})
                r["jobs"].append(j.get("id"))
        return out

    def explain_doc(self, spec):
        roles = self.plan_roles(spec)
        plans = sorted(roles)
        d = explain_mod.build(self.bind.get("src") or "", plans)
        d["code"] = explain_mod.code_locations(Path(self.bind.get("src") or ""))
        # the workloads-appendix records (tools/workloads_appendix.py --json, generated from the repository at
        # deploy time): facts, conditions per plan, exact templates and rendered texts, answer previews
        static = read_json(self.explain_static) if self.explain_static else None
        cplans = d.get("campaign_plans") or []
        jt = {}
        for j in spec.get("jobs") or []:
            if j.get("plan"):
                jt.setdefault(j["plan"], set()).update((j.get("params") or {}).get("tiers") or [])
        order = ["XS", "S", "M", "L"]
        for cp in cplans:
            cp["tiers"] = sorted(jt.get(cp["file"]) or ([cp["tier"]] if cp.get("tier") else []),
                                 key=lambda t: order.index(t) if t in order else 9)
        if static:
            d.update({k: static[k] for k in ("tests", "queries", "common", "test_plan", "envelope",
                                             "request_record", "preview_label") if k in static})
            d["source"] = static.get("generator")
        for cp in cplans:
            cp.update(roles.get(cp["file"]) or {})
            try:      # the decisions a plan names in its header comments (e.g. D-78, D-80)
                head = [x for x in (Path(self.bind.get("src") or "") / cp["file"]).read_text().splitlines()[:12]
                        if x.startswith("#")]
                cp["decisions"] = sorted(set(re.findall(r"\bD-\d+\b", "\n".join(head))),
                                         key=lambda x: int(x[2:])) or None
                cp["header"] = " ".join(x.lstrip("# ").strip() for x in head if "SPDX" not in x)[:900] or None
            except OSError:
                pass
        d["campaign_plans"] = cplans
        d["campaign"] = spec.get("name")
        # what / why / pass per test (docs/test-purpose.md through the appendix json); a test of a plan this campaign
        # runs with no explanation is listed in `missing` and raised by the truth check
        purpose = (static or {}).get("test_purpose") or {}
        gm = (static or {}).get("gate_meaning") or {}
        d["purpose"] = {tid: dict(p, pass_gates=[{"id": g, "meaning": gm.get(g), "title": cstatus.GATE_TITLES.get(g)}
                                                 for g in p.get("pass_gates") or []])
                        for tid, p in purpose.items()}
        d["missing"] = self.explain_missing(d)
        d["samples"] = {"status": "pending data regeneration",
                        "note": "Sample rows are shown once the regenerated datasets are published."}
        d["generated"] = iso()
        return d

    @staticmethod
    def explain_missing(d) -> list:
        """Tests of the campaign's plans without what, why and pass, or without a test-plan row or test record."""
        out = []
        for cp in d.get("campaign_plans") or []:
            for tid in cp.get("tests") or {}:
                p = (d.get("purpose") or {}).get(tid) or {}
                lack = [k for k in ("what", "why", "pass") if not str(p.get(k) or "").strip()]
                if tid not in (d.get("tests") or {}) and tid not in (d.get("test_plan") or {}):
                    lack.append("test record")
                if lack:
                    out.append({"test": tid, "plan": cp.get("file"), "lacks": lack})
        return out

    @staticmethod
    def job_cruns(jid, js, bind) -> list:
        """Conductor runs of a job: (run id, label, extra). A tune job has one per trial slot, a partitioned quick
        job one per partition (stack and tier); every other job its current conductor run (a restarted job's
        earlier attempts are not shown). extra["stack_run"] names the stack a run is on when it is not the job's."""
        parts = js.get("parts")
        if isinstance(parts, dict):
            parts = list(parts.values())
        if isinstance(parts, list) and parts:
            out = []
            for p in parts:
                cr = p.get("conductor_run")
                if cr:
                    out.append((cr, "%s@%s" % (p.get("tier") or "-", p.get("stack") or p.get("run") or "-"),
                                {"tier": p.get("tier"), "stack_run": p.get("run") or p.get("stack_run"),
                                 "stack": p.get("stack"), "state": p.get("state"),
                                 "current": p.get("state") not in ("done", "ended", "halted", "failed", "stopped")}))
            return out
        if js.get("kind") == "tune":
            out = []
            cur = (js.get("current_trial") or {}).get("conductor_run")
            for t in list(js.get("trials") or []) + ([js["current_trial"]] if js.get("current_trial") else []):
                if t.get("conductor_run") and t["conductor_run"] not in [x[0] for x in out]:
                    out.append((t["conductor_run"], "slot %s" % t.get("slot"),
                                {"slot": t.get("slot"), "ids": t.get("ids"), "state": t.get("state"),
                                 "failed": t.get("failed"), "skipped": t.get("skipped"),
                                 "current": t["conductor_run"] == cur}))
            return out
        cr = js.get("conductor_run") or (bind.get("stacks", {}).get(js.get("stack")) or {}).get("conductor_run")
        post = js.get("post") or {}
        main = js.get("main_conductor_run")
        if post.get("run") and main and cr == post["run"] and main != cr:
            # a round's post-plan (D-71, D-79, D-80): the main plan's run stays shown (its units are done) next to
            # the post-plan run, which has no archived unit until its first step ends
            return [(main, "main plan", {"current": False, "state": "done"}),
                    (cr, "post-plan %s" % os.path.basename(str(post.get("plan") or "")), {"current": True})]
        return [(cr, "", {})] if cr else []

    # ---------------------------------------------------------------- parts (quick jobs: one run per tier and stack)
    UNIT_KINDS = ("round", "repro", "tuned_round", "quick", "adopt", "tune")

    def post_tests(self, post) -> list:
        """The tests a round's post-plan reruns, in plan order (its keep_tests, then its own tests)."""
        if not (post or {}).get("plan"):
            return []
        return list(dict.fromkeys(self.plan_view({"plan": post["plan"]}).get("plan_tests") or []))

    @staticmethod
    def post_plan_steps(js, main_state, tests) -> list:
        """A running post-plan's steps before its conductor archives a state file: its tests in plan order, with the
        rounds, units, type and systems of the same steps in the main plan's archived state (the post-plan reruns
        them on the same load). The engine's current step is running; the steps after it are pending."""
        c = js.get("conductor") or {}
        rounds = sorted(int(r) for r in (c.get("rounds") or {}) if str(r).isdigit())
        by = {}
        for x in (main_state or {}).get("steps") or []:
            by.setdefault(x.get("test"), []).append(x)
        out = []
        for t in tests:
            src = [x for x in by.get(t, []) if not rounds or x.get("round") in rounds] or by.get(t, [])
            if src:
                out += [{"key": x.get("key"), "test": t, "round": x.get("round"), "type": x.get("type"),
                         "phase": x.get("phase"), "units": list(x.get("units") or [])} for x in src]
            else:
                out += [{"key": "r%d-%s" % (r, t), "test": t, "round": r,
                         "units": ["r%d-%s-%s" % (r, t, sd) for sd in ("os", "ch")]} for r in rounds or [1]]
        keys = [x["key"] for x in out]
        ci = keys.index(c.get("current")) if c.get("current") in keys else None
        for i, x in enumerate(out):
            x["from_plan"] = True
            if ci is not None and i == ci:
                x["status"] = "running"
                x["started"] = c.get("first_start") if i == 0 else None
            elif ci is None or i > ci:
                x["status"] = "pending"
        return out

    def part_view(self, p, now):
        """One part, normalized: its units with their status decided by the shared rule from the part's own
        conductor liveness (a unit is running only while that conductor is alive with a fresh heartbeat)."""
        units = p.get("units")
        if not isinstance(units, list) or not units:
            us = p.get("units_status")
            units = ([dict(v, unit=k) for k, v in us.items()] if isinstance(us, dict) else
                     us if isinstance(us, list) else [])
        units = [u for u in units if isinstance(u, dict) and u.get("unit")]
        c = dict(p.get("conductor") or {})
        if "alive" not in c:
            c["alive"] = None
        c.setdefault("heartbeat_at", (p.get("progress") or {}).get("written_at") or p.get("observed_at"))
        if p.get("state") in ("ended", "done", "halted", "failed", "stopped") or p.get("ended") or c.get("ended"):
            c["ended"] = True
            c.setdefault("ended_at", p.get("ended"))
            c["reason"] = c.get("reason") or (("halted: %s" % p["halted"]) if p.get("halted") else
                                              "the part ended (%s)" % (p.get("exit") or p.get("state") or "-"))
        evs = []
        for u in units:
            st, en = u.get("started") or u.get("started_at"), u.get("ended") or u.get("ended_at")
            if st:
                evs.append({"kind": "unit_start", "unit": u["unit"], "ts": st})
            if u.get("status") in cstatus.FINAL:
                evs.append({"kind": "unit_end", "unit": u["unit"], "status": u["status"], "ts": en,
                            "gates_failed": u.get("gates_failed"), "error": u.get("error")})
        ust = cstatus.unit_states([u["unit"] for u in units], evs, c, now, self.poll_s)
        meta = {u["unit"]: u for u in units}
        for k, v in ust.items():
            m = meta.get(k) or {}
            v.update({"test": m.get("test") or re.sub(r"^r\d+-|-(os|ch|both)$", "", k), "system": m.get("system"),
                      "duration_s": m.get("duration_s"), "attempts": m.get("attempts"), "step": m.get("step")})
        done = sum(1 for v in ust.values() if v["status"] in cstatus.FINAL)
        running = [k for k, v in ust.items() if v["status"] == "running"]
        eta, basis = p.get("eta_at"), p.get("eta_basis")
        if p.get("started") and p.get("budget_s") and not c.get("ended"):
            t, b = cstatus.part_eta(p.get("started"), p["budget_s"], now)     # never before now
            if t is not None:           # a start that gives no time (e.g. epoch 0) keeps the part's own values
                eta, basis = iso(t), b
        return {k: p.get(k) for k in ("id", "tier", "stack", "account", "conductor_run", "budget_s", "started",
                                       "ended", "exit", "state", "observed_at", "progress", "tests", "halted")} | {
            "stack_run": p.get("stack_run") or p.get("run"), "conductor": c, "unit_status": ust,
            "units_total": len(ust), "units_done": done, "running": running,
            "current": (p.get("progress") or {}).get("unit") or (running[0] if running else p.get("current")),
            "eta_at": eta if not c.get("ended") else None, "eta_basis": basis if not c.get("ended") else "finished",
            "report_archived": bool(p.get("report_s3") or p.get("report")),
            "label": "%s@%s" % (p.get("tier") or "-", p.get("stack") or p.get("stack_run") or "-")}

    def quick_parts(self, js, sjob, now):
        """(parts, source) of a partitioned job: the engine status's `parts` when it has them, else the engine
        state's (read-only; the header says the engine fields are pending)."""
        for src, parts in (("engine status", (sjob or {}).get("parts")),
                           ("engine state (engine fields pending)", js.get("parts"))):
            if isinstance(parts, dict):
                parts = list(parts.values())
            if isinstance(parts, list) and parts:
                return [self.part_view(p, now) for p in parts if isinstance(p, dict)], src
        return None, None

    def previous_runs(self, js, sjob, now):
        prev = (sjob or {}).get("previous_runs") or js.get("previous_runs") or []
        out = []
        for r in prev if isinstance(prev, list) else []:
            parts = r.get("parts") or {}
            parts = list(parts.values()) if isinstance(parts, dict) else parts
            out.append({"ended": r.get("ended"), "started": r.get("started"),
                        "run_id": vocab.run_id(r["started"]) if r.get("started") else None,
                        "parts": [self.part_view(p, now) for p in parts if isinstance(p, dict)]})
        return sorted(out, key=lambda r: r.get("ended") or "", reverse=True)


    # ---------------------------------------------------------------- engine files
    def engine_files(self):
        st = self.read_last_good(self.state_path, "state")
        status = self.read_last_good(self.status_path, "status")
        rec = self.recovery()
        for jid, js in (st.get("jobs") or {}).items():
            r = (rec.get("jobs") or {}).get(jid)
            if isinstance(js, dict) and isinstance(r, dict):
                js["_recovery"] = r
        return st, status

    def read_last_good(self, path, what) -> dict:
        """A JSON file the engine rewrites (atomically, but possibly half-written by an older writer or mid-copy):
        read it, retry once after a short pause, and keep the last good snapshot when it still does not parse; the
        age of a snapshot in use is reported in `stale_inputs`."""
        good = self.__dict__.setdefault("_last_good", {})
        for k in range(2):
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    good[what] = (d, time.time())
                    self.__dict__.setdefault("stale_inputs", {}).pop(what, None)
                    return d
            except FileNotFoundError:
                break
            except (OSError, ValueError):
                pass
            if k == 0:
                time.sleep(0.2)
        if what in good:
            self.__dict__.setdefault("stale_inputs", {})[what] = {"path": str(path), "since": iso(good[what][1])}
            return json.loads(json.dumps(good[what][0]))
        return {}

    # ---------------------------------------------------------------- recoveries (engine record or recovery file)
    def recovery_path(self) -> Path:
        cid = str(self.entry.get("id") or (read_json(self.state_path) or {}).get("campaign") or "")
        return Path(self.root_home) / "overlays" / "recovery" / ("%s.json" % cid)

    def recovery(self) -> dict:
        """Reruns of a halted job's units on its loaded data and the resume of its conductor, from the file a recovery
        job on the controller writes (read-only on the clients): {jobs: {job id: {stack, run, reason, updated,
        reachable, last_seen, units: [{unit, attempt, state, started_at, ended_at}], resume: {result, at, note}}}}.
        A job of an engine with rerun support carries the same record in its state (`rerun`)."""
        d = read_json(self.recovery_path())
        return d if isinstance(d, dict) else {}

    KNOWN_PHASES = vocab.KNOWN_PHASES

    def phase_label(self, js) -> str:
        """The label shown for a job: `recovering` while its failed units are rerun (engine phase `rerunning`, or
        halted with an active recovery record); a phase this publisher does not know is shown as it is."""
        ph = str(js.get("phase") or "unknown")
        try:
            rv = cstatus.recovery_view(js, js.get("_recovery"), time.time())
        except Exception:  # noqa: BLE001
            rv = None
        if rv and rv["state"] != "resumed" and ph in ("halted",) + cstatus.RERUN_PHASES:
            return rv["label"]
        if rv and rv["state"] == "resumed" and ph in ("halted",) + cstatus.RERUN_PHASES:
            return "recovering: resumed, waiting for the engine"
        return ph if ph in self.KNOWN_PHASES else "%s (unknown phase)" % ph[:40]

    def recovery_doc(self, js):
        try:
            rv = cstatus.recovery_view(js, js.get("_recovery"), time.time())
        except Exception as e:  # noqa: BLE001
            return {"state": "unknown", "label": "recovery record unreadable: %s" % type(e).__name__}
        if not rv:
            return None
        out = dict(rv, end=iso(rv["end"]) if rv.get("end") else None)
        out["units"] = [dict(u, eta=iso(u["eta"]) if u.get("eta") else None) for u in rv["units"]]
        return scrub(out)

    def env_of(self, run):
        """A stack's env.json: in this campaign's home, else in the controller home (a leased stack)."""
        for h in (self.home, Path(self.root_home)):
            e = read_json(h / "stacks" / run / "env.json")
            if e:
                return e
        return None

    def stacks_in_use(self, st, status):
        """run -> {account, env, jobs, down} for every stack the engine knows, partitions on leased stacks too."""
        out = {}
        down = {s["run"]: s.get("down") for s in status.get("stacks", [])}
        for jid, js in (st.get("jobs") or {}).items():
            runs = [js.get("run")] + [x[2].get("stack_run") for x in self.job_cruns(jid, js, self.bind)]
            for run in [r for r in dict.fromkeys(runs) if r]:
                env = self.env_of(run)
                if not env:
                    continue
                o = out.setdefault(run, {"account": js.get("account") or env.get("account"), "env": env, "jobs": [],
                                         "down": down.get(run) or (st.get("stacks", {}).get(run) or {}).get("down")})
                if jid not in o["jobs"]:
                    o["jobs"].append(jid)
        return out

    # ---------------------------------------------------------------- views
    def campaign_doc(self, st, status):
        jobs = []
        sjobs = {j["id"]: j for j in status.get("jobs", [])}
        sj_spec = {j["id"]: j for j in self.spec(status.get("campaign") or st.get("campaign")).get("jobs", [])}
        for jid, js in (st.get("jobs") or {}).items():
            j = dict(sjobs.get(jid) or {"id": jid, "kind": js.get("kind"), "phase": js.get("phase")})
            held = (sjobs.get(jid) or {}).get("held") or js.get("held") or {}
            held = held if isinstance(held, dict) else {}
            run = js.get("run")
            rec = None
            if run:
                rec = read_json(self.home / "stacks" / run / ("record-%s.json" % jid))
            env = self.env_of(run) if run else None
            j.update({
                "history": js.get("history", [])[-40:], "started": js.get("started"), "ended": js.get("ended"),
                "code_hash": js.get("code_hash"), "conductor_run": js.get("conductor_run"),
                "rounds": (js.get("conductor") or {}).get("rounds"),
                "conductor_state": (js.get("conductor") or {}).get("state"),
                "steps_done": (js.get("conductor") or {}).get("steps_done"),
                "steps": (js.get("conductor") or {}).get("steps"),
                "guards": scrub(js.get("guards")),
                "az_id": (env or {}).get("az_id") or (rec or {}).get("az_id"),
                "topology": (env or {}).get("topology"),
                "types": {"os": ((env or {}).get("os") or {}).get("instance_type"),
                          "ch": ((env or {}).get("ch") or {}).get("instance_type"),
                          "client": ((env or {}).get("client_spec") or {}).get("instance_type")} if env else None,
                "ch_tag": ((env or {}).get("ch") or {}).get("tag"),
                "loader_setting": scrub((rec or {}).get("loader_setting")),
                "code_commit": (rec or {}).get("code_commit"),
                "manifest_sha256": ((rec or {}).get("dataset") or {}).get("manifest_sha256"),
                "has_record": rec is not None,
                "conductor_runs": [x[0] for x in self.job_cruns(jid, js, self.bind)],
                "recovery": self.recovery_doc(js),
                "phase_label": self.phase_label(js),
                "trials": [dict(x[2], conductor_run=x[0]) for x in self.job_cruns(jid, js, self.bind)]
                if js.get("kind") == "tune" else None,
                "run_started": js.get("run_started"),
                "tiers": js.get("tiers") or ([js["tier"]] if js.get("tier") else None),
                "hold_reason": held.get("reason") or js.get("hold_reason") or
                ((js.get("note") or "") if js.get("phase") == "held" else None),
                "held_since": held.get("since"),
                "attempt": js.get("attempt"),
                "run_id": vocab.run_id(js["run_started"]) if js.get("run_started") else None,
                "actions": vocab.job_actions(j.get("kind") or js.get("kind"), js.get("phase"), bool(js.get("held"))),
                **self.failures_view(js),
                **self.plan_view(sj_spec.get(jid) or {}),
                "observed_at": (sjobs.get(jid) or {}).get("observed_at") or status.get("checked")
                or status.get("generated_at"),
                "conductor_live": cstatus.conductor_view(dict(sjobs.get(jid) or {}, phase=js.get("phase"),
                                                              observed_at=(sjobs.get(jid) or {}).get("observed_at")
                                                              or status.get("checked")), time.time(), self.poll_s),
                "progress_live": (sjobs.get(jid) or {}).get("progress") if isinstance(
                    (sjobs.get(jid) or {}).get("progress"), dict) else None,
            })
            parts, psrc = self.quick_parts(js, sjobs.get(jid), time.time())
            if parts is not None:
                j.update({"parts": parts, "parts_source": psrc,
                          "units": sum(p["units_total"] for p in parts),
                          "units_done": sum(p["units_done"] for p in parts),
                          "current": ", ".join("%s %s" % (p["label"], p["current"]) for p in parts
                                               if p["current"] and not p["conductor"].get("ended")) or None})
            j["previous_runs"] = self.previous_runs(js, sjobs.get(jid), time.time()) or None
            j["reports"] = self.reports_of(js, sjobs.get(jid)) or None
            j["quick_notes"] = (sjobs.get(jid) or {}).get("quick_notes") or None    # expected quick-mode readings
            j["stack_states"] = {k: {"state": v.get("state")} for k, v in ((sjobs.get(jid) or {}).get("leases")
                                                                         or {}).items()} or None
            j["history_label"] = self.history_label(js, j)
            jobs.append(j)
        spec = self.spec(status.get("campaign") or st.get("campaign"))
        sj = {j["id"]: j for j in spec.get("jobs", [])}
        for j in jobs:
            s = sj.get(j["id"]) or {}
            j["estimate_h"] = s.get("estimate_h") or spec.get("estimate_h")
            j["plan"] = s.get("plan")
        cp = self.etas(spec, st, jobs)
        truth = read_json(self.truth_path) if getattr(self, "truth_path", None) else None
        return scrub({
            "truth": truth,
            "campaign": status.get("campaign") or st.get("campaign"), "engine_checked": status.get("checked"),
            "campaign_eta": cp, "poll_s": self.poll_s,
            "generated_at": status.get("generated_at") or status.get("checked"),
            "spec_hash": st.get("spec_hash"), **self.spend(st, status),
            "jobs": jobs, "alerts": status.get("alerts", []), "frozen": st.get("frozen", {}), "vocab": vocab.doc(),
            "capacity": status.get("capacity"), "signals": st.get("signals", {}), "created": st.get("created")})

    @staticmethod
    def spend(st, status) -> dict:
        """Spend of this campaign: each stack from the later of its creation and the campaign's first use of it
        (cstatus.stack_spend), plus the controller share the engine status carries (its total minus its stacks)."""
        stacks, total = cstatus.stack_spend(st, time.time())
        eng_stacks = sum(float(x.get("spend_usd") or 0) for x in status.get("stacks") or [])
        ctl = max(0.0, float(status.get("spend_usd") or 0) - eng_stacks)
        return {"spend_usd": round(total + ctl, 2), "stacks": stacks, "spend_controller_usd": round(ctl, 2),
                "spend_basis": "deployed hours x list price per stack, counted from the later of the stack's creation "
                               "and this campaign's first job on it, plus the controller"}

    @staticmethod
    def failures_view(js) -> dict:
        """The job's engine failures split by attempt: those since the current attempt started are current (the
        newest is shown with its time and attempt); older ones belong to superseded attempts and are only counted."""
        start = js.get("run_started") or js.get("phase_since") or ""
        fs = [f for f in js.get("failures") or [] if isinstance(f, dict)]
        cur = [f for f in fs if str(f.get("t") or "") >= start] if js.get("run_started") else []
        att = js.get("attempt")
        last = cur[-1] if cur else None
        return {"latest_failure": {"t": last.get("t"), "why": str(last.get("why") or "")[-300:], "attempt": att}
                if last else None,
                "failures_current": len(cur), "failures_superseded": len(fs) - len(cur),
                "superseded_attempts": [{"attempt": i + 1, "conductor_run": a.get("conductor_run"),
                                         "ended": a.get("ended"), "label": "superseded",
                                         "state": (a.get("conductor") or {}).get("state") or a.get("from_phase"),
                                         "why": ((a.get("conductor") or {}).get("halted") or {}).get("reason")
                                         or a.get("reason") or "restarted on newer code or plan"}
                                        for i, a in enumerate(js.get("aborted") or []) if isinstance(a, dict)],
                # D-80: post-plans replaced by a newer one (their attempts are kept, not current)
                "superseded_post_plans": [{"conductor_run": p.get("run"), "plan": p.get("plan"),
                                           "ended": p.get("ended"), "state": p.get("state"),
                                           "label": "superseded (%s)" % p.get("superseded")}
                                          for p in js.get("post_history") or [] if isinstance(p, dict)
                                          and p.get("superseded")] or None}

    @staticmethod
    def history_label(js, j) -> dict | None:
        """A held job whose run had halted (the operator kept it from continuing, e.g. the rehearsal under D-78) is
        history: shown under History / superseded with its date, never as a current failure. A current job that
        halts stays current: its failure is the news."""
        c = js.get("conductor") or {}
        halted = c.get("halted") if isinstance(c.get("halted"), dict) else None
        held = js.get("held") or j.get("held_since")
        if held and (js.get("phase") in HISTORY_PHASES or halted):
            return {"label": "halted", "at": (halted or {}).get("at") or js.get("phase_since"),
                    "why": failure_text((halted or {}).get("reason")) or j.get("note") or js.get("phase")}
        return None

    def plan_view(self, sjob) -> dict:
        """Plan name, the tests it runs (when the plan lists them) and the decision that scoped it, for the
        matrix's "not in plan" cells."""
        f = sjob.get("plan")
        if not f:
            return {}
        if f in self._plans:
            return self._plans[f]
        out = {"plan_name": Path(f).stem}
        try:
            txt = (Path(self.bind.get("src") or "") / f).read_text()
            d = yaml.safe_load(txt) or {}
            out["plan_name"] = d.get("name") or out["plan_name"]
            if d.get("keep_tests") is not None:
                out["plan_tests"] = list(d["keep_tests"]) + [t["id"] for t in d.get("tests") or [] if t.get("id")]
            head = "\n".join(x for x in txt.splitlines()[:6] if x.startswith("#"))
            m = re.search(r"\((D-\d+)\)", head)
            if m:
                out["plan_decision"] = m.group(1)
        except (OSError, yaml.YAMLError, TypeError, KeyError):
            pass
        self._plans[f] = out
        return out


    # ---------------------------------------------------------------- H-30 overlay (obench.rederive_d77)
    def overlay_path(self) -> Path:
        """The offline verdict overlay: overlays/g06/<campaign>.json (G-06 re-derivations, D-85/D-87/D-89, with the
        H-30 records carried over) when it exists, else overlays/h30/<campaign>.json."""
        cid = str(self.entry.get("id") or (read_json(self.state_path) or {}).get("campaign") or "")
        g = Path(self.root_home) / "overlays" / "g06" / ("%s.json" % cid)
        return g if g.exists() else Path(self.root_home) / "overlays" / "h30" / ("%s.json" % cid)

    def rederived(self, cr, unit) -> dict | None:
        """The re-derived D-77 verdict of one unit from the campaign's overlay file (written by the H-30 job from the
        results mirror, never by the engine), when it changed the engine's verdict; read again when the file
        changes."""
        p = self.overlay_path()
        try:
            mt = p.stat().st_mtime
        except OSError:
            self._ov = ({}, None)
            return None
        if getattr(self, "_ov", ({}, None))[1] != mt:
            idx = {}
            for r in ((read_json(p) or {}).get("units") or {}).values():
                if isinstance(r, dict) and r.get("changed"):
                    idx[(r.get("run"), r.get("unit"))] = {
                        "label_tag": r.get("tag") or "re-derived (H-30)", "rules": r.get("rules") or ["H-30"],
                        "g06": r.get("g06"), "engine_g06": r.get("engine_g06"),
                        "status": r.get("status"), "label": r.get("label"),
                        "d77": r.get("d77"), "engine_status": r.get("engine_status"),
                        "engine_label": r.get("engine_label"), "step_above": r.get("step_above"),
                        "step_above_p99_ms": r.get("step_above_p99_ms"),
                        "step_above_sample_p99_ms": r.get("step_above_sample_p99_ms"), "notes": r.get("notes"),
                        "built": (read_json(p) or {}).get("built")}
            self._ov = (idx, mt)
        return self._ov[0].get((cr, unit))

    def audit_doc(self):
        """The engine's append-only command audit log (www/audit.json, newest last), newest first, at most 200."""
        a = read_json(self.status_path.parent / "audit.json")
        rows = []
        for r in a if isinstance(a, list) else []:
            c = r.get("command") or {}
            if isinstance(c.get("raw"), str):            # rejected before parsing: the raw text, parsed if possible
                try:
                    c = dict(json.loads(c["raw"]), raw=True)
                except ValueError:
                    c = {"raw": True}
            rows.append({"applied_at": r.get("applied_at"), "result": r.get("result"), "reason": r.get("reason"),
                         "source": (r.get("source") or "").split(":")[0], "action": c.get("action"),
                         "target": c.get("target"), "params": c.get("params"), "nonce": c.get("nonce"),
                         "requested_at": c.get("requested_at"), "requested_by_ip": c.get("requested_by_ip")})
        return {"generated": iso(), "entries": list(reversed(rows))[:200]}

    def events_doc(self, st):
        """The newest 300 events. Each text has its sensitive values replaced in place (redact_event_text), so the
        rest of the line stays readable; the document still passes the denylist check before it is written."""
        evs = []
        for e in (st.get("events") or [])[-300:]:
            e = dict(e)
            if isinstance(e.get("text"), str):
                e["text"] = redact_event_text(e["text"])
            evs.append(e)
        return {"events": scrub(evs)}

    def repro_doc(self, st):
        recs = []
        for p in sorted(glob.glob(str(self.home / "stacks" / "*" / "record-*.json"))):
            r = read_json(p)
            if r:
                recs.append(scrub(r))
        return {"records": recs}


    # ---------------------------------------------------------------- documents
    def loading_doc(self, st, stacks):
        out = {}
        for run, s in stacks.items():
            js = [st["jobs"][j] for j in s["jobs"]]
            cur = [(j, (st["jobs"][j].get("conductor") or {}).get("current")) for j in s["jobs"]]
            res = self.results.get(run) or {}
            ing = [u for u in (res.get("units") or {}).values() if u["test"] == "TC-ING-01"]
            clients = {h: self.series.get((run, h), []) for (r, h) in list(self.series) if r == run
                       and h.startswith("cli")}
            out[run] = {"down": s["down"], "jobs": s["jobs"], "current": cur,
                        "phases": {j: x.get("phase") for j, x in zip(s["jobs"], js)},
                        "rows_expected": (s["env"].get("load") or {}).get("rows") if isinstance(
                            s["env"].get("load"), dict) else None,
                        "os_docs": (self.domain.get(run) or {}).get("SearchableDocuments", []),
                        "os_indexing_rate": (self.domain.get(run) or {}).get("IndexingRate", []),
                        "os_write_queue": (self.domain.get(run) or {}).get("ThreadpoolWriteQueue", []),
                        "os_write_rejected": (self.domain.get(run) or {}).get("ThreadpoolWriteRejected", []),
                        "client_cpu": {h: [[p["t"], p["cpu_pct"]] for p in v] for h, v in clients.items()},
                        "client_net_tx": {h: [[p["t"], p["net_tx_bps"]] for p in v] for h, v in clients.items()},
                        "ch_disk_w": {h: [[p["t"], p["disk_w_bps"]] for p in v] for (r, h), v in self.series.items()
                                      if r == run and h.startswith("ch")},
                        "ingest_units": ing}
        return {"stacks": out}

    def resources_doc(self, stacks):
        out = {}
        for run, s in stacks.items():
            hosts = {h: v for (r, h), v in self.series.items() if r == run}
            out[run] = {"down": s["down"], "hosts": hosts, "domain": self.domain.get(run) or {},
                        "polled": run in getattr(self, "_active", set()),
                        "types": {"os": (s["env"].get("os") or {}).get("instance_type"),
                                  "os_count": (s["env"].get("os") or {}).get("count"),
                                  "ch": (s["env"].get("ch") or {}).get("instance_type"),
                                  "ch_count": (s["env"].get("ch") or {}).get("count"),
                                  "client": (s["env"].get("client_spec") or {}).get("instance_type")}}
        return {"stacks": out, "window_s": KEEP_S}

    def results_doc(self, st, status=None):
        stacks = {}
        for run, c in self.results.items():
            # a restarted job gets a new conductor run id: show only the units of each job's current conductor run
            cur = {cr for crs in (c.get("crun") or {}).values() for cr in crs}
            units = sorted((u for u in c["units"].values() if u.get("crun") in cur),
                           key=lambda u: (u["round"], u["test"], u["side"], u["attempt"]))
            runs = {}
            sjobs = {j["id"]: j for j in (status or {}).get("jobs", [])}
            now = time.time()
            for cr, meta in (c.get("runs") or {}).items():
                cst = (c.get("states") or {}).get(cr) or {}
                js = dict(sjobs.get(meta["job"]) or {}, **{"phase": (st["jobs"].get(meta["job"]) or {}).get("phase")})
                js.setdefault("observed_at", (status or {}).get("checked") or (status or {}).get("generated_at"))
                cond = cstatus.conductor_view(js, now, self.poll_s)
                if meta.get("current") is False:     # an earlier tune trial or partition: that run has ended
                    cond.update(alive=False, ended=True, reason=meta.get("state") or "the trial ended")
                jst = st["jobs"].get(meta["job"]) or {}
                post = jst.get("post") or {}
                rerun = self.post_tests(post) if post.get("run") else []
                csteps = cst.get("steps") or []
                if not csteps and meta.get("current") is not False and post.get("run") == cr:
                    # a running post-plan whose conductor has not archived its state yet: steps from its plan, units
                    # running or pending from the engine's live state (its current step)
                    csteps = self.post_plan_steps(jst, (c.get("states") or {}).get(jst.get("main_conductor_run")), rerun)
                plan_units = [u for x in csteps for u in (x.get("units") or [])]
                evs = list((c.get("events") or {}).get(cr) or [])
                # the engine's own per-unit records (contract 3.3, read from the conductor's unit_end events at each
                # poll) are newer than the archive: add them as events so the same rule decides
                eu = (sjobs.get(meta["job"]) or {}).get("units_status") or (sjobs.get(meta["job"]) or {}).get("unit_status")
                if isinstance(eu, dict):
                    eu = [dict(v, unit=k) for k, v in eu.items() if isinstance(v, dict)]
                for x in eu if isinstance(eu, list) and meta.get("current") is not False else []:
                    if x.get("conductor_run") not in (None, cr) or not x.get("unit"):
                        continue
                    if x.get("started_at"):
                        evs.append({"kind": "unit_start", "unit": x["unit"], "ts": x["started_at"]})
                    if x.get("status") in cstatus.FINAL:
                        evs.append({"kind": "unit_end", "unit": x["unit"], "status": x["status"],
                                    "ts": x.get("ended_at"), "gates_failed": x.get("gates_failed")})
                # the engine's current step (its conductor's own `current`) is running now even before the conductor
                # archives a unit_start: its units start at the step's start, so the matrix never shows them pending
                ecur = ((st["jobs"].get(meta["job"]) or {}).get("conductor") or {}).get("current")
                started = {e.get("unit") for e in evs if e.get("kind") in ("unit_start", "unit_end")}
                for x in csteps if ecur and meta.get("current") is not False else []:
                    if x.get("key") == ecur:
                        for u in x.get("units") or []:
                            if u not in started:
                                evs.append({"kind": "unit_start", "unit": u, "ts": x.get("started") or
                                            js.get("observed_at")})
                ust = cstatus.unit_states(plan_units, evs, cond, now, self.poll_s)
                arch = {"r%s-%s-%s" % (str(u["round"]).lstrip("r"), u["test"], u["side"]): u
                        for u in c["units"].values() if u.get("crun") == cr}
                # the conductor's own per-unit error (state.json units_result), e.g. a hold with no knee to hold
                urs = {x["unit"]: x for y in csteps for x in (y.get("units_result") or [])
                       if isinstance(x, dict) and x.get("unit")}
                for k, v in ust.items():
                    if v.get("status") in ("failed", "invalid"):
                        a = dict(arch.get(k) or {})
                        if not failure_text(a.get("error")) and failure_text((urs.get(k) or {}).get("error")):
                            a["error"] = urs[k]["error"]
                        v["reason"] = cstatus.failure_reason(v["status"], a.get("error"), v.get("gates_failed"),
                                                             a.get("detail")) \
                            if (a.get("error") or a.get("detail") or not failure_text(v.get("reason"))) else v["reason"]
                short = None
                if meta.get("label") == "main plan" and post.get("run"):
                    # units the round's post-plan reruns (D-71, D-79, D-80) no longer count: superseded, not failed
                    short = "main"
                    dec = decision_of(post.get("plan"))
                    earlier = ["%s (%s, superseded by %s)" % (h.get("run"), decision_of(h.get("plan")) or "-",
                                                              h.get("superseded"))
                               for h in jst.get("post_history") or [] if isinstance(h, dict) and h.get("superseded")]
                    for k, v in ust.items():
                        m = re.match(r"^r\d+-(.+)-(os|ch|both)$", k)
                        if m and m.group(1) in rerun:
                            v.update(was=v.get("status"), status="superseded",
                                     superseded_by={"conductor_run": post["run"], "decision": dec,
                                                    "plan": os.path.basename(str(post.get("plan") or "")),
                                                    "running": jst.get("phase") == "running",
                                                    "earlier": earlier or None},
                                     reason="superseded by the %s post-plan %s%s; this attempt %s%s" % (
                                         dec or "", post["run"], " (running)" if jst.get("phase") == "running" else "",
                                         v.get("status"), (": " + str(v["reason"])[:300]) if v.get("reason") and
                                         v.get("status") in ("failed", "invalid") else ""))
                elif post.get("run") == cr:
                    short = decision_of(post.get("plan")) or "post-plan"
                for k, v in ust.items():         # H-30: an offline re-derivation of a D-77 verdict (overlay file)
                    rd = self.rederived(cr, k)
                    if rd:
                        v["rederived"] = rd
                runs[cr] = dict(meta, conductor_state=cst.get("state"), halted=cst.get("halted"), conductor=cond,
                                unit_status=ust, short=short,
                                replaced={u: v for (r_, u), v in (c.get("replaced") or {}).items()
                                          if r_ == cr and v} or None,
                                steps_source="plan (the conductor has not archived its state yet)"
                                if csteps and csteps[0].get("from_plan") else None,
                                steps=[{k: x.get(k) for k in ("key", "test", "round", "status", "started", "ended",
                                                              "type", "phase", "units", "from_plan")}
                                       for x in csteps])
            jobs = {j: (st["jobs"].get(j) or {}).get("phase") for j in c.get("crun", {})}
            final = bool(jobs) and all(p == "done" for p in jobs.values())
            stacks[run] = {"jobs": jobs, "conductor_runs": c.get("crun"), "runs": runs, "units": units,
                           "interim": not final}
        sweeps = {}
        for p in sorted(glob.glob(str(self.home / "stacks" / "*" / "sweep" / "sweep-*.json"))):
            d = read_json(p)
            if d:
                name = Path(p).stem
                sweeps[name] = {"system": d.get("system"), "rule": d.get("rule"), "grid": d.get("grid"),
                                "steps": [{k: s.get(k) for k in ("step", "conc", "bulk_mb", "rule_ok", "rows_per_s",
                                                                  "mb_per_s", "errors", "throttled_429",
                                                                  "client_cpu_max_avg_pct", "latency_p50_s",
                                                                  "latency_p99_s", "note")}
                                          for s in d.get("steps", [])], "best": d.get("best"),
                                "setting": d.get("setting")}
        tuning = []
        for pat in ("tune*.json", "selection*.json", "tuning*.json"):
            for p in sorted(glob.glob(str(self.home / "state" / pat))):
                d = read_json(p)
                if d is not None and len(json.dumps(d)) < 200000:
                    tuning.append({"file": Path(p).name, "record": scrub(d)})
        return {"stacks": stacks, "sweeps": sweeps, "frozen": st.get("frozen", {}), "tuning": tuning}


    # ---------------------------------------------------------------- output
    def on_disk_ok(self, name) -> bool:
        """The output file exists, is not empty and is the body last written (its hash equals the cached one)."""
        f = self.out / (name + ".json")
        try:
            b = f.read_bytes()
        except OSError:
            return False
        return bool(b) and hashlib.sha256(b).hexdigest() == self._hash.get(name)

    def write_atomic(self, name, body: str, ext: str = "json"):
        """Temp file in the same directory, fsync, rename: a failed write (e.g. a full disk) leaves the old file."""
        f = self.out / ("%s.%s" % (name, ext))
        tmp = f.with_name(".%s.tmp" % f.name)
        try:
            with open(tmp, "w") as fh:
                fh.write(body)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, f)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def put(self, name, doc):
        raw = json.dumps(doc, default=str, separators=(",", ":"), sort_keys=True)
        rh = hashlib.sha256(raw.encode()).hexdigest()
        if self._hash.get("raw:" + name) == rh and self.on_disk_ok(name) and name not in self._unsent:
            return False                  # nothing changed since the last write: no redaction pass, no upload
        doc = deny_scrub(json.loads(raw))
        body = json.dumps(doc, default=str, separators=(",", ":"), sort_keys=True)
        hits = denied(body)
        if hits:
            raise ValueError("refusing to publish %s: denylist match %s" % (name, hits))
        h = hashlib.sha256(body.encode()).hexdigest()
        # the caches are set only after the file and the upload succeeded, so a failed write is retried next cycle
        self._hash.pop("raw:" + name, None)
        disk_ok = self.on_disk_ok(name)
        if not (self._hash.get(name) == h and disk_ok):
            self._hash.pop(name, None)
            self.write_atomic(name, body)
        # a file that was missing, empty or different on disk is uploaded again too
        same = self._hash.get(name) == h and disk_ok and name not in self._unsent
        self._hash[name] = h
        if same:
            self._hash["raw:" + name] = rh
            return False
        self._unsent.add(name)
        if self.bucket:
            self.home_s3().put_object(Bucket=self.bucket, Key="%s%s.json" % (self.prefix, name), Body=body.encode(),
                                      ContentType="application/json", CacheControl="no-store",
                                      ServerSideEncryption="AES256")
        self._unsent.discard(name)
        self._hash["raw:" + name] = rh
        return True

    def missing_units(self, camp, results):
        """Jobs that run units (rounds, quick runs, the rehearsal, tuning), are running or done, and for which no
        source gave the dashboard a single unit."""
        have = {}
        for s in (results.get("stacks") or {}).values():
            for meta in (s.get("runs") or {}).values():
                have[meta.get("job")] = have.get(meta.get("job"), 0) + len(meta.get("unit_status") or {})
        out = []
        for j in camp.get("jobs") or []:
            if j.get("kind") not in self.UNIT_KINDS or j.get("phase") not in ("running", "trials", "done"):
                continue
            ls = [v.get("state") for v in (j.get("stack_states") or {}).values()]
            if j.get("kind") == "quick" and not (j.get("parts") or []) and ls and \
                    all(x in ("undeployed", "deploying", "new", "preparing") for x in ls):
                continue                  # its own stacks are still being deployed or prepared: no group has started
            starts = [_age_s(p.get("started")) for p in j.get("parts") or []]
            if j.get("kind") == "quick" and starts and all(a is not None and a < NEW_GROUP_GRACE_S for a in starts):
                continue                  # every group started in the last 180 s: its first unit is not published yet
            n = have.get(j["id"], 0) + sum(p.get("units_total") or 0 for p in j.get("parts") or [])
            a = _age_s(j.get("run_started"))
            if not n and j.get("phase") == "running" and a is not None and a < NEW_RUN_GRACE_S:
                continue                  # a round started in the last two results polls: no unit archived yet
            if not n:
                out.append(j["id"])
        return out

    @staticmethod
    def failed_current(camp, results) -> int:
        """Failed or invalid units of the current attempts only: jobs under History / superseded do not count, nor a
        unit whose D-77 verdict an offline re-derivation (H-30) changed to a pass."""
        hist = {j["id"] for j in camp.get("jobs") or [] if j.get("history_label")}

        def bad(v):
            st = ((v.get("rederived") or {}).get("status")) or v.get("status")
            return st in ("failed", "invalid")
        n = 0
        for s in (results.get("stacks") or {}).values():
            for meta in (s.get("runs") or {}).values():
                if meta.get("job") in hist or meta.get("current") is False:
                    continue
                n += sum(1 for v in (meta.get("unit_status") or {}).values() if bad(v))
        for j in camp.get("jobs") or []:
            if j["id"] not in hist:
                n += sum(1 for p in j.get("parts") or [] for v in (p.get("unit_status") or {}).values()
                         if v.get("status") in ("failed", "invalid"))
        return n

    LIVE_PHASES = vocab.LIVE_PHASES

    def active_runs(self, st, status):
        """Stacks where work runs now: a job in a live phase (its own stack, or the stacks of its parts that have
        not ended), or a halted job whose units are being rerun. Host and domain series are published only for
        these."""
        act = set()
        for jid, js in (st.get("jobs") or {}).items():
            rec = js.get("_recovery") if isinstance(js.get("_recovery"), dict) else None
            rerun_live = rec and any(isinstance(u, dict) and u.get("state") == "running" for u in rec.get("units") or [])
            if js.get("phase") not in self.LIVE_PHASES and not rerun_live:
                continue
            cr = self.job_cruns(jid, js, self.bind)
            parts = [x for x in cr if x[2].get("stack_run")]
            if parts:
                act.update(x[2]["stack_run"] for x in parts if x[2].get("current"))
            elif js.get("run"):
                act.add(js["run"])
        return act

    def cycle(self):
        t0 = time.time()
        st, status = self.engine_files()
        stacks = self.stacks_in_use(st, status)
        errors = []
        active = self._active = self.active_runs(st, status)
        for run, s in stacks.items():
            if s["down"]:
                continue
            work = []
            if run in active:             # host and domain series only while a unit runs there
                work += [("hosts", lambda: [self.poll_host(run, s["account"], s["env"], h)
                                            for h in self.host_names(run, s["account"], s["env"])]),
                         ("domain", lambda: self.poll_domain(run, s["account"], s["env"]))]
            c = self.results.get(run) or {}
            known = {cr for crs in (c.get("crun") or {}).values() for cr in crs}
            now_crs = {x[0] for jid in s["jobs"] for x in self.job_cruns(jid, st["jobs"][jid], self.bind)
                       if (x[2].get("stack_run") or st["jobs"][jid].get("run")) == run}
            if c and now_crs - known:
                c["at"] = 0               # a new conductor run on this stack: read its archive now, not in 5 min
            if run in active or time.time() - c.get("at", 0) > 6 * RESULTS_EVERY_S:
                work.append(("results", lambda: self.poll_results(run, s["account"], s["env"], st)))
            for what, fn in work:
                try:
                    fn()
                except Exception as e:  # noqa: BLE001  one stack's read error never stops the others
                    errors.append("%s %s: %s: %s" % (run, what, type(e).__name__, str(e)[:200]))
        for run, s in stacks.items():
            if s["down"] and run not in self.results:
                try:
                    self.poll_results(run, s["account"], s["env"], st)
                except Exception as e:  # noqa: BLE001
                    errors.append("%s results: %s" % (run, type(e).__name__))
        camp = self.campaign_doc(st, status)
        results = self.results_doc(st, status)
        # every job that ran units must show them: a job that is running or done with no unit data anywhere is a
        # visible warning (and a truth-check mismatch), never an empty matrix
        camp["no_unit_data"] = self.missing_units(camp, results)
        camp["failed_current"] = self.failed_current(camp, results)
        try:
            self.add_schedules(camp, results)
        except Exception as e:  # noqa: BLE001  the per-test times never stop the other documents
            errors.append("schedule: %s: %s" % (type(e).__name__, str(e)[:200]))
        errors += self.plan_errors()
        try:
            fails = self.failures_doc(st, results, stacks)
        except Exception as e:  # noqa: BLE001  the failure detail never stops the other documents
            fails = None
            errors.append("failures: %s: %s" % (type(e).__name__, str(e)[:200]))
        errors += self.publish_merged_reports(camp, st)
        errors += self.publish_full_reports(camp, st, status)
        camp["publisher"] = {"generated": iso(), "cycle_s": round(time.time() - t0, 2), "errors": errors[-20:],
                             "stale_inputs": dict(getattr(self, "stale_inputs", {}) or {}) or None}
        docs = [("campaign", camp)]
        # hourly, and at once when the published file is missing, empty or not what was last written (a write that
        # failed, e.g. on a full disk) or its last build or upload failed
        if time.time() - self._explain_at > 3600 or not self.on_disk_ok("explain") or "explain" in self._unsent:
            try:
                ex = self.explain_doc(self.spec(camp.get("campaign")))
                docs.append(("explain", ex))
                self._explain_missing = ex.get("missing") or []
                self._explain_at = time.time()
            except Exception as e:  # noqa: BLE001  retried next cycle (the time stays unset)
                self._explain_at = 0.0
                errors.append("explain: %s: %s" % (type(e).__name__, str(e)[:200]))
        camp["explain_missing"] = getattr(self, "_explain_missing", None) or None
        camp["explain_state"] = getattr(self, "_explain_state", None)
        changed = []
        for n, d in docs + [("events", self.events_doc(st)), ("audit", self.audit_doc()),
                            ("loading", self.loading_doc(st, stacks)),
                            ("resources", self.resources_doc(stacks)), ("results", results),
                            ("repro", self.repro_doc(st))] + ([("failures", fails)] if fails else []):
            try:
                if self.put(n, d):
                    changed.append(n)
            except ValueError as e:
                errors.append(str(e))
            except Exception as e:  # noqa: BLE001  e.g. ENOSPC: the old file stays, the next cycle retries
                if n == "explain":
                    self._explain_at = 0.0
                errors.append("%s: %s: %s" % (n, type(e).__name__, str(e)[:200]))
        # whether the explanations are published (on disk, not empty, uploaded): the truth check reads this next cycle
        ok = self.on_disk_ok("explain") and "explain" not in self._unsent
        self._explain_state = {"ok": ok, "why": None if ok else (
            "not uploaded" if "explain" in self._unsent else "empty or missing on the controller")}
        return {"changed": changed, "errors": errors, "seconds": round(time.time() - t0, 2)}


def read_registry(primary_bindings: str) -> dict:
    """Campaigns and stack leases. The registry (campaigns.json in the controller's campaign home) is a list of
    entries {id, home, status_path, state_path, engine_unit, started_at, last_poll_at, active}, or an object with
    `campaigns` and `leases` ([{stack, leased_to, since}]). Without a registry: the one campaign of the bindings."""
    b = yaml.safe_load(open(primary_bindings))
    reg = read_json(Path(b["home"]) / "campaigns.json")
    if isinstance(reg, list):
        camps, leases = reg, []
    elif isinstance(reg, dict):
        camps, leases = reg.get("campaigns") or [], reg.get("leases") or []
    else:
        camps, leases = [], []
    if not camps:
        st = read_json(Path(b["home"]) / "state" / "campaign-state.json") or {}
        camps = [{"id": st.get("campaign") or b.get("campaign_id") or "campaign", "home": b["home"], "active": True,
                  "source": "bindings (no registry yet)"}]
    out = []
    for c in camps:
        if c.get("id") and re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", str(c["id"])):
            out.append(c)
    return {"campaigns": out, "leases": leases, "registry": reg is not None}


class MultiPublisher:
    """One Publisher per registered campaign, each writing data/<campaign>/<doc>.json, plus data/campaigns.json:
    the campaign list (the default is the most recently active one) and the stack leases."""

    def __init__(self, bindings, bucket, out, explain_static=None):
        self.bindings, self.bucket, self.explain_static = bindings, bucket, explain_static
        self.out = Path(out) if out else Path(yaml.safe_load(open(bindings))["home"]) / "mc" / "out"
        self.pubs = {}
        self.index = Publisher(bindings, bucket, str(self.out), explain_static=None, prefix="data/")

    def cycle(self):
        t0 = time.time()
        reg = read_registry(self.bindings)
        res, rows = {}, []
        for c in reg["campaigns"]:
            p = self.pubs.get(c["id"])
            stable = {k: v for k, v in c.items() if k not in ("last_poll_at", "active")}
            if p is not None and p.entry_key == stable:
                p.entry = c                       # only the poll time or the active flag moved
            if p is None or p.entry_key != stable:
                old = p
                p = Publisher(self.bindings, self.bucket, str(self.out / c["id"]), explain_static=self.explain_static,
                              entry=c, prefix="data/%s/" % c["id"])
                if old is not None:          # keep the series and caches across registry updates
                    for k in ("series", "domain", "hosts", "last_key", "results", "_totals", "_hash", "_explain_at",
                              "_fails", "_unsent", "_explain_missing"):
                        setattr(p, k, getattr(old, k))
                p.entry_key = stable
                self.pubs[c["id"]] = p
            p.truth_path = self.out.parent / "truth" / ("%s.json" % c["id"])
            p.campaign_ids = tuple(x["id"] for x in reg["campaigns"])
            try:
                res[c["id"]] = p.cycle()
            except Exception as e:  # noqa: BLE001  one campaign's error never stops the others
                res[c["id"]] = {"errors": ["%s: %s" % (type(e).__name__, str(e)[:200])]}
            st = read_json(p.status_path) or {}
            rows.append({"id": c["id"], "active": c.get("active", True), "engine_unit": c.get("engine_unit"),
                         "started_at": c.get("started_at"), "last_poll_at": c.get("last_poll_at") or st.get("checked"),
                         "engine_checked": st.get("checked") or st.get("generated_at"),
                         "jobs": len(st.get("jobs") or []),
                         "running": sum(1 for j in st.get("jobs") or [] if j.get("phase") in ("running", "trials"))})
        live = [r for r in rows if r["active"]] or rows
        default = max(live, key=lambda r: (r["running"] > 0, r["last_poll_at"] or ""))["id"] if live else None
        self.index.put("campaigns", {"generated": iso(), "campaigns": rows, "default": default,
                                     "leases": reg["leases"], "registry": reg["registry"]})
        return {"campaigns": res, "seconds": round(time.time() - t0, 2)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-mc-publish")
    ap.add_argument("--bindings", required=True)
    ap.add_argument("--bucket", default=os.environ.get("MC_BUCKET"))
    ap.add_argument("--out")
    ap.add_argument("--explain-static", help="tools/workloads_appendix.py --json output")
    ap.add_argument("--interval", type=float, default=60)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    p = MultiPublisher(a.bindings, a.bucket, a.out, explain_static=a.explain_static)
    while True:
        t0 = time.time()
        try:
            r = p.cycle()
            print("%s publish %s" % (iso(), json.dumps(r)), flush=True)
        except Exception as e:  # noqa: BLE001  keep publishing; the dashboard shows the data age
            print("%s publish error %s: %s" % (iso(), type(e).__name__, e), flush=True)
        if a.once:
            return 0
        time.sleep(max(5.0, a.interval - (time.time() - t0)))


if __name__ == "__main__":
    sys.exit(main())
