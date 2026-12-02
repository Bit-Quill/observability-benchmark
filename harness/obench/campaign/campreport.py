# SPDX-License-Identifier: Apache-2.0
"""The merged campaign report, built by the engine when a campaign of rounds has ended (D-113).

Engine side (`poll`, every engine poll): when every job of the campaign is terminal (done, halted, failed_deploy,
rejected) and the campaign has round jobs, the engine starts one background report job on the controller and
records it in the campaign state as `campaign_report` {state: building|ready|failed, step, started, ended, error,
dir, built_from (every job's phase and end time it was built from), runs, sync, code, budget_s}. Events
report_started, report_ready, report_failed (an alert). A failure never blocks or undoes anything else. When the
job set changes later (a rerun that finishes, a restart that ends), `built_from` differs and the engine builds once
more; a build that failed is not retried for the same job set. The operator signal `report@<tag>` (written by
`obench campaign report`) builds again on request; `report-force@<tag>` also builds while some job is not
terminal (a partial report of what has ended).

Job side (`python -m obench.campaign.campreport TASK.json`, detached, own process group, `nice`):

1. sizing: the S3 size of every run folder it needs. When the work directory's free disk is short of that size plus
   a reserve, only the files the merged report reads are synced (READS_ONLY: no loader bodies and outputs under
   olproc/, no engine telemetry except the ClickHouse query logs of the units obench.report.readings reads); the
   state says why;
2. syncing: `aws s3 sync` of each run folder from the job's data bucket into <work>/runs/<stack run>/conductor/<run>/;
3. building: `python -m obench.cli report --campaign <rounds> --post <post-plans> [--val ..] [--repro RUN
   --repro-post RUN] --name <campaign> --out <work>/out/<dir>` from the engine's own code tree (cwd and
   interpreter), so the report never runs from another tree than the runs;
4. installing: the built directory replaces <home>/www/reports/<dir>/ in one rename, where the Mission Control
   publisher serves it (merged_dirs, REPORT_ORDER). <dir> is `<campaign>-partial` when a job ended halted or with
   failed units, else `<campaign>`.

The synced run folders are deleted afterwards, whatever the outcome (they stay in S3). Progress is in
<work>/progress.json, which the engine reads every poll; past `budget_s` the engine stops the job's process group.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback

REPORT_BUDGET_S = 3600
ROUND_KINDS = ("round", "tuned_round")      # a historical job (D-150) is in no report group
HISTORICAL = "historical"
REPRO_KINDS = ("repro",)
REPORT_TERMINAL = ("done", "halted", "failed_deploy", "rejected")      # engine.TERMINAL
# kept free beside the synced folders: the report output, the engine's logs and state, the publishers' copies. A full
# sync that left less would put the controller's own work at risk, so the job syncs only what the report reads
RESERVE_BYTES = 10 * 1024 ** 3
# aws s3 sync filters (later ones win) that keep only what obench.report reads from a run folder
READS_ONLY = (("exclude", "*/olproc/*"), ("exclude", "*/telemetry/*"),
              ("include", "*-TC-VAL-0*-both/*/telemetry/ch_query_log*"),
              ("include", "*-TC-SER-0*-ch/*/telemetry/ch_query_log*"),
              ("include", "*-TC-CAL-01-ch/*/telemetry/ch_query_log*"))
ALWAYS_EXCLUDE = (("exclude", "*/prebuilt/*"), ("exclude", "prebuilt/*"))


def _iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t if t is not None else time.time()))


def _parse(s) -> float:
    import datetime as dt
    return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()


# ------------------------------------------------------------------ engine side
def job_tier(job):
    """The tier a job reports under: `params.report_group`, else the first of `params.tiers`, else None."""
    p = job.params or {}
    return p.get("report_group") or (list(p.get("tiers") or [None])[0])


def groups(eng) -> list:
    """D-117: the report groups. A campaign whose round jobs run one tier (or name none) builds one merged report
    (group None, state `campaign_report`, dir <campaign>); a campaign of several tiers builds one per tier, each as
    soon as that tier's jobs have ended (state `campaign_reports[<tier>]`, dir <campaign>-<tier>): rounds of two
    tiers are never merged into one ratio."""
    ts = list(dict.fromkeys(job_tier(j) for j in eng.spec.jobs if j.kind in ROUND_KINDS + REPRO_KINDS))
    return ts if len(ts) > 1 else [None]


def _in(job, g) -> bool:
    return g is None or job_tier(job) == g


def get_rp(eng, g=None) -> dict:
    return (eng.state.get("campaign_report") if g is None else (eng.state.get("campaign_reports") or {}).get(g)) or {}


def set_rp(eng, g, rec) -> None:
    if g is None:
        eng.state["campaign_report"] = rec
    else:
        eng.state.setdefault("campaign_reports", {})[g] = rec


def report_jobs(eng, g=None) -> list:
    return [j for j in eng.spec.jobs if j.kind in ROUND_KINDS + REPRO_KINDS and _in(j, g)]


ADDENDUM = "addendum"


def _waiting_addendum(eng, j) -> bool:
    """D-124: an addendum that has not started (it waits for its job, its stack or an operator signal) neither holds
    a report back nor changes its job set; once it starts, the group's report waits for it and is built again."""
    return j.kind == ADDENDUM and (eng.state["jobs"].get(j.id) or {}).get("phase") in (None, "pending")


def built_from(eng, g=None) -> dict:
    """Every job's phase and end time: the job set a report is built from (a change triggers one rebuild). A
    historical job (D-150) is never part of it."""
    out = {}
    for j in eng.spec.jobs:
        if not _in(j, g) or _waiting_addendum(eng, j) or j.kind == HISTORICAL:
            continue
        js = eng.state["jobs"].get(j.id) or {}
        out[j.id] = {"phase": js.get("phase"), "ended": js.get("ended") or js.get("phase_since"),
                     "run": js.get("conductor_run")}
    return out


def all_terminal(eng, g=None) -> bool:
    return all((eng.state["jobs"].get(j.id) or {}).get("phase") in REPORT_TERMINAL for j in eng.spec.jobs
               if _in(j, g) and not _waiting_addendum(eng, j) and j.kind != HISTORICAL)


def job_runs(eng, job, js) -> dict:
    """{main, post}: the job's main conductor run and its current post-plan run (None when it has none)."""
    post = js.get("post") or {}
    main = js.get("main_conductor_run") if post.get("run") else js.get("conductor_run")
    return {"main": main or js.get("conductor_run"), "post": post.get("run") if not post.get("superseded") else None}


def failed_units(js) -> int:
    """Units of the job's main and post-plan runs that failed for a reason other than a test result: the
    conductor's halt count (`fault_count`; a unit fixed by a rerun no longer counts), else its failed units less
    those it lists apart as test results (`not_counted`, D-77)."""
    n = 0
    for k in ("main_conductor", "conductor"):
        c = js.get(k) or {}
        if isinstance(c.get("fault_count"), int):
            n += c["fault_count"]
        else:
            n += len(set(c.get("failed_units") or []) - set(c.get("not_counted") or []))
    return n


def plan_runs(eng, g=None) -> dict:
    """The run folders of the merged report: {rounds, posts, val, repro, repro_post, partial (why), skipped}. Each
    run {job, role, run, stack_run, s3, profile}. Rounds in round order; the first repro job is the reproduction
    round; a stack job with `params.report: val` gives its main run as an answer-check run (TC-VAL-02)."""
    out = {"rounds": [], "posts": [], "val": [], "repro": None, "repro_post": None, "partial": [], "skipped": [],
           "addenda": []}

    def ent(job, js, role, cr):
        a = eng.acct(js.get("account") or "a")
        return {"job": job.id, "role": role, "run": cr, "stack_run": js.get("run"),
                "s3": "s3://%s/runs/%s/conductor/%s/" % (a.get("data_bucket") or a.get("bucket"), js.get("run"), cr),
                "profile": a.get("profile"), **({"attempts": attempts_of(js), "attempt_archives": archives_of(js)}
                                                if role == "round" else {})}
    jobs = sorted(report_jobs(eng, g) + [j for j in eng.spec.jobs
                                         if (j.params or {}).get("report") == "val" and _in(j, g)],
                  key=lambda j: (j.kind in REPRO_KINDS, j.round or 0, j.id))
    for job in jobs:
        js = eng.state["jobs"].get(job.id) or {}
        r = job_runs(eng, job, js)
        if js.get("phase") != "done":
            out["partial"].append("%s %s" % (job.id, js.get("phase")))
        fu = failed_units(js)
        if fu:
            out["partial"].append("%s: %d failed unit(s)" % (job.id, fu))
        if not r["main"] or not js.get("run") or not js.get("account"):
            out["skipped"].append("%s: no conductor run" % job.id)
            continue
        if (job.params or {}).get("report") == "val":
            out["val"].append(ent(job, js, "val", r["main"]))
        elif job.kind in REPRO_KINDS:
            if out["repro"] is not None:
                out["skipped"].append("%s: a second reproduction round (the report takes one)" % job.id)
                continue
            out["repro"] = ent(job, js, "repro", r["main"])
            if r["post"]:
                out["repro_post"] = ent(job, js, "repro_post", r["post"])
        else:
            out["rounds"].append(ent(job, js, "round", r["main"]))
            if r["post"]:
                out["posts"].append(ent(job, js, "post", r["post"]))
    # D-124: the addenda of the group (their own section of the report; they never make the report partial)
    for job in [j for j in eng.spec.jobs if j.kind == ADDENDUM and _in(j, g)]:
        js = eng.state["jobs"].get(job.id) or {}
        cr = js.get("conductor_run")
        if js.get("phase") == "done" and cr and js.get("run") and js.get("account"):
            out["addenda"].append(dict(ent(job, js, "addendum", cr), after=job.after))
        elif js.get("phase") not in (None, "pending"):
            out["skipped"].append("addendum %s %s" % (job.id, js.get("phase")))
    return out


def attempts_of(js: dict) -> list:
    """D-202: a round job's attempts from its campaign state, oldest first: {attempt, conductor_run, start, end,
    outcome, ended_by, auto} for each aborted attempt (the restart record: when its conductor started and halted,
    the state it ended in and why it was restarted), then the current attempt with `current: true` (its run start,
    its end when the job has ended, its phase). Nothing else of the state (no log tail, no archive path)."""
    out = []
    ab = [a for a in js.get("aborted") or [] if isinstance(a, dict)]
    rs = restarts_of(js)
    for a in ab:
        c = a.get("conductor") if isinstance(a.get("conductor"), dict) else {}
        h = c.get("halted") if isinstance(c.get("halted"), dict) else {}
        what = "; ".join(x for x in (c.get("state"), h.get("reason")) if x)
        out.append({"attempt": a.get("n"), "conductor_run": a.get("conductor_run"), "start": c.get("first_start"),
                    "end": h.get("at") or c.get("last_step_end"),
                    # D-246: the record the end comes from (the engine's own job history may differ by seconds)
                    "end_record": ("the conductor's halt record" if h.get("at") else
                                   "the conductor's last step" if c.get("last_step_end") else None),
                    "outcome": "%s%s" % (a.get("from_phase") or "ended", (": " + what) if what else ""),
                    "ended_by": ("automatic restart" if a.get("auto") else "restart by %s" % (
                        a.get("signal") or "an operator signal")) + (" at %s" % a["requested"] if a.get("requested")
                                                                    else ""),
                    "auto": bool(a.get("auto")),
                    # D-234: the engine's restart of it, from its phase history
                    **({"restart": rs[len(out)]} if len(out) < len(rs) else {})})
    out.append({"attempt": int(js.get("attempt") or len(ab) + 1), "conductor_run": js.get("conductor_run"),
                "start": js.get("run_started"), "end": js.get("ended") if js.get("phase") in REPORT_TERMINAL else None,
                "outcome": js.get("phase"), "ended_by": None, "auto": False, "current": True})
    return out


def restarts_of(js: dict) -> list:
    """D-234: the restarts of a round job from its phase history (the engine's record), oldest first: {start, end,
    states}: from the transition into `aborting` to the next one into `running`, and the phases between."""
    out, cur = [], None
    for h in js.get("history") or []:
        if not isinstance(h, dict):
            continue
        if h.get("to") == "aborting" and cur is None:
            cur = {"start": h.get("t"), "end": None, "states": ["aborting"]}
        elif cur is not None and h.get("to") == "running":
            cur["end"] = h.get("t")
            out.append(cur)
            cur = None
        elif cur is not None and h.get("to") and h.get("to") not in cur["states"]:
            cur["states"].append(h["to"])
    return out


def archives_of(js: dict) -> dict:
    """D-212: {attempt number: the S3 folder its run was archived to} of a round job's aborted attempts (the restart
    record's `archive`); the job side reads the attempt's own records there (attempt_records)."""
    return {str(a.get("n")): a["archive"] for a in js.get("aborted") or []
            if isinstance(a, dict) and a.get("n") and str(a.get("archive") or "").startswith("s3://")}


ATTEMPT_FILES = ("ABORTED.json", "events.jsonl")
UNIT_FILES = ("manifest.json",)
ATTEMPT_UNIT_FILES = ("load-errors.json", "gates.json")


def attempt_records(uri: str, dest: str, profile=None) -> dict:
    """D-212: the records of an archived attempt that say why it ended, copied from `uri` into `dest`: its
    ABORTED.json and events.jsonl, and for each unit that failed its manifest.json and its last attempt's
    load-errors.json and gates.json (small files; the archive keeps everything). {name: parsed JSON or event list}."""
    os.makedirs(dest, exist_ok=True)

    def get(rel):
        p = os.path.join(dest, rel.replace("/", "__"))
        try:
            _aws(["s3", "cp", uri.rstrip("/") + "/" + rel, p, "--only-show-errors"], profile, timeout=120)
        except Exception:       # noqa: BLE001  a record the archive does not hold is left out
            return None
        with open(p, encoding="utf-8", errors="replace") as f:
            txt = f.read()
        if rel.endswith(".jsonl"):
            return [json.loads(x) for x in txt.splitlines() if x.strip().startswith("{")]
        try:
            return json.loads(txt)
        except ValueError:
            return None
    out = {n: get(n) for n in ATTEMPT_FILES}
    ab = out.get("ABORTED.json") or {}
    units = [u for u in ((ab.get("conductor") or {}).get("failed_units") or [])
             if isinstance(u, str) and re.fullmatch(r"r\d+-[A-Z0-9-]+-(os|ch|cs|both)", u)]
    for u in units:
        man = get(u + "/manifest.json") or {}
        out[u + "/manifest.json"] = man
        cur = man.get("current") or ((man.get("attempts") or [{}])[-1] or {}).get("attempt") or 1
        for f in ATTEMPT_UNIT_FILES:
            out["%s/a%s/%s" % (u, cur, f)] = get("%s/a%s/%s" % (u, cur, f))
        # D-216: each load client's own record of the load (worker.json), and for a client whose load stopped the
        # rows its acknowledged bulks carried (bulks-*.jsonl, summed here and not kept)
        base = "%s/a%s/load/" % (u, cur)
        try:
            names = [ln.split()[-1].rstrip("/") for ln in _aws(["s3", "ls", uri.rstrip("/") + "/" + base], profile,
                                                                timeout=120).splitlines() if ln.strip()]
        except Exception:       # noqa: BLE001  a unit without load records (not a load unit)
            names = []
        clients = {}
        for c in [n for n in names if re.fullmatch(r"client-[A-Za-z0-9-]{1,40}", n)]:
            w = get(base + c + "/worker.json")
            if not isinstance(w, dict):
                continue
            ent = {"worker": w}
            stopped = any(isinstance(x, dict) and (x.get("aborted") or x.get("error")) for x in w.get("per_file") or [])
            if stopped:
                try:
                    fl = [ln.split()[-1] for ln in _aws(["s3", "ls", uri.rstrip("/") + "/" + base + c + "/"], profile,
                                                        timeout=120).splitlines()]
                except Exception:   # noqa: BLE001
                    fl = []
                rows, files = 0, set()
                for b in [f for f in fl if re.fullmatch(r"bulks-\d+\.jsonl", f)]:
                    for x in get(base + c + "/" + b) or []:
                        # D-264: by item, as the loader counts (loaders/multi.py): a bulk answered HTTP 200 still
                        # carries the items it did not index (items_err, items_429, items_retry, items_unresolved)
                        n = int(x.get("docs") or 0) - sum(int(x.get(k) or 0) for k in (
                            "items_err", "items_429", "items_retry", "items_unresolved"))
                        if x.get("code") == 200 and n > 0:
                            rows += n
                            files.add(x.get("file"))
                    try:
                        os.remove(os.path.join(dest, (base + c + "/" + b).replace("/", "__")))
                    except OSError:
                        pass
                ent["acked"] = {"rows": rows, "files": len(files)}
            clients[c[len("client-"):]] = ent
        out[u + "/load"] = clients
    out["units"] = units
    return out


def _iso_s(t) -> str | None:
    """An epoch second as ISO UTC ("2026-11-21T22:29:26Z"), or None."""
    import datetime as dt
    try:
        return dt.datetime.fromtimestamp(float(t), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


# D-282: a bulk the client got no HTTP answer to, by what its error says: the D-278 wording, else the exception
NO_ANSWER = ((r"answered no response \(connection closed\)|RemoteDisconnected|closed connection without response|"
              r"Connection aborted", "got no response (connection closed)"),
             (r"answered not sent \(connection failed\)|Failed to establish a new connection|NewConnectionError|"
              r"ConnectTimeout", "were not sent (connection failed)"))
OTHER_CLIENT = "another client of this load could not be resolved"       # D-195: the coordinator's abort


def no_answer_text(x: dict) -> str:
    """D-282: how a bulk without an HTTP answer ended, in plain words, from its file record (worker.json)."""
    t = "%s %s" % (x.get("error") or "", x.get("reason") or "")
    for pat, text in NO_ANSWER:
        if re.search(pat, t):
            return text
    return "got no response"


def load_summary(clients: dict, le: dict) -> dict | None:
    """D-216: what a stopped load did, from its clients' worker.json and its load-errors.json: per client its
    target, files, the files whose bulks answered HTTP 200 with items inside at status 5xx (with the item counts
    per error type and the window they came in), the files whose bulk got no HTTP answer (D-282, with what the
    client's error says), the files it then stopped (partly loaded: some bulks acknowledged; never sent: none) and
    whether another client's stop aborted them (D-195), the rows acknowledged item by item (D-264) and when its loader
    ended; the first failed request and the last recorded error (an item error, else any failed request)."""
    if not clients:
        return None
    out = []
    for c, ent in sorted(clients.items()):
        w = ent.get("worker") or {}
        pf = [x for x in w.get("per_file") or [] if isinstance(x, dict)]
        tg = sorted({str(x.get("target") or re.sub(r"^obench-([a-z]+)-.*$", r"\1", str(x.get("index") or "")))
                     for x in pf if x.get("target") or x.get("index")})
        failed = [x for x in pf if x.get("error") and not x.get("aborted")]
        aborted = [x for x in pf if x.get("aborted")]
        kinds = {}
        for x in failed:
            m = re.search(r"answered (\d{3}) ([a-z_]+)", str(x.get("error") or ""))
            if m:
                k = (m.group(1), m.group(2))
                kinds.setdefault(k, {"status": int(m.group(1)), "type": m.group(2), "files": 0, "items": 0})
                kinds[k]["files"] += 1
                kinds[k]["items"] += int(x.get("docs") or 0)
        noans = {}
        for x in failed:
            if not (isinstance(x.get("status"), int) and x["status"] > 0):
                k = no_answer_text(x)
                noans[k] = noans.get(k, 0) + 1
        out.append({"client": c, "targets": tg, "files": int(w.get("files") or len(pf)), "failed_files": len(failed),
                    "http": sorted({int(x["status"]) for x in failed if isinstance(x.get("status"), int)
                                    and x["status"] > 0}),
                    "no_answer": [{"text": k, "files": v} for k, v in sorted(noans.items())],
                    "aborted_by_other": sum(1 for x in aborted if OTHER_CLIENT in str(x.get("error") or "")),
                    "item_errors": sorted(kinds.values(), key=lambda v: -v["items"]),
                    "partly_loaded": sum(1 for x in aborted if int(x.get("bulk") or 0) > 0),
                    "never_sent": sum(1 for x in aborted if not int(x.get("bulk") or 0)),
                    "acked": ent.get("acked"), "ended": _iso_s(w.get("t1")),
                    "docs": sum(int(x.get("docs") or 0) for x in pf if not x.get("error") and not x.get("aborted"))})
    reqs = [r for t in ((le or {}).get("targets") or {}).values() for r in (t or {}).get("requests") or []]
    grp = [g for t in ((le or {}).get("targets") or {}).values() for g in (t or {}).get("groups") or []
           if g.get("kind") == "item"]
    starts = sorted(str(r.get("started_utc")) for r in reqs if r.get("started_utc"))
    lasts = sorted(str(g.get("last")) for g in grp if g.get("last"))
    alls = sorted(str(g.get("last")) for t in ((le or {}).get("targets") or {}).values()
                  for g in (t or {}).get("groups") or [] if g.get("last"))
    return {"clients": out, "first_request": starts[0][:19] + "Z" if starts else None,
            "last_item_error": lasts[-1][:19] + "Z" if lasts else None,
            "last_error": alls[-1][:19] + "Z" if alls else None,
            "items": {g.get("type"): int(g.get("count") or 0) for g in grp}}


def load_text(u: str, at: str | None, ls: dict) -> str:
    """D-216: one sentence of a stopped load, in plain words: HTTP 200 bulks with items at status 5xx inside; D-282:
    bulks that got no HTTP answer as such (never "HTTP 0"), the end of the window as the last recorded error, and a
    client whose loader another client's stop aborted (D-195) as aborted, with its acknowledged rows."""
    parts = []
    for c in ls["clients"]:
        tg = "/".join(c["targets"]) or "?"
        acked = (", with {:,} {} rows acknowledged across {} files".format(c["acked"]["rows"], tg, c["acked"]["files"])
                 if c.get("acked") else "")
        na = c.get("no_answer") or []
        if c["failed_files"] and c["item_errors"] or (c["failed_files"] and not na):
            it = c["item_errors"]
            if ls.get("items") and len(ls["clients"]) and sum(1 for z in ls["clients"] if z["failed_files"]) == 1:
                st = sorted({k["status"] for k in it}) or [500]   # the item counts of load-errors.json, by type
                it = [{"status": st[0], "type": t, "items": v} for t, v in sorted(ls["items"].items(), key=lambda kv: kv[1])]
            n = sum(k["items"] for k in it)
            if not it:              # D-282: whole bulks answered with an error status, no item inside
                parts.append("between %s and %s, bulk requests of client %s (%s) answered HTTP %s in %d of its %d %s "
                             "files; the client then stopped its other %d files: %d partly loaded and %d never "
                             "sent%s" % (
                                 ls.get("first_request") or "?", ls.get("last_error") or "?", c["client"], tg,
                                 "/".join(str(h) for h in c["http"]) or "?", c["failed_files"], c["files"], tg,
                                 c["partly_loaded"] + c["never_sent"], c["partly_loaded"], c["never_sent"], acked))
                continue
            parts.append("between %s and %s, bulk requests of client %s (%s) answered HTTP %s with %s items inside them "
                         "at status %s (%s) in %d of its %d %s files%s; the client then stopped its other %d files: %d "
                         "partly loaded and %d never sent%s" % (
                             ls.get("first_request") or "?", ls.get("last_item_error") or "?", c["client"], tg,
                             "/".join(str(h) for h in c["http"]) or "?", "{:,}".format(n),
                             "/".join(sorted({str(k["status"]) for k in it})),
                             ", ".join("{:,} {}".format(k["items"], k["type"]) for k in it),
                             c["failed_files"] - sum(x["files"] for x in na), c["files"], tg,
                             "".join(" and %s in %d" % (x["text"], x["files"]) for x in na),
                             c["partly_loaded"] + c["never_sent"], c["partly_loaded"], c["never_sent"], acked))
        elif c["failed_files"]:     # D-282: every failed bulk got no HTTP answer
            parts.append("between %s and %s, bulk requests of client %s (%s) %s in %d of its %d %s files; the client "
                         "then stopped its other %d files: %d partly loaded and %d never sent%s" % (
                             ls.get("first_request") or "?", ls.get("last_error") or "?", c["client"], tg,
                             " and ".join("%s%s" % (x["text"], "" if len(na) == 1 else " in %d" % x["files"])
                                          for x in na), c["failed_files"], c["files"], tg,
                             c["partly_loaded"] + c["never_sent"], c["partly_loaded"], c["never_sent"], acked))
        elif c.get("aborted_by_other"):     # D-195: stopped because another client's outcome could not be resolved
            parts.append("client %s's loader (%s, %d files) was aborted because another client of this load could not "
                         "be resolved exactly (D-195): %d files stopped, %d partly loaded and %d never sent%s; it "
                         "ended at %s" % (c["client"], tg, c["files"], c["partly_loaded"] + c["never_sent"],
                                    c["partly_loaded"], c["never_sent"], acked, c["ended"] or "?"))
        else:
            parts.append("client %s's loader (%s, %d files) finished at %s" % (c["client"], tg, c["files"],
                                                                               c["ended"] or "?"))
    return "%s: the load stopped: %s; the unit ended failed at %s" % (u, "; ".join(parts), at or "?")


def _bulks(err: str) -> list:
    """(status, error type, [bulks]) from a loader's error text, in the order they came."""
    groups = {}
    for m in re.finditer(r"items of bulk (\d+) answered (\d{3}) ([a-z_]+)", err or ""):
        groups.setdefault((m.group(2), m.group(3)), [])
        if int(m.group(1)) not in groups[(m.group(2), m.group(3))]:
            groups[(m.group(2), m.group(3))].append(int(m.group(1)))
    return [(s, t, b) for (s, t), b in groups.items()]


def attempt_cause(rec: dict) -> dict:
    """D-212: why an archived attempt ended, from its own records (attempt_records): each failed unit with when it
    ended, its error (the first clause, and the HTTP status and error type of the bulks it names), the load-error
    line and the gates it failed with their detail; then the conductor's halt. {units: [...], halt, text}."""
    ev = rec.get("events.jsonl") or []
    ends = {e.get("unit"): e for e in ev if e.get("kind") == "unit_end"}
    halt = next((e for e in reversed(ev) if e.get("kind") == "halt"), None)
    units, parts = [], []
    for u in rec.get("units") or []:
        man = rec.get(u + "/manifest.json") or {}
        att = (man.get("attempts") or [{}])[-1] or {}
        cur = man.get("current") or att.get("attempt") or 1
        err = re.sub(r"^\w+(Error|Exception): ", "", str(att.get("error") or ""))
        le = rec.get("%s/a%s/load-errors.json" % (u, cur)) or {}
        gates = [{"gate": g.get("gate"), "detail": g.get("detail")} for g in rec.get("%s/a%s/gates.json" % (u, cur))
                 or [] if isinstance(g, dict) and g.get("status") == "fail"]
        e = ends.get(u) or {}
        x = {"unit": u, "status": e.get("status") or att.get("status"), "at": e.get("ts") or att.get("ended"),
             "error": err.split("; ")[0] if err else None, "bulks": [{"status": s, "type": t, "bulks": b}
                                                                    for s, t, b in _bulks(err)],
             "load_errors": le.get("mc_line"), "gates_failed": gates}
        ls = load_summary(rec.get(u + "/load") or {}, le)
        if ls:
            x["load"] = ls
        units.append(x)
        txt = "%s %s at %s" % (u, x["status"] or "ended", x["at"] or "?")
        if ls:                  # D-216: the clients' own records, in place of the loader's error text
            txt = load_text(u, x["at"], ls)
        elif x["error"]:
            txt += ": " + x["error"]
        if x["bulks"] and not ls:
            txt += "; OpenSearch answered %s" % ", ".join("HTTP %s %s (the error names bulk%s %s)" % (
                b["status"], b["type"], "s" if len(b["bulks"]) > 1 else "", ", ".join(str(n) for n in b["bulks"][:8])
                + (", ..." if len(b["bulks"]) > 8 else "")) for b in x["bulks"])
        if x["load_errors"] and not ls:
            txt += "; " + str(x["load_errors"])
        if gates:
            txt += "; then %s failed (%s)" % (", ".join(g["gate"] for g in gates), "; ".join(
                str(g["detail"] or "no detail") for g in gates))
        parts.append(txt)
    h = {"at": halt.get("ts"), "reason": halt.get("reason")} if halt else None
    if h:
        parts.append("the conductor halted at %s: %s" % (h["at"], h["reason"]))
    return {"units": units, "halt": h, "text": "; ".join(parts) or None}


def hosts_up(prefix: str, start: str, end: str, profile=None) -> dict | None:
    """D-231: the stack's host telemetry (runs/<stack>/hostmon/<host>/<host>-<epoch>.jsonl, one file per 10 s window)
    between two ISO times: {hosts, files_min, max_gap_s, start, end} over the hosts that wrote in the window (the
    largest gap between a host's files, and from the window's ends), or None when no host wrote."""
    import datetime as dt

    def ts(s):
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    a, b = ts(start), ts(end)
    per = {}
    for ln in _aws(["s3", "ls", "--recursive", prefix], profile, timeout=900).splitlines():
        m = re.search(r"hostmon/([^/]+)/[^/]*-(\d{9,11})\.jsonl\s*$", ln)
        if m and a - 10 <= int(m.group(2)) <= b:
            per.setdefault(m.group(1), []).append(int(m.group(2)))
    if not per:
        return None
    gaps = []
    for v in per.values():
        v = sorted(v)
        gaps.append(max([y - x for x, y in zip(v, v[1:])] + [max(0, v[0] - a), max(0, b - v[-1])]))
    return {"hosts": len(per), "files_min": min(len(v) for v in per.values()), "max_gap_s": int(max(gaps)),
            "start": start, "end": end}


def report_name(eng, g=None) -> str:
    return eng.spec.name + ("-%s" % g if g else "")


def report_dir(eng, runs, g=None) -> str:
    return report_name(eng, g) + ("-partial" if runs["partial"] else "")


def budget(eng) -> int:
    return int((eng.spec.doc.get("report") or {}).get("budget_s") or eng.bind.get("report_budget_s")
               or REPORT_BUDGET_S)


def _signals(eng, g=None) -> list:
    done = set(get_rp(eng, g).get("signals_done") or [])
    return [s for s in sorted(eng.state.get("signals") or {})
            if (s.startswith("report@") or s.startswith("report-force@")) and s not in done]


def due(eng, g=None) -> str | None:
    """Why a report build of group g should start now, or None."""
    rp = get_rp(eng, g)
    if rp.get("state") == "building" or not report_jobs(eng, g):
        return None
    sig = _signals(eng, g)
    if any(s.startswith("report-force@") for s in sig):
        return "requested (%s)" % sig[-1]
    if not all_terminal(eng, g):
        return None
    if sig:
        return "requested (%s)" % sig[-1]
    if not rp.get("state"):
        return "every job has ended" if g is None else "every job of tier %s has ended" % g
    if rp.get("built_from") != built_from(eng, g):
        return "the job set changed since the last build"
    return None


def pending(eng) -> bool:
    """A report build runs or should start: the engine does not exit meanwhile."""
    return any(get_rp(eng, g).get("state") == "building" or due(eng, g) is not None for g in groups(eng))


def poll(eng) -> None:
    """One build at a time (they share the work disk): a building group is stepped; else the first group due
    starts."""
    gs = groups(eng)
    for g in gs:
        rp = get_rp(eng, g)
        if rp.get("state") == "building":
            return step(eng, rp)
    for g in gs:
        why = due(eng, g)
        if not why:
            continue
        try:
            start(eng, why, g)
        except Exception as e:  # noqa: BLE001  recorded, so the same job set is not retried every poll
            prev = get_rp(eng, g)
            set_rp(eng, g, dict(prev, state="failed", step="starting", started=_iso(), ended=_iso(),
                                error="%s: %s" % (type(e).__name__, e), built_from=built_from(eng, g), pid=None,
                                signals_done=list(prev.get("signals_done") or []) + _signals(eng, g)))
            eng.event(None, "report_failed", "merged report %s could not start: %s: %s" % (
                report_name(eng, g), type(e).__name__, e), "alert")
        return
    # D-450: with no merged report building or due, a three-system report whose builder code changed (D-434) is built
    # again here too, so a code change reaches a campaign whose jobs have all ended (its engine polls once at start)
    build_threesys(eng)


def start(eng, why: str, g=None) -> dict:
    runs = plan_runs(eng, g)
    sig = _signals(eng, g)
    prev = get_rp(eng, g)
    done_sigs = list(prev.get("signals_done") or []) + sig
    name = report_dir(eng, runs, g)
    work = eng.home / "campaign-report" / name
    rec = {"state": "building", "step": "sizing", "started": _iso(), "ended": None, "error": None, "dir": name,
           "why": why, "built_from": built_from(eng, g), "budget_s": budget(eng), "work": str(work), "group": g,
           "partial": runs["partial"], "skipped": runs["skipped"], "signals_done": done_sigs,
           "runs": {k: ([x["run"] for x in v] if isinstance(v, list) else (v or {}).get("run"))
                    for k, v in runs.items() if k in ("rounds", "posts", "val", "repro", "repro_post", "addenda")},
           "history": (prev.get("history") or [])[-9:] + ([{k: prev.get(k) for k in (
               "state", "dir", "started", "ended", "error")}] if prev.get("state") else [])}
    if not runs["rounds"]:
        rec.update(state="failed", step=None, ended=_iso(), error="no round job has a conductor run")
        set_rp(eng, g, rec)
        eng.event(None, "report_failed", "merged report %s: %s" % (name, rec["error"]), "alert")
        eng.save(upload=True)
        return rec
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    from .engine import treehash
    rec["code"] = treehash(str(eng.src))[0][:12]
    oss = {}
    for x in runs["rounds"] + runs["posts"] + runs["val"]:      # D-453: each round's os_system, for its records
        try:
            nm = (eng.spec.job(x["job"]).params or {}).get("os_system")
        except Exception:  # noqa: BLE001  a job the spec does not hold names no system
            nm = None
        if nm:
            oss[x["run"]] = str(nm)
    task = {"work": str(work), "www_reports": str(eng.home / "www" / "reports"), "dir": name, "os_system": oss,
            "name": report_name(eng, g), "runs": runs, "python": eng.bind.get("python") or sys.executable,
            "harness": str(eng.src / "harness"), "reserve_bytes": int(eng.bind.get("report_reserve_bytes")
                                                                    or RESERVE_BYTES)}
    (work / "task.json").write_text(json.dumps(task, indent=1))
    cmd = ["nice", "-n", "10", task["python"], "-m", "obench.campaign.campreport", str(work / "task.json")]
    launch = getattr(eng, "launch_report", None) or _launch
    rec["pid"] = launch(cmd, str(eng.src / "harness"), str(work / "job.log"))
    set_rp(eng, g, rec)
    eng.event(None, "report_started", "merged report %s: %d round(s), %d post-plan(s)%s%s, budget %ds (%s)" % (
        name, len(runs["rounds"]), len(runs["posts"]), ", reproduction round" if runs["repro"] else "",
        (", %d answer-check run(s)" % len(runs["val"])) if runs["val"] else "", rec["budget_s"], why))
    eng.save(upload=True)
    return rec


def _launch(cmd, cwd, log_path) -> int:
    with open(log_path, "w") as log:
        pr = subprocess.Popen(cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              start_new_session=True)
    return pr.pid


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    try:
        with open("/proc/%d/stat" % int(pid)) as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return True


def step(eng, rp) -> None:
    prog = {}
    try:
        with open(str(rp.get("work")) + "/progress.json") as f:
            prog = json.load(f)
    except (OSError, ValueError, TypeError):
        pass
    for k in ("step", "error", "sync", "files"):
        if prog.get(k) is not None:
            rp[k] = prog[k]
    state = prog.get("state") or "building"
    if state == "building":
        over = time.time() - _parse(rp["started"]) > float(rp.get("budget_s") or REPORT_BUDGET_S)
        dead = not _alive(rp.get("pid"))
        if not (over or dead):
            return
        if over and not dead:
            try:
                os.killpg(int(rp["pid"]), signal.SIGTERM)
            except (OSError, TypeError, ValueError):
                pass
        state = "failed"
        rp["error"] = ("over its budget of %ss in step %s" % (rp.get("budget_s"), rp.get("step")) if over else
                       "the report job exited without a result in step %s" % rp.get("step"))
    rp.update(state=state, ended=prog.get("ended") or _iso())
    rp.pop("pid", None)
    if state == "ready":
        eng.event(None, "report_ready", "merged report %s ready: www/reports/%s/ (%s sync, %s)" % (
            rp["dir"], rp["dir"], (rp.get("sync") or {}).get("mode"), rp.get("why")))
    else:
        eng.event(None, "report_failed", "merged report %s failed in step %s: %s" % (
            rp["dir"], rp.get("step"), rp.get("error")), "alert")
    eng.save(upload=True)
    build_threesys(eng)                # D-429: each group G with its G-GEN, once both are ready
    build_summary(eng)                 # D-366: once no merged report of the campaign is building or due


SUMMARY_SUFFIX = "-summary"


def build_summary(eng) -> dict | None:
    """D-366: the campaign's one-page summary (obench.report.summary) over its built merged reports, once no report
    group is building or due: <home>/www/reports/<campaign>-summary/ (summary.html, summary.json), replaced in one
    rename, where the publisher reads it. State `campaign_summary` {state: ready|failed, started, ended, inputs,
    dir, error}; events summary_ready and summary_failed. A failure is written to the engine log and the state and
    never stops or fails the campaign (nothing is raised)."""
    try:
        gs = groups(eng)
        if any(get_rp(eng, g).get("state") == "building" or due(eng, g) for g in gs):
            return None
        www = eng.home / "www" / "reports"
        dirs = [get_rp(eng, g).get("dir") for g in gs if get_rp(eng, g).get("state") == "ready"]
        dirs = [d for d in dirs if d and (www / d / "campaign-report.json").is_file()]
        if not dirs:
            return None
    except Exception as e:  # noqa: BLE001  the summary never touches the campaign
        eng.log("summary: not started: %s: %s" % (type(e).__name__, e))
        return None
    name = eng.spec.name + SUMMARY_SUFFIX
    rec = {"state": "building", "started": _iso(), "ended": None, "inputs": dirs, "dir": name, "error": None}
    try:
        from ..report import summary
        work = eng.home / "campaign-report" / name
        if work.exists():
            shutil.rmtree(work)
        lines = []
        ms = eng.state.get("campaign_threesys") or {}          # D-454: each stack's multi-system report
        links = [(r["dir"], "%s (%s)" % (g, r["dir"].rsplit("-", 1)[-1])) for g, r in ms.items()
                 if isinstance(r, dict) and r.get("state") == "ready" and r.get("dir")
                 and (www / r["dir"]).is_dir()]
        rc = summary.write([str(www / d) for d in dirs], str(work), log=lines.append, links=links or None)
        for ln in lines[-20:]:
            eng.log("summary: %s" % ln)
        if rc != 0:
            raise RuntimeError("its independent check found differences (rc %d); nothing installed" % rc)
        install(str(work), str(www), name)
        rec.update(state="ready", ended=_iso())
        eng.event(None, "summary_ready", "campaign summary ready: www/reports/%s/summary.html (%d merged report(s))"
                  % (name, len(dirs)))
    except Exception as e:  # noqa: BLE001  logged and recorded; the campaign carries on
        rec.update(state="failed", ended=_iso(), error="%s: %s" % (type(e).__name__, str(e)[:500]))
        eng.log("summary: FAILED %s" % rec["error"])
        eng.event(None, "summary_failed", "campaign summary not built (the campaign is not affected): %s"
                  % rec["error"], "warn")
    eng.state["campaign_summary"] = rec
    try:
        eng.save(upload=True)
    except Exception as e:  # noqa: BLE001
        eng.log("summary: state not saved: %s" % e)
    return rec


GEN_SUFFIX = "-GEN"
THREESYS_SUFFIX = "-3SYS"
THREESYS_FILES = ("concise.html", "index.html", "report-3sys.json", "check.json")


def nsys_suffix(n_jobs: int) -> str:
    """D-453: the directory suffix of a stack's multi-system report: -<N>SYS, N the compared systems (ClickHouse and
    one OpenSearch system per job)."""
    return "-%dSYS" % (n_jobs + 1)


def nsys_files(n_jobs: int) -> tuple:
    return ("concise.html", "index.html", "report-%dsys.json" % (n_jobs + 1), "check.json")


def _group_stacks(eng) -> dict:
    """{report group: stack} from the spec's round jobs (the first job of each group); empty when the spec has none."""
    out = {}
    for j in getattr(eng.spec, "jobs", None) or []:
        if j.kind in ROUND_KINDS + REPRO_KINDS:
            out.setdefault(job_tier(j), getattr(j, "stack", None))
    return out


def stack_sets(gs: list, stacks: dict) -> list:
    """D-453: [(G, [G, later groups])]: each stack's report groups in spec order. A group starts a new set unless an
    earlier set's first group G is of the same stack and the group is named G-<suffix> (G-GEN, G-GEN8); with no stack
    recorded for either, only G-GEN<suffix> joins G (the names of the phase 1 and phase 2 campaigns)."""
    sets = []
    for g in gs:
        home = None
        for base, members in sets:
            sb, sg = stacks.get(base), stacks.get(g)
            if sb and sg:
                ok = sb == sg and g.startswith(base + "-")
            else:
                ok = g.startswith(base + GEN_SUFFIX)
            if ok:
                home = members
                break
        if home is None:
            sets.append((g, [g]))
        else:
            home.append(g)
    return sets


def _mtime(p) -> float | None:
    try:
        return os.path.getmtime(str(p))
    except OSError:
        return None


def installed_builder(d, n_jobs: int = 2) -> str | None:
    """D-434: the builder version an installed multi-system report records (report-<N>sys.json `builder`)."""
    try:
        with open(os.path.join(str(d), nsys_files(n_jobs)[2]), encoding="utf-8") as f:
            return json.load(f).get("builder")
    except (OSError, ValueError, AttributeError):
        return None


def build_threesys(eng) -> list:
    """D-429: the three-system round report (obench.report.threesys) of each group G whose group G-GEN of the same
    campaign has a ready merged report too, built into <home>/www/reports/<campaign>-<G>-3SYS/ (concise.html,
    index.html, report-3sys.json, check.json) and installed in one rename, beside the other report directories.
    It is built again only when either input's campaign-report.json is newer than the installed report (or than
    the inputs a failed build was refused on). State `campaign_threesys[<G>]` {state: ready|failed, started, ended,
    inputs, dir, error, inputs_mtime}; events threesys_ready and threesys_failed. A campaign without a -GEN group
    does nothing. A -GEN group without its G, or a G with no -GEN group in a campaign that has them, writes nothing
    and is logged once. A failure (a refused pair, a check difference, any error) is logged and recorded, and never
    stops or fails the campaign or another report (nothing is raised). Returns the records written this call."""
    out = []
    try:
        gs = [g for g in groups(eng) if g]
        sets = stack_sets(gs, _group_stacks(eng))               # D-453: every group of the stack, in spec order
        if not any(GEN_SUFFIX in g for g in gs) and not any(len(m) > 1 for _, m in sets):
            return out
        st = eng.state.setdefault("campaign_threesys", {})
        www = eng.home / "www" / "reports"
        pairs = []
        for g, members in sets:
            if len(members) < 2:
                if g.endswith(GEN_SUFFIX) and g[:-len(GEN_SUFFIX)] not in gs:
                    why = "group %s has no group %s; no three-system report" % (g, g[:-len(GEN_SUFFIX)])
                else:
                    why = "group %s has no group %s; no three-system report" % (g, g + GEN_SUFFIX)
                if (st.get(g) or {}).get("error") != why:
                    eng.log("threesys: %s" % why)
                    st[g] = {"state": "unpaired", "error": why, "dir": None}
                continue
            pairs.append((g, members))
    except Exception as e:  # noqa: BLE001  the three-system report never touches the campaign
        eng.log("threesys: not started: %s: %s" % (type(e).__name__, e))
        return out
    for g, members in pairs:
        try:
            rps = [get_rp(eng, x) for x in members]
            if any(x.get("state") != "ready" for x in rps):
                continue                       # built once every group of the stack is ready
            ins = [x.get("dir") for x in rps]
            if any(str(d or "").endswith("-partial") for d in ins):
                continue                       # D-430: built from the groups' complete reports only
            files = [www / d / "campaign-report.json" for d in ins if d]
            if len(files) != len(members) or not all(f.is_file() for f in files):
                continue
            latest = max(_mtime(f) for f in files)
            nj = len(members)
            name = report_name(eng, g) + nsys_suffix(nj)
            built = _mtime(www / name / nsys_files(nj)[2])
            prev = st.get(g) or {}
            from ..report.threesys import builder_version
            code = builder_version()                                     # D-434: the running builder's code
            if built is not None and built >= latest and prev.get("inputs") == ins and \
                    installed_builder(www / name, nj) == code:
                continue                       # installed by this code and no input is newer
            if prev.get("state") == "failed" and prev.get("inputs") == ins and prev.get("builder") == code and \
                    float(prev.get("inputs_mtime") or 0) >= latest:
                continue                       # refused on these same inputs by this code already
        except Exception as e:  # noqa: BLE001
            eng.log("threesys: %s not started: %s: %s" % (g, type(e).__name__, e))
            continue
        rec = {"state": "building", "started": _iso(), "ended": None, "inputs": ins, "dir": name, "error": None,
               "inputs_mtime": latest, "builder": code}
        try:
            from ..report import threesys
            work = eng.home / "campaign-report" / name
            if work.exists():
                shutil.rmtree(work)
            lines = []
            rc = threesys.write_n([str(www / d) for d in ins], str(work), log=lines.append)
            for ln in lines[-20:]:
                eng.log("threesys: %s" % ln)
            if rc != 0:
                raise RuntimeError("its independent check found differences (rc %d); nothing installed" % rc)
            if sorted(p.name for p in work.iterdir()) != sorted(nsys_files(nj)):
                raise RuntimeError("the build wrote %s" % sorted(p.name for p in work.iterdir()))
            install(str(work), str(www), name)
            rec.update(state="ready", ended=_iso())
            eng.event(None, "threesys_ready", "%s report ready: www/reports/%s/ (from %s)"
                      % ("three-system" if nj == 2 else "%d-system" % (nj + 1), name,
                         " and ".join([", ".join(ins[:-1]), ins[-1]])))
        except Exception as e:  # noqa: BLE001  logged and recorded; the campaign and the other reports carry on
            rec.update(state="failed", ended=_iso(), error="%s: %s" % (type(e).__name__, str(e)[:500]))
            eng.log("threesys: %s FAILED %s" % (g, rec["error"]))
            eng.event(None, "threesys_failed", "%s report %s not built (the campaign is not affected): %s"
                      % ("three-system" if nj == 2 else "%d-system" % (nj + 1), name, rec["error"]), "warn")
            try:
                shutil.rmtree(eng.home / "campaign-report" / name, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass
        st[g] = rec
        out.append(rec)
    if out:
        try:
            eng.save(upload=True)
        except Exception as e:  # noqa: BLE001
            eng.log("threesys: state not saved: %s" % e)
    return out


ENGINE_FRESH_S = 600      # an engine saves its state every poll; older than this, no engine is running


def request(bindings_path: str, force: bool = False, tag: str | None = None, log=print) -> int:
    """`obench campaign report`: a running engine (its state saved within ENGINE_FRESH_S) gets the signal
    `report@<tag>` (`report-force@<tag>` with --force) and builds on its next poll; with no engine running, the
    same report job runs here in the foreground and its result is written to the campaign state."""
    import glob
    import yaml
    from .spec import load_bindings
    b = load_bindings(bindings_path)
    home = __import__("pathlib").Path(b["home"])
    tag = tag or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    name = "%s@%s" % ("report-force" if force else "report", tag)
    d = home / "signals"
    d.mkdir(parents=True, exist_ok=True)
    sp = home / "state" / "campaign-state.json"
    running = sp.exists() and time.time() - sp.stat().st_mtime < ENGINE_FRESH_S
    (d / name).write_text("merged report requested")
    if running:
        log(json.dumps({"signal": name, "path": str(d / name), "engine": "running; builds on its next poll"}))
        return 0
    camp = json.loads(sp.read_text()).get("campaign") if sp.exists() else None
    src = b.get("src") or str(__import__("pathlib").Path(__file__).resolve().parents[3])
    spec = next((f for f in sorted(glob.glob(os.path.join(src, "campaigns", "*.yaml")))
                 if (yaml.safe_load(open(f)) or {}).get("name") == camp), None)
    if not spec:
        log("obench campaign report: no spec named %r under %s/campaigns" % (camp, src))
        return 2
    from .engine import Engine
    eng = Engine(spec, bindings_path)
    todo = [(g, due(eng, g)) for g in groups(eng)]
    todo = [(g, w) for g, w in todo if w]
    if not todo:
        for g in groups(eng):
            rp = get_rp(eng, g)
            rp.setdefault("signals_done", []).append(name)
            set_rp(eng, g, rp)
        eng.save()
        log("obench campaign report: not every job has ended; --force builds a partial report of what has")
        return 2

    def foreground(cmd, cwd, log_path):
        with open(log_path, "w") as lf:
            subprocess.run(cmd, cwd=cwd, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        return None                    # the job has ended: step() reads its result from progress.json
    eng.launch_report = foreground
    ok = True
    for g, why in todo:
        start(eng, why, g)
        rp = get_rp(eng, g)
        if rp.get("state") == "building":
            step(eng, rp)
        eng.save(upload=True)
        log(json.dumps({k: rp.get(k) for k in ("state", "dir", "error", "started", "ended")}))
        ok = ok and rp.get("state") == "ready"
    return 0 if ok else 1


# ------------------------------------------------------------------ job side
class Progress:
    def __init__(self, path):
        self.path = path
        self.doc = {"state": "building", "step": "sizing", "started": _iso(), "ended": None, "error": None,
                    "pid": os.getpid()}
        self.write()

    def write(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.doc, f, indent=1)
        os.replace(tmp, self.path)

    def step(self, s):
        self.doc["step"] = s
        self.write()


def _aws(args, profile=None, timeout=3600) -> str:
    cmd = ["aws"] + (["--profile", profile] if profile else []) + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("aws %s: %s" % (" ".join(args[:2]), r.stderr[-400:]))
    return r.stdout


def s3_list(uri: str, profile=None) -> list:
    """[(key relative to uri, bytes)] of every object under the folder."""
    out = []
    for line in _aws(["s3", "ls", "--recursive", uri], profile, timeout=600).splitlines():
        p = line.split(None, 3)
        if len(p) == 4 and p[2].isdigit():
            b, _, k = uri[5:].partition("/")
            rel = p[3]
            if rel.startswith(k):
                rel = rel[len(k):]
            out.append((rel, int(p[2])))
    return out


def s3_sync(uri: str, dest: str, filters, profile=None) -> None:
    args = ["s3", "sync", uri, dest, "--only-show-errors"]
    for kind, pat in filters:
        args += ["--%s" % kind, pat]
    _aws(args, profile)


def selected(rel: str, filters) -> bool:
    """aws s3 sync filter semantics: everything is included, the last matching filter decides."""
    keep = True
    for kind, pat in filters:
        if fnmatch.fnmatchcase(rel, pat):
            keep = kind == "include"
    return keep


def all_runs(runs) -> list:
    return list(runs["rounds"]) + list(runs["posts"]) + list(runs["val"]) + \
        [x for x in (runs.get("repro"), runs.get("repro_post")) if x] + list(runs.get("addenda") or [])


def run(task: dict, prog: Progress) -> None:
    work, runs = task["work"], task["runs"]
    root = os.path.join(work, "runs")
    try:
        listing = {x["run"]: s3_list(x["s3"], x.get("profile")) for x in all_runs(runs)}
        empty = [r for r, ls in listing.items() if not ls]
        if empty:
            raise RuntimeError("no objects in S3 for run(s) %s" % ", ".join(empty))
        full = sum(b for ls in listing.values() for k, b in ls if selected(k, ALWAYS_EXCLUDE))
        reads = sum(b for ls in listing.values() for k, b in ls if selected(k, ALWAYS_EXCLUDE + READS_ONLY))
        os.makedirs(root, exist_ok=True)
        free = shutil.disk_usage(root).free
        reserve = int(task.get("reserve_bytes") or RESERVE_BYTES)
        sync = {"full_bytes": full, "reads_bytes": reads, "free_bytes": free, "reserve_bytes": reserve}
        if full + reserve <= free:
            sync.update(mode="full", filters=list(ALWAYS_EXCLUDE))
        elif reads + reserve <= free:
            sync.update(mode="reads-only", filters=list(ALWAYS_EXCLUDE + READS_ONLY),
                        why="free disk %.1f GB is short of the run folders' %.1f GB plus %.1f GB reserve: only the "
                            "files the report reads (%.1f GB)" % (free / 1e9, full / 1e9, reserve / 1e9, reads / 1e9))
        else:
            raise RuntimeError("free disk %.1f GB is short even of the files the report reads (%.1f GB plus %.1f GB "
                               "reserve)" % (free / 1e9, reads / 1e9, reserve / 1e9))
        prog.doc["sync"] = sync
        prog.step("syncing")
        t0 = time.time()
        path = {}
        for x in all_runs(runs):
            path[x["run"]] = os.path.join(root, x["stack_run"] or "-", "conductor", x["run"])
            s3_sync(x["s3"], path[x["run"]], sync["filters"], x.get("profile"))
        # D-203: the stack's own env.json (unmasked, beside conductor/ in the data bucket), from which the merged
        # build fills the values the captures recorded as <account>; deleted with the run folders below
        for st in sorted({(x["stack_run"], x["s3"], x.get("profile")) for x in all_runs(runs) if x.get("stack_run")}):
            m = st[1].split("/conductor/", 1)[0] if "/conductor/" in st[1] else None
            if m:
                try:
                    _aws(["s3", "cp", m + "/env.json", os.path.join(root, st[0], "env.json"), "--only-show-errors"],
                         st[2], timeout=120)
                except Exception as e:          # a report without the fills is still a report
                    prog.doc.setdefault("env_copy_errors", []).append("%s: %s" % (st[0], type(e).__name__))
        sync["sync_s"] = round(time.time() - t0)
        prog.doc["sync"] = sync
        prog.step("building")
        out = os.path.join(work, "out", task["dir"])
        if os.path.exists(out):
            shutil.rmtree(out)
        argv = [task["python"], "-m", "obench.cli", "report", "--campaign"] + [path[x["run"]] for x in runs["rounds"]]
        if runs["posts"]:
            argv += ["--post"] + [path[x["run"]] for x in runs["posts"]]
        if runs["val"]:
            argv += ["--val"] + [path[x["run"]] for x in runs["val"]]
        if runs.get("repro"):
            argv += ["--repro", path[runs["repro"]["run"]]]
            if runs.get("repro_post"):
                argv += ["--repro-post", path[runs["repro_post"]["run"]]]
        # D-117: the data section reads each tier's manifest from the rounds' data bucket (its name is redacted in
        # the run folders)
        dbk = next((x["s3"][5:].split("/", 1)[0] for x in runs["rounds"] if str(x.get("s3", "")).startswith("s3://")),
                   None)
        if dbk:
            argv += ["--dataset-bucket", dbk]
        for x in runs["rounds"]:        # D-212: each earlier attempt's cause, from its archived records
            for a in x.get("attempts") or []:
                uri = (x.get("attempt_archives") or {}).get(str(a.get("attempt")))
                if uri and not a.get("current"):
                    try:
                        a["cause"] = attempt_cause(attempt_records(uri, os.path.join(
                            work, "attempts", "%s-%s" % (x["run"], a.get("attempt"))), x.get("profile")))
                    except Exception as e:      # noqa: BLE001  the attempt shows the engine's halt reason instead
                        prog.doc.setdefault("attempt_errors", []).append("%s: %s" % (x["run"], type(e).__name__))
            att_ = x.get("attempts") or []
            for a, nxt in zip(att_, att_[1:]):    # D-231: were the stack's hosts up while the attempt stood halted
                uri = (x.get("attempt_archives") or {}).get(str(a.get("attempt")))
                if uri and a.get("end") and nxt.get("start") and "/runs/" in uri:
                    try:
                        a["halted_hosts"] = hosts_up(uri.split("/aborted-", 1)[0] + "/hostmon/", a["end"],
                                                     nxt.get("start"), x.get("profile"))
                    except Exception as e:      # noqa: BLE001  the halted hours stay unlabelled
                        prog.doc.setdefault("attempt_errors", []).append("%s hostmon: %s" % (x["run"],
                                                                                            type(e).__name__))
        att = {x["run"]: x["attempts"] for x in runs["rounds"] if x.get("attempts")}
        if att:                         # D-202: each round job's attempts, for the run cards and the stack table
            with open(os.path.join(work, "attempts.json"), "w") as f:
                json.dump(att, f, indent=1)
            argv += ["--attempts", os.path.join(work, "attempts.json")]
        # D-262: the round pages are rendered again from the synced run folders with this code (a scratch directory;
        # nothing is written to the run folders or to S3), so a round page's texts follow the merged report's code;
        # a round whose re-rendered numbers differ keeps its archived page, and the merged page says which
        argv += ["--rerender-rounds", "--name", task["name"], "--out", out]
        prog.doc["argv"] = argv
        t0 = time.time()
        env = dict(os.environ)
        if task.get("os_system"):        # D-453: the jobs' os_system, read by report.ossystem into the records
            env["OBENCH_OS_SYSTEM"] = json.dumps(task["os_system"], sort_keys=True)
        with open(os.path.join(work, "build.log"), "w") as log:
            r = subprocess.run(argv, cwd=task["harness"], stdout=log, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, env=env)
        prog.doc["build_s"] = round(time.time() - t0)
        if r.returncode != 0 or not os.path.isfile(os.path.join(out, "index.html")):
            with open(os.path.join(work, "build.log"), errors="replace") as f:
                tail = f.read()[-500:]
            raise RuntimeError("obench report --campaign exited %s: %s" % (r.returncode, tail))
        prog.step("installing")
        install(out, task["www_reports"], task["dir"])
        # the OS-OPT / ClickStack comparison is built beside it (obench.report.campaign.build_campaign)
        if os.path.isfile(os.path.join(out + "-clickstack", "index.html")):
            install(out + "-clickstack", task["www_reports"], task["dir"] + "-clickstack")
    finally:
        shutil.rmtree(root, ignore_errors=True)          # the run folders stay in S3


def install(out: str, www_reports: str, name: str) -> None:
    """Replace www/reports/<name>/ by the built directory: the publisher sees the old report or the new one."""
    os.makedirs(www_reports, exist_ok=True)
    dst = os.path.join(www_reports, name)
    old = os.path.join(os.path.dirname(out), ".old-" + name)
    if os.path.exists(old):
        shutil.rmtree(old)
    if os.path.exists(dst):
        shutil.move(dst, old)
    shutil.move(out, dst)
    shutil.rmtree(old, ignore_errors=True)


def main(argv=None) -> int:
    a = argv if argv is not None else sys.argv[1:]
    with open(a[0]) as f:
        task = json.load(f)
    os.makedirs(task["work"], exist_ok=True)
    prog = Progress(os.path.join(task["work"], "progress.json"))
    try:
        run(task, prog)
        prog.doc.update(state="ready", ended=_iso())
    except Exception as e:  # noqa: BLE001  the engine reads the error from progress.json
        prog.doc.update(state="failed", ended=_iso(), error="%s: %s" % (type(e).__name__, str(e)[:600]),
                        traceback=traceback.format_exc()[-2000:])
    prog.write()
    return 0 if prog.doc["state"] == "ready" else 1


if __name__ == "__main__":
    sys.exit(main())
