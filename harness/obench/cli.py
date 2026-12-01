# SPDX-License-Identifier: Apache-2.0
"""`obench` command line.

    obench run --plan P --env fake|env.json [--only TC-..,..] [--query ID,..] [--system os|ch] [--round N]
               [--round-index N] [--tier XS|S|M|L] [--reuse-load] [--results-from RUN] [--run-id ID] [--runs DIR]
               [--dry-run [--out DIR]] [--resume] [--include-optional] [--no-report]
    obench rerun <run-id> <unit> [--env ..] [--runs DIR] [--reason TEXT]   new attempt of one unit; the old one is kept
    obench stop <run-id> [--runs DIR]                           STOP file: halt before the next unit
    obench report <run-id> [--runs DIR] [--out DIR]             final report + summary.md
    obench report --campaign RUN_DIR.. --out DIR [--post ..] [--val ..] [--secondary ..] [--rehearsal DIR] [--repro DIR] [--repro-post DIR] [--name N] [--rerender-rounds]   merged report
    obench report --compare REPORT.. --out DIR   comparison of campaigns (their campaign-report.json, D-189)
    obench report --summary REPORT.. --out DIR   one-page summary of one or more campaigns (D-366)
    obench report --combined CAMPAIGN.. --out DIR   combined summary from the raw unit records (D-406)
    obench report --combined CAMPAIGN.. --three-way --out DIR   the same with ClickHouse, OS-OPT and OS-GEN (D-418)
    obench report --three-system G_DIR G_GEN_DIR --out OUT   one stack's round: ClickHouse, OS-OPT and OS-GEN (D-423)
    obench report --public-copy IN OUT           repository copy of a results page, AWS identifiers masked (D-409)
    obench live <run-id> [--runs DIR]                           rebuild the live page once
    obench watch <run-id> [--runs DIR] [--s3 URI] [--interval S] [--timeout S]
    obench plan <plan> [--only ..] [--query ..] [--system ..] [--round ..]   list the steps a run would execute
    obench deploy|wait|status|extend|start|teardown|verify|pull ...  environment commands (obench.env), also as
    obench env <command> ...  (obench env software-update: a kept stack's service-software update, D-343)
    obench ingest-sweep --env E --system os|ch --grid ..        TC-ING-01 loader sweep (obench.sweep)
    obench campaign run|status|signal|plan|add ...              campaign engine (obench.campaign)
    obench experiment ...                                       pilot-style experiments (obench.experiments)
    obench targets [--profile P] [--region R] [--offline]       default targets, spec pins, newest releases (read-only)
Runs live in --runs, $OBENCH_RUNS or ~/obench-runs. Every subcommand has --help.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys

from . import catalog as catalog_mod
from . import plan as plan_mod
from . import render
from .select import Selection, build_steps

ENV_COMMANDS = ("deploy", "status", "extend", "start", "teardown", "verify", "wait", "pull", "software-update")
MODULE_COMMANDS = {"ingest-sweep": "obench.sweep", "campaign": "obench.campaign.cli", "targets": "obench.targets"}


def default_runs_dir() -> str:
    # raw run data never lives in the repository (gate G-12)
    return os.environ.get("OBENCH_RUNS") or os.path.join(os.path.expanduser("~"), "obench-runs")


def load_env(spec: str | None) -> dict:
    from .backends import fake
    if spec in (None, "fake"):
        return fake.fake_env()
    with open(spec, encoding="utf-8") as f:
        env = json.load(f)
    env["_path"] = os.path.abspath(spec)
    if env.get("kind") == "fake":
        base = fake.fake_env()
        base.update(env)
        env = base
    return env


def executor_types() -> set:
    from .drivers import EXECUTORS
    return set(EXECUTORS)


def load_plan(path: str, cat=None):
    cat = cat or catalog_mod.load_for(plan_mod.workload_of(path))     # D-308: the plan's workload
    return plan_mod.load(path, cat, executor_types()), cat


def _sel(a) -> Selection:
    return Selection.from_args(only=a.only, query=a.query, system=a.system, round_no=a.round,
                               reuse_load=getattr(a, "reuse_load", False),
                               include_optional=getattr(a, "include_optional", False),
                               round_index=getattr(a, "round_index", None), tier=getattr(a, "tier", None))


def dry_run(plan, cat, sel, env, out_dir=None, stream=sys.stdout) -> dict:
    """Render every step and every query text of the selection (both engines, every language) without AWS."""
    from .context import render_context
    steps = build_steps(plan, sel)
    lines = ["plan %s (%s, tier %s, tuning %s, %d rounds, hash %s)" % (plan.name, plan.path, plan.tier, plan.tuning,
                                                                       plan.rounds, plan.hash[:12])]
    texts = {}
    for st in steps:
        lines.append("  %-22s %-12s %-9s units=%s queries=%d%s" % (
            st.key, st.test.type, st.test.phase, ",".join(st.units()), len(st.queries), " (prerequisite)" if st.prereq else ""))
        for qid in st.queries:
            q = cat.get(qid)
            ctx = render_context(env, plan, cat, st.round)
            for (system, lang) in q.texts:
                if system not in st.systems and not st.joint:
                    continue
                for purpose in ("hot", "first_run", "cold"):
                    lit = render.literals(q, st.round, 0, purpose, ctx)
                    key = "r%d.%s.%s.%s.%s" % (st.round, qid, system, lang, purpose)
                    if key not in texts:
                        texts[key] = render.render(q, system, lang, lit)
    lines.append("%d steps, %d rendered texts" % (len(steps), len(texts)))
    stream.write("\n".join(lines) + "\n")
    if out_dir:
        os.makedirs(os.path.join(out_dir, "queries"), exist_ok=True)
        with open(os.path.join(out_dir, "plan.txt"), "w") as f:
            f.write("\n".join(lines) + "\n")
        for k, t in texts.items():
            with open(os.path.join(out_dir, "queries", k + ".txt"), "w") as f:
                f.write(t + "\n")
    return {"steps": steps, "texts": texts}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    from .rundir import raise_nofile
    raise_nofile()                      # H-33: a conductor's in-process units and its pipes share one limit
    if argv[:1] == ["env"] and argv[1:2] and argv[1] in ENV_COMMANDS:
        argv = argv[1:]                 # `obench env start ...` is `obench start ...`
    if argv and argv[0] in ENV_COMMANDS:
        try:
            envmod = importlib.import_module("obench.env")
        except ImportError:
            sys.stderr.write("obench %s: environment module obench.env is not installed\n" % argv[0])
            return 2
        return int(envmod.cli(argv[0], argv[1:]) or 0)
    if argv and argv[0] in MODULE_COMMANDS:
        return int(importlib.import_module(MODULE_COMMANDS[argv[0]]).main(argv[1:]) or 0)
    if argv and argv[0] == "report" and "--compare" in argv:      # D-189: a comparison of campaigns
        from .report.compare import main as compare_main
        return int(compare_main(argv[1:]) or 0)
    if argv and argv[0] == "report" and "--public-copy" in argv:  # D-409: the repository copy of a results page
        from .report.publiccopy import main as public_main
        return int(public_main(argv[1:]) or 0)
    if argv and argv[0] == "report" and "--combined" in argv:     # D-406: the combined summary from raw records
        from .report.combined import main as combined_main
        return int(combined_main(argv[1:]) or 0)
    if argv and argv[0] == "report" and "--three-system" in argv:  # D-423: one stack's three-system round report
        from .report.threesys import main as threesys_main
        return int(threesys_main(argv[1:]) or 0)
    if argv and argv[0] == "report" and "--summary" in argv:      # D-366: a one-page summary of campaigns
        from .report.summary import main as summary_main
        return int(summary_main(argv[1:]) or 0)
    if argv and argv[0] == "report" and "--campaign" in argv:
        cp = argparse.ArgumentParser(prog="obench report --campaign")
        cp.add_argument("--campaign", nargs="+", required=True, help="scored run directories")
        cp.add_argument("--rehearsal")
        cp.add_argument("--repro", default=None, help="the reproduction round's main run (P4, not scored)")
        cp.add_argument("--repro-post", default=None, help="the reproduction round's throughput post-plan run")
        cp.add_argument("--post", nargs="*", default=[], help="the rounds' throughput post-plan runs (D-80)")
        cp.add_argument("--val", nargs="*", default=[], help="the rounds' answer-check runs (TC-VAL-02)")
        cp.add_argument("--secondary", nargs="*", default=[], help="the rounds' secondary M-MIX runs (D-84)")
        cp.add_argument("--deviation", default=None, help="a deviation from the plan, shown first in the report")
        cp.add_argument("--name", default="campaign")
        cp.add_argument("--rerender-rounds", action="store_true",
                        help="render the round reports again from their run folders (same numbers) with this code")
        cp.add_argument("--repeat-cache-pct", type=float, default=None,
                        help="share of repeated serial texts ClickHouse's query condition cache served (its query log)")
        cp.add_argument("--repeat-cache-source", default=None, help="where that share was measured")
        cp.add_argument("--out", required=True)
        cp.add_argument("--dataset-bucket", default=None,
                        help="bucket holding the tiers' manifests, for the data section when a run has no "
                             "dataset-summary.json (env.redacted.json hides the bucket name)")
        cp.add_argument("--attempts", default=None,
                        help="JSON {conductor run: [attempt records]}: each round job's attempts from the engine's "
                             "campaign state (D-202; campreport writes it)")
        ca = cp.parse_args(argv[1:])
        if ca.dataset_bucket:
            os.environ["OBENCH_DATASET_BUCKET"] = ca.dataset_bucket
        from .report.campaign import build_campaign
        rc = {"pct": ca.repeat_cache_pct, "source": ca.repeat_cache_source} if ca.repeat_cache_pct is not None else None
        print(build_campaign(ca.campaign, ca.out, ca.rehearsal, ca.name, ca.post, ca.val, ca.secondary,
                             ca.deviation, ca.rerender_rounds, rc, repro_path=ca.repro,
                             repro_post_path=ca.repro_post, attempts_path=ca.attempts))
        return 0
    if argv and argv[0] == "experiment":
        from .experiments import main as experiment_main
        return int(experiment_main(argv[1:]) or 0)
    ap = argparse.ArgumentParser(prog="obench", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def filters(p):
        p.add_argument("--only")
        p.add_argument("--query")
        p.add_argument("--system", choices=("os", "ch", "cs"))
        p.add_argument("--round", type=int)
        p.add_argument("--round-index", type=int, help="run round N alone on a fresh stack (with its qualification)")
        p.add_argument("--tier", help="dataset tier (XS, S, M, L), overriding the plan's tier")

    p = sub.add_parser("run")
    p.add_argument("--plan", required=True)
    p.add_argument("--env", default=None)
    filters(p)
    p.add_argument("--reuse-load", action="store_true")
    p.add_argument("--results-from", help="run id whose unit results this run reads (a post-plan, D-71)")
    p.add_argument("--include-optional", action="store_true")
    p.add_argument("--run-id")
    p.add_argument("--runs", default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--out")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--no-report", action="store_true")
    p = sub.add_parser("rerun")
    p.add_argument("run_id")
    p.add_argument("unit")
    p.add_argument("--env", default=None)
    p.add_argument("--runs", default=None)
    p.add_argument("--reason", default=None, help="label the earlier attempts superseded, with this reason")
    p.add_argument("--loader-override", default=None,
                   help="D-437, D-446: JSON object of load settings for this rerun only (keys in "
                        "obench.loadoverride.LOADER_OVERRIDE)")
    for name in ("stop", "report", "live"):
        p = sub.add_parser(name)
        p.add_argument("run_id")
        p.add_argument("--runs", default=None)
        if name == "report":
            p.add_argument("--out")
    p = sub.add_parser("watch")
    p.add_argument("run_id")
    p.add_argument("--runs", default=None)
    p.add_argument("--s3")
    p.add_argument("--interval", type=float, default=60.0)
    p.add_argument("--timeout", type=float, default=0.0)
    p.add_argument("--once", action="store_true")
    p = sub.add_parser("plan")
    p.add_argument("plan")
    filters(p)
    p.add_argument("--reuse-load", action="store_true")
    p.add_argument("--include-optional", action="store_true")
    a = ap.parse_args(argv)
    runs = getattr(a, "runs", None) or default_runs_dir()

    if a.cmd == "plan":
        plan, cat = load_plan(a.plan)
        for st in build_steps(plan, _sel(a)):
            print("%-22s %-12s %-9s %s" % (st.key, st.test.type, st.test.phase, " ".join(st.units())))
        return 0
    if a.cmd == "run":
        plan, cat = load_plan(a.plan)
        env = load_env(a.env)
        if getattr(a, "results_from", None):
            env["results_from"] = os.path.join(runs, a.results_from)
        if a.dry_run:
            dry_run(plan, cat, _sel(a), env, a.out)
            return 0
        from . import conductor
        res = conductor.run(plan, cat, env, _sel(a), runs_dir=runs, run_id=a.run_id, resume=a.resume,
                            report=not a.no_report)
        print(json.dumps({"run_id": res["run_id"], "state": res["state"], "path": res["path"]}))
        return 0 if res["state"] in ("archived", "reported", "done") else 3
    if a.cmd == "rerun":
        from . import conductor
        res = conductor.rerun(runs, a.run_id, a.unit, env=load_env(a.env) if a.env else None, reason=a.reason,
                              loader_override=json.loads(a.loader_override) if a.loader_override else None)
        print(json.dumps(res))
        return 0 if res.get("status") == "done" else 3
    if a.cmd == "stop":
        from .rundir import RunDir
        RunDir(runs, a.run_id).request_stop("obench stop")
        return 0
    if a.cmd == "report":
        from .report import build as report_build
        out = report_build.build(os.path.join(runs, a.run_id), a.out)
        print(out)
        return 0
    if a.cmd == "live":
        from .live import page
        print(page.build(os.path.join(runs, a.run_id)))
        return 0
    if a.cmd == "watch":
        from . import watch
        return watch.main(os.path.join(runs, a.run_id), s3=a.s3, interval=a.interval, timeout=a.timeout, once=a.once)
    return 2


if __name__ == "__main__":
    sys.exit(main())
