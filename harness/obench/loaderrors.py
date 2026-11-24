# SPDX-License-Identifier: Apache-2.0
"""Load errors as the clients recorded them (D-176).

A load unit's clients write one line per request (load/client-<name>/bulks-<pid>.jsonl for OS-OPT, inserts*.jsonl for
ClickHouse) and, since D-176, one line per failed OS-OPT bulk item and per item accepted after a re-send
(items-<pid>.jsonl). From those records only, nothing read from the target, this module gives per target:

- `groups`: every item error and every request (whole-bulk or insert) error, grouped by kind, status and error
  type: the count, the first and last UTC time, how many were re-sent, accepted after a re-send, left unresolved
  (the load stopped) or not stored, and one example error text;
- `requests`: every failed request and every attempt of it, one row each;
- `flag`: when the load re-sent anything, the "with retries" flag: items re-sent per error type, bulks re-sent and
  the client time spent in retries (the latency of each re-send plus the backoff before it, summed over the loader
  processes);
- `rowcheck`: the G-03 difference of the target when the unit's row check failed (load-check.json);
- `resent_no_response` (D-278): the bulks re-sent after their connection closed without a response, or that were
  never sent, with their attempts and whether a re-send was accepted; such a bulk may have been applied twice.

A bulk without a response is shown by what the client's exception told (D-278, the record's `transport`): "no response
(connection closed)" or "not sent (connection failed)"; any other one, and every record before D-278, as "no
response".

Records written before D-176 have no item lines, no attempt numbers and no wait times: the item outcomes are then
read from each response line's counts (items re-sent, still failed), "accepted after a re-send" is given only when
no item of the target stayed failed, and the retry time is not recorded.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re

from . import conndiag

CAP_ROWS = 200                     # request rows shown in a report; the evidence file has every one
CAP_RECORDS = 200_000              # records in a report directory's per-item file
GROUP_HEAD = ["system", "round", "target", "kind", "HTTP / item status", "error type", "count", "first (UTC)",
              "last (UTC)", "re-sent", "accepted after re-send", "unresolved", "not stored",
              "example as the client recorded it"]
REQ_HEAD = ["system", "round", "target", "client", "started (UTC)", "elapsed ms", "HTTP", "file", "bulk", "attempt",
            "documents or rows", "outcome", "error as the client recorded it"]


def _utc(t) -> str | None:
    if t is None:
        return None
    try:
        x = dt.datetime.fromtimestamp(float(t), dt.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return x.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (x.microsecond // 1000)


def _clean(text) -> str | None:
    if not text:
        return None
    from .redact import scrub_addresses_str, scrub_str
    return scrub_addresses_str(scrub_str(str(text)))[:300]


RESEND_KEYS = ("502", "closed", "connect")      # a re-send's `resend` for a whole bulk (D-176, D-278)


def status_of(r: dict):
    """The HTTP status a report shows for an OS-OPT request record: its code, or for a bulk without a response what
    the client's exception told (D-278)."""
    from .loaders.os_bulk import NO_RESPONSE_STATUS
    code = r.get("code")
    if not code:
        return NO_RESPONSE_STATUS.get(r.get("transport"), code)
    return code


def _key_rule(key: str) -> str:
    from .loaders.os_bulk import item_rule
    st, _, typ = key.partition(" ")
    try:
        s = int(st)
    except ValueError:
        s = 500
    return item_rule(s, None if typ in ("", "unknown") else typ)[0]


def split_line(rec: dict) -> dict:
    """Per "STATUS TYPE" key of one OS-OPT response line: {count, resent, not_stored, unresolved}, from the line's
    failure counts and its items_429 / items_retry / items_err / items_unresolved totals (unresolved first to the
    `stop` keys, not stored first to the `error` keys, the rest re-sent)."""
    fails = {k: int(v) for k, v in (rec.get("failures") or {}).items()}
    out = {k: {"count": v, "resent": 0, "not_stored": 0, "unresolved": 0} for k, v in fails.items()}
    left = dict(fails)

    def take(n, field, prefer):
        n = int(n or 0)
        for k in sorted(left, key=lambda k: (_key_rule(k) != prefer, k)):
            if n <= 0:
                break
            x = min(n, left[k])
            out[k][field] += x
            left[k] -= x
            n -= x
    take(rec.get("items_unresolved"), "unresolved", "stop")
    take(rec.get("items_err"), "not_stored", "error")
    take(int(rec.get("items_retry") or 0) + int(rec.get("items_429") or 0), "resent", "resend")
    for k, v in left.items():           # a count the line's totals do not cover: not stored
        out[k]["not_stored"] += v
    return out


def flag_of_records(recs: list, items: list | None = None) -> dict | None:
    """The "with retries" flag of one target's OS-OPT request records, or None when nothing was re-sent."""
    by = {}
    if items:
        for x in items:
            if x.get("action") == "re-sent":
                k = "%s %s" % (x.get("status"), x.get("type") or "unknown")
                by[k] = by.get(k, 0) + 1
    else:
        for r in recs:
            for k, v in split_line(r).items():
                if v["resent"]:
                    by[k] = by.get(k, 0) + v["resent"]
    bulks = sum(1 for r in recs if r.get("code") == 429 or (r.get("code") in (0, 502) and r.get("outcome") == "re-sent"))
    timed = [r for r in recs if r.get("resend") or r.get("wait_s")]
    if not by and not bulks:
        return None
    return {"items_resent": dict(sorted(by.items())), "items_resent_total": sum(by.values()), "bulks_resent": bulks,
            "retry_s": round(sum(float(r.get("lat") or 0) + float(r.get("wait_s") or 0) for r in timed), 3)
            if timed else None}


def flag_text(fl: dict | None) -> str:
    if not fl:
        return ""
    parts = ["%s %s" % ("{:,}".format(v), k) for k, v in (fl.get("items_resent") or {}).items()]
    t = "with retries: %s items re-sent (%s)" % ("{:,}".format(fl.get("items_resent_total") or 0),
                                                 ", ".join(parts) or "none")
    t += ", %s bulks re-sent" % "{:,}".format(fl.get("bulks_resent") or 0)
    t += (", %.1f s in retries" % fl["retry_s"]) if fl.get("retry_s") is not None else ", retry time not recorded"
    return t


def _read(load_dir: str):
    reqs, items = [], []
    for cdir in sorted(glob.glob(os.path.join(load_dir, "client-*"))):
        client = os.path.basename(cdir)[len("client-"):]
        for pat, dst, kind in (("bulks-*.jsonl", reqs, "os"), ("inserts*.jsonl", reqs, "ch"),
                               ("items-*.jsonl", items, "os")):
            for p in sorted(glob.glob(os.path.join(cdir, pat))):
                with open(p, encoding="utf-8", errors="replace") as f:
                    for ln in f:
                        if ln.strip():
                            try:
                                r = json.loads(ln)
                            except ValueError:
                                continue
                            r["_client"], r["_kind"] = client, kind
                            dst.append(r)
    return reqs, items


def _target(r) -> str:
    return str(r.get("index") or r.get("target") or "-")


def _failed_req(r) -> bool:
    if r["_kind"] == "ch":
        return r.get("status") != 200 or bool(r.get("error"))
    return r.get("code") not in (200,) or bool(r.get("items_unresolved"))


def summarize(load_dir: str, row_check: dict | None = None) -> dict:
    """{target: {groups, requests, requests_total, flag, rowcheck, per_item: bool}} of one load unit's records; {}
    when no request or item failed."""
    if not os.path.isdir(load_dir):
        return {}
    reqs, items = _read(load_dir)
    out = {}
    for tgt in sorted({_target(r) for r in reqs} | {_target(x) for x in items}):
        mine = [r for r in reqs if _target(r) == tgt]
        its = [x for x in items if _target(x) == tgt]
        groups = {}

        def g(kind, status, typ):
            return groups.setdefault((kind, str(status), typ or "-"), {
                "kind": kind, "status": str(status), "type": typ or "-", "count": 0, "first": None, "last": None,
                "resent": 0, "accepted_after_resend": 0, "unresolved": 0, "not_stored": 0, "example": None})

        def seen(e, t, text):
            if t is not None:
                e["first"] = t if e["first"] is None else min(e["first"], t)
                e["last"] = t if e["last"] is None else max(e["last"], t)
            if not e["example"] and text:
                e["example"] = _clean(text)
        os_recs = [r for r in mine if r["_kind"] == "os"]
        if its:                                    # D-176 records: one line per failed item
            for x in its:
                if x.get("action") == "accepted after re-send":
                    st, _, typ = str(x.get("first") or "unknown unknown").partition(" ")
                    g("item", st, typ)["accepted_after_resend"] += 1
                    continue
                e = g("item", x.get("status"), x.get("type"))
                e["count"] += 1
                e[{"re-sent": "resent", "unresolved": "unresolved"}.get(x.get("action"), "not_stored")] += 1
                seen(e, x.get("t"), x.get("reason"))
        else:                                      # before D-176: the counts of each response line
            for r in os_recs:
                for k, v in split_line(r).items():
                    st, _, typ = k.partition(" ")
                    e = g("item", st, typ)
                    for f in ("count", "resent", "not_stored", "unresolved"):
                        e[f] += v[f]
                    seen(e, r.get("t"), r.get("reason") if len(r.get("failures") or {}) == 1 else None)
            stayed = sum(int(r.get("items_err") or 0) + int(r.get("items_unresolved") or 0) for r in os_recs)
            for e in groups.values():
                e["accepted_after_resend"] = e["resent"] if not stayed else None
                e["note"] = "per-item outcome not recorded (records before D-176)" + (
                    "; no item stayed failed" if not stayed else "")
        rows = []
        for r in mine:
            if not _failed_req(r):
                continue
            ch = r["_kind"] == "ch"
            code = r.get("status") if ch else status_of(r)
            if code == 200 and r.get("items_unresolved"):
                outcome = "items unresolved: the load stopped"
            elif ch:
                outcome = (r.get("ambiguous") or [{}])[0].get("outcome") or "not accepted"
            elif code == 429:
                outcome = "re-sent"
            else:
                outcome = r.get("outcome") or ("unresolved" if r.get("code") in (0, 502, 503, 504) else "not accepted")
            err = r.get("error") or (r.get("reason") if code == 200 else None)
            lat, t_end = r.get("lat"), r.get("t")
            start = float(t_end) - float(lat or 0) if t_end is not None else None
            if code != 200:              # a 200 with unresolved items: its items are in the item groups
                e = g("insert" if ch else "bulk", code or "no response", _err_class(err) if err else None)
                e["count"] += 1
                if outcome == "re-sent":
                    e["resent"] += 1
                elif outcome.startswith("unresolved"):
                    e["unresolved"] += 1
                else:
                    e["not_stored"] += 1
                seen(e, start, err)
            rows.append({"client": r["_client"], "started_utc": _utc(start), "_t": start or 0,
                         "elapsed_ms": round(float(lat) * 1000, 1) if lat is not None else None,
                         "http_status": code, "file": r.get("file"),
                         "bulk": r.get("slice") if ch else r.get("bulk"), "attempt": r.get("attempt"),
                         "count": r.get("rows") if ch else r.get("docs"), "outcome": outcome, "error": _clean(err),
                         **conndiag.fields(r)})                 # D-279: the request's connection
        # a re-sent bulk accepted later: the 200 line of the same file and bulk with resend "502" (D-176) or the
        # no-response kind (D-278)
        acc = {(r.get("file"), r.get("bulk")) for r in os_recs if r.get("resend") in RESEND_KEYS and
               r.get("code") == 200}
        for (kind, st, typ), e in groups.items():
            if kind == "bulk" and e["resent"]:
                e["accepted_after_resend"] = sum(1 for r in rows if str(r["http_status"]) == st and r["outcome"] ==
                                                 "re-sent" and (r["file"], r["bulk"]) in acc)
            if kind == "bulk" and st == "429":
                e["accepted_after_resend"] = None
                e["note"] = "a whole-bulk 429 is retried until accepted or the load stops"
        rows.sort(key=lambda x: (x["_t"], x["client"]))
        for x in rows:
            x.pop("_t", None)
        if not groups and not rows:
            continue
        gl = []
        for e in sorted(groups.values(), key=lambda e: (e["kind"] != "item", e["first"] or 0, e["status"], e["type"])):
            if not e["count"] and not e["accepted_after_resend"]:
                continue
            e = dict(e, first=_utc(e["first"]), last=_utc(e["last"]))
            gl.append({k: v for k, v in e.items() if v is not None})
        ent = {"groups": gl, "requests": rows[:CAP_ROWS], "requests_total": len(rows), "per_item": bool(its),
               "flag": flag_of_records(os_recs, its) if os_recs else None,
               "resent_no_response": resent_no_response(os_recs, acc) or None,
               "conn_spread": conndiag.spread([r for r in os_recs if _failed_req(r)], os_recs)}     # D-279
        rc = (row_check or {}).get(_short(tgt)) or (row_check or {}).get(tgt)
        if rc:
            ent["rowcheck"] = rc
        out[tgt] = {k: v for k, v in ent.items() if v is not None}
    return out


def resent_no_response(os_recs: list, acc: set | None = None) -> list:
    """D-278: the bulks of one target re-sent after their connection closed without a response, or that were never
    sent: [{file, bulk, client, transport, resends, accepted}] in time order (at most CAP_ROWS); `accepted`: a re-send
    of it was accepted. Such a bulk may have been applied twice: its documents carry no row id, so only G-03 can
    tell."""
    if acc is None:
        acc = {(r.get("file"), r.get("bulk")) for r in os_recs if r.get("resend") in RESEND_KEYS and
               r.get("code") == 200}
    by = {}
    for r in sorted(os_recs, key=lambda r: float(r.get("t") or 0)):
        if r.get("code") == 0 and r.get("outcome") == "re-sent":
            k = (r.get("_client"), r.get("file"), r.get("bulk"))
            e = by.setdefault(k, {"file": r.get("file"), "bulk": r.get("bulk"), "client": r.get("_client"),
                                  "transport": r.get("transport"), "first_utc": _utc(r.get("t")), "resends": 0})
            e["resends"] += 1
    for (c, f, b), e in by.items():
        e["accepted"] = (f, b) in acc
    return list(by.values())[:CAP_ROWS]


def resent_names(lst: list, limit: int = 8) -> str:
    """"file bulk N" of the re-sent no-response bulks (D-278), the first `limit` of them and the count of the rest."""
    xs = ["%s bulk %s" % (x.get("file"), x.get("bulk")) for x in lst or []]
    return ", ".join(xs[:limit]) + (" and %d more" % (len(xs) - limit) if len(xs) > limit else "")


def _short(index: str) -> str:
    """obench-spans-r2 -> spans: the row check names targets by signal."""
    m = re.match(r"^obench-(logs|spans)-", str(index))
    return m.group(1) if m else str(index)


def _err_class(err) -> str | None:
    from .failedexec import error_class
    return error_class(err)


def row_check(ad: str) -> dict:
    """The G-03 difference per target (load-check.json) when it differs: rows expected and got, the groups that
    differ and the first of them."""
    try:
        with open(os.path.join(ad, "load-check.json"), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for t, v in (d.get("targets") or {}).items():
        if not isinstance(v, dict) or v.get("equal", True):
            continue
        diff = v.get("diff") or {}
        rows = diff.get("totals.rows") or {}
        gr = diff.get("groups") or {}
        out[t] = {k: x for k, x in {
            "rows_expected": rows.get("expected"), "rows_got": rows.get("got"),
            "rows_more": (rows.get("got") - rows.get("expected")) if isinstance(rows.get("got"), int) and
            isinstance(rows.get("expected"), int) else None,
            "groups_differ": gr.get("differ"), "first_groups": (gr.get("first") or [])[:5],
            "other_checks": sorted(k for k in diff if k not in ("groups", "totals.rows"))}.items() if x not in (None, [])}
    return out


RULE_D278, RULE_D176 = "D-278", "D-176"


def resend_rule(load_dir: str) -> str | None:
    """D-289: the whole-bulk re-send rule an OS-OPT load's loader followed, from its clients' own per-file records
    (load/client-*/worker.json `per_file`), not from the code that reads them: "D-278" when they count
    `bulks_resent_no_response` (the counter D-278 added: a bulk without a response is re-sent like a 502), "D-176"
    when they count `bulks_resent_502` only (a bulk without a response stops the load), None when no client of the
    load recorded either (a ClickHouse load, or no such record)."""
    rule = None
    for p in sorted(glob.glob(os.path.join(load_dir, "client-*", "worker.json"))):
        try:
            with open(p, encoding="utf-8") as f:
                w = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(w, dict) or w.get("system") not in (None, "os"):
            continue
        for x in w.get("per_file") or []:
            if isinstance(x, dict) and "bulks_resent_no_response" in x:
                return RULE_D278
            if isinstance(x, dict) and "bulks_resent_502" in x:
                rule = RULE_D176
    return rule


def for_unit(ad: str) -> dict:
    """summarize() of a unit attempt folder (<ad>/load), with its row check difference."""
    return summarize(os.path.join(ad, "load"), row_check(ad))


def evidence(ad: str, unit: str, run: str) -> dict:
    """The full per-item list of a load unit for its report directory: every item line (D-176 records) or, for
    older records, every response line that carried a failed item; and every failed request."""
    reqs, items = _read(os.path.join(ad, "load"))
    keep = ("t", "index", "target", "file", "bulk", "item", "attempt", "status", "type", "reason", "action", "first",
            "code", "docs", "rows", "failures", "items_429", "items_retry", "items_err", "items_unresolved", "lat",
            "wait_s", "resend", "outcome", "error", "slice") + conndiag.FIELDS        # D-279
    sel = items if items else [r for r in reqs if r.get("failures") or _failed_req(r)]
    if items:
        sel = sel + [r for r in reqs if _failed_req(r)]
    recs = []
    for r in sel[:CAP_RECORDS]:
        x = {k: r[k] for k in keep if k in r}
        x["client"] = r["_client"]
        if "t" in x:
            x["utc"] = _utc(x["t"])
        for k in ("reason", "error"):
            if x.get(k):
                x[k] = _clean(x[k])
        recs.append(x)
    return {"schema": "obench-load-errors/1", "unit": unit, "run": run, "per_item": bool(items),
            "note": "every failed bulk item and every item accepted after a re-send, as the clients recorded them"
            if items else "records before D-176: one line per response that carried a failed item, with its counts",
            "records_total": len(sel), "truncated": len(sel) > CAP_RECORDS, "records": recs}


def evidence_name(rnd, system, run) -> str:
    return "evidence-loaderr-r%s-%s-%s.json" % (rnd, system, re.sub(r"[^A-Za-z0-9._-]", "-", str(run))[:30])


def _hms(t) -> str | None:
    u = _utc(t)
    return u[11:19] + "Z" if u else None


def load_stop(ad: str, system: str | None = None, load_dir: str | None = None) -> dict | None:
    """D-195: why a load unit's load stopped, from its clients' records only, when it stopped on an outcome no client
    could resolve: OS-OPT bulk items answered with a 5xx (D-176) or a whole bulk or a ClickHouse insert without a
    usable answer (D-174). None when no record was left unresolved (a load that completed, or one that failed in
    another way). -> {system, at (UTC), at_t, items, requests, groups, os_side, row_check_ran, text}; `os_side`: the
    outcome came from the OS-OPT domain (the case the campaign engine restarts once, D-196); `text` is the line the
    halt, the engine's alert, G-03 and Mission Control show. `load_dir`: the records' folder (default <ad>/load)."""
    load_dir = load_dir or os.path.join(ad, "load")
    if not os.path.isdir(load_dir):
        return None
    reqs, items = _read(load_dir)
    if not system:
        man = {}
        try:
            with open(os.path.join(ad, "manifest.json"), encoding="utf-8") as f:
                man = json.load(f)
        except (OSError, ValueError):
            pass
        system = man.get("system") or ("os" if any(r["_kind"] == "os" for r in reqs) else "ch")
    by, first, times, n_items, n_req = {}, {}, [], 0, 0
    unres = [x for x in items if x.get("action") == "unresolved"]
    if unres:
        for x in unres:
            k = (str(x.get("status")), str(x.get("type") or "unknown"))
            by[k] = by.get(k, 0) + 1
            if x.get("t") is not None:
                times.append(float(x["t"]))
                first[k] = min(first.get(k, float(x["t"])), float(x["t"]))
        n_items = len(unres)
    else:                    # records before D-176, or a 200 line whose items were not written one by one
        for r in reqs:
            if r["_kind"] == "os" and r.get("items_unresolved"):
                for k, v in split_line(r).items():
                    if v["unresolved"]:
                        st, _, typ = k.partition(" ")
                        k = (st, typ or "unknown")
                        by[k] = by.get(k, 0) + v["unresolved"]
                        n_items += v["unresolved"]
                        if r.get("t") is not None:
                            first[k] = min(first.get(k, float(r["t"])), float(r["t"]))
                if r.get("t") is not None:
                    times.append(float(r["t"]))
    reqby = {}
    for r in reqs:
        if r["_kind"] == "os":
            bad = r.get("code") in (0, 502, 503, 504) and str(r.get("outcome") or "unresolved").startswith(
                "unresolved") and r.get("outcome") != "re-sent"
        else:
            bad = any((a or {}).get("outcome") == "unresolved" for a in r.get("ambiguous") or [])
        if not bad:
            continue
        code = status_of(r) if r["_kind"] == "os" else r.get("status")
        k = ("insert" if r["_kind"] == "ch" else "bulk", str(code or "no response"),
             _err_class(r.get("error")) or "-")
        reqby[k] = reqby.get(k, 0) + 1
        n_req += 1
        if r.get("t") is not None:
            times.append(float(r["t"]))
    if not n_items and not n_req:
        return None
    from .systems import NAME
    parts = []
    stat = {}
    order = sorted(by, key=lambda k: (first.get(k, float("inf")), k))     # the error types in the order they came
    for st, typ in order:
        stat.setdefault(st, []).append((typ, by[(st, typ)]))
    for st, ts in sorted(stat.items()):
        parts.append("%s items %s %s" % ("{:,}".format(sum(n for _, n in ts)), st, " / ".join(t for t, _ in ts)))
    for (kind, code, cls), n in sorted(reqby.items()):
        parts.append("%s %s%s %s%s" % ("{:,}".format(n), kind, "" if n == 1 else "s", code,
                                       "" if cls == "-" else " " + cls))
    rule = "D-176" if n_items else "D-174"
    ran = os.path.isfile(os.path.join(ad, "load-check.json"))
    at = max(times) if times else None
    text = "%s load stopped%s: %s, unresolved (%s)%s" % (
        NAME.get(system, system), " at %s" % _hms(at) if at is not None else "", ", ".join(parts), rule,
        "" if ran else "; the row check did not run")
    return {"system": system, "at": _utc(at), "at_t": at, "items": n_items, "requests": n_req,
            "groups": [{"status": st, "type": typ, "count": by[(st, typ)]} for st, typ in order] +
                      [{"kind": kind, "status": code, "type": cls, "count": n} for (kind, code, cls), n in
                       sorted(reqby.items())],
            "rule": rule, "os_side": system == "os", "row_check_ran": ran, "text": text}


def mc_line(summ: dict) -> str:
    """One line of a unit's load errors for Mission Control: per target the item and request error counts."""
    parts = []
    for tgt, v in sorted(summ.items()):
        gs = []
        for e in v.get("groups") or []:
            if not e.get("count"):
                continue
            what = ("%s %s" % (e["status"], e["type"])) if e["kind"] == "item" else "%s %s %s" % (
                e["kind"], e["status"], e["type"] if e["type"] != "-" else "")
            how = ", ".join("%s %s" % ("{:,}".format(e[k]), lab) for k, lab in (
                ("resent", "re-sent"), ("unresolved", "unresolved"), ("not_stored", "not stored")) if e.get(k))
            gs.append("%s x %s (%s)" % ("{:,}".format(e["count"]), what.strip(), how))
        if v.get("rowcheck", {}).get("rows_more") is not None:
            gs.append("row check %+d rows" % v["rowcheck"]["rows_more"])
        if gs and v.get("conn_spread"):
            gs.append(conndiag.spread_text(v["conn_spread"]))     # D-279: counts only, no address
        if gs:
            parts.append("%s: %s" % (_short(tgt), "; ".join(gs)))
    return "load errors: " + " | ".join(parts) if parts else ""
