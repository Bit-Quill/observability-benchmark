# SPDX-License-Identifier: Apache-2.0
"""Failed executions as the client recorded them (D-173).

Every request a unit sends is one row of its requests.parquet, written by the host that sent it: the query, its
phase and iteration, the client, the start on that host's monotonic clock, the elapsed time, the status, the HTTP
status, the error text and whether the request opened a new connection. A failed execution (a row that G-07 counts)
is reported from that row alone: nothing is read from the target's own logs or metrics, so the same report works for
a target the benchmark does not manage.

The UTC start comes from the clock pair (`obench.clock`: monotonic ns and wall ns, read together) that
requests.parquet carries in its schema metadata, written by the host that recorded the rows. A file written before
D-173 has no pair: its rows give the offset from the unit's first request instead, and say that the wall time was not
recorded.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time

CAP = 20                                   # rows kept per unit (gates.json, the report); the total is kept apart
ANCHOR_KEY = b"obench.clock"
COLUMNS = ["query_id", "qid", "purpose", "iter", "step", "status", "t_start_ns", "latency_ms", "error",
           "http_status", "new_conn", "client"]
_CLASS = re.compile(r"\b([A-Z][A-Za-z0-9]*(?:Error|Exception|Disconnected|Timeout|Reset|Refused|Closed)[A-Za-z0-9]*)\b")


def anchor_metadata(clock=None) -> dict:
    """Schema metadata with the clock pair of this host (or of `clock`: now_ns() and wall_s())."""
    if clock is not None:
        mono, wall = int(clock.now_ns()), int(clock.wall_s() * 1e9)
    else:
        mono, wall = time.monotonic_ns(), time.time_ns()
    return {ANCHOR_KEY: json.dumps({"mono_ns": mono, "wall_ns": wall}).encode()}


def read_anchor(path: str) -> dict | None:
    """The clock pair of a requests.parquet, or None (no file, or written before D-173)."""
    try:
        import pyarrow.parquet as pq
        md = pq.read_schema(path).metadata or {}
        a = json.loads(md[ANCHOR_KEY]) if ANCHOR_KEY in md else None
        return a if isinstance(a, dict) and isinstance(a.get("mono_ns"), int) and isinstance(a.get("wall_ns"), int) \
            else None
    except (OSError, ValueError, KeyError, ImportError):
        return None


def error_class(err) -> str | None:
    """The exception class named in a client error text (`RemoteDisconnected`, `ReadTimeout`), else its prefix
    before the first ':' (`timeout`, `http 502`)."""
    if not err:
        return None
    found = _CLASS.findall(str(err))
    if found:
        return found[-1]
    head = str(err).split(":", 1)[0].strip()
    return head[:40] if head and len(head) <= 40 else None


def _utc(wall_ns: int) -> str:
    t = dt.datetime.fromtimestamp(wall_ns / 1e9, dt.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (t.microsecond // 1000)


def _clean(text) -> str | None:
    if text is None:
        return None
    from .redact import scrub_addresses_str, scrub_str
    return scrub_addresses_str(scrub_str(str(text)))[:300]


def records(rows: list, anchor: dict | None, first_ns: int | None) -> list:
    """One record per failed row, in start order: what the client saw."""
    out = []
    for r in sorted(rows, key=lambda x: x.get("t_start_ns") or 0):
        t = r.get("t_start_ns")
        nc = r.get("new_conn")
        err = r.get("error")
        rec = {"query": r.get("qid"), "phase": r.get("purpose"), "iteration": r.get("iter"),
               "step": r.get("step") or None, "client": r.get("client"),
               "started_utc": _utc(anchor["wall_ns"] + t - anchor["mono_ns"]) if anchor and t is not None else None,
               "after_first_s": round((t - first_ns) / 1e9, 3) if t is not None and first_ns is not None else None,
               "elapsed_ms": round(float(r["latency_ms"]), 1) if r.get("latency_ms") is not None else None,
               "status": r.get("status"), "http_status": r.get("http_status"),
               "error_kind": (str(err).split(":", 1)[0].strip()[:40] or None) if err and ":" in str(err) else None,
               "error_class": error_class(err), "error": _clean(err),
               "connection": None if nc is None else ("new" if nc else "reused")}
        rec = {k: v for k, v in rec.items() if v is not None}
        rec["line"] = line(rec)              # the one line Mission Control shows (its publisher runs standalone)
        out.append(rec)
    return out


def summary(failed: list, total: int) -> dict:
    return {"failed_total": int(total), "failed": failed[:CAP]}


def when(rec: dict) -> str:
    if rec.get("started_utc"):
        return rec["started_utc"]
    if rec.get("after_first_s") is not None:
        return "%.1f s after the unit's first request (wall time not recorded)" % rec["after_first_s"]
    return "not recorded"


def line(rec: dict) -> str:
    """One line: 'Q38 hot #15 on cli-b at 2026-...Z, failed after 6,080.9 ms: connection RemoteDisconnected (Remote
    end closed connection without response); reused connection; no HTTP status'."""
    what = " ".join(str(x) for x in (rec.get("query"), rec.get("phase")) if x) + (
        " #%s" % rec["iteration"] if rec.get("iteration") is not None else "") + (
        " at step %s" % rec["step"] if rec.get("step") else "")
    err = " ".join(x for x in (rec.get("error_kind"), rec.get("error_class")) if x) or rec.get("status") or "failed"
    msg = rec.get("error") or ""
    inner = re.search(r"\(\s*'([^']{1,120})'\s*\)\)?\s*$", msg)
    detail = " (%s)" % inner.group(1) if inner else ""
    at = ("at %s" % rec["started_utc"]) if rec.get("started_utc") else (
        "%.1f s after the unit's first request (wall time not recorded)" % rec["after_first_s"]
        if rec.get("after_first_s") is not None else "at an unrecorded time")
    ms = "{:,.1f}".format(rec["elapsed_ms"]) if rec.get("elapsed_ms") is not None else "?"
    parts = ["%s on %s %s, failed after %s ms: %s%s" % (what, rec.get("client") or "the client", at, ms, err, detail)]
    if rec.get("connection"):
        parts.append("%s connection" % rec["connection"])
    parts.append("HTTP %s" % rec["http_status"] if rec.get("http_status") else "no HTTP status")
    return "; ".join(parts)


def for_unit(ad: str) -> dict | None:
    """{failed_total, failed} of a unit attempt folder: from its gates.json (G-07 values, D-173), else derived from
    its requests.parquet by the G-07 rule (a run before D-173). None when nothing failed or nothing was recorded."""
    from .rundir import read_json
    g7 = next((g for g in read_json(os.path.join(ad, "gates.json"), []) or []
               if isinstance(g, dict) and g.get("gate") == "G-07"), None)
    vals = (g7 or {}).get("values") or {}
    if vals.get("failed"):
        return {"failed_total": int(vals.get("failed_total") or len(vals["failed"])), "failed": vals["failed"][:CAP]}
    if not os.path.exists(os.path.join(ad, "requests.parquet")):
        return None
    from .gates import g07
    r = g07(ad, read_json(os.path.join(ad, "manifest.json"), {}) or {}, {})
    v = (r or {}).get("values") or {}
    return {"failed_total": int(v["failed_total"]), "failed": v["failed"][:CAP]} if v.get("failed") else None


# ------------------------------------------------------------------ failed load requests (D-174)
LOAD_HEAD = ["client", "started (UTC)", "elapsed ms", "HTTP", "target", "file", "request", "documents or rows",
             "outcome", "error as the client recorded it"]
_AMB_TEXT = re.compile(r"(\S+): bulk of (\d+) documents answered (\d+)")


def load_failures(ad: str) -> dict | None:
    """{failed_total, failed} of a load unit attempt: every load request its clients recorded as not accepted (an
    OS-OPT bulk answered with no response, 5xx or another non-429 error; a ClickHouse insert or slice that failed),
    from the per-client request records under <attempt>/load/ (bulks-*.jsonl, inserts*.jsonl) and nothing else, so
    it reads the same for a target the benchmark does not manage. None when no request failed."""
    import glob
    out = []
    for cdir in sorted(glob.glob(os.path.join(ad, "load", "client-*"))):
        client = os.path.basename(cdir)[len("client-"):]
        wtext = []                       # worker.json errors: the error text of records written before D-174
        try:
            with open(os.path.join(cdir, "worker.json"), encoding="utf-8") as f:
                wtext = [str(x.get("error")) for x in json.load(f).get("per_file") or []
                         if isinstance(x, dict) and x.get("error")]
        except (OSError, ValueError):
            pass
        for p in sorted(glob.glob(os.path.join(cdir, "bulks-*.jsonl"))) + sorted(glob.glob(os.path.join(cdir, "inserts*.jsonl"))):
            ins = os.path.basename(p).startswith("inserts")
            with open(p, encoding="utf-8") as f:
                lines = [json.loads(x) for x in f if x.strip()]
            for r in lines:
                code = r.get("status") if ins else r.get("code")
                if ins and not (code != 200 or r.get("error")):
                    continue
                if not ins and code == 429:
                    continue
                if not ins and code == 200 and not r.get("items_unresolved"):
                    continue          # D-176: a 200 with items that may or may not be stored stopped the load
                err = r.get("error")
                if not ins and not err:
                    m = [t for t in wtext if (_AMB_TEXT.search(t) or [None])[0] and
                         _AMB_TEXT.search(t).group(1) == r.get("index") and
                         int(_AMB_TEXT.search(t).group(2)) == int(r.get("docs") or -1)]
                    err = m[0] if m else None
                lat = r.get("lat")
                t_end = r.get("t")
                start = (float(t_end) - float(lat or 0)) if t_end else None
                req = ("slice %s" % r["slice"]) if "slice" in r else ("bulk %s" % r["bulk"]) if "bulk" in r else \
                    ("insert" if ins else "bulk")
                amb = (r.get("ambiguous") or [{}])[0] if ins else {}
                rec = {"client": client, "started_utc": _utc(int(start * 1e9)) if start else None,
                       "elapsed_ms": round(float(lat) * 1000, 1) if lat is not None else None,
                       "http_status": code if code else None,
                       "target": r.get("target") if ins else r.get("index"), "file": r.get("file"),
                       "request": req, "count": r.get("rows") if ins else r.get("docs"),
                       "outcome": amb.get("outcome") or r.get("outcome") or (
                           "unresolved" if (code or 0) in (0, 502, 503, 504) else
                           "%d items unresolved" % r["items_unresolved"] if r.get("items_unresolved") else
                           "not accepted"),
                       "error": _clean(err), "_t": start or 0}
                out.append({k: v for k, v in rec.items() if v is not None})
    if not out:
        return None
    out.sort(key=lambda x: (x["_t"], x["client"]))
    for x in out:
        x.pop("_t", None)
    return {"failed_total": len(out), "failed": out[:CAP]}


# ------------------------------------------------------------------ row checks not answered (D-178)
ROWCHECK_HEAD = ["target", "HTTP", "error as the client got it", "query"]


def row_check_failures(ad: str) -> dict | None:
    """{failed: [{target, http_status, error, query}]} of a load unit attempt: each row check (G-03) query the target
    did not answer, from its load-check.json (what the client sent and got). None when every check was read."""
    try:
        with open(os.path.join(ad, "load-check.json"), encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    out = []
    for t, c in sorted((doc.get("targets") or {}).items()):
        u = c.get("unreadable") if isinstance(c, dict) else None
        if u:
            out.append({k: v for k, v in {"target": t, "http_status": u.get("http_status"),
                                          "error": _clean(u.get("error")), "query": u.get("query")}.items()
                        if v is not None})
    return {"failed": out} if out else None
