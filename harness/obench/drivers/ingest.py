# SPDX-License-Identifier: Apache-2.0
"""TC-ING-01 bulk ingest (and load prerequisites) with the G-03 row check; TC-STO-01 storage.

Systems: os (OS-OPT), ch and cs (the exporter and the ClickStack schema on the same ClickHouse nodes, each loaded
from the Parquet files with a load of its own and checked on its own). An OS-OPT load starts only after the pre-load
check (loaders.os_bulk.preload_check) and ends with G-21 (segment merges) and G-22 (the live mapping against its
schema file, obench.osmapping) on each loaded index.

Per target, two times from the last acknowledged write of the load:
  time to queryable  the first moment the engine's row count equals the manifest. OS-OPT is polled before the
                     harness's forced `_refresh` (which would hide the natural refresh), every QUERYABLE_POLL_S for
                     up to QUERYABLE_MAX_S; the forced refresh follows, so later tests start from the same state.
                     ClickHouse inserts are synchronous: its first count already equals the manifest.
  time to settled    the first of two consecutive polls with no merge running on the target and the same segment
                     (OS-OPT, index stats) or active part (ClickHouse, `system.parts` of the local tables on every
                     node) count. Measured by the conductor in a background thread (start_settle_watch) every
                     SETTLE_POLL_S, during the wait for background merges that G-04 does before the next unit, for at
                     most the G-04 settle limit; it never delays a unit. A target not settled by then is recorded as
                     "not settled after N s".

Load order (D-51): with `concurrent_targets`, the scored targets of the system load first, all at once, then the
remaining (unscored) targets, all at once. An unscored load running beside the scored one would take part of the
same requests-in-flight budget, so the scored rate would be diluted on the system that loads more targets. The
total number of requests is unchanged, so the load takes the same time; `groups` records each group's wall time.

TC-STO-01 reads the storage of a target only once it is settled (the same reading as the settle watch above), or at
the G-04 settle limit with "not settled after N s"; the wait is recorded per target.
"""
from __future__ import annotations

import os
import threading
import time

from .. import backends
from ..context import dataset, files_for
from ..rundir import write_json

SIGNAL = {"logs": "logs", "spans": "spans", "w2": "w2"}       # D-308: w2, the second workload's one table
OS_KEY = {"logs": "os_logs", "spans": "os_spans", "w2": "os_w2"}
DEFAULT_TARGETS = {"os": ["logs", "spans"], "ch": ["logs", "spans"], "cs": ["logs", "spans"]}


QUERYABLE_POLL_S = 1.0
QUERYABLE_MAX_S = 120.0
SETTLE_POLL_S = 5.0          # the cadence of the G-04 settle wait (obench.qualify.hooks)
SETTLE_MAX_S = 600.0         # the G-04 settle limit (env `health_settle_s`)


def wait_queryable(counts, want: dict, t_ack: dict, *, clock=time.time, sleep=time.sleep,
                   poll_s: float = QUERYABLE_POLL_S, max_s: float = QUERYABLE_MAX_S) -> dict:
    """Poll `counts(targets) -> {target: rows or None}` until every target's count equals want[target].
    -> {target: {"time_to_queryable_s": s from t_ack[target]} or {"queryable": False, "note": ...}}."""
    out, todo = {}, [t for t in want]
    t0 = clock()
    polls = 0
    while todo:
        got = counts(list(todo))
        polls += 1
        now = clock()
        for t in list(todo):
            if got.get(t) is not None and int(got[t]) == int(want[t]):
                out[t] = {"time_to_queryable_s": round(max(0.0, now - t_ack[t]), 3), "queryable_polls": polls}
                todo.remove(t)
        if not todo:
            break
        if now - t0 >= max_s:
            for t in todo:
                out[t] = {"queryable": False, "time_to_queryable_s": None, "last_count": got.get(t),
                          "note": "not queryable after %.0f s without a forced refresh" % (now - t_ack[t])}
            break
        sleep(poll_s)
    return out


def watch_settled(read, targets: list, t_ack: dict, *, clock=time.time, sleep=time.sleep,
                  poll_s: float = SETTLE_POLL_S, max_s: float = SETTLE_MAX_S, stop=None) -> dict:
    """Poll `read(targets) -> {target: (merges running, segments or parts)}`; a target is settled at the first of
    two consecutive polls with 0 merges and the same count. -> {target: {"time_to_settled_s", "segments"} or
    {"settled": False, "note": "not settled after N s"}}."""
    out, prev = {}, {}
    todo = list(targets)
    t0 = clock()
    while todo:
        now = clock()
        try:
            got = read(list(todo))
        except Exception as e:  # noqa: BLE001  a failed reading ends the watch for the remaining targets
            for t in todo:
                out[t] = {"settled": False, "time_to_settled_s": None,
                          "note": "not measured: %s: %s" % (type(e).__name__, str(e)[:200])}
            return out
        for t in list(todo):
            m, n = got.get(t) or (None, None)
            quiet = m is not None and int(m) == 0
            p = prev.get(t)
            if quiet and p is not None and p[1] == 0 and p[2] == n:
                out[t] = {"settled": True, "time_to_settled_s": round(max(0.0, p[0] - t_ack[t]), 3), "segments": n}
                todo.remove(t)
            prev[t] = (now, m, n)
        if not todo or (stop is not None and stop.is_set()):
            break
        if now - t0 >= max_s:
            break
        sleep(poll_s)
    for t in todo:
        p = prev.get(t) or (clock(), None, None)
        out[t] = {"settled": False, "time_to_settled_s": None, "merges": p[1], "segments": p[2],
                  "note": "not settled after %.0f s" % (p[0] - t_ack[t])}
    return out


def _want(ds: dict, target: str):
    c = ((ds.get("manifest") or {}).get("checksums") or {}).get(SIGNAL[target]) or {}
    return c.get("count")


def _os_index(env, target):
    from ..env import names
    return names(env)[OS_KEY[target]]


def counts_reader(env: dict, system: str):
    """-> counts(targets) -> {target: rows}: OS-OPT a PPL count (no refresh), ClickHouse count() of the table."""
    if system == "os":
        from ..backends.ppl import PplBackend
        be = PplBackend(env)

        def counts(ts):
            out = {}
            for t in ts:
                r = be.execute("source=%s | stats count() as n" % _os_index(env, t), timeout_s=60,
                               query_id="queryable-%s" % t)
                out[t] = int(r.rows[0][0]) if r.ok and r.rows else None
            return out
        return counts
    from ..backends.chhttp import ChHttp
    from ..loaders.ch_insert import database, table
    h = ChHttp(env)

    def counts(ts):
        return {t: int(h.query("SELECT count() FROM %s.%s" % (database(env, system, t), table(system, t)))["rows"][0][0])
                for t in ts}
    return counts


def settle_reader(env: dict, system: str):
    """-> read(targets) -> {target: (merges running, segments or active parts)}."""
    if system == "os":
        from ..backends.ppl import os_http
        o = os_http(env)

        def read(ts):
            out = {}
            for t in ts:
                code, j = o.json("GET", "/%s/_stats/merge,segments" % _os_index(env, t), timeout_s=60)
                if code != 200:
                    raise RuntimeError("index stats HTTP %s" % code)
                sh = (j or {}).get("_shards") or {}
                if sh.get("failed") or (sh.get("total") is not None and sh.get("successful") != sh.get("total")):
                    # D-397: counters of some shards only are no reading of the index
                    raise RuntimeError("index stats from %s of %s shards (%s failed)" % (
                        sh.get("successful"), sh.get("total"), sh.get("failed")))
                tot = ((j.get("_all") or {}).get("total") or {})
                cur, cnt = (tot.get("merges") or {}).get("current"), (tot.get("segments") or {}).get("count")
                if cur is None or cnt is None:          # D-391: a reading without the counters is not a quiet one
                    raise RuntimeError("index stats without merges.current or segments.count")
                out[t] = (int(cur), int(cnt))
            return out
        return read
    from ..backends.chhttp import ChHttp
    from ..loaders.ch_insert import database, table
    h = ChHttp(env)

    def read(ts):
        out = {t: [0, 0] for t in ts}
        for host in h.hosts:
            for t in ts:
                local, db = table(system, t) + "_local", database(env, system, t)
                r = h.query("SELECT (SELECT count() FROM system.merges WHERE database = '%s' AND table = '%s'), "
                            "(SELECT count() FROM system.parts WHERE database = '%s' AND table = '%s' AND active)"
                            % (db, local, db, local), host=host, timeout_s=60)
                m, n = r["rows"][0]
                out[t][0] += int(m)
                out[t][1] += int(n)
        return {t: tuple(v) for t, v in out.items()}
    return read


def queryable(env: dict, system: str, ds: dict, t_ack: dict) -> dict:
    """Time to queryable of the loaded targets (before any forced refresh). Fake env: nothing measured here."""
    want = {t: _want(ds, t) for t in t_ack if _want(ds, t) is not None}
    if not want:
        return {}
    return wait_queryable(counts_reader(env, system), want, t_ack,
                          max_s=float((env.get("loader") or {}).get("queryable_max_s", QUERYABLE_MAX_S)))


def start_settle_watch(env: dict, system: str, ad: str, result: dict):
    """Conductor, after a load unit: watch every loaded target until it settles (background thread; it writes
    settle.json and the time_to_settled_s of each target into the unit's result.json). -> the thread or None."""
    from ..rundir import read_json
    tg = (result or {}).get("targets") or {}
    t_ack = {t: v["last_ack_wall"] for t, v in tg.items() if isinstance(v, dict) and v.get("last_ack_wall")}
    if not t_ack or env.get("kind") == "fake" or system not in ("os", "ch", "cs"):
        return None
    max_s = float(env.get("health_settle_s", SETTLE_MAX_S))

    def go():
        try:
            r = watch_settled(settle_reader(env, system), list(t_ack), t_ack, max_s=max_s)
        except Exception as e:  # noqa: BLE001  recorded, never fatal to the conductor
            r = {t: {"settled": False, "time_to_settled_s": None, "note": "not measured: %s" % e} for t in t_ack}
        write_json(os.path.join(ad, "settle.json"), {"system": system, "poll_s": SETTLE_POLL_S, "max_s": max_s,
                                                     "targets": r})
        try:
            mf = final_merges(env, system, ad, list(t_ack)) if system == "os" else None
        except Exception:  # noqa: BLE001  evidence for the reports; the settle reading is written regardless
            mf = None
        res = read_json(os.path.join(ad, "result.json"), {}) or {}
        if mf:
            res["merge_failures"] = mf
        res["settle_watch"] = "ended"
        for t, v in r.items():
            if t in (res.get("targets") or {}):
                res["targets"][t]["time_to_settled_s"] = v.get("time_to_settled_s")
                if not v.get("settled"):
                    res["targets"][t]["settled_note"] = v.get("note")
        write_json(os.path.join(ad, "result.json"), res)
    # "started" without settle.json tells a resumed conductor or a rerun that the watch died (note_lost_settle)
    result["settle_watch"] = "started"
    write_json(os.path.join(ad, "result.json"), result)
    th = threading.Thread(target=go, daemon=True, name="settle-%s" % system)
    th.start()
    return th


def final_merges(env: dict, system: str, ad: str, targets: list, check=None) -> dict | None:
    """D-179: the settle watch's last reading of the OS-OPT merge stats (merge-final.json), once no merge runs or its
    limit passed: the failed merges and the segment counts the query units read. -> the failed merges per index
    (obench.mergefail.indices_of), or None. Evidence for the reports only; a reading that fails is recorded."""
    from .. import mergefail
    rec = merge_record(env, [_os_index(env, t) for t in targets], check=check)
    rec["reading"] = "after the settle watch"
    write_json(os.path.join(ad, mergefail.FINAL), rec)
    return mergefail.indices_of(rec) or None


def item_failure_summary(recs: list) -> dict:
    """D-169: the OS-OPT bulk item failures of one target's request records (bulks-*.jsonl): failed items by status
    and error type (every failed item, re-sent or not), the items re-sent after a transient failure, the items that
    still failed (errors), and the first reason recorded."""
    by = {}
    for r in recs:
        for k, v in (r.get("failures") or {}).items():
            by[k] = by.get(k, 0) + int(v)
    return {"item_failures": dict(sorted(by.items())),
            "item_retries": sum(int(r.get("items_retry") or 0) for r in recs),
            "items_failed": sum(int(r.get("items_err") or 0) for r in recs),
            "item_failure_reason": next((r["reason"] for r in recs if r.get("reason")), None)}


def _normalize_load_stats(st: dict, rows_loaded: int) -> None:
    """Fill the contract keys (rows, seconds, errors, rejected) from the engine loaders' own statistics."""
    tot = st.get("totals") or {}
    st.setdefault("rows", int(tot.get("docs") or rows_loaded or 0))
    st.setdefault("seconds", float(st.get("wall_s") or 0.0))
    if not isinstance(st.get("errors"), (int, float)):
        st["errors"] = int(tot.get("item_errors") or 0) + (len(st["errors"]) if isinstance(st.get("errors"), list) else 0)
    st.setdefault("rejected", int(tot.get("retries_429") or 0) + int(tot.get("item_retries_429") or 0))
    if "item_failures" in tot:                  # D-169: OS-OPT bulk item failures
        st.setdefault("item_failures", tot["item_failures"])
        st.setdefault("item_retries", int(tot.get("item_retries_transient") or 0))
        st.setdefault("items_failed", int(tot.get("item_errors") or 0))
        st.setdefault("item_failure_reason", tot.get("item_failure_reason"))
        if (tot.get("item_resent") or tot.get("bulks_resent_502") or tot.get("bulks_resent_no_response")
                or tot.get("retries_429")):     # D-176, D-278
            st.setdefault("with_retries", {"items_resent": tot.get("item_resent") or {},
                                           "bulks_resent": int(tot.get("bulks_resent_502") or 0) +
                                           int(tot.get("bulks_resent_no_response") or 0) +
                                           int(tot.get("retries_429") or 0),
                                           "retry_s": round(float(tot.get("retry_s") or 0), 3)})
    if st["seconds"]:
        st.setdefault("rows_per_s", st["rows"] / st["seconds"])


def _aborted(x: dict) -> bool:
    """A file the loader did not send because another of the client's requests could not be resolved (D-174: the
    OS-OPT loader's AmbiguousBulkError abort as well as the ClickHouse loader's)."""
    return bool(x.get("aborted")) or "load aborted" in str(x.get("error") or "")[:60]


def load_failure_text(bad: list, limit: int = 4000) -> str:
    """The failure of a concurrent load (D-172): per failed client loader the failed files first, each with its
    target, file (and slice), node, status and reason, and the count of files it then did not send; the raw
    records follow, cut to `limit` characters, so the cut never hides which file failed and why."""
    import json
    heads = []
    for w in bad:
        if not isinstance(w, dict):
            heads.append("client %s: loader exited with an error" % w)
            continue
        pf = [x for x in (w.get("per_file") or []) if isinstance(x, dict) and x.get("error")]
        real = [x for x in pf if not _aborted(x)]
        h = "%s loader, %s files: %d failed, %d not sent after a failure" % (
            w.get("system"), w.get("files"), len(real), len(pf) - len(real))
        if w.get("error"):
            h += "; loader error: %s" % str(w["error"])[:500]
        for x in real[:5]:
            part = " slice %s" % x["slice"] if "slice" in x else " bulk %s" % x["bulk"] if "bulk" in x else ""
            where = str(x.get("host") or "").split(".")[0] or (w.get("client") or "the client")
            why = x.get("error") if not x.get("reason") else "%s (%s)" % (x["error"], x["reason"])
            h += "; %s %s%s on %s: status %s: %s" % (
                x.get("target"), x.get("file"), part, where, x.get("status"), " ".join(str(why).split())[:400])
        heads.append(h)
    msg = " | ".join(heads)
    return msg + " | records: " + json.dumps(bad, default=str)[:max(0, limit - len(msg))]


class LoadStopped(RuntimeError):
    """D-195: a concurrent load stopped on an outcome no client could resolve (obench.loaderrors.load_stop)."""

    def __init__(self, stop: dict, msg: str):
        super().__init__(msg)
        self.stop = stop


def _load_concurrent(env: dict, system: str, ds: dict, targets: list, out_dir: str, ls: dict) -> dict:
    """All targets at once from every client at the frozen loader setting (env `loader`: os_procs / ch_procs =
    requests in flight in total, bulk_mb); per target: rows, seconds from the load start to its last request,
    errors and 429s, from the per-request records."""
    import json
    import time

    from ..loaders import multi
    from ..loaders.ch_insert import ChLoader
    from ..loaders.os_bulk import OsLoader
    if system == "os":
        from ..loaders.os_bulk import CREATED_FILE
        recs = [OsLoader().ensure_index(env, t) for t in targets]
        write_json(os.path.join(out_dir, CREATED_FILE), recs)        # D-390: what each new index was created with
    else:
        for t in targets:
            ChLoader(system).ensure_schema(env, t)
    lp = multi.load_path(env, ds, system, ls)        # pre-built or Parquet path and its setting (D-70)
    conc = lp["conc"]
    files = {t: files_for(ds, SIGNAL[t]) for t in targets}
    t0 = time.time()
    res = multi.run(env, system, files, conc, out_dir, bulk_mb=lp["bulk_mb"],
                    rows_of=multi.rows_by_file(ds), prebuilt=lp["prebuilt"])
    wall = time.time() - t0
    bad = [w for w in res["workers"] if w.get("error") or w.get("failed")] + \
        [c for c, rc in res["rc"].items() if rc != 0]
    if bad:
        from ..loaderrors import load_stop
        ls_ = load_stop(os.path.dirname(out_dir.rstrip("/")), system, load_dir=out_dir)
        if ls_:                 # D-195: an outcome no client could resolve stopped the load; its line comes first
            raise LoadStopped(ls_, "%s | concurrent load: a client loader failed: %s" % (
                ls_["text"], load_failure_text(bad)))
        raise RuntimeError("concurrent load: a client loader failed: %s" % load_failure_text(bad))
    recs = multi._records(out_dir, system)
    from ..env import names
    nm = names(env)
    key = OS_KEY
    per = {}
    for t in targets:
        mine = [r for r in recs if (r.get("index") == nm[key[t]] if system == "os" else r.get("target") == t)]
        end = max([r["t"] for r in mine] or [t0])
        if system == "os":
            rows = sum(r["docs"] - r.get("items_429", 0) - r.get("items_err", 0) - r.get("items_retry", 0)
                       - r.get("items_unresolved", 0) for r in mine if r.get("code") == 200)
            # D-176, D-278: a whole bulk answered 502, or without a response, and sent again is a retry, not an error;
            # its re-send is counted
            errs = sum(r.get("items_err", 0) + r.get("items_unresolved", 0) +
                       (0 if r.get("code") in (200, 429) or r.get("outcome") == "re-sent" else 1) for r in mine)
            rej = sum((1 if r.get("code") == 429 else 0) + r.get("items_429", 0) for r in mine)
            fails = item_failure_summary(mine)
        else:
            rows = sum(r.get("rows", 0) for r in mine if r.get("status") == 200 and not r.get("error"))
            errs = sum(1 for r in mine if r.get("status") != 200 or r.get("error"))
            rej = 0
            fails = None
        # D-165: the records can only hold this load's requests; more acknowledged rows than the manifest gives the
        # target's files means records of another load were counted
        man_rows = sum(int(f.get("rows") or 0) for f in ds["manifest"].get("files", []) if f.get("signal") == SIGNAL[t])
        if man_rows and rows > man_rows:
            raise RuntimeError("concurrent load: the request records of %s count %d rows, more than the %d rows of "
                               "its files in the manifest (records of another load under %s)"
                               % (t, rows, man_rows, out_dir))
        per[t] = {"system": system, "target": t, "rows": rows, "seconds": round(end - t0, 3), "errors": errs,
                  "rejected": rej, "requests": len(mine), "concurrent": True, "conc": conc,
                  "bulk_mb": lp["bulk_mb"], "clients": res["clients"], "worker_rc": res["rc"],
                  "prebuilt": lp["path"] == "prebuilt",
                  "load_path": {k: v for k, v in lp.items() if k != "prebuilt"}, "_end": end}
        if fails is not None:
            per[t].update(fails)
            from ..loaderrors import flag_of_records
            fl = flag_of_records(mine)          # D-176: the load re-sent something: the "with retries" flag
            if fl:
                per[t]["with_retries"] = fl
    # every ambiguous request (no response, 5xx): it stopped the load, since no row id tells what it applied
    for w in res["workers"]:
        for pf in w.get("per_file") or []:
            if not isinstance(pf, dict):
                continue
            t = pf.get("target") or next((x for x in targets if nm[key[x]] == pf.get("index")), None)
            if t in per:     # D-142: attribute keys the strict OS-OPT mapping could not take, per key
                for k, v in (pf.get("unmapped") or {}).items():
                    per[t].setdefault("unmapped", {})[k] = per[t].get("unmapped", {}).get(k, 0) + v
            if not pf.get("ambiguous"):
                continue
            t = pf.get("target") or next((x for x in targets if nm[key[x]] == pf.get("index")), None)
            if t in per:
                per[t].setdefault("ambiguous", []).extend(dict(a, file=pf.get("file")) for a in pf["ambiguous"])
    for t in targets:
        per[t]["ambiguous_requests"] = len(per[t].get("ambiguous") or [])
        per[t]["last_ack_wall"] = per[t].pop("_end")          # wall time of the target's last acknowledged write
    if system == "os":
        from ..tuning import os_after_load
        for t in targets:
            os_after_load(env, nm[key[t]])          # T1 load candidates: e.g. refresh_interval back to its default
    # time to queryable, before the forced refresh on OS-OPT
    for t, v in queryable(env, system, ds, {t: per[t]["last_ack_wall"] for t in targets}).items():
        per[t].update(v)
    if system == "os":
        from ..backends.ppl import os_http
        for t in targets:
            os_http(env).json("POST", "/%s/_refresh" % nm[key[t]], timeout_s=600)
    with open(os.path.join(out_dir, "concurrent-load.json"), "w") as f:
        json.dump({"wall_s": wall, "targets": per, "setting": ls,
                   "load_path": {k: v for k, v in lp.items() if k != "prebuilt"}}, f, indent=1, default=str)
    per["_wall_s"] = wall
    return per


DEFAULT_SCORED = ["logs", "spans"]


MERGE_CHECK = "merge-check.json"
MAPPING_CHECK = "mapping-check.json"
PRELOAD_CHECK = "preload-check.json"


def merge_record(env: dict, indices: list, check=None) -> dict:
    """G-21 (D-146, D-179) record of an OS-OPT load: the merge stats of every loaded index
    (loaders.os_bulk.merge_check); a reading that fails is recorded with its reason. G-21 reports and never blocks."""
    from ..loaders.os_bulk import merge_check
    try:
        return (check or merge_check)(env, indices)
    except Exception as e:  # noqa: BLE001
        return {"gate": "G-21", "status": "fail", "detail": "merge stats: %s: %s" % (type(e).__name__, str(e)[:300]),
                "indices": {}}


def mapping_record(env: dict, indices: dict, check=None) -> dict:
    """G-22 record of an OS-OPT load: the live mapping of every loaded index ({target: index}) against its schema
    file's rules (loaders.os_bulk.mapping_check); a reading that fails is a failed gate, recorded with its reason."""
    from ..loaders.os_bulk import mapping_check
    try:
        return (check or mapping_check)(env, indices)
    except Exception as e:  # noqa: BLE001
        return {"gate": "G-22", "status": "fail", "detail": "mapping: %s: %s" % (type(e).__name__, str(e)[:300]),
                "indices": {}}


def capture_os_indices(env: dict, indices: list, ad: str, capture=None) -> dict:
    """D-120: the domain record and each loaded index's live settings and mapping -> os-indices.json. Evidence for the
    report only: a failed capture is recorded in the file and never fails the load."""
    from ..qualify import osinfo
    path = os.path.join(ad, "os-indices.json")
    try:
        return (capture or osinfo.capture)(env, indices, path)
    except Exception as e:  # noqa: BLE001 - evidence capture must not fail a load that passed G-03
        rec = {"error": "%s: %s" % (type(e).__name__, str(e)[:300]), "indices_requested": indices}
        write_json(path, rec)
        return rec


def capture_ch_tables(env: dict, ad: str, tier: str | None = None, capture=None) -> dict:
    """D-125: every node's version, timezone, tables (SHOW CREATE TABLE, columns, indexes), cluster and changed
    settings, the loaded pod names and the dataset's Parquet schema -> ch-tables.json. Evidence for the report only:
    a failed capture is recorded in the file and never fails the load."""
    from ..qualify import chinfo
    path = os.path.join(ad, "ch-tables.json")
    try:
        return (capture or chinfo.capture)(env, path, tier=tier)
    except Exception as e:  # noqa: BLE001 - evidence capture must not fail a load that passed G-03
        rec = {"error": "%s: %s" % (type(e).__name__, str(e)[:300])}
        write_json(path, rec)
        return rec


def load_groups(targets: list, scored: list | None = None) -> list:
    """D-51: [(targets, scored)] in load order: the scored targets in plan order, then the rest; no empty group."""
    sc = DEFAULT_SCORED if scored is None else list(scored)
    g1 = [t for t in targets if t in sc]
    g2 = [t for t in targets if t not in sc]
    return [(g, flag) for g, flag in ((g1, True), (g2, False)) if g]


def confirm_dropped(env: dict, dropped: list, http=None) -> None:
    """D-389: every OS-OPT index (or daily alias) a fresh load dropped is gone before the load creates it again: a
    DELETE answered other than 200 or 404, or an index that still answers HEAD 200, raises, so the bulk never writes
    into the index of an earlier run."""
    from ..backends.ppl import os_http
    o = http or os_http(env)
    for rec in dropped or []:
        idx, code = (rec or {}).get("index"), (rec or {}).get("status")
        if not idx:
            continue
        head, _ = o.json("HEAD", "/%s" % idx)
        if head == 404:
            continue
        raise RuntimeError("D-389: %s still exists after its drop (DELETE HTTP %s, HEAD HTTP %s); the fresh load "
                           "does not write into it: delete it, then restart the job" % (idx, code, head))


def load_targets(ctx, tier: str, targets: list, env: dict | None = None, scored: list | None = None) -> dict:
    env = env or ctx.env
    ds = dataset(env, tier)
    env["_dataset_manifest"] = ds["manifest"]
    loader = backends.make_loader(env, ctx.system)
    if ctx.system == "os":
        from .. import loadoverride
        if loadoverride.index_settings(env):
            # D-446: a rerun's index settings are checked against every target's layout before anything is dropped
            # or created (a key the layout sets itself, or the daily logs layout, is refused here)
            from ..loaders.os_bulk import index_body
            for t in targets:
                index_body(env, t)
    dropped = []
    drop = getattr(loader, "drop", None)
    if drop and env.get("kind") != "fake":
        # the targets of a round have fixed names; drop leftovers of an earlier run so the load starts empty
        dropped = [drop(env, t) for t in targets]
        from ..loaders.os_bulk import OsLoader
        if isinstance(loader, OsLoader):
            confirm_dropped(env, dropped)            # D-389: no bulk goes to an index that survived its drop
    else:
        dropped = []
    ls = env.get("loader") or {}
    if ctx.system == "os" and env.get("kind") != "fake":
        # an attribute key the index layout cannot hold stops the load before anything is sent
        from ..loaders.os_bulk import preload_check
        try:
            pre = preload_check(ds, [SIGNAL[t] for t in targets], env)
        except RuntimeError as e:
            write_json(os.path.join(ctx.ad, PRELOAD_CHECK), {"ok": False, "error": str(e)})
            raise
        write_json(os.path.join(ctx.ad, PRELOAD_CHECK), pre)
    sampler = None
    place = getattr(loader, "place_shards", None)
    if place and env.get("kind") != "fake":
        # D-274: the round's OS-OPT indexes are created here and their shard placement checked (evened when uneven,
        # the unit failed when it stays uneven) before the first bulk; then sampled every 60 s until the load ends
        sampler = place(env, ds["manifest"], targets, [_os_index(env, t) for t in targets], ctx.ad)
    try:
        per, groups = _load_all(ctx, env, ds, loader, targets, scored, ls)
    finally:
        if sampler is not None:
            sampler.stop()
    return _after_load(ctx, env, ds, loader, targets, tier, per, groups, dropped)


def _load_all(ctx, env, ds, loader, targets, scored, ls) -> tuple:
    per = {}
    if getattr(ctx, "live", None) is not None:
        from ..context import files_for as _ff
        from ..loaders.multi import rows_by_file
        rb = rows_by_file(ds)
        ctx.live.load(sum(rb.get(f, 0) for t in targets for f in _ff(ds, SIGNAL[t])), os.path.join(ctx.ad, "load"))
    groups = []
    if ls.get("concurrent_targets") and env.get("kind") != "fake":
        # D-51: the scored group first (records under load/), then the unscored group (records under load/group2/);
        # each target's seconds count from its own group's start
        root = os.path.join(ctx.ad, "load")
        for k, (g, flag) in enumerate(load_groups(targets, scored)):
            gp = _load_concurrent(env, ctx.system, ds, g, root if k == 0 else os.path.join(root, "group%d" % (k + 1)),
                                  ls)
            gw = gp.pop("_wall_s")
            per.update(gp)
            groups.append({"targets": list(g), "wall_s": gw, "scored": flag})
    for t in targets:
        if t in per:
            st = per[t]
        else:
            files = files_for(ds, SIGNAL[t])
            tdir = os.path.join(ctx.ad, "load", t)
            os.makedirs(tdir, exist_ok=True)
            st = loader.load(env, ds["manifest"], t, files, tdir)
            st.setdefault("last_ack_wall", time.time())
            if env.get("kind") != "fake" and ctx.system in ("ch", "cs") and "time_to_queryable_s" not in st:
                st.update(queryable(env, ctx.system, ds, {t: st["last_ack_wall"]}).get(t) or {})
            per[t] = st
    return per, groups


def _after_load(ctx, env, ds, loader, targets, tier, per, groups, dropped) -> dict:
    checks = {}
    wall = None
    if groups:
        sc = [g for g in groups if g["scored"]]
        wall = sc[0]["wall_s"] if sc else sum(g["wall_s"] for g in groups)
    # G-03: the row check of every target against the dataset (obench.rowcheck)
    from .. import rowcheck
    exp = rowcheck.expected(ds, sorted({SIGNAL[t] for t in targets}))
    for t in targets:
        try:
            got = loader.row_check(env, t, exp[SIGNAL[t]])
            unm = (per.get(t) or {}).get("unmapped") or {}
            ok, diff = rowcheck.with_unmapped(*rowcheck.compare(exp[SIGNAL[t]], got), unm)
            checks[t] = {"equal": ok, "engine": got, "expected": exp[SIGNAL[t]], "diff": diff,
                         "unmapped": sum(unm.values())}
        except Exception as e:  # noqa: BLE001  a reading that fails is a failed check, recorded with its reason
            got, checks[t] = {}, {"equal": False, "error": "%s: %s" % (type(e).__name__, str(e)[:500]),
                                  "expected": exp[SIGNAL[t]]}
            if getattr(e, "info", None):         # D-178: the query, HTTP status and error text as the client got them
                checks[t]["unreadable"] = {"query": str(e.info.get("query") or "")[:600],
                                           "http_status": e.info.get("http_status"),
                                           "error": str(e.info.get("error") or "")[:1500]}
        _normalize_load_stats(per[t], int((got.get("totals") or {}).get("rows") or 0))
    write_json(os.path.join(ctx.ad, "load-check.json"), {"tier": tier, "manifest": ds.get("manifest_path"),
                                                          "check": "row check (obench.rowcheck)",
                                                          "targets": checks})
    if ctx.system == "os" and env.get("kind") != "fake":
        from .. import oslayout
        lg = oslayout.logs_name(env)
        if lg and "logs" in targets:
            # D-299: every field any day index maps, in the mapping of every index behind the alias (no document
            # changes), before G-22 reads them
            from ..backends.ppl import os_http
            try:
                al = oslayout.align_mappings(os_http(env), lg)
            except Exception as e:  # noqa: BLE001  recorded; G-22 and the queries show what is missing
                al = {"errors": ["%s: %s" % (type(e).__name__, str(e)[:300])]}
            write_json(os.path.join(ctx.ad, oslayout.ALIGN_FILE), al)
        conc = oslayout.expand(env, [_os_index(env, t) for t in targets])     # D-299: each index behind an alias
        capture_os_indices(env, conc, ctx.ad)
        mrec = merge_record(env, conc)
        write_json(os.path.join(ctx.ad, MERGE_CHECK), mrec)
        write_json(os.path.join(ctx.ad, MAPPING_CHECK), mapping_record(env, {t: _os_index(env, t) for t in targets}))
    if ctx.system in ("ch", "cs") and env.get("kind") != "fake":
        capture_ch_tables(env, ctx.ad, tier)
    for g in groups:
        g["rows"] = sum(int(per[t].get("rows") or 0) for t in g["targets"])
        g["rows_per_s"] = g["rows"] / g["wall_s"] if g["wall_s"] else 0.0
    out = {"tier": tier, "targets": per, "identity": {t: c["equal"] for t, c in checks.items()},
           "loader": loader, "dropped_before_load": dropped, "concurrent_wall_s": wall}
    unread = {t: c["unreadable"] for t, c in checks.items() if c.get("unreadable")}
    if unread:
        out["row_check_unreadable"] = unread
    if ctx.system == "os" and env.get("kind") != "fake":
        from .. import mergefail
        mf = mergefail.indices_of(mrec)
        if mf:                  # D-179: the failed merges per index, reported (Mission Control reads result.json)
            out["merge_failures"] = mf
    if groups:
        out["groups"] = groups
    return out


LOAD_ERRORS = "load-errors.json"


def write_load_errors(ad: str) -> dict:
    """D-176: <attempt>/load-errors.json, the unit's load errors from its clients' records (obench.loaderrors) and
    the one line Mission Control shows; written after every load, also one that stopped. Never fails the unit."""
    try:
        from .. import loaderrors
        s = loaderrors.for_unit(ad)
        doc = {"targets": {k: dict(v, requests=(v.get("requests") or [])[:20]) for k, v in s.items()},
               "mc_line": loaderrors.mc_line(s), "with_retries": {k: v["flag"] for k, v in s.items() if v.get("flag")}}
        unres = any(e.get("unresolved") for v in s.values() for e in v.get("groups") or [])
        stop = loaderrors.load_stop(ad) if unres else None
        if stop:                    # D-195: the load stopped on an outcome no client could resolve
            doc["load_stop"] = stop
        write_json(os.path.join(ad, LOAD_ERRORS), doc)
        return doc
    except Exception as e:  # noqa: BLE001  the record is for people; the gates read the load itself
        write_json(os.path.join(ad, LOAD_ERRORS), {"error": "%s: %s" % (type(e).__name__, str(e)[:300])})
        return {}


def run_ingest(ctx) -> dict:
    p = ctx.params
    targets = (p.get("targets") or DEFAULT_TARGETS).get(ctx.system, DEFAULT_TARGETS[ctx.system])
    ctx.env["load_params"] = dict(p.get("load_params") or {})
    want = list(p.get("scored_targets") or DEFAULT_SCORED)
    try:
        r = load_targets(ctx, p.get("tier") or ctx.plan.tier, targets, scored=want)
    finally:
        write_load_errors(ctx.ad)
    r.pop("loader")
    scored = [t for t in want if t in r["targets"]]
    rows = sum(r["targets"][t]["rows"] for t in scored)
    if r.get("concurrent_wall_s") is not None:
        # the scored targets load at once, before the unscored ones (D-51): the scored rate is the scored rows over
        # the time until the last scored target finished; the rate over every target is every row over the walls of
        # both groups, reported beside it
        secs = max(r["targets"][t]["seconds"] for t in scored) if scored else 0.0
        all_rows = sum(v["rows"] for v in r["targets"].values())
        total = sum(g["wall_s"] for g in r.get("groups") or []) or r["concurrent_wall_s"]
        r["all_targets_rows_per_s"] = all_rows / total if total else 0.0
        r["loader_setting"] = dict(ctx.env.get("loader") or {})
    else:
        secs = sum(r["targets"][t]["seconds"] for t in scored)
    r.update(scored_targets=scored, rows=rows, seconds=secs, rows_per_s=rows / secs if secs else 0.0,
             prereq=ctx.step.prereq, status="ok" if all(r["identity"].values()) else "fail")
    return r


def wait_settled(read, targets: list, *, clock=time.time, sleep=time.sleep, poll_s: float = SETTLE_POLL_S,
                 max_s: float = SETTLE_MAX_S) -> dict:
    """TC-STO-01: poll the settle reading (watch_settled's) from now until every target is settled or max_s.
    -> {target: {"settled": bool, "settle_wait_s": s, ["settle_note": "not settled after N s"]}}."""
    t0 = clock()
    resumed = {}
    while True:
        left = max(0.0, max_s - (clock() - t0))
        got = watch_settled(read, targets, {t: t0 for t in targets}, clock=clock, sleep=sleep, poll_s=poll_s,
                            max_s=left)
        if not all((got.get(t) or {}).get("settled") for t in targets):
            break
        # D-391: one more reading of every target at once: each one still quiet with the count it settled at, else
        # a target that went quiet early merged again, and the wait starts over (within max_s)
        try:
            now = read(list(targets))
        except Exception as e:  # noqa: BLE001
            got = {t: {"settled": False, "note": "not measured: %s: %s" % (type(e).__name__, str(e)[:200])}
                   for t in targets}
            break
        resumed = {t: now.get(t) for t in targets
                   if (now.get(t) or (None, None))[0] != 0 or (now.get(t) or (None, None))[1] != got[t].get("segments")}
        if not resumed:
            break
        if clock() - t0 >= max_s:
            for t in resumed:
                got[t] = {"settled": False, "note": "merging again after it was quiet"}
            break
        sleep(poll_s)
    w = round(max(0.0, clock() - t0), 3)          # the delay before the storage read (the same for every target)
    out = {}
    for t in targets:
        v = got.get(t) or {}
        if v.get("settled"):
            # D-401: the segments (OS-OPT) or active parts (ClickHouse) of the confirmed quiet reading
            out[t] = {"settled": True, "settle_wait_s": w, "settle_count": v.get("segments")}
        else:
            out[t] = {"settled": False, "settle_wait_s": w,
                      "settle_note": v.get("note") if str(v.get("note") or "").startswith(("not measured",
                                                                                            "merging again"))
                      else "not settled after %.0f s" % w}
    return out


def storage_settle(env: dict, system: str, targets: list, p: dict, read=None) -> dict:
    """Wait for every target to settle before TC-STO-01 reads its bytes (both systems; G-04 already leaves
    ClickHouse settled, so its wait is about 0). Fake env: no wait."""
    if env.get("kind") == "fake" and read is None:
        return {}
    max_s = float(p.get("settle_max_s", env.get("health_settle_s", SETTLE_MAX_S)))
    try:
        return wait_settled(read or settle_reader(env, system), list(targets), max_s=max_s)
    except Exception as e:  # noqa: BLE001  the storage is read anyway; the reason is recorded
        return {t: {"settled": False, "settle_wait_s": None, "settle_note": "not measured: %s" % str(e)[:200]}
                for t in targets}


def run_storage(ctx) -> dict:
    """TC-STO-01 (obench.loaders.sizes): settle first, then one read-only reading of every target's sizes and rows
    (and the domain or cluster), the dataset's Parquet sizes, the derived ratios and the cross-checks. The unit
    fails when a size cannot be read, a row count differs from the manifest or, D-384, a target had not settled when
    it was read (the sizes are kept; the unit is measured again once the merges end); any failed cross-check is
    listed with both values (`check_failures`)."""
    from ..loaders import sizes
    p = ctx.params
    targets = (p.get("targets") or DEFAULT_TARGETS).get(ctx.system, DEFAULT_TARGETS[ctx.system])
    ds = dataset(ctx.env, p.get("tier") or ctx.plan.tier)
    ctx.env["_dataset_manifest"] = ds["manifest"]
    settle = storage_settle(ctx.env, ctx.system, targets, p)
    errors, unsettled = [], []
    try:
        rec = backends.storage(ctx.env, ctx.system, list(targets))
    except Exception as e:  # noqa: BLE001  an unreadable size fails the unit, with its reason
        rec = {"targets": {}, "error": "%s: %s" % (type(e).__name__, str(e)[:500])}
        errors.append("storage not readable: " + rec["error"])
    dsz = sizes.dataset_sizes(ds, sorted({SIGNAL[t] for t in targets}), local=ctx.env.get("kind") != "fake")
    out = {}
    for t in targets:
        s = dict((rec.get("targets") or {}).get(t) or {"bytes": None, "rows": None})
        if t in settle:
            s.update(settle[t])
        sig = SIGNAL[t]
        pq = (dsz.get(sig) or {}).get("manifest_bytes")
        rows = s.get("rows")
        s["parquet_bytes"] = pq
        s["bytes_per_row"] = s["bytes"] / rows if (s.get("bytes") is not None and rows) else None
        s["ratio_vs_parquet"] = sizes.ratio(s.get("bytes"), pq)
        s["ratio_vs_raw_json"] = None
        s["raw_json"] = sizes.RAW_JSON
        if ctx.system in ("ch", "cs"):
            s["uncompressed_vs_compressed"] = sizes.ratio(s.get("data_uncompressed_bytes"),
                                                          s.get("data_compressed_bytes"))
            s["secondary_share_of_disk"] = sizes.ratio(s.get("secondary_indices_compressed_bytes"), s.get("bytes"))
        if s.get("bytes") is None:
            errors.append("%s: size not readable" % t)
        running = (s.get("stats") or {}).get("merges_current")
        if ctx.system == "os" and s.get("settled") and running:       # D-391: the size reading itself saw a merge
            s.update(settled=False, settle_note="a merge was running at the size reading (%s)" % running)
        if s.get("settled") and "settle_count" in s:                  # D-401: the same data as the quiet reading
            now = (s.get("stats") or {}).get("segments_count") if ctx.system == "os" else s.get("parts")
            unit = "segments" if ctx.system == "os" else "active parts"
            if now is None or (ctx.system == "os" and running is None):
                s.update(settled=False, settle_note="the size reading has no %s or merge count" % unit)
            elif now != s["settle_count"]:
                s.update(settled=False, settle_note="%s %s at the size reading, %s at the last quiet reading" % (
                    now, unit, s["settle_count"]))
        if s.get("settled") is False:          # D-384: a reported size is a settled one
            unsettled.append("%s: %s; measure again once the merges end (obench campaign rerun)" % (
                t, s.get("settle_note") or "not settled"))
            errors.append(unsettled[-1])
        errors += ["%s: %s" % (t, e) for e in s.get("errors") or []]
        out[t] = s
    chk = sizes.checks("os" if ctx.system == "os" else "ch", {"targets": out, "domain": rec.get("domain")}, dsz,
                       SIGNAL)
    rows_bad = [c for c in chk if c["check"] == "rows equal the manifest" and not c["pass"]]
    errors += ["%s: rows %s, manifest %s" % (c["target"], c["a"], c["b"]) for c in rows_bad]
    res = {"targets": out, "dataset": dsz, "checks": chk, "check_failures": [c for c in chk if not c["pass"]],
           "raw_json": sizes.RAW_JSON, "read_at": rec.get("read_at"),
           "status": "fail" if errors else "ok"}
    for k in ("domain", "cluster", "synthetic", "error"):
        if k in rec:
            res[k] = rec[k]
    if errors:
        res["errors"] = list(dict.fromkeys(errors))
    if unsettled and set(errors) == set(unsettled):
        res["unsettled_only"] = True           # D-388: the halt rule does not count it (conductor.is_test_result)
    return res
