# SPDX-License-Identifier: Apache-2.0
"""Conductor: the run state machine of docs/design.md section 3 over the steps of a plan.

States: preflight -> qualifying -> compat -> loading -> validating -> measuring (-> loading for the next round)
-> reporting -> archived (or reported when no archive is configured). Stops: qual_failed, compat_blocked,
blocked_answers, halted (STOP file, two failed units, a failed G-01 = version or service update). `--resume`
continues a halted run from its first unfinished step; a stopped step's units are run again as new attempts, except
units whose latest attempt ended done (D-112: a step interrupted mid-way keeps them, and closes when all are done).

Every unit: new attempt directory, hooks before (G-01, G-14, G-04, G-08, G-05 as configured), telemetry, executor,
hooks after (G-04, G-08), requests.parquet, result.json, gates.json. Every step: archive hook when configured."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import threading
import time
import traceback

from . import backends, clock as clockmod, gates as gates_mod, remote, saturation, textidx
from .systems import SYSTEMS, engine, is_ch
from .context import dataset, targets_for
from .report import chlayout, schemas
from .drivers import get as get_executor
from .drivers.common import UnitCtx
from .rundir import STATE_LOCK, RunDir, Requests, now_iso, read_json, write_json
from .select import NEEDS_DATA, Selection, build_steps, client_for
from .unitlive import LiveWriter, UnitLive

STATE_OF_PHASE = {"qualify": "qualifying", "compat": "compat", "pre_load": "loading", "load": "loading",
                  "validate": "validating", "measure": "measuring"}
DEFAULT_HOOKS = {"before": ["G-01", "G-14", "G-04", "G-08", "G-05"], "after": ["G-04", "G-08"]}
HOOK_SYSTEMS = {"G-14": {"os"}, "G-05": {"ch", "cs"}}
HOOK_FILES = {"G-01": "compat/g01.json", "G-14": "compat/g14.json", "G-05": "env/g05.json",
              "G-04": "health-%s.json", "G-08": "g08-%s.json"}
SECRET_WORDS = ("secret", "password", "token", "credential", "private_key")
TERMINAL_OK = ("archived", "reported")


def new_run_id() -> str:
    return "obr-%s-%s" % (time.strftime("%Y%m%d-%H%M%S", time.gmtime()), os.urandom(2).hex())


def redact(obj):
    """Secrets out (by key name) of the env written as env.redacted.json; account ids are kept (D-191)."""
    return _redact_secrets(obj)


def _redact_secrets(obj):
    if isinstance(obj, dict):
        return {k: ("<redacted>" if any(w in k.lower() for w in SECRET_WORDS) else _redact_secrets(v))
                for k, v in obj.items() if not k.startswith("_")}
    if isinstance(obj, list):
        return [_redact_secrets(x) for x in obj]
    return obj


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


CACHES_FILE = "caches.json"          # obench.caches.FILE


def prefilter_steps(steps) -> set:
    """D-316, D-317: the OS-OPT steps after the run's last OS-OPT load step (TC-ING-01), or every OS-OPT step when the
    run loads nothing; the first of them to run reads both systems' caches (caches_before)."""
    os_steps = [s for s in steps if "os" in (getattr(s, "systems", None) or ())]
    last_load = max((i for i, s in enumerate(os_steps) if s.test.type == "ingest"), default=-1)
    return {s.key for s in os_steps[last_load + 1:] if s.test.type != "ingest"}


class Conductor:
    def __init__(self, plan, cat, env, run: RunDir, sel: Selection):
        self.plan, self.cat, self.env, self.run, self.sel = plan, cat, env, run, sel
        if getattr(plan, "workload", "w1") != "w1":
            self.env["workload"] = plan.workload     # D-308: names, datasets and the ClickHouse database follow it
        self.env.setdefault("_fake_state", {})
        self.env["_catalog"] = cat
        # D-403: the plan's expected cluster settings under the job's; G-14 and the preflight add DEFAULT_EXPECTED
        from .qualify import hooks as _hooks
        ov, src = _hooks.merge_expected((getattr(plan, "doc", None) or {}).get(_hooks.EXPECT_KEY),
                                        self.env.get(_hooks.EXPECT_KEY))
        self.env[_hooks.EXPECT_KEY], self.env[_hooks.EXPECT_SOURCE_KEY] = ov, src
        self.clocks = {}
        self.lock = threading.Lock()
        self.hooks = dict(DEFAULT_HOOKS, **(plan.doc.get("unit_hooks") or {}))
        self.running = {}                    # unit -> {started, budget_s, step}: read by the progress writer
        self.settle_watchers = []            # background time-to-settled watches of finished load units
        self.digests = {}                    # rel path -> {key: size:mtime, sha256, bytes} of the archive check

    # ---------------------------------------------------------------- setup
    def clock(self, lane):
        if lane not in self.clocks:
            self.clocks[lane] = clockmod.make(dict(self.env, _clock=None))
        return self.clocks[lane]

    def lane_env(self, system: str, round_no: int) -> dict:
        e = dict(self.env)
        e["_clock"] = self.clock(system)
        e["_round"] = round_no
        e["targets"] = targets_for(self.env, round_no, None, self.run.id)
        e["_targets_key"] = ""
        e["run_id"] = self.run.id
        e["round"] = round_no
        e["system"] = system
        return e

    def unit_budget(self, step):
        """(budget_s, hard limit) of a unit: the test's `budget_s` times the plan's `budget_factor` (quick mode);
        (None, None) when either is unset."""
        b = step.test.params.get("budget_s")
        if isinstance(b, dict):                     # per tier: {XS: 60, S: 420}
            b = b.get(self.plan.tier) or max(b.values())
        f = self.plan.doc.get("budget_factor")
        if not b or not f:
            return (float(b) if b else None), None
        scale = float(self.env.get("time_scale", 1.0))
        return float(b) * scale, float(b) * float(f) * scale

    def write_header(self, steps):
        lock = {"plan": {"name": self.plan.name, "path": self.plan.path, "hash": self.plan.hash,
                         "tier": self.plan.tier, "tuning": self.plan.tuning},
                "catalog": {"hash": self.cat.hash, "files": [os.path.basename(f) for f in self.cat.files]},
                "versions": self.env.get("versions") or {}, "datasets": {},
                "ch_schema": chlayout.schema_record(),             # D-88: which CH layout this run creates
                "schema_files": schemas.file_hashes(workload=getattr(self.plan, "workload", "w1"),
                                                    gen=schemas.is_gen(self.env))}  # D-125, D-308, D-416
        if getattr(self.plan, "workload", "w1") != "w1":
            lock["workload"] = self.plan.workload
        tiers = {self.plan.tier} | {t.params.get("load_tier") for t in self.plan.tests if t.params.get("load_tier")}
        for tier in sorted(x for x in tiers if x):
            try:
                ds = dataset(self.env, tier)
                lock["datasets"][tier] = {"manifest": ds.get("manifest_path"),
                                          "sha256": _sha(ds["manifest_path"]) if ds.get("manifest_path") and
                                          os.path.exists(ds["manifest_path"]) else None,
                                          "generator_version": (ds.get("manifest") or {}).get("version")}
            except KeyError:
                lock["datasets"][tier] = None
        write_json(self.run.p("versions.lock.json"), lock)
        write_json(self.run.p("run.json"), {
            "run_id": self.run.id, "created": now_iso(), "plan": self.plan.path, "plan_name": self.plan.name,
            "selection": self.sel.__dict__, "env_kind": self.env.get("kind", "aws"),
            "env_path": self.env.get("_path"), "synthetic": bool(self.env.get("synthetic")),
            "prices": self.env.get("prices"), "archive_enabled": bool((self.env.get("archive") or {}).get("command")),
            "results_from": os.path.basename(str(self.env.get("results_from")).rstrip("/"))
            if self.env.get("results_from") else None})
        write_json(self.run.p("env.redacted.json"), redact(self.env))

    def init_state(self, steps):
        return {"run_id": self.run.id, "state": "preflight", "plan": self.plan.name, "failed_units": 0,
                "halted": None, "archive": {}, "archive_enabled": bool((self.env.get("archive") or {}).get("command")),
                "steps": [{"key": s.key, "test": s.test.id, "type": s.test.type, "phase": s.test.phase,
                           "round": s.round, "systems": s.systems, "units": s.units(), "queries": len(s.queries),
                           "prereq": s.prereq, "status": "pending"} for s in steps]}

    def preflight(self, steps):
        problems = []
        for s in steps:
            try:
                get_executor(s.test.type)
            except Exception as e:  # noqa: BLE001
                problems.append("%s: executor %s: %s" % (s.key, s.test.type, e))
        try:
            dataset(self.env, self.plan.tier)
        except Exception as e:  # noqa: BLE001
            problems.append("dataset for tier %s: %s" % (self.plan.tier, e))
        g12 = gates_mod.g12(self.run.path, {}, {})
        if g12["status"] == "fail":
            problems.append(g12["detail"])
        return problems

    def loaded_targets(self, st, by_key) -> dict:
        """D-299: {round: {system: {targets}}} that a load step (TC-ING-01) of this execution loads, its unfinished
        steps only; a load step's targets are its `targets` parameter (the driver's default: logs and spans)."""
        from .drivers.ingest import DEFAULT_TARGETS
        out = {}
        for rec in st.get("steps") or []:
            step = by_key.get(rec["key"])
            if step is None or rec.get("status") in ("done", "skipped", "invalid"):
                continue
            if getattr(step.test, "phase", None) == "load" and getattr(step.test, "type", None) == "ingest":
                tg = (getattr(step.test, "params", None) or {}).get("targets") or DEFAULT_TARGETS
                for s in getattr(step, "systems", None) or ():
                    out.setdefault(step.round, {}).setdefault(s, set()).update(tg.get(s, DEFAULT_TARGETS.get(s, [])))
        return out

    def reused_os_rounds(self, st, by_key) -> list:
        """D-249: the rounds whose OS-OPT indexes a step of this execution reads before the execution loads them
        (a `--reuse-load` run, a resumed run past its load, a run without a load step, D-299: a load step that loads
        only some of the indexes)."""
        from .loaders.os_bulk import run_targets
        wanted = set(run_targets(self.env))          # D-379: the W2 index on a W2 run
        loaded, need = set(), []
        for rec in st.get("steps") or []:
            step = by_key.get(rec["key"])
            if step is None or rec.get("status") in ("done", "skipped", "invalid") or \
                    "os" not in (getattr(step, "systems", None) or ()):
                continue
            ph, typ = getattr(step.test, "phase", None), getattr(step.test, "type", None)
            if ph == "load" and typ == "ingest":
                tg = ((getattr(step.test, "params", None) or {}).get("targets") or {}).get("os")
                if tg is None or wanted <= set(tg):
                    loaded.add(step.round)
                elif step.round not in need:
                    need.append(step.round)
            elif ph in NEEDS_DATA and step.round not in loaded and step.round not in need:
                need.append(step.round)
        return need

    def reuse_problem(self, st, by_key, rounds=None) -> str | None:
        """D-249: an OS-OPT index this execution reads without loading it must have been created with the current
        schema file's settings (loaders.os_bulk.settings_check) and, D-379, have its mapping (G-22's comparison,
        loaders.os_bulk.mapping_check); on a W2 run the W2 index is the one checked. The check of each such round is
        written to reuse-check.json. -> the halt reason, or None."""
        if self.env.get("kind") == "fake":
            return None
        rounds = self.reused_os_rounds(st, by_key) if rounds is None else rounds
        if not rounds:
            return None
        from .env import names
        from .loaders.os_bulk import mapping_check, run_targets, settings_check, settings_problem
        recs, why = {}, None
        for r in rounds:
            env = self.lane_env("os", r)
            nm = names(env)
            try:
                skip = (self.loaded_targets(st, by_key).get(r) or {}).get("os") or set()
                indices = {t: nm[k] for t, k in run_targets(env).items() if t not in skip}
                rec = settings_check(env, indices)
                # D-379: then the mapping of every index that exists (an absent one fails the tests that read it);
                # an index whose settings differ already halts the run
                present = {t: ix for t, ix in indices.items()
                           if (rec["indices"].get(ix) or {}).get("status") != "absent"}
                rec["mapping"] = mapping_check(env, present) if (rec["ok"] and present) else None
            except Exception as e:  # noqa: BLE001  an unreadable index is not reused
                rec = {"ok": False, "indices": {}, "error": "%s: %s" % (type(e).__name__, str(e)[:300])}
            recs[str(r)] = rec
            mapping_fail = (rec.get("mapping") or {}).get("status") == "fail"
            why = why or settings_problem(rec) or (rec.get("error") and "reused OS-OPT indexes not readable: %s"
                                                   % rec["error"]) or (mapping_fail and (
                "a reused OS-OPT index's mapping does not follow its schema file (D-379, G-22): %s"
                % rec["mapping"]["detail"])[:1500]) or None
        prev = read_json(self.run.p("reuse-check.json"), {}) or {}
        prev.setdefault("checks", []).append({"at": now_iso(), "rounds": recs, "ok": not why})
        write_json(self.run.p("reuse-check.json"), prev)
        return why

    def settings_problem(self, steps) -> str | None:
        """D-378: before the first unit of an execution (a resume too), every round with an OS-OPT unit reads the
        domain's cluster settings once and compares the settings the run expects (D-403: DEFAULT_EXPECTED, then the
        plan's and the job's `os_expect_cluster_settings`);
        cluster-settings-check.json. A differing or unreadable setting halts the run before any unit, so a load is not
        spent on a domain that is configured otherwise. -> the halt reason, or None."""
        from .qualify import hooks
        if self.env.get("kind") == "fake" or not hooks.expected_settings(self.env):
            return None
        from .backends.ppl import os_http
        rounds = sorted({s.round for s in steps if {"os", "both"} & set(getattr(s, "systems", None) or ())})
        checks, problems = [], []
        for r in rounds:
            env = self.lane_env("os", r)
            o = os_http(env)
            exp, how, bad = hooks.resolve_expected(hooks.expected_settings(env), o)      # D-386: CPU/2 and the like
            srcs = hooks.expected_sources(env)                                          # D-403: default, plan, job
            code, j = o.json("GET", "/_cluster/settings?flat_settings=true&include_defaults=true")
            got = hooks.tracked_settings(j)["tracked"] if code == 200 else {}
            bad = bad + (hooks.expectation_problems(got, exp, srcs) if code == 200
                         else ["cluster settings not readable (http %s)" % code])
            checks.append({"round": r, "http": code, "expected": exp, "expected_source": srcs,
                           **({"expected_from": how} if how else {}),
                           "got": {k: got.get(k) for k in exp}, "problems": bad})
            problems += ["round %s: %s" % (r, p) for p in bad]
        write_json(self.run.p("cluster-settings-check.json"), {"at": now_iso(), "rounds": checks,
                                                                "ok": not problems})
        self.run.event("cluster_settings", ok=not problems, problems=problems[:5])
        return "; ".join(problems) or None

    def caches_convert(self, st, by_key) -> str | None:
        """D-322: with env `os_cache_convert` and the policy `off`, each OS-OPT index this execution reads without
        loading it is converted to the policy in place (obench.caches.convert: close, set both caches, open, every
        check before and after), before D-249 checks it; caches-convert.json. A refused conversion halts the run with
        the step's reason (the index must be loaded again). -> the halt reason, or None."""
        if self.env.get("kind") == "fake" or not self.env.get("os_cache_convert"):
            return None
        from . import caches, oslayout
        if caches.policy(self.env) != "off":
            return None
        rounds = self.reused_os_rounds(st, by_key)
        if not rounds:
            return None
        from .backends.ppl import os_http
        from .env import names
        from .loaders.os_bulk import TARGETS
        doc = read_json(self.run.p(caches.CONVERT_FILE), {}) or {}
        why = None
        for r in rounds:
            env = self.lane_env("os", r)
            nm = names(env)
            skip = (self.loaded_targets(st, by_key).get(r) or {}).get("os") or set()
            o = os_http(env)
            ixs = oslayout.expand(env, [nm[k] for t, (k, _, _) in TARGETS.items() if t not in skip and nm.get(k)], o)
            for ix in ixs:
                try:
                    rec = caches.convert(o, ix, "off", allowed=tuple(ixs))
                except caches.ConvertRefused as e:
                    rec = dict(getattr(e, "record", {}) or {}, index=ix, status="refused", reason=str(e))
                    why = why or str(e)
                except Exception as e:  # noqa: BLE001  an unreadable index is not converted
                    rec = {"index": ix, "status": "error", "reason": "%s: %s" % (type(e).__name__, str(e)[:300])}
                    why = why or "cache conversion of %s failed: %s" % (ix, rec["reason"])
                doc.setdefault("conversions", []).append(dict(rec, round=r))
                self.run.event("caches_convert", index=ix, status=rec.get("status"), s=rec.get("total_s"))
                write_json(self.run.p(caches.CONVERT_FILE), doc)
                if why:
                    return why
        return None

    def unloaded_rounds(self, st, by_key) -> dict:
        """D-294: {round: systems} of the rounds whose steps read data that no step of this execution loads (a plan
        without a load step, `--reuse-load`); steps already finished are left out. A resumed run whose load step
        is in its step list is not listed (its load proved the data, G-03). D-299: a load step proves only the
        systems and targets it loads; unloaded_signals gives the signals of each system left to check."""
        return {r: sorted(v, key=SYSTEMS.index) for r, v in self.unloaded_signals(st, by_key).items()}

    def unloaded_signals(self, st, by_key) -> dict:
        """{round: {system: [signals]}} that steps of this execution read and no load step of it loads."""
        from .datacheck import signals_of
        SIGNALS = signals_of(self.env)              # D-308: the workload's signals (W1: logs, spans)
        loads = self.loaded_targets(st, by_key)
        out = {}
        for rec in st.get("steps") or []:
            step = by_key.get(rec["key"])
            rnd = getattr(step, "round", None)
            if step is None or rnd is None or rec.get("status") in ("done", "skipped", "invalid"):
                continue
            systems = [s for s in (getattr(step, "systems", None) or ()) if s in SYSTEMS]
            if getattr(step.test, "phase", None) not in NEEDS_DATA:
                continue
            for s in systems:
                left = [g for g in SIGNALS if g not in ((loads.get(rnd) or {}).get(s) or set())]
                if left:
                    out.setdefault(rnd, {})[s] = left
        return out

    def data_problem(self, st, by_key) -> str | None:
        """D-294: the data check (obench.datacheck) of every round this execution reads without loading it: each
        system's indexes or tables hold exactly the tier's dataset (the row check's readings against the dataset's
        expected values) and each ClickHouse table is the current schema file's. Recorded in data-check.json.
        -> the halt reason, or None."""
        rounds = self.unloaded_signals(st, by_key)
        if not rounds:
            return None
        from . import datacheck
        recs, why = {}, None
        for r, per in sorted(rounds.items()):
            groups = {}
            for s, sigs in per.items():
                groups.setdefault(tuple(sigs), []).append(s)
            try:
                rec = None
                for sigs, systems in sorted(groups.items()):
                    one = datacheck.check(lambda s, r=r: self.lane_env(s, r), sorted(systems, key=SYSTEMS.index),
                                          dataset(self.env, self.plan.tier), signals=sigs)
                    if rec is None:
                        rec = one
                    else:
                        rec["checks"] += one["checks"]
                        rec["ok"] = rec["ok"] and one["ok"]
            except Exception as e:  # noqa: BLE001  no expected values or no reading: nothing is proven
                rec = {"ok": False, "checks": [], "error": "%s: %s" % (type(e).__name__, str(e)[:300])}
            recs[str(r)] = rec
            if not why:
                why = ("the data check could not run (D-294): %s" % rec["error"]) if rec.get("error") else \
                    datacheck.problem(rec)
        prev = read_json(self.run.p(datacheck.FILE), {}) or {}
        prev.setdefault("checks", []).append({"at": now_iso(), "tier": self.plan.tier, "rounds": recs,
                                              "ok": not why})
        write_json(self.run.p(datacheck.FILE), prev)
        return why

    # ---------------------------------------------------------------- units
    def _hook(self, gate, system, phase, env, ad, joint=False):
        if system not in HOOK_SYSTEMS.get(gate, set(SYSTEMS)):
            return
        if gate in ("G-01", "G-14", "G-05") and phase == "after":
            return
        ev = backends.run_qualify(env, gate, system, {"phase": phase}, ad)
        name = HOOK_FILES[gate] % phase if "%s" in HOOK_FILES[gate] else HOOK_FILES[gate]
        if joint:   # a joint unit holds the evidence of every system: health-before-os.json, ...
            name = name.replace(".json", "-%s.json" % system)
        write_json(os.path.join(ad, name), ev)

    def _setup_capture(self, step, systems, phase, env, ad) -> None:
        """D-269: the setup readings before the first timed unit (TC-SER-02) and after TC-SER-01, outside every
        timed execution; a failure is written into the record (setupcap.take never raises)."""
        from . import setupcap
        point = setupcap.point_of(step.test.id, phase)
        if point and not step.prereq:
            for s in systems:
                setupcap.take(env, s, ad, point)

    def run_unit(self, step, system: str, unit: str) -> dict:
        env = self.lane_env("both" if system == "both" else system, step.round)
        client = client_for(self.env, step.round, system) if system != "both" else None
        info = {"test": step.test.id, "round": step.round, "system": system, "client": client, "prereq": step.prereq}
        rf = self.env.get("results_from")
        if rf and os.path.isdir(rf):
            # D-79/D-80: a post-plan unit that the round (or an earlier post-plan of it) ran too supersedes those
            # attempts (kept there and in the archive, labelled here)
            root, name = os.path.dirname(rf.rstrip("/")), os.path.basename(rf.rstrip("/"))
            sup = []
            for d in [name] + sorted(x for x in os.listdir(root) if x.startswith(name + "-tp") and x != self.run.id):
                src = RunDir(root, d)
                if os.path.exists(src.p(unit, "manifest.json")):
                    prev = [a.get("attempt") for a in src.attempts(unit)]
                    if prev:
                        sup.append({"run": src.id, "unit": unit, "attempts": prev, "label": "superseded"})
            if sup:
                info["supersedes"] = sup[0] if len(sup) == 1 else {"runs": sup, "label": "superseded"}
        ad = self.run.new_attempt(unit, info)
        budget, limit = self.unit_budget(step)
        from .unitplan import planned_s
        with self.lock:
            self.running[unit] = {"started": now_iso(), "t0": time.time(), "budget_s": budget, "step": step.key,
                                  "rq": None,
                                  # The worst case of the unit's plan (a hold's levels), for its ETA
                                  "planned_s": planned_s(step.test.type, step.test.params,
                                                         float(self.env.get("time_scale", 1.0)))}
        clk = env["_clock"]
        systems = list(step.systems) if system == "both" else [system]
        man = {"unit": unit, "test": step.test.id, "type": step.test.type, "phase": step.test.phase,
               "round": step.round, "system": system, "client": client, "step": step.key, "prereq": step.prereq,
               "queries": step.queries, "params": step.test.params, "targets": env["targets"],
               "t_start_ns": clk.now_ns(), "wall_start_ns": int(clk.wall_s() * 1e9), "started": now_iso()}
        pf = getattr(self, "_prefilter", None)
        if pf and system in ("os", "both"):
            from . import oslayout
            eff = None
            if step.test.type != "ingest":      # D-316: the value in effect, read back before the unit
                try:
                    eff = oslayout.in_effect(pf["env"])
                except Exception as e:  # noqa: BLE001  recorded; the unit runs
                    eff = {"readable": False, "error": "%s: %s" % (type(e).__name__, str(e)[:300])}
            man["os_query_settings"] = oslayout.unit_record(pf["enter"], eff)      # D-299, D-316
        write_json(os.path.join(ad, "manifest.json"), man)
        self.run.event("unit_start", unit=unit, attempt_dir=ad)
        rq = Requests(client, spill_dir=os.path.join(ad, "requests.parts"),
                      spill_rows=int(self.env.get("spill_rows", 100_000)))
        live = UnitLive(rq, clk, ad)
        result, status, err = {}, "done", None
        host = remote.remote_host(self.env, client) if system != "both" else None
        with self.lock:
            self.running[unit].update(live=live, remote_host=host, ad=ad)
        remote_n = 0
        tels = []
        try:
            for s in systems:
                for gate in self.hooks.get("before", []):
                    self._hook(gate, s, "before", env, ad, system == "both")
            self._setup_capture(step, systems, "before", env, ad)        # D-269, read-only, never raises
            # a scaling unit (TC-SCL-01) loads its own targets inside the unit: its driver runs G-19 after that load
            for s in systems:
                if is_ch(s) and step.test.type != "scaling":
                    # G-19 (D-88) on the schema's own texts and tables, raises on no use
                    textidx.require(env, self.plan, self.cat, step, step.round, ad, system=s)
            # one collector set per unit: a joint unit gets one telemetry for both systems (two would share and
            # overwrite the same telemetry files)
            for s in (["both"] if system == "both" else systems):
                t = backends.make_telemetry(env, s)
                t.start(env, ad)
                tels.append(t)
            if host:
                out = bounded(lambda: remote.exec_unit(self.env, host, self.run.root, self.run.id, step.key, unit,
                                                       system, ad, timeout_s=(limit + 60) if limit else 6 * 3600),
                              limit, budget)
                result, remote_n = out.get("result") or {}, int(out.get("requests") or 0)
                man["executed_on"] = host
                if out.get("failed"):
                    status, err = "failed", result.get("error")
            else:
                ctx = UnitCtx(run=self.run, plan=self.plan, cat=self.cat, env=env, step=step, system=system,
                              unit=unit, ad=ad, clock=clk, rq=rq, client=client, live=live)
                with self.lock:
                    self.running[unit]["rq"] = rq
                if getattr(self, "progress_writer", None) is None:
                    # A unit run without a progress writer (`obench rerun`) writes its own live counters to
                    # <attempt>/live.json, which the engine reads while the job is `rerunning`
                    with LiveWriter(live, os.path.join(ad, "live.json")):
                        result = bounded(lambda: get_executor(step.test.type)(ctx) or {}, limit, budget)
                else:
                    result = bounded(lambda: get_executor(step.test.type)(ctx) or {}, limit, budget)
        except Exception as e:  # noqa: BLE001  a failed unit is recorded, never fatal to the conductor
            status, err = "failed", "%s: %s" % (type(e).__name__, e)
            result = {"status": "error", "error": err, "traceback": traceback.format_exc()[-4000:]}
        finally:
            for t in tels:
                try:
                    t.stop()
                except Exception as e:  # noqa: BLE001
                    result.setdefault("telemetry_errors", []).append(str(e))
            for s in systems:
                for gate in self.hooks.get("after", []):
                    try:
                        self._hook(gate, s, "after", env, ad, system == "both")
                    except Exception as e:  # noqa: BLE001
                        result.setdefault("hook_errors", []).append("%s: %s" % (gate, e))
            self._setup_capture(step, systems, "after", env, ad)         # D-269
            if not host or not os.path.exists(os.path.join(ad, "requests.parquet")):
                rq.write(os.path.join(ad, "requests.parquet"), clock=clk)
            if step.test.type in saturation.SAT_TYPES and isinstance(result, dict) and system in SYSTEMS:
                try:
                    result = saturation.annotate(ad, system, result)        # D-75, after the unit's telemetry
                except Exception as e:  # noqa: BLE001  evidence is added when it can be; the unit stands
                    result["saturation_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
            man.update(t_end_ns=clk.now_ns(), wall_end_ns=int(clk.wall_s() * 1e9), ended=now_iso(),
                       requests=remote_n if host else rq.n_rows)
            write_json(os.path.join(ad, "manifest.json"), man)
            write_json(os.path.join(ad, "result.json"), result)
        if step.test.type == "ingest" and status == "done" and isinstance(result, dict):
            # time to settled: watched in the background while the next unit's G-04 waits for merges (never blocks)
            from .drivers.ingest import start_settle_watch
            try:
                th = start_settle_watch(env, system, ad, result)
            except Exception as e:  # noqa: BLE001  the unit stands; the reading is missing
                th = None
                result["settle_watch_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
                write_json(os.path.join(ad, "result.json"), result)
            if th is not None:
                self.settle_watchers.append(th)
        gl = gates_mod.evaluate(ad, man, self.run.state())
        from . import memtrim
        memtrim.release()                 # The gates' and the unit's records are returned to the OS
        write_json(os.path.join(ad, "gates.json"), gl)
        blocking = gates_mod.blocking_failures(gl)
        rs = result.get("status")
        sat_fail = []
        if status == "done":
            if rs == "skipped":
                status = "skipped"
            elif rs in ("error", "fail", "blocked") or blocking:
                status = "invalid"
        if status in ("done", "invalid") and system in SYSTEMS and self.plan.doc.get("require_saturation", True):
            sat_fail = saturation.d77_failures(step.test.type, result)     # D-77: not saturated = FAIL
            if sat_fail:
                status, err = "failed", "D-77 not saturated: " + "; ".join(sat_fail)[:1500]
                result["d77"] = {"failed": True, "reasons": sat_fail}
                write_json(os.path.join(ad, "result.json"), result)
        # H-32: a knee search that found no rate meeting the target (D-79: a query of the mix alone is slower than
        # the target) is the test's result, recorded and reported like a D-77 failure, not an infrastructure fault
        knee_fail = bool(status == "invalid" and rs == "fail" and not blocking and isinstance(result, dict)
                         and knee_search_failed(result))
        # D-388: a storage reading that failed only because a target had not settled is measured again later
        unsettled = bool(status == "invalid" and rs == "fail" and not blocking and isinstance(result, dict)
                         and step.test.type == "storage" and result.get("unsettled_only"))
        stop = load_stop_of(ad) if step.test.type == "ingest" and status in ("failed", "invalid") else None
        self.run.finish_attempt(unit, status, gates_failed=blocking, error=err, result_status=rs,
                                **({"saturation_failed": True} if sat_fail else {}),
                                **({"knee_failed": True} if knee_fail else {}),
                                **({"storage_unsettled": True} if unsettled else {}),
                                **({"load_stop": stop} if stop else {}))
        with self.lock:
            self.running.pop(unit, None)
        self.run.event("unit_end", unit=unit, status=status, gates_failed=blocking)
        return {"unit": unit, "status": status, "gates_failed": blocking, "result_status": rs, "error": err,
                "saturation_failed": bool(sat_fail), "knee_failed": knee_fail, "storage_unsettled": unsettled,
                **({"load_stop": stop} if stop else {})}

    def execute_here(self, step, system: str, unit: str, ad: str) -> dict:
        """Executor part of a unit, run on this host for a conductor on another host (obench.remote)."""
        env = self.lane_env(system, step.round)
        client = client_for(self.env, step.round, system)
        rq = Requests(client, spill_dir=os.path.join(ad, "requests.parts"),
                      spill_rows=int(self.env.get("spill_rows", 100_000)))
        failed = False
        live = UnitLive(rq, env["_clock"], ad)
        try:
            ctx = UnitCtx(run=self.run, plan=self.plan, cat=self.cat, env=env, step=step, system=system, unit=unit,
                          ad=ad, clock=env["_clock"], rq=rq, client=client, live=live)
            with LiveWriter(live, os.path.join(ad, "live.json")):      # read by the conductor's progress writer
                result = get_executor(step.test.type)(ctx) or {}
        except Exception as e:  # noqa: BLE001
            failed = True
            result = {"status": "error", "error": "%s: %s" % (type(e).__name__, e),
                      "traceback": traceback.format_exc()[-4000:]}
        rq.write(os.path.join(ad, "requests.parquet"), clock=env["_clock"])
        write_json(os.path.join(ad, "result.json"), result)
        return {"result": result, "requests": rq.n_rows, "failed": failed}

    def run_step(self, step, only=None) -> list:
        """The step's units (joint: one unit for all systems). `only`: run just these units of the step (a resumed
        step whose other units already ended done, D-112). With `parallel_systems`, each engine runs its units in a
        lane of its own: OS-OPT beside ClickHouse, and the two ClickHouse schemas one after the other (they share
        the nodes, so they never run at the same time)."""
        if step.joint:
            return [self.run_unit(step, "both", step.units()[0])]
        pairs = [(s, u) for s, u in zip(step.systems, step.units()) if only is None or u in only]
        stopped = []            # D-195: the first unit of an ingest step whose load stopped unresolved

        def one(s, u):
            if stopped:
                return self.not_run(step, u, stopped[0])
            r = self.run_unit(step, s, u)
            if r.get("load_stop") and not stopped:
                stopped.append(r)
            return r
        if self.plan.doc.get("parallel_systems") and len(pairs) > 1 and not step.test.params.get("exclusive"):
            out = [None] * len(pairs)
            lanes = {}
            for k, (s, u) in enumerate(pairs):
                lanes.setdefault(engine(s), []).append((k, s, u))

            def go(lane):
                for k, s, u in lane:
                    out[k] = one(s, u)
            ths = [threading.Thread(target=go, args=(lane,)) for lane in lanes.values()]
            for t in ths:
                t.start()
            for t in ths:
                t.join()
            return out
        return [one(s, u) for s, u in pairs]

    def not_run(self, step, unit: str, by: dict) -> dict:
        """D-195: a unit of an ingest step that is not run because an earlier unit's load stopped on an outcome no
        client could resolve (the run halts after the step): no attempt, not counted as failed."""
        why = "not run: the load of %s stopped (%s)" % (by["unit"], by["load_stop"]["text"])
        self.run.event("unit_not_run", unit=unit, step=step.key, reason=why[:600])
        return {"unit": unit, "status": "not_run", "gates_failed": [], "result_status": None, "error": None,
                "saturation_failed": False, "knee_failed": False, "reason": why[:600]}

    # ---------------------------------------------------------------- archive
    def archive(self, st, key):
        arch = self.env.get("archive") or {}
        cmd = arch.get("command")
        if not cmd:
            return
        # every file with its SHA-256; a file whose size and mtime did not change since the last check (or since
        # the archive command's own pass, .archive-state.json) is not read again
        from .archive import cached_digest, read_state
        prev = read_state(self.run.path)
        files = []
        for root, _d, fs in os.walk(self.run.path):
            for f in fs:
                p = os.path.join(root, f)
                if f.endswith(".tmp") or f == "ARCHIVE-CHECK.json":
                    continue
                rel = os.path.relpath(p, self.run.path)
                if rel == STATE_LOCK:
                    continue
                n, sha = cached_digest(p, rel, self.digests, prev)
                files.append({"path": rel, "bytes": n, "sha256": sha})
        argv = [a.format(run_dir=self.run.path, run_id=self.run.id) for a in shlex.split(cmd)]
        try:
            pr = subprocess.run(argv, capture_output=True, text=True, timeout=float(arch.get("timeout_s", 900)))
            ok, detail = pr.returncode == 0, (pr.stderr or pr.stdout)[-500:]
        except Exception as e:  # noqa: BLE001
            ok, detail = False, str(e)
        st["archive"][key] = {"ok": ok, "detail": detail, "files": len(files), "at": now_iso()}
        write_json(self.run.p("ARCHIVE-CHECK.json"), {"ok": ok, "step": key, "files": files, "command": argv[0],
                                                      "detail": detail, "at": now_iso()})

    def join_watchers(self):
        """Wait for the settle watches of finished load units (each bounded by the G-04 settle limit; finished long
        before in a round): they write settle.json and time_to_settled_s, and die with the process otherwise."""
        while self.settle_watchers:
            self.settle_watchers.pop(0).join(timeout=float(self.env.get("health_settle_s", 600)) + 120)

    # ---------------------------------------------------------------- main loop
    def execute(self, steps, resume=False, report=True) -> dict:
        try:
            return self._execute(steps, resume, report)
        finally:
            self.join_watchers()            # every exit, also a halt or STOP right after a load unit

    def prefilter_enter(self, steps) -> dict | None:
        """D-345: before the first unit, the shard pre-filter threshold in effect on the domain and its source, read
        only (oslayout.prefilter_enter); the record goes to os-query-settings.json and into every OS-OPT unit's
        manifest, and D-316 reads the value again before each timed OS-OPT unit."""
        from . import oslayout
        rounds = sorted({s.round for s in steps if "os" in (getattr(s, "systems", None) or ())})
        if self.env.get("kind") == "fake" or not rounds:
            return None
        env = self.lane_env("os", rounds[0])
        try:
            rec = oslayout.prefilter_enter(env)
        except Exception as e:  # noqa: BLE001  recorded; the units record that the setting was not readable
            rec = {"layout": oslayout.of(env), "setting": oslayout.PREFILTER, "status": "not readable",
                   "effective": None, "source": None, "error": "%s: %s" % (type(e).__name__, str(e)[:300])}
        self._prefilter = {"env": env, "enter": rec}
        doc = read_json(self.run.p(oslayout.RECORD), {}) or {}
        doc.setdefault("enter", []).append(rec)
        write_json(self.run.p(oslayout.RECORD), doc)
        self.run.event("os_query_settings", status=rec.get("status"), effective=rec.get("effective"),
                       source=rec.get("source"))
        return rec

    def caches_steps(self, steps):
        """D-317: the steps the first of which reads both systems' caches, or None: the fake backend, or a run that
        has its caches.json already. D-365: a capture that halted a W2 run (`w2_refused`) is read again."""
        if self.env.get("kind") == "fake":
            return None
        if os.path.exists(self.run.p(CACHES_FILE)) and not (read_json(self.run.p(CACHES_FILE), {}) or {}).get(
                "w2_refused"):
            return None
        return prefilter_steps(steps)

    def caches_before(self, step) -> str | None:
        """D-317: the caches of both systems (obench.caches), read once, before the first OS-OPT step after the logs
        load; caches.json. D-365: in a W2 run, the reason to halt before the step when a cache that could answer a
        repeated W01-W19 text is on (caches.w2_problems), else None."""
        at = getattr(self, "_caches_at", None)
        if not at or step.key not in at:
            return None
        self._caches_at = None
        from . import caches
        rnd = step.round
        rec = caches.capture(self.lane_env("os", rnd), self.lane_env("cs", rnd))
        rec["before_step"] = step.key
        bad = caches.w2_problems(rec) if self.env.get("workload") == "w2" else []
        if bad:
            rec["w2_refused"] = bad
        write_json(self.run.p(caches.FILE), rec)
        self.run.event("caches", problems=caches.os_problems(rec)[:5], **({"w2_refused": bad} if bad else {}))
        if bad:
            return ("D-365: a W2 round repeats its W01-W19 texts, so no result or filter cache may be on: "
                    + "; ".join(bad))
        return None

    def _execute(self, steps, resume, report) -> dict:
        st = self.run.state() if resume else {}
        if not st:
            self.write_header(steps)
            st = self.init_state(steps)
            problems = self.preflight(steps)
            if problems:
                st.update(state="preflight_failed", halted={"reason": "; ".join(problems)})
                self.run.save_state(st)
                return st
        else:
            self.run.clear_stop()
            st["halted"] = None
            recount(self.run, st)
        self.run.save_state(st)
        by_key = {s.key: s for s in steps}
        why = (self.settings_problem(steps) or self.caches_convert(st, by_key) or self.reuse_problem(st, by_key)
               or self.data_problem(st, by_key))
        if why:
            st.update(state="preflight_failed", halted={"reason": why, "at": now_iso()})
            self.run.save_state(st)
            self.run.event("halt", state="preflight_failed", reason=why)
            return st
        self.prefilter_enter(steps)
        self._caches_at = self.caches_steps(steps)
        for rec in st["steps"]:
            if rec["status"] in ("done", "skipped", "invalid"):
                continue
            step = by_key.get(rec["key"])
            if step is None:
                rec["status"] = "missing"
                continue
            if self.run.stop_requested():
                st.update(state="halted", halted={"reason": "STOP file", "before": rec["key"], "at": now_iso()})
                self.run.save_state(st)
                return st
            why = self.caches_before(step)         # D-317: both systems' caches, read once at the same point
            if why:                                # D-365: a W2 round with a cache on stops before its step
                st.update(state="preflight_failed", halted={"reason": why, "before": rec["key"], "at": now_iso()})
                self.run.save_state(st)
                self.run.event("halt", state="preflight_failed", reason=why)
                return st
            # D-112: a step interrupted mid-way (its record still `running`: the conductor was killed inside it)
            # keeps the units whose latest attempt ended `done` (in the step or in an `obench rerun` since); only the
            # other units run again, and a step with every unit done is closed with those results
            kept = finished_units(self.run, rec.get("units") or []) if resume and rec["status"] == "running" else {}
            note_lost_settle(self.run, kept)       # a kept unit's settle watch died with the killed conductor
            units = rec.get("units") or []
            st["state"] = STATE_OF_PHASE.get(step.test.phase, "measuring")
            st["current"] = rec["key"]
            if kept and all(u in kept for u in units):
                res = [kept[u] for u in units]
                rec.update(resumed_from_attempts=sorted(kept))
                self.run.event("step_closed", step=rec["key"], units=sorted(kept),
                               reason="every unit's latest attempt ended done")
            else:
                rec.update(status="running", started=now_iso(), **({"resumed_from_attempts": sorted(kept)}
                                                                   if kept else {}))
                self.run.save_state(st)
                self.run.event("step_start", step=rec["key"], state=st["state"],
                               **({"kept": sorted(kept)} if kept else {}))
                if kept:
                    new = {r["unit"]: r for r in self.run_step(step, only=[u for u in units if u not in kept])}
                    res = [kept.get(u) or new[u] for u in units if u in kept or u in new]
                else:
                    res = self.run_step(step)
            rec.update(units_result=res, ended=now_iso())
            statuses = {r["status"] for r in res}
            rec["status"] = "done" if statuses <= {"done"} else ("skipped" if statuses <= {"skipped", "done"}
                                                                  else "invalid")
            # a D-77 failure (a throughput test that did not saturate the system) is a result of the test, recorded
            # and reported; it does not count toward the halt rule, which stops a run for infrastructure faults,
            # unless a blocking gate of the unit failed too (is_test_result)
            bad = [r for r in res if r["status"] in ("failed", "invalid") and not is_test_result(r)]
            st.setdefault("not_counted", []).extend(
                r["unit"] for r in res if r["status"] in ("failed", "invalid") and r not in bad)
            st["failed_units"] += len(bad)
            self.archive(st, rec["key"])
            self.run.save_state(st)
            halt = self._halt_reason(step, res, st)
            if halt:
                st.update(state=halt[0], halted={"reason": halt[1], "step": rec["key"], "at": now_iso(),
                                                 **(halt[2] if len(halt) > 2 else {})})
                self.run.save_state(st)
                self.run.event("halt", state=halt[0], reason=halt[1])
                return st
        st["state"] = "reporting"
        st.pop("current", None)
        self.run.save_state(st)
        self.join_watchers()                  # the report shows the settle readings
        if report:
            from .report import build as report_build
            st["state"] = "reported"          # the report states the run as complete; archiving follows
            self.run.save_state(st)
            try:
                st["report"] = report_build.build(self.run.path)
            except Exception as e:  # noqa: BLE001
                st["report_error"] = "%s: %s" % (type(e).__name__, e)
                st["report_traceback"] = traceback.format_exc()[-3000:]
                self.run.event("report_failed", error=st["report_error"])
            self.run.save_state(st)           # the final archive carries the report outcome
        self.archive(st, "final")
        fin = st["archive"].get("final")
        st["state"] = "archived" if fin and fin.get("ok") else "reported"
        self.run.save_state(st)
        self.run.event("finished", state=st["state"])
        return st

    def _halt_reason(self, step, res, st):
        failed_gates = {g for r in res for g in (r.get("gates_failed") or [])}
        if step.test.type == "qualify" and any(r["status"] in ("invalid", "failed") for r in res):
            return "qual_failed", "%s did not pass" % step.test.id
        if step.test.type == "compat" and any(r.get("result_status") == "blocked" for r in res):
            return "compat_blocked", "a blocking compat gate failed (G-01 or G-11)"
        stop = next((r for r in res if r.get("load_stop")), None) if step.test.type == "ingest" else None
        if stop:                # D-195: the load stopped unresolved; the step's other units were not run
            return "blocked_answers", stop["load_stop"]["text"], {
                "load_stop": dict(stop["load_stop"], unit=stop["unit"]),
                "not_run": [r["unit"] for r in res if r.get("status") == "not_run"]}
        if step.test.type == "ingest" and ("G-03" in failed_gates or any(r.get("result_status") == "fail" for r in res)):
            return "blocked_answers", "row identity (G-03) failed after the load"
        if step.test.type == "ingest" and "G-22" in failed_gates:
            return "blocked_answers", "an OS-OPT index mapping does not follow its schema file after the load (G-22)"
        if "G-01" in failed_gates:
            return "halted", "engine or service software version changed (G-01)"
        if st["failed_units"] >= self.plan.halt_failed_units:
            return "halted", "%d failed units" % st["failed_units"]
        return None


def load_stop_of(ad: str) -> dict | None:
    """D-195: the load stop an ingest unit's attempt recorded (load-errors.json, written by drivers.ingest), or
    None."""
    ls = (read_json(os.path.join(ad, "load-errors.json"), {}) or {}).get("load_stop")
    return ls if isinstance(ls, dict) and ls.get("text") else None


def knee_search_failed(result: dict) -> bool:
    """A D-79 knee search that found no rate meeting the target (H-32)."""
    return str(result.get("fail") or "").startswith("D-79 knee search")


def is_test_result(att: dict) -> bool:
    """A failed or invalid unit (a unit result or an attempt record) that is a result of the test, not a fault of the
    run: a D-77 failure (the system was not saturated), a D-79 knee search without a knee or, D-388, a storage reading
    taken before a target settled (measured again with `obench campaign rerun`), with no blocking gate failed. A blocking gate failure (G-04, G-06, G-07, G-10, ...) is a fault of the run even when the unit also
    failed D-77, so the halt rule counts it."""
    return bool((att.get("saturation_failed") or att.get("knee_failed") or att.get("storage_unsettled"))
                and not att.get("gates_failed"))


def recount(run, st: dict) -> None:
    """failed_units and not_counted of a run's state from the current attempts: a unit fixed by `obench rerun` no
    longer counts; results of a test (D-77, knee search without a knee) are listed apart."""
    cur, apart = 0, []
    for rec in st.get("steps", []):
        for u in rec.get("units", []):
            at = run.attempts(u)
            if at and at[-1].get("status") in ("failed", "invalid") and not counted_out(at[-1], run, u):
                cur += 1
            elif at and at[-1].get("status") in ("failed", "invalid"):
                apart.append(u)
    st["failed_units"] = cur
    st["not_counted"] = apart


def counted_out(att: dict, run=None, unit: str | None = None) -> bool:
    """A failed or invalid attempt that the halt rule does not count (is_test_result; a knee search without a knee is
    also read from the attempt's result for an attempt recorded before the flag existed)."""
    if is_test_result(att):
        return True
    if run is None or unit is None or att.get("result_status") != "fail" or att.get("gates_failed"):
        return False
    return knee_search_failed(read_json(run.p(unit, "a%s" % att.get("attempt"), "result.json")) or {})


def unit_result_of(att: dict, unit: str) -> dict:
    """A step's unit result (the shape run_unit returns) from a finished attempt record."""
    return {"unit": unit, "status": att.get("status"), "gates_failed": att.get("gates_failed") or [],
            "result_status": att.get("result_status"), "error": att.get("error"),
            "saturation_failed": bool(att.get("saturation_failed")), "knee_failed": bool(att.get("knee_failed")),
            "storage_unsettled": bool(att.get("storage_unsettled")), "attempt": att.get("attempt")}


def _ended_in_events(run) -> dict:
    """unit -> (attempt directory name of its last `unit_start`, status of the `unit_end` after it or None). A torn
    line (the conductor killed while writing it) is skipped."""
    out = {}
    try:
        with open(run.p("events.jsonl"), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return out
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        u = e.get("unit") if isinstance(e, dict) else None
        if not u:
            continue
        if e.get("kind") == "unit_start":
            out[u] = (os.path.basename(str(e.get("attempt_dir") or "").rstrip("/")), None)
        elif e.get("kind") == "unit_end" and u in out:
            out[u] = (out[u][0], e.get("status"))
    return out


def finished_units(run, units, statuses=("done",)) -> dict:
    """D-112: unit -> unit result, for each of `units` whose latest attempt ended with one of `statuses`: the attempt
    record says so (status and end time), its result.json exists, and the run's events.jsonl has the attempt's
    `unit_start` followed by a `unit_end` with the same status. An attempt left `running` by a killed conductor, or
    one whose end was not recorded in both places, is not finished."""
    ev = _ended_in_events(run)
    out = {}
    for u in units:
        at = run.attempts(u)
        if not at:
            continue
        a = at[-1]
        name = "a%s" % a.get("attempt")
        if a.get("status") not in statuses or not a.get("ended") or not os.path.isfile(run.p(u, name, "result.json")):
            continue
        if ev.get(u) != (name, a.get("status")):
            continue
        out[u] = unit_result_of(a, u)
    return out


LOST_SETTLE = "not measured: the conductor was killed before the settle watch ended"


def note_lost_settle(run, units) -> list:
    """TC-ING-01: for each of `units` whose latest attempt started a settle watch that never wrote settle.json,
    record each target's time to settled as not measured, with the reason, in its result.json. The watch is not
    restarted: the targets have merged since, so a new watch would overstate the time. -> the units noted."""
    out = []
    for u in units or []:
        at = run.attempts(u)
        if not at:
            continue
        ad = run.p(u, "a%s" % at[-1].get("attempt"))
        res = read_json(os.path.join(ad, "result.json"), {}) or {}
        if res.get("settle_watch") != "started" or os.path.isfile(os.path.join(ad, "settle.json")):
            continue
        for v in (res.get("targets") or {}).values():
            if isinstance(v, dict) and v.get("time_to_settled_s") is None:
                v.update(time_to_settled_s=None, settled_note=LOST_SETTLE)
        res["settle_watch"] = "lost"
        write_json(os.path.join(ad, "result.json"), res)
        out.append(u)
    return out


class UnitOverBudget(RuntimeError):
    pass


def bounded(fn, limit, budget=None):
    """fn() with a hard time limit: past `limit` seconds the unit fails (UnitOverBudget) and the conductor moves on;
    the abandoned worker thread is a daemon and its results are discarded."""
    if not limit:
        return fn()
    box = {}

    def go():
        try:
            box["r"] = fn()
        except BaseException as e:  # noqa: BLE001
            box["e"] = e
    t = threading.Thread(target=go, daemon=True, name="unit")
    t.start()
    t.join(limit)
    if t.is_alive():
        raise UnitOverBudget("unit exceeded %.0f s (budget %.0f s x factor): stopped" % (limit, budget or 0))
    if "e" in box:
        raise box["e"]
    return box.get("r")


class ProgressWriter:
    """progress.json of a run (the engine/dashboard contract): written atomically every `every_s` seconds by a
    low-priority daemon thread that only reads the conductor's unit table and the request counters, never on a
    request or timer path. Unknown values are null."""

    def __init__(self, cond, every_s: float = 10.0, memguard=None):
        from .memguard import MemGuard
        self.c, self.every = cond, every_s
        self.ev = threading.Event()
        self.th = threading.Thread(target=self.loop, daemon=True, name="progress")
        # D-110: the conductor's own memory, sampled at each write (every 10 s)
        self.mem = memguard or MemGuard((getattr(cond, "env", None) or {}).get("memory_guard_fraction"))

    def start(self):
        self.th.start()

    def stop(self):
        self.ev.set()
        self.th.join(timeout=5)
        self.write()

    def loop(self):
        try:
            os.nice(5)        # Linux: lowers this thread only (nice is per task)
        except OSError:
            pass
        while not self.ev.wait(self.every):
            try:
                self.write()
            except Exception:  # noqa: BLE001  progress is best effort, never fatal
                pass

    def doc(self) -> dict:
        st = read_json(self.c.run.p("state.json"), {}) or {}
        with self.c.lock:
            run = {u: dict(v) for u, v in self.c.running.items()}
        unit = sorted(run, key=lambda u: run[u]["t0"])[0] if run else None
        cur = run.get(unit) or {}
        counters = self.counters(cur)
        mem = self.memory()
        counters["conductor_rss_mb"] = (mem or {}).get("rss_mb")
        counters["mem_available_mb"] = (mem or {}).get("mem_available_mb")
        eta = basis = None
        if cur.get("budget_s"):
            eta = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cur["t0"] + cur["budget_s"]))
            basis = "unit budget from its start"
        elif cur.get("planned_s"):
            # A hold's levels are known when it starts (its requests_planned grows level by level)
            eta = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cur["t0"] + cur["planned_s"]))
            basis = "worst case of the unit's plan from its start (%.0f s)" % cur["planned_s"]
        return {"schema": "obench-progress/1", "run": self.c.run.id, "written_at": now_iso(),
                "conductor_pid": os.getpid(), "state": st.get("state"), "step": st.get("current"), "unit": unit,
                "units_running": sorted(run), "unit_started_at": cur.get("started"), "phase_detail": None,
                "counters": counters, "counters_source": cur.get("_source"),
                "targets": [], "budget_s": cur.get("budget_s"), "eta_unit_at": eta,
                "eta_basis": basis, "interim": True, "memory": mem}

    def memory(self) -> dict | None:
        """D-110: one reading of the memory guard; a crossing of its limit is logged as a `memory_warning` event."""
        try:
            w = self.mem.sample()
            if w:
                self.c.run.event("memory_warning", rss_mb=w["rss_mb"], mem_total_mb=w["mem_total_mb"],
                                 mem_available_mb=w["mem_available_mb"], rss_fraction=w["rss_fraction"],
                                 limit_fraction=w["limit_fraction"])
            return self.mem.snapshot()
        except Exception:  # noqa: BLE001  the guard is best effort, never fatal
            return None

    def counters(self, cur: dict) -> dict:
        """The running unit's live counters: its UnitLive here, or the live.json its executor writes on the other
        client (one ssh read per write)."""
        from .unitlive import empty
        host, ad = cur.get("remote_host"), cur.get("ad")
        if host and ad:
            cur["_source"] = "remote %s" % host
            try:
                user = (self.c.env.get("ssh") or {}).get("user", "ubuntu")
                r = subprocess.run(["ssh", *remote._ssh_opts(self.c.env), "%s@%s" % (user, host),
                                    "cat %s/live.json" % shlex.quote(ad)], capture_output=True, text=True, timeout=8)
                d = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
                return {k: d.get(k) for k in empty()}
            except Exception:  # noqa: BLE001
                return empty()
        lv = cur.get("live")
        if lv is None:
            return empty()
        cur["_source"] = "local"
        try:
            return lv.snapshot()
        except Exception:  # noqa: BLE001  progress is best effort
            return empty()

    def write(self):
        if not os.path.isdir(self.c.run.path):
            return
        write_json(self.c.run.p("progress.json"), self.doc())


def run(plan, cat, env, sel: Selection, runs_dir: str, run_id: str | None = None, resume: bool = False,
        report: bool = True) -> dict:
    run_id = run_id or env.get("run_id") or new_run_id()
    rd = RunDir(runs_dir, run_id)
    if rd.exists() and not resume:
        raise FileExistsError("run %s exists; use --resume or a new --run-id" % run_id)
    os.makedirs(rd.path, exist_ok=True)
    if resume and rd.exists():
        info = read_json(rd.p("run.json"), {})
        sel = Selection(**info.get("selection", sel.__dict__))
    if sel.tier:
        plan.tier = sel.tier
    c = Conductor(plan, cat, env, rd, sel)
    pw = ProgressWriter(c)
    c.progress_writer = pw                   # the units' live counters reach progress.json through it
    pw.start()
    try:
        st = c.execute(build_steps(plan, sel), resume=resume and rd.exists(), report=report)
    finally:
        pw.stop()
    return {"run_id": run_id, "state": st["state"], "path": rd.path, "halted": st.get("halted")}


# D-437: the load settings a rerun may override, for that rerun's own load only, with their checks: the OpenSearch
# bulk re-send cap per client (D-176's rule otherwise). The override goes into the load's env and so into the load
# result's loader_setting, and into the unit attempt's record.
LOADER_OVERRIDE = {"os_bulk_resend_cap": lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 10000}


def check_loader_override(ov) -> dict:
    if not isinstance(ov, dict) or not ov:
        raise ValueError("loader override must be a non-empty JSON object")
    bad = [k for k, v in ov.items() if k not in LOADER_OVERRIDE or not LOADER_OVERRIDE[k](v)]
    if bad:
        raise ValueError("loader override: not allowed or out of range: %s (allowed: %s)" % (
            ", ".join(sorted(bad)), ", ".join(sorted(LOADER_OVERRIDE))))
    return dict(ov)


def rerun(runs_dir: str, run_id: str, unit: str, env: dict | None = None, reason: str | None = None,
          loader_override: dict | None = None) -> dict:
    """New attempt of one unit (the old attempt stays); gates are re-evaluated and the report rebuilt. With `reason`
    the attempts before the new one are labelled superseded (kept in the run folder and the archive). The run's state
    is updated under a file lock, so reruns of the two systems' units can run at the same time. The run folder is
    archived again when the env has an archive command."""
    from . import catalog as catalog_mod, plan as plan_mod
    from .cli import executor_types, load_env
    rd = RunDir(runs_dir, run_id)
    info = read_json(rd.p("run.json"))
    if not info:
        raise FileNotFoundError("run %s not found under %s" % (run_id, runs_dir))
    cat = catalog_mod.load_for(plan_mod.workload_of(info["plan"]))     # D-308
    plan = plan_mod.load(info["plan"], cat, executor_types())
    if env is None:
        env = load_env(info.get("env_path")) if info.get("env_path") else load_env("fake")
    if info.get("results_from") and not env.get("results_from"):
        # A post-plan run reads the round's own results (D-71); its rerun needs the same source
        env = dict(env, results_from=os.path.join(runs_dir, info["results_from"]))
    if loader_override is not None:                                  # D-437
        loader_override = check_loader_override(loader_override)
        env = dict(env, loader=dict(env.get("loader") or {}, **loader_override))
    sel = Selection(**info.get("selection", {}))
    sel.reuse_load = True
    if sel.tier:
        plan.tier = sel.tier
    target = None
    for s in build_steps(plan, Selection(**dict(info.get("selection", {}), reuse_load=False))):
        if unit in s.units():
            target = s
    if target is None:
        raise KeyError("unit %s is not part of run %s" % (unit, run_id))
    if reason:
        um = rd.unit_manifest(unit)
        for a in um["attempts"]:
            a.setdefault("superseded", {"label": "superseded", "reason": str(reason)[:300], "at": now_iso()})
        write_json(rd.p(unit, "manifest.json"), um)
    c = Conductor(plan, cat, env, rd, sel)
    system = unit.rsplit("-", 1)[1]
    if target.test.phase in NEEDS_DATA and system in ("os", "both") and "os" in target.systems:
        why = c.reuse_problem({}, {}, rounds=[target.round])        # D-249: the rerun reads the loaded indexes
        if why:
            raise RuntimeError(why)
    r = c.run_unit(target, system, unit)
    c.join_watchers()                       # outside the state lock: the other system's rerun is not held up
    if loader_override:                     # D-437: the attempt records the override it ran with
        um = rd.unit_manifest(unit)
        if um.get("attempts"):
            um["attempts"][-1]["loader_override"] = loader_override
            write_json(rd.p(unit, "manifest.json"), um)
    with rd.state_lock():
        st = rd.state()
        for rec in st.get("steps", []):
            if unit in rec.get("units", []):
                rec.setdefault("reruns", []).append({"unit": unit, "status": r["status"], "at": now_iso(),
                                                     **({"reason": str(reason)[:300]} if reason else {})})
                res = [x for x in (rec.get("units_result") or []) if x.get("unit") != unit] + [r]
                # D-112: a step interrupted mid-way has no units_result; its other units' latest attempts that ended
                # done complete it, so a passing rerun of the last open unit closes the step and a resume skips it
                # (a unit that did not end done keeps the step open: the resume runs that unit again)
                have = {x.get("unit") for x in res}
                more = finished_units(rd, [u for u in rec.get("units", []) if u not in have])
                note_lost_settle(rd, more)
                res += [more[u] for u in rec.get("units", []) if u in more]
                order = {u: k for k, u in enumerate(rec.get("units", []))}
                res.sort(key=lambda x: order.get(x.get("unit"), len(order)))
                rec["units_result"] = res
                sts = {x["status"] for x in res}
                if len(res) >= len(rec.get("units", [])):
                    rec["status"] = "done" if sts <= {"done"} else ("skipped" if sts <= {"skipped", "done"} else
                                                                    "invalid")
                    rec.setdefault("ended", now_iso())
        if st.get("steps"):
            recount(rd, st)                 # the halt counter and not_counted follow the new attempt
        rd.save_state(st)
        try:
            from .report import build as report_build
            report_build.build(rd.path)
        except Exception as e:  # noqa: BLE001
            r["report_error"] = str(e)
        st.setdefault("archive", {})
        c.archive(st, "rerun-" + unit)
        rd.save_state(st)
    return r
